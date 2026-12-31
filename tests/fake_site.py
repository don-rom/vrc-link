"""Маленький сайт для тестів: відео, музика, субтитри, сторінка з входом, повільний файл. Файли з ПК теж тут."""
import subprocess
import threading
import time
from collections import Counter
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

PAGE = """<html><head><title>{title}</title></head><body>
<video poster="cover.jpg"><source src="{video}" type="video/mp4">
<track kind="subtitles" srclang="uk" src="subs.vtt"></video></body></html>"""

SONG = '<html><head><title>{title}</title></head><body><audio src="song.mp3" poster="{cover}"></audio></body></html>'

LIVE = """#EXTM3U
#EXT-X-VERSION:3
#EXT-X-TARGETDURATION:2
#EXT-X-MEDIA-SEQUENCE:5
#EXTINF:2.0,
live5.ts
#EXTINF:2.0,
live6.ts
"""


def ffmpeg(folder, *args):
    subprocess.run(["ffmpeg", "-v", "error", "-y", *args], cwd=folder, check=True)


def make_media(folder: Path, seconds=10):
    """Короткі ролики; ключові кадри нерівномірні, як у справжніх відео."""
    picture = f"testsrc2=s=1920x1080:r=24:d={seconds}"
    sound = f"sine=f=440:d={seconds}"
    x264 = ["-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p", "-b:v", "5M"]  # важче програма перекодує
    ffmpeg(folder, "-f", "lavfi", "-i", picture, "-f", "lavfi", "-i", sound, *x264,
           "-force_key_frames", "0,1.5,4.2,6,9.1", "-g", "999", "-sc_threshold", "0",
           "-c:a", "aac", "-shortest", "clip.mp4")
    ffmpeg(folder, "-i", "clip.mp4", "-frames:v", "1", "cover.jpg")
    # Відео кількох якостей і звук окремо.
    (folder / "dash").mkdir(exist_ok=True)
    ffmpeg(folder, "-i", "clip.mp4", "-map", "0:v", "-map", "0:v", "-map", "0:a", *x264, "-g", "48",
           "-s:v:1", "1280x720", "-b:v:1", "2M", "-c:a", "aac", "-f", "dash", "-seg_duration", "2", "dash/film.mpd")
    ffmpeg(folder, "-f", "lavfi", "-i", "testsrc2=s=360x640:r=24:d=6", "-c:v", "libvpx",
           "-deadline", "realtime", "-cpu-used", "8", "-threads", "1", "vertical.webm")
    ffmpeg(folder, "-f", "lavfi", "-i", "sine=f=300:d=6", "song.mp3")
    (folder / "subs.vtt").write_text(
        "WEBVTT\n\n00:00:00.500 --> 00:00:09.000\nПривіт, це тест\n", encoding="utf-8")
    (folder / "live.m3u8").write_text(LIVE)
    # Файли з ПК: фільм із двома доріжками звуку та субтитрами, пісня з обкладинкою і назвою у старому кодуванні.
    ffmpeg(folder, "-i", "clip.mp4", "-f", "lavfi", "-i", f"sine=f=1200:d={seconds}", "-i", "subs.vtt",
           "-map", "0", "-map", "1", "-map", "2", "-c:v", "copy", "-c:a", "aac", "-c:s", "srt", "-disposition:a:0", "default",
           "-metadata:s:a:0", "language=eng", "-metadata:s:a:1", "language=ukr", "-metadata:s:s:0", "language=ukr",
           "-metadata:s:s:0", "title=Повні", "film.mkv")
    old = "Океан Ельзи".encode("cp1251").decode("latin-1")
    ffmpeg(folder, "-i", "song.mp3", "-i", "cover.jpg", "-map", "0", "-map", "1", "-c", "copy", "-disposition:v", "attached_pic",
           "-metadata", f"artist={old}", "-metadata", "title=Обійми", "tagged.mp3")


class Handler(SimpleHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def page(self, text, code=200):
        data = text.encode()
        self.send_response(code)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        if self.command == "GET":
            self.wfile.write(data)

    def do_GET(self):
        path = self.path.partition("?")[0]
        site = self.server.site
        signed_in = "session=ok" in (self.headers.get("Cookie") or "")
        with site.lock:
            site.hits[path] += 1
            site.signed[path] += signed_in
        if path in site.broken:
            return self.page("Збій", 500)
        if path == "/film.html":
            return self.page(PAGE.format(title="Фільм", video="clip.mp4"))
        if path == "/other.html":
            return self.page(PAGE.format(title="Інший фільм", video="clip.mp4?other"))
        if path == "/song.html":
            return self.page(SONG.format(title="Пісня", cover="cover.jpg"))
        if path == "/bad-cover.html":
            return self.page(SONG.format(title="Пісня", cover="subs.vtt"))
        if path == "/secret.html":
            if not signed_in:
                return self.page("Увійдіть", 403)
            return self.page(PAGE.format(title="Лише для своїх", video="secret.mp4"))
        if path == "/half.html":  # сторінка відкрита, а файл ні
            return self.page(PAGE.format(title="Напіввідкрите", video="secret.mp4"))
        if path == "/secret.mp4":
            if not signed_in:
                return self.page("Увійдіть", 403)
            self.path = "/clip.mp4"
        if path == "/slow.mp4":
            return self.slow()
        return super().do_GET()

    def slow(self):
        data = (Path(self.directory) / "clip.mp4").read_bytes()
        self.send_response(200)
        self.send_header("Content-Type", "video/mp4")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        try:
            for i in range(0, len(data), 20000):
                self.wfile.write(data[i:i + 20000])
                time.sleep(0.05)
        except OSError:
            self.close_connection = True


class Server(ThreadingHTTPServer):
    daemon_threads = True

    def handle_error(self, *a):
        pass  # програма часто обриває завантаження, це нормально


class Site:
    def __init__(self, folder):
        self.hits, self.signed, self.broken = Counter(), Counter(), set()
        self.lock = threading.Lock()

        def handler(*a):
            return Handler(*a, directory=str(folder))
        self.server = Server(("127.0.0.1", 0), handler)
        self.server.site = self
        self.url = f"http://127.0.0.1:{self.server.server_port}"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def close(self):
        self.server.shutdown()
        self.server.server_close()
