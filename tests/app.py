"""Запуск справжньої програми для тестів."""
import http.client
import json
import os
import shutil
import signal
import socket
import subprocess
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def free_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


class FriendsServer:
    """Сервер для друзів: справжній rsync, лише ssh підмінено, тож «віддалена» тека лежить поруч.

    speed: швидкість інтернету в КБ/с, типово без обмежень.
    """

    def __init__(self, folder, speed=0):
        self.root, self.bin, self.down = folder / "remote", folder / "bin", folder / "down"
        self.root.mkdir()
        self.bin.mkdir()
        ssh = self.bin / "ssh"
        # Справжній сервер дозволяє лише rrsync: перевіряємо, що він приймає наші команди.
        limited = shutil.which("rrsync")
        serve = f"""SSH_ORIGINAL_COMMAND="$*" exec '{limited}' -wo '{self.root}'""" if limited else 'exec "$@"'
        ssh.write_text(f"""#!/bin/sh
[ -e '{self.down}' ] && exit 255
while [ "$1" != test ]; do shift; done
shift
cd '{self.root}' && {serve}
""")
        ssh.chmod(0o755)
        if speed:
            rsync = self.bin / "rsync"
            rsync.write_text(f"""#!/bin/sh
[ "$1" = --server ] || set -- --bwlimit={speed} "$@"
exec '{shutil.which("rsync")}' "$@"
""")
            rsync.chmod(0o755)

    def connect(self, data):
        home = Path(data) / "hosting"
        home.mkdir(exist_ok=True)
        (home / "server.json").write_text(json.dumps({"ssh": "vrclink@test", "port": 22, "url": "https://friends.test"}))

    def files(self):
        return sorted(str(p.relative_to(self.root)) for p in self.root.rglob("*") if p.is_file())


class App:
    def __init__(self, data, *options, port=None, path=None):
        self.data, self.port = data, port or free_port()
        # deno лежить поруч із python у .venv, як і після start.sh
        env = dict(os.environ, PATH=f"{path or ''}:{Path(sys.executable).parent}:{os.environ['PATH']}".lstrip(":"))
        self.proc = subprocess.Popen([sys.executable, str(ROOT / "server.py"), "--port", str(self.port),
                                      "--data", str(data), *options],
                                     env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
        self.greeting = self.proc.stdout.readline()

    def request(self, method, path, body=None, headers=None, host="127.0.0.1"):
        c = http.client.HTTPConnection(host, self.port, timeout=60)
        try:
            c.request(method, path, body, headers or {})
            r = c.getresponse()
            return r.status, dict(r.getheaders()), r.read()
        finally:
            c.close()

    def get(self, path):
        return self.request("GET", path)

    def post(self, path, data):
        status, _, body = self.request("POST", path, json.dumps(data), {"Content-Type": "application/json"})
        return status, json.loads(body)

    def call(self, path, data):
        status, answer = self.post(path, data)
        assert status == 200, answer
        return answer

    def items(self):
        return json.loads(self.get("/api/library")[2])["items"]

    def item(self, ident):
        return next((i for i in self.items() if i["id"] == ident), None)

    def wait(self, ident, *states, timeout=60):
        states = states or ("ready", "error")
        end = time.time() + timeout
        while time.time() < end:
            item = self.item(ident)
            if item is None or item["state"] in states:
                return item
            time.sleep(0.05)
        raise AssertionError(f"Не дочекалися: {self.item(ident)}")

    def prepare(self, url, qualities=(1080,), sub=None, voice=None):
        job = self.call("/api/jobs", {"url": url, "qualities": list(qualities), "subtitles": sub, "voice": voice})
        return self.wait(job["id"])

    def send(self, path, name=None):
        """Передає файл так само, як сторінка. Повертає адресу копії."""
        url = self.call("/api/files", {"name": name or path.name, "size": path.stat().st_size})["url"]
        status, _, body = self.request("PUT", url.replace("upload:", "/api/files/"), path.read_bytes())
        assert status == 200, body.decode()
        return url

    def folder(self, item):
        return Path(self.data) / "library" / item["id"]

    def workers(self):
        """Команди yt-dlp та ffmpeg, що зараз працюють у теці програми."""
        found = []
        for p in Path("/proc").glob("[0-9]*"):
            try:
                if Path(os.readlink(p / "cwd")).is_relative_to(self.data):
                    found.append((p / "cmdline").read_bytes().replace(b"\0", b" ").decode())
            except OSError:  # процес уже завершився або чужий
                pass
        return found

    def leftovers(self):
        return self.workers() + [p.name for p in (Path(self.data) / "tmp").iterdir()]

    def stop(self, how=signal.SIGTERM):
        if not self.proc.stdout.closed:
            if self.proc.poll() is None:
                self.proc.send_signal(how)
            self.output = self.greeting + self.proc.communicate(timeout=15)[0]
        return self.output
