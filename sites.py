"""yt-dlp: відомості про посилання, вибір форматів, субтитри та cookies."""
import json
import os
import re
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path
from urllib.parse import urlsplit

from errors import UserError
from media import size_class

YTDLP = [sys.executable, "-m", "yt_dlp", "--ignore-config", "--no-playlist", "--no-warnings",
         "--socket-timeout", "20"]


# ---------- посилання ----------

def find_url(raw):
    """Адреса з поля вводу. З телефона посилання часто діляться разом із назвою відео."""
    text = raw.strip() if isinstance(raw, str) else ""
    found = re.search(r"https?://[^\s<>\"]+", text)
    url = found.group() if found else text
    if url != text:
        url = url.rstrip(".,;:!?)»”'")
    if url and "://" not in url:
        url = "https://" + url
    try:
        parts = urlsplit(url)
        ok = parts.scheme in ("http", "https") and parts.hostname and not re.search(r"\s", url)
    except ValueError:
        ok = False
    if not ok:
        raise UserError("Це не схоже на посилання. Вставте адресу, що починається з https://")
    return url


# (ознака в тексті yt-dlp, що сказати людині, рід помилки)
# "login": можуть допомогти cookies; "final": друга спроба нічого не змінить.
KNOWN_ERRORS = [
    ("not a bot", "Сайт просить підтвердити, що ви не бот.", "login"),
    ("confirm your age", "Сайт вимагає входу для підтвердження віку.", "login"),
    ("age-restricted", "Сайт вимагає входу для підтвердження віку.", "login"),
    ("members-only", "Відео лише для учасників каналу.", "login"),
    ("join this channel", "Відео лише для учасників каналу.", "login"),
    ("private video", "Це приватне відео.", "login"),
    ("unable to download video subtitles",
     "Сайт не віддав ці субтитри. Спробуйте за кілька хвилин або виберіть інші.", ""),
    ("drm protect", "Сайт захищає цей вміст (DRM), його не можна підготувати.", "final"),
    ("in your country", "Відео недоступне у вашій країні.", ""),
    ("geo restriction", "Відео недоступне у вашій країні.", ""),
    ("live event will begin", "Прямий ефір ще не почався.", "final"),
    ("premieres in", "Прем'єра ще не почалася.", "final"),
    ("video unavailable", "Відео недоступне або видалене.", ""),
    ("unsupported url", "На цій сторінці не знайдено відео.", ""),
    ("no video could be found", "На цій сторінці не знайдено відео.", ""),
    ("requested format is not available",
     "Сайт не віддав відео у потрібному форматі. Оновіть yt-dlp: ./start.sh --update", ""),
    ("no space left", "На диску закінчилося місце.", "final"),
    ("http error 404", "Сторінку не знайдено (404).", "final"),
    ("http error 403", "Сайт відмовив у доступі (403).", "login"),
    ("http error 401", "Сайт відмовив у доступі (401).", "login"),
    ("http error 429", "Сайт просить зачекати: забагато запитів. Спробуйте за кілька хвилин.", ""),
    ("http error 50", "На сайті зараз збій. Спробуйте пізніше.", ""),
    ("name or service not known", "Не вдалося знайти сайт. Перевірте адресу та інтернет.", "final"),
    ("name resolution", "Не вдалося знайти сайт. Перевірте адресу та інтернет.", "final"),
    ("failed to resolve", "Не вдалося знайти сайт. Перевірте адресу та інтернет.", "final"),
    ("connection refused", "Сайт не відповідає. Спробуйте ще раз.", "final"),
    ("timed out", "Сайт не відповідає. Спробуйте ще раз.", "final"),
    ("log in", "Сайт вимагає входу в акаунт.", "login"),
    ("login", "Сайт вимагає входу в акаунт.", "login"),
    ("sign in", "Сайт вимагає входу в акаунт.", "login"),
    ("authentication", "Сайт вимагає входу в акаунт.", "login"),
]


def explain(stderr, signed=False):
    """Перекладає помилку yt-dlp на зрозумілу мову: (текст, рід). signed: чи вже йшли з cookies."""
    low = stderr.lower()
    for needle, text, kind in KNOWN_ERRORS:
        if needle in low:
            if kind == "login":
                text += (" Додані cookies не допомогли: вони застаріли або збережені не з цього сайту." if signed
                         else " Може допомогти файл cookies цього сайту.")
            return text, kind
    detail = " ".join(stderr.rpartition("ERROR:")[2].split())  # пояснення буває аж у наступному рядку
    return f"Не вдалося отримати відео. {detail[:300]}", ""


# ---------- відомості ----------

def extract(url, cookies, work):
    """Повертає (відомості, чи знадобилися cookies)."""
    for signed in cookies.tries():
        with tempfile.TemporaryDirectory(dir=work, prefix="probe-") as tmp:
            try:
                p = subprocess.run([*YTDLP, *(cookies.lend(tmp) if signed else []), "-J", "--playlist-items", "1",
                                    "--", url], capture_output=True, encoding="utf-8", errors="replace", timeout=120)
            except subprocess.TimeoutExpired:
                raise UserError("Сайт не відповідає. Спробуйте ще раз.")
        if p.returncode == 0:
            return _first_video(json.loads(p.stdout)), signed
        text, kind = explain(p.stderr, signed)
        if kind == "final":
            break
    raise UserError(text)


def _first_video(info):
    # Сторінка каналу містить списки зі списків, тому йдемо до першого справжнього відео.
    while info.get("_type") in ("playlist", "multi_video"):
        info = next((e for e in info.get("entries") or [] if e), None)
        if info is None:
            raise UserError("У цьому списку немає доступних відео.")
    if info.get("is_live"):
        raise UserError("Це прямий ефір. Поки що підтримуються лише готові відео.")
    return info


def source_key(info, url):
    """Однаковий ключ для youtu.be/X та youtube.com/watch?v=X&si=…, щоб не готувати відео двічі."""
    site, ident = info.get("extractor_key"), info.get("id")
    # Для довільних сторінок id складається з назви файлу і може повторюватися.
    return url if not ident or site in (None, "Generic", "HTML5MediaEmbed") else f"{site}:{ident}"


def _formats(info):
    """(з картинкою і відомим розміром, лише звук). Порядок yt-dlp: від гіршого до кращого."""
    formats = [f for f in info.get("formats") or [info] if not f.get("has_drm")]
    video = [f for f in formats if f.get("vcodec") != "none" and f.get("width") and f.get("height")]
    audio = [f for f in formats if f.get("vcodec") == "none" and f.get("acodec") != "none"]
    return video, audio, bool(audio) and all(f.get("vcodec") == "none" for f in formats)


def summary(info):
    """Те, що потрібно вебсторінці."""
    video, _, audio_only = _formats(info)
    subs = [{"key": "s:" + k, "lang": v[-1].get("lang", k), "name": v[-1].get("name") or k,
             "note": v[-1].get("note", ""), "auto": False}
            for k, v in (info.get("subtitles") or {}).items() if v and k != "live_chat"]
    # Автоматичні: мова оригіналу та кілька корисних перекладів, а не всі сто.
    auto = info.get("automatic_captions") or {}
    for k, v in auto.items():
        if v and k + "-orig" not in auto and (k.endswith("-orig") or k in ("uk", "en", info.get("language"))):
            subs.append({"key": "a:" + k, "lang": k.removesuffix("-orig"),
                         "name": v[-1].get("name") or k, "note": "", "auto": True})
    subs.sort(key=lambda s: (s["auto"], not s["lang"].startswith("uk"), s["name"]))
    title = info.get("title") or "Без назви"
    if info.get("extractor_key") == "HTML5MediaEmbed":
        title = title.removesuffix(" (1)")  # yt-dlp нумерує навіть єдине відео на сторінці
    return {
        "title": title,
        "site": info.get("webpage_url_domain") or "",
        "duration": info.get("duration"),
        "thumbnail": info.get("thumbnail"),
        "max": max((size_class(f["width"], f["height"]) for f in video), default=None),
        "audio_only": audio_only,
        "subtitles": subs,
        "voices": info.get("voices") or [],
        "preset": info.get("preset"),  # субтитри, які треба вибрати відразу; None: вирішує сторінка
    }


def pick_formats(info, top):
    """Формати не вищі за потрібну якість: (картинка, звук). None означає, що вибере сам yt-dlp.

    H.264 та AAC у пріоритеті, бо їх не треба перекодовувати.
    """
    video, audio, audio_only = _formats(info)
    aac = [f for f in audio if str(f.get("acodec")).startswith("mp4a")]
    sound = (aac or audio or [None])[-1]
    if not video:
        return None, sound if audio_only else None

    def height(f):
        return size_class(f["width"], f["height"])
    lowest = min(map(height, video))
    fits = [f for f in video if height(f) <= max(top * 1.05, lowest)]
    best = max(enumerate(fits), key=lambda x: (height(x[1]), str(x[1].get("vcodec")).startswith("avc1"), x[0]))[1]
    # Буває, що звук уже в тому ж файлі.
    return best, sound if best.get("acodec") in (None, "none") else None


def expected_bytes(formats):
    return sum(f.get("filesize") or f.get("filesize_approx") or 0 for f in formats if f)


def download_command(formats, sub):
    """Один запуск завантажує все: картинку, звук, субтитри та обкладинку.

    Відомості беруться з info.json, тому сторінка не читається вдруге. Якщо посилання
    всередині застаріли, yt-dlp сам перечитає сторінку.
    """
    # Не просто id: формат може зватися «mp4» або «best», а це в yt-dlp службові слова.
    chosen = ",".join(f'b*[format_id="{f["format_id"]}"]' for f in formats if f)
    cmd = [*YTDLP, "--load-info-json", "info.json", "-f", chosen or "bv*+ba/b/ba",
           "--merge-output-format", "mkv", "--fixup", "never", "--no-part", "-N", "4",
           "--quiet", "--progress", "--newline", "--progress-template",
           "download:P %(info.format_id)s %(progress.downloaded_bytes)s %(progress.total_bytes)s "
           "%(progress.total_bytes_estimate)s %(progress.eta)s",
           "--write-thumbnail", "-o", "src.%(format_id)s.%(ext)s", "-o", "thumbnail:cover.%(ext)s"]
    if sub:
        kind, lang = sub.split(":", 1)
        # Автосубтитри у VTT часом дублюють рядки, тому для них беремо json3.
        cmd += (["--write-subs", "--sub-format", "ass/srt/vtt/best"] if kind == "s"
                else ["--write-auto-subs", "--sub-format", "json3/srt/vtt/best"])
        cmd += ["--sub-langs", re.escape(lang), "-o", "subtitle:subs.%(ext)s"]
    return cmd


# ---------- субтитри ----------

SUBTITLES = (".srt", ".ass", ".ssa", ".vtt", ".sub", ".smi")


def json3_to_srt(data):
    cues = []
    for e in data.get("events", []):
        text = "".join(s.get("utf8", "") for s in e.get("segs") or [])
        text = "\n".join(x.strip() for x in text.splitlines() if x.strip())
        if not text:
            continue
        start = e.get("tStartMs", 0)
        if cues and cues[-1][0] == start:
            cues[-1][2] += "\n" + text
        else:
            cues.append([start, start + e.get("dDurationMs", 3000), text])
    for a, b in zip(cues, cues[1:]):
        a[1] = min(a[1], b[0])  # рядки не накладаються один на одного

    def ts(ms):
        return f"{ms // 3600000:02}:{ms // 60000 % 60:02}:{ms // 1000 % 60:02},{ms % 1000:03}"
    return "\n".join(f"{i}\n{ts(a)} --> {ts(b)}\n{t}\n" for i, (a, b, t) in enumerate(cues, 1) if b > a)


def prepare_subs(folder):
    """Файл із простою назвою в UTF-8, який зрозуміє ffmpeg, або None."""
    got = next(folder.glob("subs.*"), None)
    if not got:
        return None
    raw = got.read_bytes()
    if b"\0" in raw[:4096] and raw[:2] not in (b"\xff\xfe", b"\xfe\xff"):
        return None  # не текст, наприклад картинки VobSub
    try:
        text = raw.decode("utf-8-sig")
    except UnicodeDecodeError:
        text = raw.decode("utf-16" if raw[:2] in (b"\xff\xfe", b"\xfe\xff") else "cp1251", errors="replace")
    suffix = got.suffix
    if suffix == ".json3":
        text, suffix = json3_to_srt(json.loads(text)), ".srt"
    if not text.strip() or suffix not in SUBTITLES:
        return None
    # Назва потрапляє у фільтр ffmpeg, тому в ній немає лапок і двокрапок.
    target = folder / f"burn{suffix}"
    target.write_text(text, encoding="utf-8")
    return target


# ---------- cookies ----------

SECOND_LEVEL = {"com", "co", "net", "org", "gov", "edu", "ac", "in", "or", "ne", "go", "kiev", "kyiv"}


def site_of(domain):
    """youtube.com для .www.youtube.com, example.com.ua для shop.example.com.ua."""
    parts = domain.lower().strip(".").split(".")
    if parts[-1].isdigit():  # IP-адреса
        return ".".join(parts)
    return ".".join(parts[-3 if len(parts) > 2 and len(parts[-1]) == 2 and parts[-2] in SECOND_LEVEL else -2:])


def parse_cookies(text):
    """Рядки [домен, TRUE/FALSE, шлях, лише https, термін, назва, значення]."""
    if not isinstance(text, str):
        raise UserError("Очікується текст cookies.")
    text = text.lstrip("\ufeff")
    rows = []
    if text.lstrip()[:1] in ("[", "{"):
        # Частина розширень зберігає cookies у JSON.
        try:
            data = json.loads(text)
        except ValueError:
            raise UserError("Це схоже на JSON, але не читається: текст пошкоджений або обрізаний.")
        for c in data.get("cookies") or [] if isinstance(data, dict) else data:
            if not isinstance(c, dict) or not c.get("domain") or not c.get("name"):
                continue
            domain = str(c["domain"])
            if c.get("hostOnly") is False and not domain.startswith("."):
                domain = "." + domain
            expires = c.get("expirationDate") or c.get("expires") or 0
            expires = max(0, int(expires)) if isinstance(expires, (int, float)) else 0
            rows.append([domain, "", str(c.get("path") or "/"), "TRUE" if c.get("secure") else "FALSE",
                         str(expires), str(c["name"]), str(c.get("value") or "")])
    else:
        for line in re.split(r"\r\n|\r|\n", text):
            line = line.removeprefix("#HttpOnly_")
            cells = line.split("\t")
            if len(cells) == 6:
                cells.append("")  # редактори зрізають порожнє значення в кінці
            if not line.startswith("#") and len(cells) == 7 and re.fullmatch(r"\d*(\.\d+)?", cells[4]):
                rows.append(cells)
    rows = [r for r in rows if r[0].strip(".") and not any(set(x) & set("\t\r\n") for x in r)]
    for r in rows:
        r[1] = "TRUE" if r[0].startswith(".") else "FALSE"  # інакше yt-dlp відкине весь файл
    if not rows:
        raise UserError("Це не cookies. Потрібен cookies.txt у форматі Netscape або JSON з розширення.")
    return rows


class Cookies:
    """Сховище cookies.

    Це доступ до акаунтів: файл читає лише власник ПК, а вміст ніколи не повертається назовні.
    """

    def __init__(self, folder):
        self.path = folder / "cookies.txt"
        self.flag = folder / "cookies-always"
        self.lock = threading.Lock()
        try:
            self.rows = parse_cookies(self.path.read_text(encoding="utf-8"))
        except (OSError, ValueError, UserError):
            self.rows = []

    @property
    def always(self):
        return self.flag.exists()

    def set_always(self, on):
        if on:
            self.flag.touch()
        else:
            self.flag.unlink(missing_ok=True)

    def add(self, text):
        """Додає файл. Для сайтів із нього старі cookies замінюються, решта лишається."""
        new = parse_cookies(text)
        fresh = {site_of(r[0]) for r in new}
        with self.lock:
            self._save([r for r in self.rows if site_of(r[0]) not in fresh] + new)
        return sorted(fresh)

    def remove(self, site=None):
        """Видаляє cookies одного сайту або всі."""
        with self.lock:
            self._save([r for r in self.rows if site and site_of(r[0]) != site])

    def _save(self, rows):
        if rows:
            fd, tmp = tempfile.mkstemp(dir=self.path.parent)  # одразу з правами лише для власника
            with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as f:
                f.write("# Netscape HTTP Cookie File\n")
                f.writelines("\t".join(r) + "\n" for r in rows)
            os.replace(tmp, self.path)
        else:
            self.path.unlink(missing_ok=True)
        self.rows = rows

    def sites(self):
        now, found = time.time(), {}
        for domain, _, _, _, expires, name, _ in self.rows:
            alive = found.setdefault(site_of(domain), set())
            end = float(expires or 0)
            if end == 0 or end > now:
                alive.add(name)
        # YouTube забирає LOGIN_INFO, коли сесія оновилася після експорту. Решта cookies лишається, але входу вже немає.
        return [{"site": s, "expired": not alive or s == "youtube.com" and "LOGIN_INFO" not in alive}
                for s, alive in sorted(found.items())]

    def tries(self):
        """Чи йти на сайт із cookies: порядок спроб.

        Без потреби акаунтом не користуємося: сайти можуть обмежити його за автоматичні запити.
        """
        return [False] if not self.rows else [True] if self.always else [False, True]

    def lend(self, folder):
        """Копія для одного запуску: yt-dlp переписує свій файл, а запусків буває кілька водночас."""
        with self.lock:
            if not self.rows:
                return []
            data = self.path.read_bytes()
        target = Path(folder) / "cookies.txt"
        with os.fdopen(os.open(target, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "wb") as f:
            f.write(data)
        return ["--cookies", str(target)]
