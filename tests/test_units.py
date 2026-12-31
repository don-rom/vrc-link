"""Швидкі перевірки окремих частин: без мережі та ffmpeg."""
import json
import stat
import sys
import tempfile
import threading
import time
import types
import unittest
from io import BytesIO
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import files
import library
import media
import sites
from errors import Cancelled, UserError
from hosting import publish


class Folder(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = Path(tmp.name)


class Sizes(unittest.TestCase):
    def test_size_class(self):
        for size, expected in {(1920, 1080): 1080, (1920, 800): 1080, (1080, 1920): 1080,
                               (1440, 1080): 1080, (2560, 1080): 1440, (640, 360): 360}.items():
            self.assertEqual(media.size_class(*size), expected, size)

    def test_never_upscales(self):
        self.assertEqual(media.pick_rungs([1080, 720], 1080), [1080, 720])
        self.assertEqual(media.pick_rungs([1080, 480], 720), [480])
        self.assertEqual(media.pick_rungs([1080], 720), [720])
        self.assertEqual(media.pick_rungs([1080], 240), [360])
        self.assertEqual(media.pick_rungs([1080], 576), [720])  # фільм із DVD не зменшуємо до 480p
        self.assertEqual(media.scaled(1024, 576, 720), (1024, 576))
        self.assertEqual(media.pick_rungs([1080, 480], 2160), [1080, 480])
        self.assertEqual(media.scaled(426, 240, 360), (426, 240))

    def test_scaled_keeps_shape_and_even_sides(self):
        self.assertEqual(media.scaled(1920, 1080, 480), (854, 480))
        self.assertEqual(media.scaled(1080, 1920, 720), (720, 1280))
        self.assertEqual(media.scaled(1920, 800, 720), (1280, 534))

    def test_radeon_limit_equals_average(self):
        """З вищою межею 720p на Radeon виходив важчим за 1080p, і плеєр плутав якості."""
        found = media.Media(video={"path": Path("a.mp4"), "index": 0, "w": 1920, "h": 1080})
        command = media.encode_command(found, Path("out"), [720, 480], "vaapi:/dev/dri/renderD128")
        for i, rate in enumerate(("2500k", "1200k")):
            self.assertEqual([command[command.index(f"-{x}:v:{i}") + 1] for x in ("b", "maxrate")], [rate, rate])


class Copying(unittest.TestCase):
    """Перепаковуємо лише те, що VRChat точно покаже, а інтернет витримає."""
    GOOD = {"codec_name": "h264", "profile": "High", "pix_fmt": "yuv420p", "plain": True, "striped": False,
            "hdr": False, "fps": 60, "w": 1920, "h": 1080, "kbps": 5000}

    def test_rules(self):
        self.assertTrue(media.can_copy(self.GOOD, 1080))
        self.assertTrue(media.can_copy(self.GOOD | {"w": 1280, "h": 720}, 1080))
        for odd in ({"codec_name": "hevc"}, {"profile": "High 4:4:4 Predictive"}, {"pix_fmt": "yuv420p10le"},
                    {"plain": False}, {"striped": True}, {"hdr": True}, {"fps": 120}, {"w": 2560, "h": 1440}, {"kbps": 9000}):
            self.assertFalse(media.can_copy(self.GOOD | odd, 1080), odd)
        self.assertFalse(media.can_copy(self.GOOD, 720))

    def stream(self, **more):
        return {"width": 1920, "height": 1080, "tags": {}, "avg_frame_rate": "24000/1001", **more}

    def test_what_viewer_sees(self):
        def look(**more):
            s = media._describe(self.stream(**more), {})
            return s["w"], s["h"], s["plain"]
        self.assertEqual(look(), (1920, 1080, True))
        self.assertEqual(look(sample_aspect_ratio="0:1"), (1920, 1080, True))
        self.assertEqual(look(width=720, height=576, sample_aspect_ratio="64:45"), (1024, 576, False))
        for turn, size in ((-90, (1080, 1920)), (180, (1920, 1080))):
            self.assertEqual(look(side_data_list=[{"rotation": turn}]), (*size, False))
        odd = media._describe(self.stream(avg_frame_rate="0/0", color_transfer="smpte2084", field_order="tt"), {})
        self.assertEqual((odd["fps"], odd["hdr"], odd["striped"]), (0, True, True))

    def test_bitrate_and_length_from_tags(self):
        self.assertEqual(media._kbps({"bit_rate": "5000000", "tags": {}}), 5000)
        self.assertEqual(media._kbps({"tags": {"bps-eng": "4000000"}}), 4000)
        self.assertEqual(media._kbps({"tags": {}}), 0)
        self.assertEqual(media._length({"tags": {"duration": "01:02:03.500000000"}}), 3723.5)
        self.assertEqual(media._length({"duration": "7.5", "tags": {}}), 7.5)
        self.assertEqual(media._length({"tags": {}}), 0)

    def test_filters(self):
        plain = media._normal({"fps": 25}, 1280, 720)
        self.assertEqual(plain, "scale=1280:720,setsar=1")
        with mock.patch.object(media, "has_filter", return_value=True):
            odd = media._normal({"fps": 120, "striped": True, "hdr": True, "color_transfer": "arib-std-b67"}, 1280, 720)
        self.assertRegex(odd, "^bwdif.*,fps=60,scale=1280:720,setsar=1,zscale=tin=arib-std-b67:.*format=yuv420p$")

    def test_sound(self):
        def args(**more):
            return " ".join(media._audio_args({"codec_name": "aac", "channels": 2, "sample_rate": "48000", **more}, 256, "asetpts=x"))
        self.assertEqual(args(), "-c:a copy")
        self.assertEqual(args(codec_name="mp3"), "-c:a aac -b:a 256k -ac 2 -ar 48000 -af asetpts=x")
        self.assertRegex(args(channels=6), "-af asetpts=x,aformat=channel_layouts=stereo,alimiter=")
        self.assertNotIn("copy", args(sample_rate="96000"))
        self.assertEqual(media._audio_args(None), [])


class Uploading(unittest.TestCase):
    """Коли друзям можна вмикати відео, яке ще вивантажується."""

    def start(self, film, speed):
        """Скільки секунд відео має бути на сервері."""
        done = next(i for i in range(len(film) + 1) if publish.safe(film, i, speed))
        return sum(seconds for seconds, _ in film[:done])

    def test_when_to_start(self):
        film = [(4, 2_350_000)] * 1800  # дві години 1080p, 4,7 Мбіт/с
        self.assertEqual(self.start(film, 2_700_000), 92)  # інтернет швидший за відео: досить півтори хвилини
        self.assertAlmostEqual(self.start(film, 500_000), 2550, delta=10)  # повільніший: інакше глядач наздожене
        self.assertEqual(self.start(film[:20], 2_700_000), 80)  # короткі відео вивантажуємо повністю

    def test_heavy_part_ahead(self):
        """Спокійний початок не має обманути: далі відео важче, ніж встигає інтернет."""
        light, heavy = [(4, 300_000)] * 300, [(4, 5_000_000)] * 600
        self.assertEqual(self.start(light, 1_000_000), 92)
        start = self.start(light + heavy, 1_000_000)
        self.assertGreater(start, 1200)
        self.assertFalse(publish.safe(light + heavy, 100, 1_000_000))


class LocalFiles(Folder):
    def test_find(self):
        copy = "upload:" + "0a" * 8
        good = {"/home/я/Мій фільм.mkv": "/home/я/Мій фільм.mkv", " '/a/b.mp4'\n": "/a/b.mp4", "/a/../b c.mp4": "/b c.mp4",
                "file:///a/%D1%8F%20%231.mp4": "/a/я #1.mp4", "file://localhost/a.mp4": "/a.mp4",
                "~/a.mp4": str(Path.home() / "a.mp4")}
        for raw, path in good.items():
            self.assertEqual(files.find(raw), Path(path).as_uri(), raw)
        self.assertEqual(files.find(copy), copy)
        for raw in ("https://a.b/c", "a.b/c", "a.mp4", "", None, 5, "upload:../x", "upload:0"):
            self.assertIsNone(files.find(raw), raw)

    def test_names(self):
        for name, end in {"a.MKV": ".mkv", "a.b.mp4": ".mp4", "без розширення": "", "a.m'p:4": ".mp4", ".mp4": ""}.items():
            self.assertEqual(files.suffix(name), end)
        broken = {"artist": "Îêåàí Åëüçè", "title": " Îá³éìè "}
        self.assertEqual(files._song(broken), "Океан Ельзи - Обійми")
        self.assertEqual(files._song({"title": "Déjà vu", "artist": "Beyoncé"}), "Beyoncé - Déjà vu")
        self.assertEqual(files._song({"title": "Лише назва"}), "Лише назва")
        self.assertEqual(files._song({"artist": "Лише виконавець"}), "")
        sound = {"codec_name": "ac3", "codec_type": "audio", "channel_layout": "5.1(side)", "tags": {}, "disposition": {}}
        self.assertEqual(files._track(sound, 2), {"lang": "", "name": "Доріжка 2", "note": "ac3 5.1"})

    def test_fingerprint(self):
        a, b, c = (self.dir / name for name in "abc")
        data = bytearray(5 * files.CHUNK)
        a.write_bytes(data)
        b.write_bytes(data)
        data[-1] = 1
        c.write_bytes(data)
        self.assertEqual(files.fingerprint(a), files.fingerprint(b))
        self.assertNotEqual(files.fingerprint(a), files.fingerprint(c))

    def receive(self, store, url, data, size=None):
        store.receive(url.split(":")[1], BytesIO(data), len(data) if size is None else size)

    def test_copies(self):
        store = files.Files(self.dir)
        url = store.announce("Кіно.MP4", 3)
        with self.assertRaisesRegex(UserError, "вже не має"):
            store.locate(url)
        self.receive(store, url, b"abc")
        path, name = store.locate(url)
        self.assertEqual((path.name, path.read_bytes(), name), ("file.mp4", b"abc", "Кіно.MP4"))
        store.drop(url)
        store.drop(url)
        store.drop("https://a.b/c")
        store.drop(None)
        self.assertEqual(list(self.dir.iterdir()), [])
        for name, size in ((None, 5), ("a", "5"), ("a", None), ("a", 0), ("a", -1)):
            with self.assertRaises(UserError):
                store.announce(name, size)

    def test_interrupted_copy(self):
        store = files.Files(self.dir)
        with self.assertRaises(ConnectionError):
            self.receive(store, store.announce("a", 5), b"abc", 5)
        with self.assertRaisesRegex(UserError, "ще раз"):
            self.receive(store, "upload:" + "0" * 16, b"abc")
        self.assertEqual(list(self.dir.iterdir()), [])

    def test_disk_gets_full(self):
        store, stream = files.Files(self.dir), BytesIO(b"abc")
        url = store.announce("a", 3)
        full = mock.mock_open()
        full.return_value.write.side_effect = OSError(28, "No space left on device")
        with mock.patch("builtins.open", full), self.assertRaisesRegex(UserError, "закінчилося місце"):
            store.receive(url.split(":")[1], stream, 3)
        self.assertEqual((stream.read(), list(self.dir.iterdir())), (b"", []))  # сторінка отримає пояснення
        with mock.patch.object(files.shutil, "disk_usage", return_value=types.SimpleNamespace(free=10**9)):
            with self.assertRaisesRegex(UserError, "вільно лише 0.9 ГБ, а потрібно близько 1.4 ГБ"):
                store.announce("a", 10**9)


class Links(unittest.TestCase):
    def test_find_url(self):
        good = {
            " https://youtu.be/abc ": "https://youtu.be/abc",
            "youtube.com/watch?v=1": "https://youtube.com/watch?v=1",
            "Крута пісня https://youtu.be/abc?si=x.": "https://youtu.be/abc?si=x",
            "http://127.0.0.1:9/a.mp4": "http://127.0.0.1:9/a.mp4",
        }
        for raw, url in good.items():
            self.assertEqual(sites.find_url(raw), url)

    def test_bad_links(self):
        for raw in ("", "   ", None, 5, ["x"], "file:///etc/passwd", "просто текст", "http://[", "ftp://a.b/c"):
            with self.assertRaises(UserError, msg=repr(raw)):
                sites.find_url(raw)

    def test_same_video_has_one_key(self):
        info = {"extractor_key": "Youtube", "id": "abc"}
        self.assertEqual(sites.source_key(info, "https://youtu.be/abc?si=1"),
                         sites.source_key(info, "https://www.youtube.com/watch?v=abc"))
        page = {"extractor_key": "Generic", "id": "video"}
        self.assertNotEqual(sites.source_key(page, "https://a.com/video.mp4"),
                            sites.source_key(page, "https://b.com/video.mp4"))


class Errors(unittest.TestCase):
    def test_known_errors(self):
        cases = {
            "ERROR: [youtube] x: Sign in to confirm you’re not a bot. Use --cookies": ("не бот", "login"),
            "ERROR: [youtube] x: Sign in to confirm your age. This video may be": ("віку", "login"),
            "ERROR: [youtube] x: The uploader has not made this video available in your country": ("країні", ""),
            "ERROR: [DRM] The requested site is known to use DRM protection.": ("DRM", "final"),
            "ERROR: Unable to download video subtitles for 'uk': HTTP Error 429: Too Many": ("субтитри", ""),
            "ERROR: [generic] Unable to download webpage: HTTP Error 404: Not Found": ("404", "final"),
            "ERROR: \n[download] Got error: HTTP Error 502: Bad Gateway. Giving up after 10 retries": ("збій", ""),
        }
        for stderr, (part, kind) in cases.items():
            text, got = sites.explain(stderr)
            self.assertIn(part, text)
            self.assertEqual(got, kind, stderr)

    def test_cookie_hint(self):
        self.assertIn("Може допомогти", sites.explain("ERROR: login required")[0])
        self.assertIn("не допомогли", sites.explain("ERROR: login required", signed=True)[0])

    def test_unknown_error_is_shown(self):
        self.assertEqual(sites.explain("шум\nERROR: \n[download] щось нове\n")[0],
                         "Не вдалося отримати відео. [download] щось нове")


def fmt(ident, w=None, h=None, vcodec="none", acodec="none", **more):
    return {"format_id": ident, "width": w, "height": h, "vcodec": vcodec, "acodec": acodec, **more}


# Порядок як у yt-dlp: від гіршого до кращого.
YOUTUBE = {"extractor_key": "Youtube", "id": "abc", "title": "Відео", "language": "en", "formats": [
    fmt("sb0", 320, 180),
    fmt("139", acodec="mp4a.40.5"), fmt("140", acodec="mp4a.40.2"), fmt("251", acodec="opus"),
    fmt("18", 640, 360, "avc1.42", "mp4a.40.2"), fmt("136", 1280, 720, "avc1.4d"), fmt("247", 1280, 720, "vp9"),
    fmt("137", 1920, 1080, "avc1.64"), fmt("248", 1920, 1080, "vp9"), fmt("313", 3840, 2160, "vp9")]}


class Formats(unittest.TestCase):
    def pick(self, info, top):
        return tuple(f and f["format_id"] for f in sites.pick_formats(info, top))

    def test_prefers_formats_vrchat_plays_as_is(self):
        self.assertEqual(self.pick(YOUTUBE, 1080), ("137", "140"))
        self.assertEqual(self.pick(YOUTUBE, 720), ("136", "140"))

    def test_ready_file_with_sound(self):
        self.assertEqual(self.pick(YOUTUBE, 360), ("18", None))

    def test_wide_video_counts_by_width(self):
        info = {"formats": [fmt("hd", 1920, 800, "avc1"), fmt("2k", 2560, 1066, "avc1"), fmt("a", acodec="opus")]}
        self.assertEqual(self.pick(info, 1080), ("hd", "a"))

    def test_only_higher_quality(self):
        info = {"formats": [fmt("4k", 3840, 2160, "vp9"), fmt("8k", 7680, 4320, "vp9"), fmt("a", acodec="opus")]}
        self.assertEqual(self.pick(info, 1080), ("4k", "a"))

    def test_codecs_are_unknown(self):
        """Плеєр Ashdi не називає кодеків, але якість відома."""
        info = {"formats": [fmt("hls-714", 854, 480, None, None), fmt("hls-2128", 1920, 1080, None, None)]}
        self.assertEqual(self.pick(info, 720), ("hls-714", None))
        self.assertEqual(sites.summary(info)["max"], 1080)

    def test_music_and_unknown(self):
        self.assertEqual(self.pick({"formats": [fmt("mp3", acodec="mp3"), fmt("aac", acodec="mp4a"),
                                                fmt("opus", acodec="opus")]}, 720), (None, "aac"))
        self.assertEqual(self.pick({"formats": [fmt("0", vcodec=None, acodec=None)]}, 720), (None, None))
        self.assertEqual(self.pick({"format_id": "0", "url": "x"}, 720), (None, None))

    def test_drm_is_skipped(self):
        info = {"formats": [fmt("ok", 640, 360, "avc1", "mp4a"), fmt("drm", 1920, 1080, "avc1", has_drm=True)]}
        self.assertEqual(self.pick(info, 1080), ("ok", None))

    def test_summary(self):
        info = YOUTUBE | {
            "subtitles": {"en": [{"name": "English"}], "uk": [{"name": "Ukrainian"}], "live_chat": [{}]},
            "automatic_captions": {"en-orig": [{}], "en": [{}], "uk": [{}], "fr": [{}]}}
        s = sites.summary(info)
        self.assertEqual((s["max"], s["audio_only"]), (2160, False))
        self.assertEqual([x["key"] for x in s["subtitles"]], ["s:uk", "s:en", "a:uk", "a:en-orig"])
        self.assertTrue(sites.summary({"formats": [fmt("a", acodec="mp3")]})["audio_only"])
        self.assertEqual(sites.summary({"extractor_key": "HTML5MediaEmbed", "title": "Фільм (1)"})["title"], "Фільм")

    def test_channel_page_leads_to_first_video(self):
        nested = {"_type": "playlist", "entries": [None, {"_type": "playlist", "entries": [YOUTUBE]}]}
        self.assertEqual(sites._first_video(nested)["id"], "abc")
        with self.assertRaises(UserError):
            sites._first_video({"_type": "playlist", "entries": []})
        with self.assertRaisesRegex(UserError, "ефір"):
            sites._first_video({"is_live": True})


class Subtitles(Folder):
    def test_automatic_lines_do_not_repeat(self):
        srt = sites.json3_to_srt({"events": [
            {"tStartMs": 0, "dDurationMs": 4000, "segs": [{"utf8": "раз"}]},
            {"tStartMs": 2000, "aAppend": 1, "segs": [{"utf8": "\n"}]},
            {"tStartMs": 2500, "dDurationMs": 3000, "segs": [{"utf8": "два "}, {"utf8": "три\n\nчотири"}]},
            {"tStartMs": 3661001, "dDurationMs": 1000, "segs": [{"utf8": "a"}]},
            {"tStartMs": 3661001, "dDurationMs": 1000, "segs": [{"utf8": "b"}]}]})
        self.assertEqual(srt, "1\n00:00:00,000 --> 00:00:02,500\nраз\n\n"
                              "2\n00:00:02,500 --> 00:00:05,500\nдва три\nчотири\n\n"
                              "3\n01:01:01,001 --> 01:01:02,001\na\nb\n")

    def test_old_encodings(self):
        for encoding in ("utf-8", "utf-8-sig", "cp1251", "utf-16"):
            (self.dir / "subs.uk.srt").write_bytes("1\n00:00:00,000 --> 00:00:01,000\nПривіт\n".encode(encoding))
            self.assertIn("Привіт", sites.prepare_subs(self.dir).read_text(encoding="utf-8"), encoding)

    def test_unreadable(self):
        self.assertIsNone(sites.prepare_subs(self.dir))
        (self.dir / "subs.uk.ttml").write_text("<tt/>")
        self.assertIsNone(sites.prepare_subs(self.dir))


FUTURE = str(int(time.time()) + 9999)
NETSCAPE = ("\ufeff# Netscape HTTP Cookie File\r\n\r\n"
            f"#HttpOnly_.youtube.com\tTRUE\t/\tTRUE\t{FUTURE}\tSID\tтаємниця\r\n"
            f"www.youtube.com\tTRUE\t/\tFALSE\t0\tPREF\t\r\n"      # хибна позначка TRUE
            f".example.com.ua\tTRUE\t/\tFALSE\t100\told\r\n"       # прострочена, без порожнього значення
            "сміття без табуляції\r\n")


class CookieFiles(Folder):
    def test_netscape(self):
        rows = sites.parse_cookies(NETSCAPE)
        self.assertEqual([(r[0], r[1], r[5]) for r in rows], [
            (".youtube.com", "TRUE", "SID"), ("www.youtube.com", "FALSE", "PREF"), (".example.com.ua", "TRUE", "old")])

    def test_json_from_extensions(self):
        rows = sites.parse_cookies(json.dumps([
            {"domain": "x.com", "hostOnly": False, "name": "a", "value": "1", "expirationDate": 1893456000.5, "secure": True},
            {"domain": "x.com", "hostOnly": True, "name": "b", "value": "2"}, {"name": "без домену"}, 7]))
        self.assertEqual(rows, [[".x.com", "TRUE", "/", "TRUE", "1893456000", "a", "1"],
                                ["x.com", "FALSE", "/", "FALSE", "0", "b", "2"]])
        self.assertEqual(sites.parse_cookies('{"cookies": [{"domain": "a.b", "name": "n", "expires": -1}]}')[0][4], "0")

    def test_not_cookies(self):
        for text in ("", "привіт", "[1", "[]", "{}", "a\tb\tc", None, 5,
                     json.dumps([{"domain": "a.b", "name": "n", "value": "x\ty"}])):
            with self.assertRaises(UserError, msg=repr(text)):
                sites.parse_cookies(text)

    def test_site_names(self):
        for domain, site in {".www.youtube.com": "youtube.com", "shop.example.com.ua": "example.com.ua",
                             "www.ok.ru": "ok.ru", "bbc.co.uk": "bbc.co.uk", "localhost": "localhost", "192.168.0.7": "192.168.0.7"}.items():
            self.assertEqual(sites.site_of(domain), site)

    def test_store(self):
        jar = sites.Cookies(self.dir)
        self.assertEqual((jar.sites(), jar.lend(self.dir)), ([], []))
        self.assertEqual(jar.add(NETSCAPE), ["example.com.ua", "youtube.com"])
        self.assertEqual(jar.sites(), [{"site": "example.com.ua", "expired": True}, {"site": "youtube.com", "expired": True}])
        self.assertEqual(stat.S_IMODE(jar.path.stat().st_mode), 0o600)
        # Новий файл для сайту замінює його старі cookies і не чіпає інших.
        jar.add(f".youtube.com\tTRUE\t/\tTRUE\t{FUTURE}\tSID\tнова")
        self.assertEqual([r[6] for r in jar.rows], ["", "нова"])
        again = sites.Cookies(self.dir)  # після перезапуску
        self.assertEqual(again.rows, jar.rows)
        with self.assertRaises(UserError):
            again.add("не те")
        self.assertEqual(again.rows, jar.rows)
        again.remove("youtube.com")
        again.remove("example.com.ua")
        self.assertFalse(again.path.exists())

    def test_youtube_login_is_gone(self):
        """Після оновлення сесії у файлі лишаються ключі, але без LOGIN_INFO це вже не вхід."""
        jar = sites.Cookies(self.dir)
        key, login = (f".youtube.com\tTRUE\t/\tTRUE\t{FUTURE}\t{name}\tx\n" for name in ("__Secure-3PSID", "LOGIN_INFO"))
        for text, expired in ((key, True), (key + login, False), (key + login.replace(str(FUTURE), "1"), True)):
            jar.add(text)
            self.assertEqual(jar.sites(), [{"site": "youtube.com", "expired": expired}])

    def test_yt_dlp_reads_the_copy(self):
        from yt_dlp.cookies import YoutubeDLCookieJar
        jar = sites.Cookies(self.dir)
        jar.add(NETSCAPE)
        work = self.dir / "work"
        work.mkdir()
        option, copy = jar.lend(work)
        self.assertEqual((option, stat.S_IMODE(Path(copy).stat().st_mode)), ("--cookies", 0o600))
        loaded = YoutubeDLCookieJar(copy)
        loaded.load()
        self.assertEqual({c.name for c in loaded}, {"SID", "PREF", "old"})

    def test_always_is_remembered(self):
        jar = sites.Cookies(self.dir)
        self.assertFalse(jar.always)
        jar.set_always(True)
        self.assertTrue(sites.Cookies(self.dir).always)
        jar.set_always(False)
        self.assertFalse(jar.always)


class Progress(Folder):
    def test_time_left(self):
        """ffmpeg пише швидкість то з пробілом, то зі степенем."""
        lib = library.Library(self.dir)
        self.addCleanup(lib.close)
        job, shown = library.Job({}, None, False), []

        def run(job, cmd, on_line, cwd):
            for line in ("out_time_us=N/A", "speed=N/A", "out_time_us=1000000000", "speed=12.5x", "speed= 400x",
                         "speed=1.5e+03x"):
                on_line(line)
                shown.append((job.item.get("progress"), job.item.get("eta")))
        lib._run = run
        lib._ffmpeg(job, self.dir, [], 4000)
        self.assertEqual(shown, [(None, None), (0, None), (0, None), (25, 240), (25, 7), (25, 2)])


class Playlists(Folder):
    def rendition(self, name, lengths, size=1000):
        folder = self.dir / name
        folder.mkdir()
        lines = ["#EXTM3U"]
        for i, t in enumerate(lengths):
            (folder / f"s{i}.ts").write_bytes(b"x" * size)
            lines += [f"#EXTINF:{t:.6f},", f"s{i}.ts"]
        (folder / "index.m3u8").write_text("\n".join(lines))
        return folder

    def test_alignment(self):
        a, b = self.rendition("1080", [4, 5, 2]), self.rendition("720", [4.03, 4.97, 2])
        self.assertTrue(media.aligned(a, b))
        self.assertFalse(media.aligned(a, self.rendition("480", [4, 7])))
        self.assertFalse(media.aligned(a, self.rendition("360", [4, 4, 3])))

    def test_cut_points(self):
        points = media.cut_points(self.rendition("1080", [4, 5, 2]), 0.08)
        self.assertEqual([round(p, 3) for p in points], [4.076, 9.076])
        self.assertEqual(media.cut_points(self.rendition("720", [3]), 0), [])

    def test_bitrate_ignores_short_tail(self):
        self.rendition("1080", [4, 2, 0.1], size=500000)
        r = media.measure(self.dir, 1080, 1920, 1080)
        self.assertEqual(r["peak"], 2000000)
        self.assertEqual(r["average"], int(12000000 / 6.1))
        media.write_master(self.dir, [r])
        text = (self.dir / "master.m3u8").read_text()
        self.assertIn("BANDWIDTH=2000000,", text)
        self.assertTrue(text.endswith("RESOLUTION=1920x1080\n1080/index.m3u8\n"))


class FakeJob:
    cancelled = False


class Queue(unittest.TestCase):
    def test_order_and_cancel(self):
        slots, order, jobs, threads = library.Slots(1), [], [FakeJob() for _ in range(4)], []

        def work(i):
            try:
                with slots.take(jobs[i]):
                    order.append(i)
            except Cancelled:
                order.append(f"скасовано {i}")
        with slots.take(FakeJob()):
            self.assertTrue(slots.busy())
            for i in range(4):
                threads.append(threading.Thread(target=work, args=(i,)))
                threads[-1].start()
                while len(slots.line) <= i:
                    time.sleep(0.001)
            jobs[2].cancelled = True
            slots.wake()
            threads[2].join(2)
            self.assertEqual(order, ["скасовано 2"])  # не чекає своєї черги
        for t in threads:
            t.join(2)
        self.assertEqual(order, ["скасовано 2", 0, 1, 3])
        self.assertFalse(slots.busy())

    def test_slot_returns_after_error(self):
        slots = library.Slots(1)
        with self.assertRaises(ZeroDivisionError), slots.take(FakeJob()):
            1 / 0
        self.assertFalse(slots.busy())


class Storage(Folder):
    def put(self, lib, n, used, size=100):
        ident = f"{n:016x}"
        folder = lib.dir / ident
        folder.mkdir()
        (folder / "master.m3u8").touch()
        item = dict.fromkeys(library.SAVED) | {"id": ident, "key": str(n), "created": n, "bytes": size, "title": str(n)}
        (folder / "meta.json").write_text(json.dumps(item))
        lib.items[ident] = item | {"state": "ready", "used": used}
        return ident

    def test_removes_least_recently_watched(self):
        lib = library.Library(self.dir)
        self.addCleanup(lib.close)
        now = time.time()
        old, watched, fresh = (self.put(lib, n, now - age) for n, age in ((1, 9000), (2, 100000), (3, 10)))
        lib.touch(watched)  # давнє відео зараз дивляться
        lib.limit = 200
        lib.make_room()
        self.assertEqual(set(lib.items), {watched, fresh})
        self.assertFalse((lib.dir / old).exists())
        lib.limit = 0
        lib.make_room()  # щойно переглянуте лишається навіть понад ліміт
        self.assertEqual(set(lib.items), {watched, fresh})

    def test_survives_restart(self):
        lib = library.Library(self.dir)
        ident = self.put(lib, 1, 5)
        lib.touch(ident)
        (lib.dir / f"{2:016x}").mkdir()
        (lib.dir / f"{2:016x}" / "meta.json").write_text("{пошкоджено")
        (lib.tmp / "чужий файл").touch()
        lib.close()
        for unfinished in (f"{3:016x}", "probe-x", "copy-x"):
            (lib.tmp / unfinished).mkdir()
        lib = library.Library(self.dir)
        self.addCleanup(lib.close)
        self.assertEqual(list(lib.items), [ident])
        self.assertAlmostEqual(lib.items[ident]["used"], time.time(), delta=5)
        self.assertEqual([p.name for p in lib.tmp.iterdir()], ["чужий файл"])

    def test_second_copy_refuses(self):
        lib = library.Library(self.dir)
        with self.assertRaisesRegex(UserError, "вже запущена"):
            library.Library(self.dir)
        lib.close()
        library.Library(self.dir).close()


if __name__ == "__main__":
    unittest.main()
