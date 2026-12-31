#!/usr/bin/env python3
"""Вивантажує готові відео VRC Link на ваш сервер, щоб їх бачили друзі.

    python3 hosting/publish.py setup          створити ключ і скрипт для нового сервера
    python3 hosting/publish.py connect IP     запам'ятати сервер і перевірити його
    python3 hosting/publish.py                вивантажити все готове і показати посилання

Після connect запущена програма (./start.sh) вивантажує нові відео сама.
Вміст сервера повторює бібліотеку на ПК: видалене тут зникає і там.
"""
import ipaddress
import json
import re
import shutil
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
from collections import deque
from pathlib import Path

HERE = Path(__file__).resolve().parent
DATA = HERE.parent / "data"
HOME = DATA / "hosting"  # ключ та адреса сервера; у git ця тека не потрапляє
KEY, CONFIG = HOME / "id_ed25519", HOME / "server.json"
ID_RE = re.compile(r"[0-9a-f]{16}")
PAUSE, PAUSE_BAD = 5, 15  # с між перевірками бібліотеки та після збою
AHEAD = 90     # с: на стільки вивантаження має випереджати глядача, бо плеєри качають наперед до хвилини
SLOWDOWN = 1.3  # у стільки разів інтернет може сповільнитися так, що глядач цього не помітить
MEASURE = 5    # с: коротший замір швидкості неточний


class Problem(Exception):
    """Помилка, яку треба показати людині."""


def setup():
    HOME.mkdir(parents=True, exist_ok=True)
    HOME.chmod(0o700)
    if not KEY.exists():
        subprocess.run(["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-C", "vrc-link", "-f", str(KEY)], check=True)
    public = KEY.with_name(KEY.name + ".pub").read_text().strip()
    script = HOME / "oracle-cloud-init.sh"
    script.write_text((HERE / "server-setup.sh").read_text(encoding="utf-8").replace("__PUBLIC_KEY__", public),
                      encoding="utf-8")
    print(f"Скрипт для сервера: {script}\nВставте його вміст у поле «Initialization script», коли створюєте сервер (кроки: hosting/README.md).")


def connect(ip):
    try:
        ip = str(ipaddress.IPv4Address(ip))
    except ValueError:
        raise Problem("Потрібна IP-адреса сервера, наприклад 203.0.113.5")
    if not KEY.exists():
        raise Problem("Немає ключа. Спершу: python3 hosting/publish.py setup")
    server = {"ssh": f"vrclink@{ip}", "port": 22, "url": f"https://{ip.replace('.', '-')}.sslip.io"}
    try:
        with urllib.request.urlopen(server["url"], timeout=20) as r:
            ok = r.read(64) == b"VRC Link"
    except (urllib.error.URLError, OSError) as e:
        raise Problem(f"{server['url']} ще не відповідає: {e}\nПісля створення сервера зачекайте 5 хвилин. "
                      "Якщо не допомогло, перевірте, чи відкрито порти 80 і 443 у Security List.")
    if not ok:
        raise Problem(f"{server['url']} відповідає, але це не VRC Link.")
    CONFIG.write_text(json.dumps(server))
    print("Сервер працює:", server["url"])


def parts(folder):
    """Шматки однієї якості в порядку показу: (секунди, байти)."""
    text = (folder / "index.m3u8").read_text()
    return [(float(s), (folder / name).stat().st_size) for s, name in re.findall(r"#EXTINF:([\d.]+),.*\n(\S+)", text)]


def weight(parts):
    return sum(size for _, size in parts)


def safe(parts, done, speed):
    """Чи вивантажиться кожен наступний шматок раніше, ніж до нього дійде глядач, який почне просто зараз."""
    shown, wait = sum(seconds for seconds, _ in parts[:done]), 0
    for seconds, size in parts[done:]:
        wait += size / speed * SLOWDOWN
        if wait > shown - AHEAD:
            return False
        shown += seconds
    return True


class Mirror:
    """Тримає сервер однаковим із бібліотекою на ПК. Довге відео друзі починають дивитися ще під час вивантаження."""

    def __init__(self, data):
        self.library, self.home = data / "library", data / "hosting"
        self.server = self.proc = None
        self.closed = threading.Event()
        self.forget()

    def forget(self):
        self.sent = None    # відео: якості, які вже повністю на сервері. None, поки цього не з'ясували
        self.early = None   # (відео, якість), яку ще вивантажуємо, але вже можна дивитися
        self.clean = False  # чи прибрано із сервера зайве
        self.now = self.percent = self.error = self.detail = None

    def connected(self):
        """Адресу перечитуємо щоразу: сервер можуть під'єднати, коли програма вже працює."""
        try:
            server = json.loads((self.home / "server.json").read_text())
        except (OSError, ValueError):
            server = None
        if server != self.server:
            self.forget()
            self.server = server
        return server is not None

    def ready(self):
        """Готові відео, найновіші перші. Програма переносить сюди теку вже повністю готовою."""
        found = []
        for meta in self.library.glob("*/meta.json"):
            try:
                item = json.loads(meta.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                continue
            if ID_RE.fullmatch(meta.parent.name) and (meta.parent / "master.m3u8").exists():
                found.append((item.get("created") or 0, meta.parent.name, item))
        return {ident: item for _, ident, item in sorted(found, key=lambda x: x[:2], reverse=True)}

    def status(self, item):
        """Що з цим відео на сервері: чи все там, які якості вже можна дивитися, скільки відсотків вивантажено."""
        ident, qualities = item["id"], [r["q"] for r in item.get("renditions") or []]
        sent = (self.sent or {}).get(ident, ())
        return {"online": bool(qualities) and set(qualities) <= set(sent),
                "friends": [q for q in qualities if q in sent or (ident, q) == self.early],
                "upload": self.percent if ident == self.now else None}

    def rsync(self, *args, watch=lambda line: None):
        ssh = (f"ssh -i '{self.home / 'id_ed25519'}' -p {int(self.server['port'])} -o IdentitiesOnly=yes "
               "-o BatchMode=yes -o ConnectTimeout=15 -o ServerAliveInterval=15 -o StrictHostKeyChecking=accept-new "
               f"-o UserKnownHostsFile='\"{self.home / 'known_hosts'}\"'")
        # meta.json містить джерело відео, глядачам його не віддаємо. Програма ховає файли від інших, а Caddy їх читає.
        command = ["rsync", "-rt", "--timeout=60", "--chmod=D755,F644", "--exclude=meta.json",
                   "--no-inc-recursive", "--info=progress2", "-e", ssh, *args]
        said = deque(maxlen=20)
        try:
            self.proc = subprocess.Popen(command, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                         stderr=subprocess.STDOUT, text=True, errors="replace")
        except FileNotFoundError:
            self.error = "Встановіть rsync, щоб вивантажувати відео на сервер."
            return False
        with self.proc as p:
            if self.closed.is_set():  # програму закрили саме під час запуску
                p.terminate()
            for line in p.stdout:
                said.append(line)
                watch(line)
        if p.returncode:
            self.error = "Сервер для друзів не відповідає, пробую знову."
            self.detail = "".join(said).strip()
            self.clean = False  # там могло лишитися недовантажене
        return p.returncode == 0

    def compare(self):
        """Одним запитом з'ясовує, що вже є на сервері. Після перезапуску програми там зазвичай усе."""
        items, missing = self.ready(), set()
        if not self.rsync("--dry-run", "--out-format=%n", f"{self.library}/", f"{self.server['ssh']}:./",
                          watch=lambda name: missing.add("/".join(name.split("/")[:2]))):
            return False
        self.sent = {ident: tuple(r["q"] for r in item["renditions"] if f"{ident}/{r['q']}" not in missing)
                     for ident, item in items.items()}
        return True

    def upload(self, ident, q, qualities):
        """Одна якість одного відео."""
        folder = self.library / ident
        stream = {x: parts(folder / str(x)) for x in qualities}
        total, before = sum(map(weight, stream.values())), sum(weight(stream[x]) for x in self.sent.get(ident, ()))
        todo, start = stream[q], None

        def watch(line):
            nonlocal start
            left = re.search(r"to-chk=(\d+)/", line)  # скільки файлів ще попереду; шматки відео йдуть останніми
            if not left:
                return
            done, now = max(0, len(todo) - int(left[1])), time.monotonic()
            self.percent = int((before + weight(todo[:done])) * 100 / total)
            start = start or (done, now)
            passed, speed = now - start[1], weight(todo[start[0]:done]) / max(now - start[1], 0.001)
            if passed > MEASURE and speed and safe(todo, done, speed):
                self.early = ident, q

        self.now, self.percent = ident, int(before * 100 / total)
        ok = self.rsync(*(f"--exclude=/{x}" for x in qualities if x != q), f"{folder}/", f"{self.server['ssh']}:{ident}/",
                        watch=watch)
        self.now = None
        if ok:
            self.sent = self.sent | {ident: (*self.sent.get(ident, ()), q)}
            self.early = self.error = None
        elif not folder.exists():  # людина видалила відео під час вивантаження
            self.error, ok = None, True
        return ok

    def sync(self):
        """Вивантажує нове, потім прибирає видалене. False, якщо не вдалося."""
        if self.sent is None and not self.compare():
            return False
        while True:
            items = {ident: [r["q"] for r in item["renditions"]] for ident, item in self.ready().items()}
            waiting = [(ident, q) for ident in items for q in items[ident] if q not in self.sent.get(ident, ())]
            if not waiting:
                break
            # Спершу те, що вже дивляться, потім найновіше відео, від найвищої якості: її вмикають найчастіше.
            ident, q = min(waiting, key=lambda x: x != self.early)
            if not self.upload(ident, q, items[ident]):
                return False
        if not self.clean or self.sent.keys() - items.keys():
            # Лише видалення: --existing та --ignore-existing не дають нічого надсилати.
            if not self.rsync("--delete", "--existing", "--ignore-existing", f"{self.library}/", f"{self.server['ssh']}:./"):
                return False
            self.sent = {ident: sent for ident, sent in self.sent.items() if ident in items}
            self.clean = True
        self.error = None
        return True

    def run(self):
        """Працює у фоні, поки працює програма."""
        while not self.closed.is_set():
            try:
                ok = not self.connected() or self.sync()
            except FileNotFoundError:  # відео видалили саме зараз
                ok = False
            self.closed.wait(PAUSE if ok else PAUSE_BAD)

    def close(self):
        self.closed.set()
        if self.proc and self.proc.poll() is None:
            self.proc.terminate()


def publish():
    mirror = Mirror(DATA)
    if not mirror.connected():
        raise Problem("Сервер ще не під'єднано. Спершу: python3 hosting/publish.py connect IP")
    print("Вивантажую…", flush=True)
    if not mirror.sync():
        raise Problem(f"{mirror.error}\n{mirror.detail or ''}")
    print("На сервері все готове.")
    for ident, item in mirror.ready().items():
        print(f"\n{item.get('title') or ident}")
        for r in item["renditions"]:
            print(f"  {r['q']}p  {mirror.server['url']}/v/{ident}/{r['q']}/index.m3u8")


def main(args):
    for tool in ("rsync", "ssh", "ssh-keygen"):
        if not shutil.which(tool):
            raise Problem(f"Встановіть {tool}.")
    if args == ["setup"]:
        setup()
    elif len(args) == 2 and args[0] == "connect":
        connect(args[1])
    elif not args:
        publish()
    else:
        raise Problem(__doc__)


if __name__ == "__main__":
    try:
        main(sys.argv[1:])
    except Problem as e:
        sys.exit(str(e))
    except KeyboardInterrupt:
        pass
