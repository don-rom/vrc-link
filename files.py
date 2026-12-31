"""Файли з ПК: шлях із поля вводу або вміст, який передала сторінка."""
import base64
import glob
import hashlib
import os
import re
import secrets
import shutil
import stat
import subprocess
from pathlib import Path
from urllib.parse import unquote

import media
from errors import UserError
from sites import SUBTITLES

COPY = re.compile(r"upload:([0-9a-f]{16})")
UNREADABLE = {"dvb_teletext", "eia_608", "eia_708", "arib_caption", "hdmv_text_subtitle"}  # ffmpeg їх не малює
CHUNK = 1024**2
SPARE = 500 * CHUNK  # стільки місця на диску лишаємо вільним


# ---------- адреси ----------

def find(raw):
    """Адреса файлу, якщо людина вставила шлях до нього. None, якщо це щось інше."""
    text = raw.strip().strip("'\"") if isinstance(raw, str) else ""
    if COPY.fullmatch(text):
        return text
    if text.startswith("file://"):
        text = unquote(text.removeprefix("file://").removeprefix("localhost"))
    elif text.startswith("~/"):
        text = os.path.expanduser(text)
    return Path(os.path.abspath(text)).as_uri() if text.startswith("/") else None


def is_local(url):
    return isinstance(url, str) and url.startswith(("file://", "upload:"))


def suffix(name):
    """Розширення без знаків, які мають особливе значення у фільтрах ffmpeg."""
    return re.sub(r"[^.a-z0-9]", "", Path(name).suffix.lower())[:10]


def check_space(folder, size):
    free, need = shutil.disk_usage(folder).free, size + SPARE
    if free < need:
        raise UserError(f"На диску вільно лише {free / 1024**3:.1f} ГБ, а потрібно близько {need / 1024**3:.1f} ГБ.")


class Files:
    """Знаходить файли за адресою і тримає копії тих, що вибрали на сторінці.

    Браузер не каже, де лежить вибраний файл, а лише передає вміст. Така копія живе, доки потрібна.
    Файлів, до яких людина вставила шлях, програма не змінює і не видаляє.
    """

    def __init__(self, folder):
        self.folder, self.copies = folder, {}  # номер копії: (файл, назва, розмір)

    def announce(self, name, size):
        """Готує місце для файлу зі сторінки і дає йому адресу."""
        if not isinstance(name, str) or not isinstance(size, int):
            raise UserError("Некоректний запит.")
        if size <= 0:
            raise UserError(f"Файл «{name}» порожній.")
        check_space(self.folder, size)
        ident = secrets.token_hex(8)
        path = self.folder / f"copy-{ident}" / f"file{suffix(name)}"
        path.parent.mkdir()
        self.copies[ident] = path, name, size
        return f"upload:{ident}"

    def receive(self, ident, stream, size):
        """Зберігає вміст, що надходить зі сторінки."""
        if ident not in self.copies or self.copies[ident][2] != size:
            raise UserError("Файл передано з помилкою. Виберіть його ще раз.")
        path, full = self.copies[ident][0], False
        part = path.with_name("part")
        try:
            with open(part, "wb") as f:
                while size:
                    data = stream.read(min(size, CHUNK))
                    if not data:
                        raise ConnectionError  # сторінку закрили або вибрали інший файл
                    size -= len(data)
                    try:
                        full or f.write(data)
                    except OSError:
                        full = True  # решту дочитуємо, інакше сторінка не отримає пояснення
            if full:
                raise UserError("На диску закінчилося місце.")
            part.rename(path)
        except Exception:
            self.drop(f"upload:{ident}")
            raise

    def locate(self, url):
        """(файл, назва). Перевіряє, чи його можна прочитати."""
        m = COPY.fullmatch(url)
        if m:
            path, name, _ = self.copies.get(m[1]) or (None, None, None)
            if not path or not path.exists():
                raise UserError("Програма вже не має цього файлу. Виберіть його ще раз.")
            return path, name
        path = Path(unquote(url.removeprefix("file://")))
        try:
            about = path.stat()
            if stat.S_ISDIR(about.st_mode):
                raise UserError("Це тека. Вставте шлях до самого файлу.")
            if not stat.S_ISREG(about.st_mode):
                raise FileNotFoundError
            if not about.st_size:
                raise UserError(f"Файл «{path.name}» порожній.")
            path.open("rb").close()
        except (FileNotFoundError, NotADirectoryError):
            raise UserError(f"Файлу «{path}» немає.")
        except OSError:
            raise UserError(f"Не вдалося прочитати файл «{path}». Можливо, немає дозволу.")
        return path, path.name

    def drop(self, url):
        """Видаляє копію. Для інших адрес нічого не робить."""
        m = COPY.fullmatch(url or "")
        if m and self.copies.pop(m[1], None):
            shutil.rmtree(self.folder / f"copy-{m[1]}", ignore_errors=True)


# ---------- відомості ----------

def describe(path, name):
    """Відомості про файл у тому ж вигляді, у якому yt-dlp описує посилання."""
    found = media.inspect([path])
    video, audio, stem = found.video, found.audio, Path(name).stem
    subs = {}
    if video:
        for s in found.subs:
            if s["codec_name"] not in UNREADABLE:
                subs[str(s["index"])] = [_track(s, s["order"] + 1)]
        for p in sorted(path.parent.glob(glob.escape(path.stem) + "*")):  # film.srt або film.uk.srt поруч із film.mkv
            if p.suffix.lower() in SUBTITLES:
                subs[p.name] = [{"lang": "", "name": p.name}]
    return {
        "extractor_key": "File", "id": fingerprint(path), "webpage_url_domain": "файл з ПК",
        "title": stem if video else _song(audio["tags"] | found.tags) or stem,
        "duration": found.duration or None, "thumbnail": _preview(found),
        "vcodec": video["codec_name"] if video else "none", "acodec": audio["codec_name"] if audio else "none",
        "width": video and video["w"], "height": video and video["h"],
        "subtitles": subs,
        "voices": [_track(v, i) | {"key": str(v["index"]), "main": v is audio} for i, v in enumerate(found.voices, 1)]
        if len(found.voices) > 1 else [],
    }


def fingerprint(path):
    """Однаковий для копій того самого файлу, де б вони не лежали: розмір і три шматки вмісту."""
    size = path.stat().st_size
    digest = hashlib.sha256(str(size).encode())
    with open(path, "rb") as f:
        for at in (0, size // 2, max(0, size - CHUNK)):
            f.seek(at)
            digest.update(f.read(CHUNK))
    return digest.hexdigest()


def _track(s, number):
    """Підпис доріжки у списку."""
    tags = s["tags"]
    layout = (s.get("channel_layout") or "").partition("(")[0]  # «5.1(side)» людині ні про що не каже
    about = f"{s['codec_name']} {layout}" if s["codec_type"] == "audio" else ""
    note = tags.get("title") or ("лише написи" if s["disposition"].get("forced") else about.strip())
    lang = tags.get("language", "und")
    return {"lang": "" if lang == "und" else lang, "name": f"Доріжка {number}", "note": note}


def _song(tags):
    """«Виконавець - Назва» з тегів музики."""
    artist, title = (_readable(tags.get(k, "").strip()) for k in ("artist", "title"))
    return " - ".join(x for x in (artist, title) if x) if title else ""


def _readable(text):
    """Старі mp3 мають теги в cp1251, а читаються вони як Latin-1: «Îêåàí Åëüçè»."""
    if re.search("[À-ÿ]{3}", text):
        try:
            return text.encode("latin-1").decode("cp1251")
        except UnicodeError:
            pass
    return text


def _preview(found):
    """Кадр або обкладинка просто в адресі картинки, щоб не заводити для неї окремого файлу."""
    if not found.video and not found.cover:
        return None
    for share in media.SHARES:
        command = media.picture_command(found, 360, share, "-q:v", "5", "-f", "mjpeg", "-")
        try:
            p = subprocess.run(["ffmpeg", "-v", "error", "-nostdin", *command], capture_output=True, timeout=30)
        except subprocess.TimeoutExpired:
            return None
        if p.stdout:
            return "data:image/jpeg;base64," + base64.b64encode(p.stdout).decode()
    return None
