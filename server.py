#!/usr/bin/env python3
"""VRC Link: перетворює будь-яке посилання або файл на потік HLS для плеєрів VRChat.

Потрібні лише Python 3.11+, ffmpeg та yt-dlp (його ставить start.sh).
"""
import argparse
import json
import mimetypes
import os
import re
import shutil
import signal
import socket
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import unquote, urlsplit

import files
import series
import sites
from errors import UserError
from hosting.publish import Mirror
from library import ID_RE, Library

ROOT = Path(__file__).resolve().parent
WEB = ROOT / "web"
PAGES = {"/": "index.html", "/app.js": "app.js", "/style.css": "style.css", "/hls.light.min.js": "hls.light.min.js"}
STREAM_RE = re.compile(r"/v/([0-9a-f]{16})/((?:\d{3,4}/)?[A-Za-z0-9_]+\.(m3u8|ts|jpg))")
COPY_RE = re.compile(r"/api/files/([0-9a-f]{16})")
MIME = {"m3u8": "application/vnd.apple.mpegurl", "ts": "video/mp2t", "jpg": "image/jpeg"}
BIG = {"/api/cookies": 4 * 1024**2}  # решта запитів вміщується в 64 КБ


def lan_ip():
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
        try:
            s.connect(("192.0.2.1", 9))  # пакети не надсилаються, лише вибір інтерфейсу
            return s.getsockname()[0]
        except OSError:
            return None


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_version, sys_version = "VRCLink", ""
    timeout = 60                    # глядач, що зник, не тримає потік вічно
    disable_nagle_algorithm = True  # інакше кожна відповідь чекає зайві 40 мс
    lib = mirror = None
    settings = {}

    def log_message(self, *a):
        pass

    def reply(self, code, body, ctype="application/json; charset=utf-8", extra=()):
        if not isinstance(body, bytes):
            body = json.dumps(body, ensure_ascii=False).encode()
        self.send_response(code)
        for name, value in (("Content-Type", ctype), ("Content-Length", len(body)),
                            ("X-Content-Type-Options", "nosniff"), *extra):
            self.send_header(name, str(value))
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def is_owner(self):
        """Керувати може лише цей ПК і лише зі своєї сторінки, а не чужий сайт у браузері."""
        host = self.headers.get("Host") or ""
        origin = self.headers.get("Origin")
        return (self.client_address[0] == "127.0.0.1" and host.rsplit(":", 1)[0] in ("localhost", "127.0.0.1")
                and (origin is None or urlsplit(origin).netloc == host))

    # ---------- читання ----------

    def do_HEAD(self):
        self.do_GET()

    def do_GET(self):
        path = unquote(urlsplit(self.path).path)
        m = STREAM_RE.fullmatch(path)
        if m:
            return self.stream(*m.groups())
        if not self.is_owner():
            return self.reply(403, {"error": "Керування доступне лише на цьому ПК."})
        if path == "/api/library":
            m = self.mirror
            items = [i | m.status(i) for i in self.lib.listing()]
            return self.reply(200, {**self.settings, "public": m.server and m.server["url"], "trouble": m.error,
                                    "items": items, "used": sum(i.get("bytes", 0) for i in items),
                                    "limit": self.lib.limit, "cookies": self.cookies()})
        if path in PAGES:
            name = PAGES[path]
            return self.reply(200, (WEB / name).read_bytes(), mimetypes.guess_type(name)[0] + "; charset=utf-8",
                              [("Cache-Control", "no-cache"), ("Content-Security-Policy", "frame-ancestors 'none'")])
        self.reply(404, {"error": "Не знайдено"})

    def stream(self, ident, rest, kind):
        try:
            f = open(self.lib.dir / ident / rest, "rb")
        except OSError:
            return self.reply(404, {"error": "Потік не знайдено"})
        self.lib.touch(ident)
        with f:
            self.send_response(200)
            self.send_header("Content-Type", MIME[kind])
            self.send_header("Content-Length", str(os.fstat(f.fileno()).st_size))
            self.send_header("Access-Control-Allow-Origin", "*")
            self.send_header("Cache-Control", "no-cache" if kind == "m3u8" else "max-age=86400")
            self.end_headers()
            if self.command != "HEAD":
                try:
                    self.connection.sendfile(f)
                except OSError:  # глядач пішов або перемотав
                    self.close_connection = True

    # ---------- керування ----------

    def cookies(self):
        return {"sites": self.lib.cookies.sites(), "always": self.lib.cookies.always}

    def do_POST(self):
        if not self.is_owner():
            self.close_connection = True
            return self.reply(403, {"error": "Керування доступне лише на цьому ПК."})
        try:
            self.reply(200, self.act(self.path, self.read_json()))
        except UserError as e:
            self.reply(400, {"error": str(e)})
        except (ValueError, TypeError):
            self.reply(400, {"error": "Некоректний запит."})

    def do_PUT(self):
        """Вміст файлу, вибраного на сторінці."""
        m = COPY_RE.fullmatch(self.path)
        if not m or not self.is_owner():
            self.close_connection = True
            return self.reply(403, {"error": "Керування доступне лише на цьому ПК."})
        try:
            self.lib.files.receive(m[1], self.rfile, int(self.headers.get("Content-Length") or 0))
            self.reply(200, {"ok": True})
        except (UserError, ValueError) as e:
            self.close_connection = True
            self.reply(400, {"error": str(e)})

    def read_json(self):
        size = int(self.headers.get("Content-Length") or 0)
        ctype = (self.headers.get("Content-Type") or "").split(";")[0]
        if ctype != "application/json" or not 0 <= size <= BIG.get(self.path, 65536):
            self.close_connection = True  # тіло не прочитане, тож з'єднання вже не використати
            raise UserError("Файл завеликий." if size > 65536 else "Некоректний запит.")
        data = json.loads(self.rfile.read(size) or b"{}")
        if not isinstance(data, dict):
            raise UserError("Некоректний запит.")
        return data

    def act(self, path, data):
        lib = self.lib
        if path in ("/api/info", "/api/jobs"):
            url = files.find(data.get("url")) or sites.find_url(data.get("url"))
        if path == "/api/info":
            page = series.overview(url)
            return {"series": page} if page else sites.summary(lib.probe(url)[0])
        if path == "/api/jobs":
            return lib.add(url, data.get("qualities") or [], data.get("subtitles"), data.get("voice"))
        if path == "/api/files":
            return {"url": lib.expect(data.get("name"), data.get("size"))}
        if path == "/api/files/remove":
            lib.release(data.get("url"))
            return {"ok": True}
        if path == "/api/next":
            return lib.next(str(data.get("id")))
        if path == "/api/remove":
            if ID_RE.fullmatch(str(data.get("id"))):
                lib.remove(data["id"])
            return {"ok": True}
        if path == "/api/cookies":
            added = lib.cookies.add(data.get("text"))
            lib.forget_probes()
            return {"added": added, **self.cookies()}
        if path == "/api/cookies/remove":
            lib.cookies.remove(data.get("site"))
            lib.forget_probes()
            return self.cookies()
        if path == "/api/cookies/always":
            lib.cookies.set_always(data.get("on") is True)
            lib.forget_probes()
            return self.cookies()
        raise UserError("Невідома дія.")


class Server(ThreadingHTTPServer):
    daemon_threads = True
    request_queue_size = 128  # глядачі часто під'єднуються всі разом

    def handle_error(self, request, client_address):
        if not isinstance(sys.exc_info()[1], OSError):  # обірвані з'єднання не цікаві
            super().handle_error(request, client_address)


def main():
    ap = argparse.ArgumentParser(description="Посилання для плеєрів VRChat")
    ap.add_argument("--port", type=int, default=8787)
    ap.add_argument("--lan", action="store_true", help="дозволити перегляд з інших пристроїв домашньої мережі")
    ap.add_argument("--data", type=Path, default=ROOT / "data")
    ap.add_argument("--limit-gb", type=float, default=30, help="скільки місця можна зайняти (типово 30)")
    a = ap.parse_args()
    for tool in ("ffmpeg", "ffprobe"):
        if not shutil.which(tool):
            sys.exit(f"Не знайдено {tool}. Встановіть пакет ffmpeg і запустіть ще раз.")
    os.umask(0o077)  # відео та cookies бачить лише власник
    try:
        server = Server(("0.0.0.0" if a.lan else "127.0.0.1", a.port), Handler)
    except OSError as e:
        sys.exit(f"Не вдалося зайняти порт {a.port}: {e.strerror}. Можливо, програма вже запущена: "
                 f"http://localhost:{a.port}")
    try:
        lib = Handler.lib = Library(a.data.resolve(), a.limit_gb)
    except (UserError, OSError) as e:
        sys.exit(f"Не вдалося відкрити теку {a.data}: {e}")
    mirror = Handler.mirror = Mirror(a.data.resolve())
    threading.Thread(target=mirror.run, daemon=True).start()
    ip = lan_ip() if a.lan else None
    Handler.settings = {"local": f"http://127.0.0.1:{a.port}", "lan": f"http://{ip}:{a.port}" if ip else None}

    def leave(*_):
        raise KeyboardInterrupt
    signal.signal(signal.SIGTERM, leave)
    signal.signal(signal.SIGHUP, leave)  # закрили вікно термінала
    try:
        print(f"Готово. Відкрийте http://localhost:{a.port}  (зупинити: Ctrl+C)", flush=True)
        server.serve_forever()
    except (KeyboardInterrupt, OSError):
        pass
    finally:
        mirror.close()
        lib.close()  # інакше ffmpeg і yt-dlp працювали б далі у фоні


if __name__ == "__main__":
    main()
