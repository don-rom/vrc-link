"""Повний шлях від посилання до потоку: справжні yt-dlp і ffmpeg, сайт локальний."""
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
import types
import unittest
from contextlib import redirect_stderr
from io import StringIO
from pathlib import Path
from unittest import mock

sys.path[:0] = [str(Path(__file__).resolve().parent), str(Path(__file__).resolve().parent.parent)]
import fake_site
import library
import media
import sites
from app import App, FriendsServer
from hosting import publish

COOKIES = "# Netscape HTTP Cookie File\n127.0.0.1\tFALSE\t/\tFALSE\t0\tsession\tok\n"


def setUpModule():
    global FILES, SITE
    FILES = tempfile.TemporaryDirectory()
    fake_site.make_media(Path(FILES.name))
    SITE = fake_site.Site(FILES.name)
    os.environ["MIKAI_API"] = SITE.url + "/api"
    unittest.addModuleCleanup(FILES.cleanup)
    unittest.addModuleCleanup(SITE.close)


def streams(path):
    p = subprocess.run(["ffprobe", "-v", "error", "-show_streams", "-of", "json", str(path)],
                       capture_output=True, text=True, check=True)
    return {s["codec_type"]: s for s in json.loads(p.stdout)["streams"]}


def frame(path, at, crop):
    """Шматок кадру у відтінках сірого."""
    return subprocess.run(["ffmpeg", "-v", "error", "-ss", str(at), "-i", str(path), "-frames:v", "1", "-vf",
                           f"scale=1280:720,crop={crop}", "-f", "rawvideo", "-pix_fmt", "gray", "-"],
                          capture_output=True, check=True).stdout


def tones(path):
    """Чи чути в записі кожен із тонів, якими позначено доріжки: (440 Гц, 1200 Гц)."""
    def loud(f):
        p = subprocess.run(["ffmpeg", "-hide_banner", "-i", str(path), "-map", "0:a:0", "-af",
                            f"bandpass=f={f}:width_type=h:w=60,volumedetect", "-f", "null", "-"], capture_output=True, text=True)
        return float(re.search(r"mean_volume: (\S+) dB", p.stderr)[1]) > -35
    return loud(440), loud(1200)


def difference(a, b):
    assert len(a) == len(b) > 0
    return sum(abs(x - y) for x, y in zip(a, b)) / len(a)


class Case(unittest.TestCase):
    options = ()

    @classmethod
    def setUpClass(cls):
        tmp = tempfile.TemporaryDirectory()
        cls.addClassCleanup(tmp.cleanup)
        cls.app = App(tmp.name, *cls.options)
        cls.addClassCleanup(cls.app.stop)

    def ready(self, path, qualities=(1080,), sub=None):
        item = self.app.prepare(SITE.url + path, qualities, sub)
        self.assertEqual(item["state"], "ready", item["stage"])
        return item


class Streams(Case):
    def test_single_quality_is_not_reencoded(self):
        item = self.ready("/clip.mp4")
        self.assertTrue(item["copied"])
        self.assertEqual([(r["q"], r["width"], r["height"]) for r in item["renditions"]], [(1080, 1920, 1080)])
        self.assertAlmostEqual(item["duration"], 10, delta=0.2)
        s = streams(self.app.folder(item) / "1080/index.m3u8")
        self.assertEqual((s["video"]["codec_name"], s["audio"]["codec_name"]), ("h264", "aac"))

    def test_all_qualities_switch_smoothly(self):
        item = self.ready("/clip.mp4", (1080, 720, 360))
        folder = self.app.folder(item)
        self.assertTrue(item["copied"], "найвища якість мала лише перепакуватися")
        self.assertEqual([r["q"] for r in item["renditions"]], [1080, 720, 360])
        for q, height in ((1080, 1080), (720, 720), (360, 360)):
            s = streams(folder / str(q) / "index.m3u8")
            self.assertEqual(s["video"]["height"], height)
            self.assertIn("audio", s, "звук має бути в кожній якості")
            self.assertTrue(media.aligned(folder / "1080", folder / str(q)), q)
        self.assertGreater(len(media.segment_lengths(folder / "1080")), 1)
        rates = [int(x) for x in re.findall(r"[:]BANDWIDTH=(\d+)", (folder / "master.m3u8").read_text())]
        self.assertEqual(rates, sorted(rates, reverse=True))

    def test_separate_picture_and_sound_read_page_once(self):
        SITE.hits.clear()
        about = self.app.call("/api/info", {"url": SITE.url + "/dash/film.mpd"})
        self.assertEqual(about["max"], 1080)
        item = self.ready("/dash/film.mpd", (720,))
        self.assertTrue(item["copied"])
        self.assertEqual(item["renditions"][0]["height"], 720)
        self.assertEqual(set(streams(self.app.folder(item) / "720/index.m3u8")), {"video", "audio"})
        self.assertEqual(SITE.hits["/dash/film.mpd"], 1)

    def test_subtitles_are_burned_in(self):
        about = self.app.call("/api/info", {"url": SITE.url + "/film.html"})
        self.assertEqual([s["key"] for s in about["subtitles"]], ["s:uk"])
        item = self.ready("/film.html", (720,), "s:uk")
        self.assertFalse(item["copied"])
        made, source = self.app.folder(item) / "720/index.m3u8", Path(FILES.name) / "clip.mp4"
        bottom, top = "600:60:340:640", "600:60:340:200"
        self.assertGreater(difference(frame(made, 5, bottom), frame(source, 5, bottom)), 15)
        self.assertLess(difference(frame(made, 5, top), frame(source, 5, top)), 8)
        self.assertTrue(item["cover"])
        self.assertEqual(self.app.get(f"/v/{item['id']}/cover.jpg")[2][:2], b"\xff\xd8")

    def test_vertical_video_without_sound(self):
        item = self.ready("/vertical.webm", (1080, 360))
        self.assertFalse(item["copied"])  # VP8 у VRChat не відтворити
        r = item["renditions"][0]
        self.assertEqual((r["q"], r["width"], r["height"]), (360, 360, 640))
        self.assertEqual(set(streams(self.app.folder(item) / "360/index.m3u8")), {"video"})

    def test_music_gets_a_picture(self):
        item = self.ready("/song.mp3")
        s = streams(self.app.folder(item) / "720/index.m3u8")
        self.assertEqual((s["video"]["width"], s["video"]["height"], s["audio"]["codec_name"]), (1280, 720, "aac"))
        self.assertAlmostEqual(sum(media.segment_lengths(self.app.folder(item) / "720")), 6, delta=0.3)

    def test_music_cover(self):
        center = "200:200:540:260"
        good, bad = self.ready("/song.html"), self.ready("/bad-cover.html")
        self.assertEqual((good["cover"], bad["cover"]), (True, False))
        self.assertGreater(max(frame(self.app.folder(good) / "720/index.m3u8", 2, center)), 100)
        self.assertLess(max(frame(self.app.folder(bad) / "720/index.m3u8", 2, center)), 40)  # темне тло

    def test_vrchat_resolver_understands_links(self):
        """VRChat перевіряє посилання власним yt-dlp і бере один із варіантів."""
        item = self.ready("/clip.mp4", (1080, 720, 360))
        for path in ("master.m3u8", "720/index.m3u8"):
            url = f"http://127.0.0.1:{self.app.port}/v/{item['id']}/{path}"
            p = subprocess.run([sys.executable, "-m", "yt_dlp", "--ignore-config", "-f",
                                "(mp4/best)[height<=?1080][height>=?64]", "--get-url", url],
                               capture_output=True, text=True)
            self.assertRegex(p.stdout, rf"^http://127\.0\.0\.1:{self.app.port}/v/{item['id']}/\d+/index\.m3u8\n$", p.stderr)

    def test_same_link_is_not_prepared_twice(self):
        first = self.ready("/clip.mp4", (480,))
        self.assertEqual(self.app.prepare(SITE.url + "/clip.mp4", (480,))["id"], first["id"])
        self.assertNotEqual(self.ready("/clip.mp4", (360,))["id"], first["id"])
        self.app.call("/api/remove", {"id": first["id"]})
        self.assertFalse(self.app.folder(first).exists())
        self.assertEqual(self.app.get(f"/v/{first['id']}/master.m3u8")[0], 404)
        self.assertNotEqual(self.ready("/clip.mp4", (480,))["id"], first["id"])


class Local(Case):
    """Файли з ПК: шлях у полі або вміст, переданий сторінкою."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir, self.source = Path(tmp.name), Path(FILES.name)

    def tearDown(self):
        for item in self.app.items():
            self.app.call("/api/remove", {"id": item["id"]})
        self.assertEqual(self.app.leftovers(), [])

    def done(self, url, *args, **options):
        item = self.app.prepare(url, *args, **options)
        self.assertEqual(item["state"], "ready", item["stage"])
        return item, self.app.folder(item) / str(item["renditions"][0]["q"]) / "index.m3u8"

    def error(self, url, path="/api/info", **more):
        status, answer = self.app.post(path, {"url": str(url), "qualities": [720], **more})
        self.assertEqual(status, 400, answer)
        return answer["error"]

    def burned(self, made):
        return difference(frame(made, 5, "600:60:340:640"), frame(self.source / "clip.mp4", 5, "600:60:340:640")) > 10

    def test_path(self):
        film = self.dir / "Фільм 'тест' [1080p], 50%: кінець.mkv"  # усе, на чому спотикаються фільтри ffmpeg
        shutil.copy(self.source / "film.mkv", film)
        beside = film.with_name(film.stem + ".uk.srt")
        beside.write_text("1\n00:00:00,500 --> 00:00:09,000\nПереклад лежить поруч\n", encoding="cp1251")
        (self.dir / "Інший фільм.srt").touch()
        before = film.stat()
        about = self.app.call("/api/info", {"url": f" '{film}' "})
        self.assertEqual((about["title"], about["max"], about["audio_only"]), (film.stem, 1080, False))
        self.assertAlmostEqual(about["duration"], 10, delta=0.2)
        self.assertTrue(about["thumbnail"].startswith("data:image/jpeg;base64,/9j/"))
        self.assertEqual([(v["lang"], v["main"]) for v in about["voices"]], [("eng", True), ("ukr", False)])
        inside, outside = (s["key"] for s in about["subtitles"])
        self.assertEqual(outside, "s:" + beside.name)

        item, made = self.done(film.as_uri())
        self.assertTrue(item["copied"] and item["cover"])
        self.assertEqual((tones(made), self.burned(made)), ((True, False), False))
        _, made = self.done(str(film), [720], voice=about["voices"][1]["key"])
        self.assertEqual((tones(made), self.burned(made)), ((False, True), False))
        for sub in inside, outside:
            item, made = self.done(str(film), [720], sub)
            self.assertTrue(self.burned(made), sub)
        self.assertEqual(len(self.app.items()), 4)
        self.assertEqual((film.stat().st_mtime_ns, film.stat().st_size, len(list(self.dir.iterdir()))),
                         (before.st_mtime_ns, before.st_size, 3))  # чужих файлів програма не чіпає

    def test_chosen_on_page(self):
        first, second = (self.app.send(self.source / "film.mkv", name) for name in ("Моє кіно.mkv", "копія"))
        self.assertEqual(self.app.call("/api/info", {"url": first})["title"], "Моє кіно")
        item, _ = self.done(first)
        self.assertEqual((item["title"], item["copied"]), ("Моє кіно", True))
        self.assertEqual(len(self.app.leftovers()), 1)  # перша копія вже не потрібна
        self.assertEqual(self.app.prepare(second)["id"], item["id"])  # той самий файл
        self.app.call("/api/files/remove", {"url": second})
        self.assertEqual(self.app.leftovers(), [])
        self.assertIn("Виберіть його ще раз", self.error(second))

    def test_own_subtitles_for_link(self):
        subs = self.app.send(self.source / "subs.vtt")
        _, made = self.done(SITE.url + "/clip.mp4", [720], subs)
        self.assertTrue(self.burned(made))
        self.done(SITE.url + "/clip.mp4", [480], subs)  # копія ще потрібна сторінці
        bad = self.app.send(self.source / "song.mp3", "не субтитри.srt")
        self.assertIn("прочитати ці субтитри", self.app.prepare(SITE.url + "/clip.mp4", [360], bad)["stage"])

    def test_music(self):
        song = self.app.send(self.source / "tagged.mp3")
        about = self.app.call("/api/info", {"url": song})
        self.assertEqual((about["title"], about["audio_only"], about["voices"]), ("Океан Ельзи - Обійми", True, []))
        self.assertIn("До музики", self.error(song, "/api/jobs", subtitles="s:x"))
        item, made = self.done(song)
        self.assertAlmostEqual(item["duration"], 6, delta=0.1)
        self.assertTrue(item["cover"])
        self.assertGreater(max(frame(made, 2, "200:200:540:260")), 100)
        self.assertNotIn("Обійми".encode(), b"".join(p.read_bytes() for p in made.parent.iterdir()))

    def test_unusual_video(self):
        """Телефон знімає боком, телебачення смугами, а камера занадто важко для інтернету."""
        clip = ["-i", self.source / "clip.mp4", "-t", "2", "-c:v", "libx264", "-preset", "ultrafast", "-an"]
        for name, before, after, size in (
                ("боком.mp4", ["-display_rotation", "90"], ["-c:v", "copy"], (1080, 1920)),
                ("смуги.ts", [], ["-flags", "+ilme+ildct", "-x264-params", "tff=1"], (1920, 1080)),
                ("вузьке.mkv", [], ["-vf", "scale=720:576,setsar=64/45"], (1024, 576)),
                ("важке.mp4", [], ["-qp", "4"], (1920, 1080))):
            fake_site.ffmpeg(self.dir, *before, *clip, *after, name)
            item, made = self.done(str(self.dir / name))
            self.assertFalse(item["copied"], name)
            video = streams(made)["video"]
            self.assertEqual((video["width"], video["height"], video["sample_aspect_ratio"]), (*size, "1:1"), name)
            self.assertEqual(video.get("field_order", "progressive"), "progressive", name)
            self.assertLess(item["renditions"][0]["average"], 6e6, name)

    def test_every_segment_can_be_first(self):
        """Плеєр на Quest починає лише з кадру IDR, а в телеефірі він буває один на все відео."""
        fake_site.ffmpeg(self.dir, "-i", self.source / "clip.mp4", "-s", "640x360", "-an", "-c:v", "libx264",
                         "-preset", "ultrafast", "-x264-params", "open-gop=1:bframes=2:keyint=48", "ефір.ts")
        item, made = self.done(str(self.dir / "ефір.ts"))
        self.assertFalse(item["copied"])
        self.assertTrue(media.independent(made.parent))

    def test_clear_messages(self):
        (self.dir / "порожній.mp4").touch()
        (self.dir / "текст.mp4").write_text("привіт")
        (self.dir / "тека.mp4").mkdir()
        for name, text in (("немає.mp4", "немає"), ("порожній.mp4", "порожній"), ("текст.mp4", "не відео й не музика"),
                           ("тека.mp4", "Це тека")):
            self.assertIn(text, self.error(self.dir / name))
        for url in "/dev/zero", self.source / "cover.jpg", self.source / "live.m3u8", self.source / "subs.vtt":
            self.assertRegex(self.error(url), "немає|не відео й не музика")
        film = self.source / "film.mkv"
        self.assertIn("звукової доріжки", self.error(film, "/api/jobs", voice="7"))
        self.assertIn("субтитрів", self.error(film, "/api/jobs", subtitles="s:../film.srt"))
        self.assertIn("порожній", self.app.post("/api/files", {"name": "a.mp4", "size": 0})[1]["error"])
        self.assertIn("На диску вільно", self.app.post("/api/files", {"name": "a.mp4", "size": 10**15})[1]["error"])
        broken = self.app.send(self.source / "subs.vtt", "відео.mp4")
        self.assertIn("ні відео, ні звуку", self.error(broken))
        self.assertEqual(self.app.leftovers(), [])  # непридатну копію не зберігаємо

    def test_only_page_can_send(self):
        url = self.app.call("/api/files", {"name": "a.mp4", "size": 3})["url"].replace("upload:", "/api/files/")
        for headers in {"Origin": "http://evil.example"}, {"Host": "evil.example"}:
            self.assertEqual(self.app.request("PUT", url, b"abc", headers)[0], 403)
        self.assertEqual(self.app.request("PUT", "/api/files/../../x", b"abc")[0], 403)
        self.assertEqual(self.app.request("PUT", "/api/files/" + "0" * 16, b"abc")[0], 400)
        self.assertEqual(self.app.request("PUT", url, b"abcd")[0], 400)  # не той розмір
        self.assertEqual(self.app.request("PUT", url, b"abc")[0], 200)
        self.app.call("/api/files/remove", {"url": url.replace("/api/files/", "upload:")})


class Anime(Case):
    PAGE = "https://mikai.me/anime/377-myslyvets-kh-myslyvets"

    def series(self, url):
        return self.app.call("/api/info", {"url": url})["series"]

    def test_from_page_to_next_episode(self):
        page = self.series(self.PAGE + "?a=1#comments")
        self.assertEqual((page["title"], page["original"], page["page"], page["problem"]),
                         ("Мисливець х Мисливець", "Hunter x Hunter (2011)", self.PAGE, None))
        self.assertEqual(page["official"]["name"], "Netflix")
        self.assertEqual([(r["name"], r["subtitles"]) for r in page["releases"]],
                         [("FanVoxUA", False), ("Amanogawa", False), ("Netflix", True)])
        episodes = page["releases"][0]["episodes"]
        self.assertEqual([e["label"] for e in episodes[:5]], ["1", "2", "4", "4.5", "5"])  # третя лише в чужому плеєрі

        about = self.app.call("/api/info", {"url": episodes[1]["url"]})
        self.assertEqual((about["title"], about["site"], about["max"], about["preset"]),
                         ("Мисливець х Мисливець, серія 2 (FanVoxUA)", "mikai.me", 1080, ""))
        self.assertEqual([s["key"] for s in about["subtitles"]], ["s:uk", "s:en"])

        item = self.app.prepare(episodes[1]["url"], (480,))
        self.assertEqual(item["state"], "ready", item["stage"])
        self.assertTrue(item["copied"] and item["cover"] and item["episode"])
        self.assertEqual(item["renditions"][0]["height"], 480)
        self.assertAlmostEqual(item["duration"], 10, delta=0.3)
        for label in ("4", "4.5"):
            item = self.app.wait(self.app.call("/api/next", {"id": item["id"]})["id"])
            self.assertEqual((item["state"], item["title"], item["wanted"]),
                             ("ready", f"Мисливець х Мисливець, серія {label} (FanVoxUA)", [480]))

    def test_subtitled_episode(self):
        first, last = (e["url"] for e in self.series(self.PAGE)["releases"][2]["episodes"])
        about = self.app.call("/api/info", {"url": first})
        self.assertEqual((about["title"], about["preset"]), ("Мисливець х Мисливець, серія 1 (субтитри Netflix)", "s:uk"))
        item = self.app.prepare(first, (480,), "s:uk")
        self.assertEqual((item["state"], item["copied"]), ("ready", False))
        following = self.app.call("/api/next", {"id": item["id"]})
        self.assertEqual((following["url"], following["sub"]), (last, "s:uk"))
        self.assertIn("остання серія", self.app.post("/api/next", {"id": following["id"]})[1]["error"])

    def test_nothing_to_watch(self):
        licensed, foreign = self.series("https://mikai.me/anime/1"), self.series("https://mikai.me/anime/3")
        self.assertIn("офіційну ліцензію", licensed["problem"])
        self.assertEqual(licensed["official"]["link"], "https://www.netflix.com/ua/title/70300472")
        self.assertIn("не віддають відео", foreign["problem"])
        for url, text in (("https://mikai.me/anime/9", "404"), ("https://mikai.me/anime/377#t_2:voice/3", "Цієї серії"),
                          ("https://mikai.me/anime/377#t_9:voice/1", "Цього озвучення")):
            self.assertIn(text, self.app.post("/api/info", {"url": url})[1]["error"])
        self.assertIn("Виберіть серію", self.app.post("/api/jobs", {"url": self.PAGE, "qualities": [480]})[1]["error"])
        self.assertIn("немає", self.app.post("/api/next", {"id": "0123456789abcdef"})[1]["error"])

    def test_film(self):
        url = self.series("https://mikai.me/anime/2")["releases"][0]["episodes"][0]["url"]
        self.assertEqual(self.app.call("/api/info", {"url": url})["title"], "Мисливець х Мисливець (FanVoxUA)")


class Work(Case):
    def test_cancel_stops_everything_and_link_can_be_added_again(self):
        url = SITE.url + "/slow.mp4"
        job = self.app.call("/api/jobs", {"url": url, "qualities": [1080]})
        while not (self.app.item(job["id"])["progress"] or 0) > 0:
            time.sleep(0.05)
        self.assertTrue(self.app.workers())
        self.app.call("/api/remove", {"id": job["id"]})
        again = self.app.call("/api/jobs", {"url": url, "qualities": [1080]})
        self.assertNotEqual(again["id"], job["id"])
        self.app.call("/api/remove", {"id": again["id"]})
        end = time.time() + 5
        while self.app.leftovers() and time.time() < end:
            time.sleep(0.05)
        self.assertEqual(self.app.leftovers(), [])
        self.assertEqual(self.app.items(), [])

    def test_quick_video_does_not_wait_for_long_one(self):
        slow = self.app.call("/api/jobs", {"url": SITE.url + "/slow.mp4", "qualities": [1080]})
        quick = self.app.prepare(SITE.url + "/clip.mp4")
        self.assertEqual(quick["state"], "ready")
        self.assertEqual(self.app.item(slow["id"])["state"], "working")
        self.app.call("/api/remove", {"id": slow["id"]})
        self.app.call("/api/remove", {"id": quick["id"]})

    def test_retry_after_failure(self):
        url = SITE.url + "/other.html"
        self.app.call("/api/info", {"url": url})
        SITE.broken.update(["/other.html", "/clip.mp4"])
        self.addCleanup(SITE.broken.clear)
        failed = self.app.prepare(url)
        self.assertEqual(failed["state"], "error")
        self.assertIn("На сайті зараз збій", failed["stage"])
        SITE.broken.clear()
        self.assertEqual(self.app.prepare(url)["state"], "ready")
        self.assertEqual(len(self.app.items()), 1)  # невдала спроба зникла


class Computer(unittest.TestCase):
    """Збої самого ПК: їх зручніше влаштувати всередині одного процесу."""

    def prepare(self, qualities):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        lib = library.Library(Path(tmp.name))
        self.addCleanup(lib.close)
        ident = lib.add(SITE.url + "/clip.mp4", qualities)["id"]
        while lib.jobs:
            time.sleep(0.05)
        return lib.items[ident]

    def test_processor_replaces_broken_graphics_card(self):
        log = StringIO()
        with mock.patch.object(media, "_encoder", "vaapi:/dev/nothing"), redirect_stderr(log):
            item = self.prepare([360])
        self.assertEqual(item["state"], "ready", item["stage"])
        self.assertIn("ffmpeg:", log.getvalue())  # причина є в терміналі

    def test_forgotten_file(self):
        """Сторінку закрили, а копія файлу лишилася: програма прибере її сама, але не під час підготовки."""
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        film = Path(FILES.name) / "film.mkv"
        with mock.patch.object(library, "FORGOTTEN", 0.5):
            lib = library.Library(Path(tmp.name))
            self.addCleanup(lib.close)
            size = film.stat().st_size
            used, forgotten = (lib.expect(name, size) for name in ("a.mkv", "b.mkv"))
            for url in used, forgotten:
                with film.open("rb") as f:
                    lib.files.receive(url.split(":")[1], f, size)
            with lib.packs.take(types.SimpleNamespace(cancelled=False)), lib.packs.take(types.SimpleNamespace(cancelled=False)):
                item = lib.add(used, [1080])
                time.sleep(1)
                self.assertEqual({p.name for p in lib.tmp.iterdir()}, {item["id"], "copy-" + used.split(":")[1]})
            while lib.jobs:
                time.sleep(0.05)
        self.assertEqual((lib.items[item["id"]]["state"], list(lib.tmp.iterdir())), ("ready", []))

    def test_full_disk(self):
        disk = types.SimpleNamespace(free=10**8)
        with mock.patch.object(library.shutil, "disk_usage", return_value=disk):
            item = self.prepare([1080])
        self.assertEqual(item["state"], "error")
        self.assertIn("На диску вільно лише 0.1 ГБ", item["stage"])


class Problems(Case):
    def error(self, path, data):
        status, answer = self.app.post(path, data)
        self.assertEqual(status, 400, answer)
        return answer["error"]

    def info(self, url):
        return self.error("/api/info", {"url": url})

    def test_clear_messages(self):
        self.assertIn("404", self.info(SITE.url + "/nope.mp4"))
        self.assertIn("ефір", self.info(SITE.url + "/live.m3u8"))
        self.assertIn("не відповідає", self.info("http://127.0.0.1:1/x.mp4"))
        self.assertIn("не схоже на посилання", self.info("ftp://example.com/x.mp4"))
        page = {"url": SITE.url + "/film.html", "qualities": [720]}
        self.assertIn("немає таких субтитрів", self.error("/api/jobs", page | {"subtitles": "s:fr"}))
        self.assertIn("якість", self.error("/api/jobs", page | {"qualities": [5]}))
        self.assertEqual(self.app.items(), [])

    def test_odd_requests(self):
        for data in ({"url": 5}, {"url": SITE.url + "/film.html", "qualities": ["x"]},
                     {"url": SITE.url + "/film.html", "qualities": 7}, {"url": SITE.url + "/film.html", "qualities": [720],
                                                                       "subtitles": {"a": 1}}):
            self.error("/api/jobs", data)
        self.error("/api/nothing", {})
        json_type = {"Content-Type": "application/json"}
        for body, headers in ((b"[]", json_type), (b"{", json_type), (b"{}", {"Content-Type": "text/plain"}),
                              (b"", json_type | {"Content-Length": "-5"}), (b"", json_type | {"Content-Length": "99999999"})):
            self.assertEqual(self.app.request("POST", "/api/info", body, headers)[0], 400, body)


class Cookies(Case):
    def test_login_page(self):
        url = {"url": SITE.url + "/secret.html"}
        status, answer = self.app.post("/api/info", url)
        self.assertEqual(status, 400)
        self.assertIn("Може допомогти файл cookies", answer["error"])
        half = self.app.prepare(SITE.url + "/half.html")
        self.assertIn("Може допомогти файл cookies", half["stage"])

        self.assertIn("Netscape", self.app.post("/api/cookies", {"text": "не те"})[1]["error"])
        state = self.app.call("/api/cookies", {"text": COOKIES})
        self.assertEqual(state["added"], ["127.0.0.1"])
        self.assertEqual(self.app.call("/api/info", url)["title"], "Лише для своїх")
        self.assertEqual(self.ready("/secret.html")["title"], "Лише для своїх")
        self.assertGreater(SITE.signed["/secret.mp4"], 0)
        self.ready("/half.html")
        self.assertEqual(SITE.signed["/half.html"], 0)

        # Звідки не просять входу, акаунт не показуємо, доки людина сама не попросить.
        self.app.call("/api/info", {"url": SITE.url + "/film.html"})
        self.assertEqual(SITE.signed["/film.html"], 0)
        self.app.call("/api/cookies/always", {"on": True})
        self.app.call("/api/info", {"url": SITE.url + "/film.html"})
        self.assertGreater(SITE.signed["/film.html"], 0)

        # Вміст cookies не виходить назовні й не лишається у файлах відео.
        library = self.app.get("/api/library")[2].decode()
        self.assertNotIn("session", library)
        for path in ("/cookies.txt", "/data/cookies.txt", "/v/../cookies.txt", "/v/0123456789abcdef/../../cookies.txt",
                     "/v/0123456789abcdef/..%2f..%2fcookies.txt"):
            self.assertEqual(self.app.get(path)[0], 404, path)
        saved = [p for p in Path(self.app.data).rglob("*") if p.is_file()
                 and re.search(rb"session[\t=]ok", p.read_bytes())]
        self.assertEqual([p.name for p in saved], ["cookies.txt"])
        self.assertEqual(saved[0].stat().st_mode & 0o077, 0)

        other = self.app.call("/api/cookies", {"text": COOKIES.replace("127.0.0.1", "example.com")})
        self.assertEqual([s["site"] for s in other["sites"]], ["127.0.0.1", "example.com"])
        self.app.call("/api/cookies/remove", {"site": "127.0.0.1"})
        self.assertIn("не з цього сайту", self.app.post("/api/info", url)[1]["error"])
        self.assertEqual(self.app.call("/api/cookies/remove", {"site": None})["sites"], [])
        self.assertFalse(saved[0].exists())


class Access(Case):
    options = ("--lan",)

    def test_only_owner_controls(self):
        json_type = {"Content-Type": "application/json"}
        for headers in ({"Host": "evil.example"}, {"Origin": "http://evil.example"}, {"Origin": "null"}):
            self.assertEqual(self.app.request("GET", "/api/library", headers=headers)[0], 403, headers)
            self.assertEqual(self.app.request("POST", "/api/remove", b"{}", headers | json_type)[0], 403, headers)
        same = {"Host": f"localhost:{self.app.port}", "Origin": f"http://localhost:{self.app.port}"}
        self.assertEqual(self.app.request("GET", "/api/library", headers=same)[0], 200)

    def test_home_network_can_only_watch(self):
        lan = json.loads(self.app.get("/api/library")[2])["lan"]
        if not lan:
            self.skipTest("немає мережі")
        address = lan.split("//")[1].split(":")[0]
        item = self.ready("/clip.mp4")
        status, headers, body = self.app.request("GET", f"/v/{item['id']}/1080/index.m3u8", host=address)
        self.assertEqual((status, headers["Content-Type"]), (200, "application/vnd.apple.mpegurl"))
        self.assertEqual(headers["Access-Control-Allow-Origin"], "*")
        segment = body.decode().split()[-2]
        status, headers, body = self.app.request("GET", f"/v/{item['id']}/1080/{segment}", host=address)
        self.assertEqual((status, headers["Content-Type"], len(body)), (200, "video/mp2t", int(headers["Content-Length"])))
        self.assertEqual(self.app.request("HEAD", f"/v/{item['id']}/master.m3u8", host=address)[2], b"")
        for path in ("/", "/api/library", f"/v/{item['id']}/meta.json"):
            self.assertEqual(self.app.request("GET", path, host=address)[0], 403, path)


class Restart(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.data = tmp.name

    def start(self, **options):
        app = App(self.data, **options)
        self.addCleanup(app.stop)
        return app

    def test_library_survives_and_second_copy_refuses(self):
        app = self.start()
        item = app.prepare(SITE.url + "/clip.mp4")
        link = f"/v/{item['id']}/1080/index.m3u8"
        body = app.get(link)[2]
        self.assertIn("порт", self.start(port=app.port).greeting)
        self.assertIn("вже запущена", self.start().greeting)
        app.stop()
        app = self.start()
        self.assertEqual(app.item(item["id"])["state"], "ready")
        self.assertEqual(app.get(link)[2], body)  # старе посилання працює далі
        self.assertEqual(app.prepare(SITE.url + "/clip.mp4")["id"], item["id"])

    def test_closing_terminal_stops_background_work(self):
        app = self.start()
        app.call("/api/jobs", {"url": SITE.url + "/slow.mp4", "qualities": [1080]})
        while not app.workers():
            time.sleep(0.05)
        self.assertTrue(app.leftovers())
        app.stop(signal.SIGHUP)
        self.assertEqual(app.leftovers(), [])


@unittest.skipUnless(shutil.which("rsync"), "немає rsync")
class Friends(unittest.TestCase):
    """Готове відео саме потрапляє на сервер для друзів і зникає звідти разом із локальним."""

    def wait(self, check):
        end = time.time() + 15
        while not check():
            self.assertLess(time.time(), end, "не дочекалися")
            time.sleep(0.1)

    def test_upload_and_remove(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        data = Path(tmp.name) / "дані з пробілом"
        data.mkdir()
        friends = FriendsServer(Path(tmp.name))
        (friends.root / ("0" * 16)).mkdir()  # лишилося від видаленого колись відео
        (friends.root / ("0" * 16) / "master.m3u8").write_text("old")
        app = App(data, path=friends.bin)
        self.addCleanup(app.stop)
        listing = lambda: json.loads(app.get("/api/library")[2])
        first = app.prepare(SITE.url + "/clip.mp4")
        self.assertEqual((listing()["public"], app.item(first["id"])["online"]), (None, False))
        self.assertEqual(len(friends.files()), 1)

        friends.connect(data)  # програму не перезапускаємо
        self.wait(lambda: app.item(first["id"])["online"])
        self.assertEqual(listing()["public"], "https://friends.test")
        self.wait(lambda: not (friends.root / ("0" * 16) / "master.m3u8").exists())
        local = sorted(str(p.relative_to(data / "library")) for p in (data / "library").rglob("*")
                       if p.is_file() and p.name != "meta.json")
        self.assertEqual(friends.files(), local)

        app.call("/api/remove", {"id": first["id"]})
        self.wait(lambda: not friends.files())

    def test_server_down(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        folder = Path(tmp.name)
        friends = FriendsServer(folder)
        friends.connect(folder)
        friends.down.touch()
        app = App(folder, path=friends.bin)
        self.addCleanup(app.stop)
        listing = lambda: json.loads(app.get("/api/library")[2])
        self.wait(lambda: listing()["trouble"])
        self.assertIn("не відповідає", listing()["trouble"])
        item = app.prepare(SITE.url + "/clip.mp4")  # підготовці це не заважає
        self.assertEqual((item["state"], item["online"], item["friends"]), ("ready", False, []))

    def mirror(self, speed, **qualities):
        """Вивантаження без програми. Відео несправжнє: важать лише розмір і тривалість його шматків."""
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        folder = Path(tmp.name)
        video = folder / "library" / ("a" * 16)
        for q, (count, seconds, size) in qualities.items():
            (video / q[1:]).mkdir(parents=True)
            names = [f"s{i:05d}.ts" for i in range(count)]
            for name in names:
                (video / q[1:] / name).write_bytes(os.urandom(size))
            (video / q[1:] / "index.m3u8").write_text("".join(f"#EXTINF:{seconds},\n{name}\n" for name in names))
        (video / "master.m3u8").touch()
        item = {"id": video.name, "renditions": [{"q": int(q[1:])} for q in qualities]}
        (video / "meta.json").write_text(json.dumps(item))
        friends = FriendsServer(folder, speed)
        friends.connect(folder)
        env = mock.patch.dict(os.environ, PATH=f"{friends.bin}:{os.environ['PATH']}")
        env.start()
        self.addCleanup(env.stop)
        mirror = publish.Mirror(folder)
        self.assertTrue(mirror.connected())
        return mirror, friends, video, lambda: mirror.status(item)

    def test_watching_while_uploading(self):
        """Друг вмикає відео, щойно це дозволено, і жодного разу не наздоганяє вивантаження."""
        mirror, friends, video, status = self.mirror(1600, q1080=(40, 0.2, 160_000), q720=(40, 0.2, 20_000))
        there, percents = friends.root / video.name, []
        with mock.patch.multiple(publish, AHEAD=2, MEASURE=0.5):
            upload = threading.Thread(target=mirror.sync)
            upload.start()
            self.wait(lambda: status()["friends"])
            begin = time.monotonic()
            self.assertEqual((status()["friends"], (there / "720").exists()), ([1080], False))  # спершу найвища якість
            for i in range(40):
                time.sleep(max(0, begin + i * 0.2 - 1 - time.monotonic()))  # плеєр качає на секунду наперед
                self.assertTrue((there / "1080" / f"s{i:05d}.ts").exists(), f"шматка {i} ще немає")
                percents += filter(None, [status()["upload"]])
            upload.join()
        self.assertEqual(percents, sorted(percents))
        self.assertTrue(percents[0] < 40 < 80 < percents[-1] <= 100, percents)
        self.assertEqual(status(), {"online": True, "friends": [1080, 720], "upload": None})

        again = publish.Mirror(video.parent.parent)  # після перезапуску програми нічого не надсилаємо знову
        self.assertTrue(again.connected())
        with mock.patch.object(again, "upload") as upload:
            self.assertTrue(again.sync())
        upload.assert_not_called()
        self.assertEqual(again.sent, {video.name: (1080, 720)})

    def test_remove_while_uploading(self):
        mirror, friends, video, _ = self.mirror(300, q1080=(20, 1, 100_000))
        upload = threading.Thread(target=mirror.sync)
        upload.start()
        self.wait(friends.files)
        shutil.rmtree(video)
        upload.join()
        self.assertEqual((mirror.error, friends.files()), (None, []))


if __name__ == "__main__":
    unittest.main()
