"""Вебсторінка у справжньому браузері. Потрібен Playwright, без нього ці тести пропускаються."""
import base64
import json
import os
import re
import shutil
import sys
import tempfile
import unittest
from pathlib import Path

sys.path[:0] = [str(Path(__file__).resolve().parent), str(Path(__file__).resolve().parent.parent)]
try:
    from playwright.sync_api import expect, sync_playwright
except ImportError:
    raise unittest.SkipTest("немає Playwright")
import fake_site
from app import App, FriendsServer

COOKIES = "# Netscape HTTP Cookie File\n127.0.0.1\tFALSE\t/\tFALSE\t0\tsession\tok\n"
SHOTS = os.environ.get("SHOTS")  # тека для знімків екрана


class Page(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        files = tempfile.TemporaryDirectory()
        cls.addClassCleanup(files.cleanup)
        cls.files = Path(files.name)
        fake_site.make_media(cls.files)
        cls.site = fake_site.Site(files.name)
        cls.addClassCleanup(cls.site.close)
        os.environ["MIKAI_API"] = cls.site.url + "/api"
        play = sync_playwright().start()
        cls.addClassCleanup(play.stop)
        cls.browser = play.chromium.launch(executable_path=shutil.which("google-chrome") or shutil.which("chromium"))
        cls.addClassCleanup(cls.browser.close)

    def setUp(self):
        data = tempfile.TemporaryDirectory()
        self.addCleanup(data.cleanup)
        self.app = App(data.name)
        self.addCleanup(self.app.stop)
        context = self.browser.new_context(viewport={"width": 1000, "height": 1000}, color_scheme="dark", locale="uk",
                                           permissions=["clipboard-read", "clipboard-write"])
        self.addCleanup(context.close)
        self.problems = []
        self.page = context.new_page()
        self.page.set_default_timeout(15000)
        self.page.on("pageerror", lambda e: self.problems.append(str(e)))
        # Відповідь 400 з поясненням браузер теж пише в консоль, це не збій сторінки.
        self.page.on("console", lambda m: m.type == "error" and "400" not in m.text and self.problems.append(m.text))
        self.page.goto(f"http://localhost:{self.app.port}")
        self.cards = self.page.locator("#list > li")

    def tearDown(self):
        self.assertEqual(self.problems, [])

    def shot(self, name):
        if SHOTS:
            self.page.screenshot(path=f"{SHOTS}/{name}.png", full_page=True)

    def button(self, name):
        return self.page.get_by_role("button", name=name, exact=True)

    def test_from_link_to_player(self):
        page = self.page
        page.get_by_label("720p").check()
        page.fill("#url", self.site.url + "/film.html")
        expect(page.locator("#title")).to_have_text("Фільм")
        expect(page.locator("#about")).to_have_text(self.site.url.removeprefix("http://"))
        self.assertEqual(page.locator("#subs option").all_inner_texts(), ["Без субтитрів", "Українська"])
        self.shot("form")
        self.button("Підготувати посилання").click()
        expect(self.cards).to_have_count(1)
        expect(self.button("Скопіювати")).to_be_visible(timeout=40000)
        expect(page.locator("#message")).to_have_text("Готово. Посилання нижче.")
        self.button("Скопіювати").click()
        expect(self.button("Скопійовано")).to_be_visible()
        copied = page.evaluate("navigator.clipboard.readText()")
        self.assertRegex(copied, rf"^http://127\.0\.0\.1:{self.app.port}/v/[0-9a-f]{{16}}/master\.m3u8$")
        page.get_by_label("Якість у посиланні").select_option(label="720p")
        self.assertTrue(page.get_by_label("Посилання для VRChat").input_value().endswith("/720/index.m3u8"))
        self.button("Переглянути").click()
        page.wait_for_function("document.querySelector('video').currentTime > 0.5")
        self.shot("player")
        self.button("Закрити").click()
        self.shot("ready")

        # Повторне посилання не створює другої картки.
        self.button("Підготувати посилання").click()
        expect(page.locator("#message")).to_contain_text("вже готове")
        expect(self.cards).to_have_count(1)

        self.button("Видалити").click()
        expect(self.cards).to_have_count(1)
        self.button("Точно видалити?").click()
        expect(self.cards).to_have_count(0)

    @unittest.skipUnless(shutil.which("rsync"), "немає rsync")
    def test_link_for_friends(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        friends = FriendsServer(Path(folder.name))
        friends.connect(folder.name)
        friends.down.touch()
        app = App(folder.name, path=friends.bin)
        self.addCleanup(app.stop)
        page, link = self.page, self.page.get_by_label("Посилання для VRChat")
        page.goto(f"http://localhost:{app.port}")
        page.get_by_label("720p").check()
        page.fill("#url", self.site.url + "/clip.mp4")
        self.button("Підготувати посилання").click()
        expect(link).to_have_value(re.compile(r"^http://127\.0\.0\.1:"))
        expect(self.cards).to_contain_text("посилання працює лише на цьому ПК")
        self.shot("friends-waiting")
        friends.down.unlink()
        expect(link).to_have_value(re.compile(r"^https://friends\.test/v/[0-9a-f]{16}/master\.m3u8$"), timeout=40000)
        expect(self.cards).to_contain_text("Працює для друзів через інтернет.")
        self.button("Переглянути").click()  # перегляд іде з цього ПК
        page.wait_for_function("document.querySelector('video').currentTime > 0.2")
        self.button("Закрити").click()
        self.shot("friends")

        def early(route):  # довге відео, з якого на сервері поки лише початок
            data = route.fetch().json()
            data["items"][0] |= {"online": False, "friends": [1080], "upload": 43}
            route.fulfill(json=data)
        page.route("**/api/library", early)
        expect(self.cards).to_contain_text("Друзі вже можуть дивитися. Решту вивантажую: 43%.")
        expect(link).to_have_value(re.compile(r"^https://friends\.test/v/[0-9a-f]{16}/1080/index\.m3u8$"))
        expect(page.get_by_label("Якість у посиланні")).to_have_count(0)  # інших якостей там ще немає
        self.shot("friends-early")

    def test_file_from_pc(self):
        page, choose = self.page, lambda *files: self.page.set_input_files("#file", files)
        with page.expect_file_chooser() as chooser:
            self.button("Вибрати файл").click()
        self.assertTrue(chooser.value.is_multiple())
        chooser.value.set_files(self.files / "film.mkv")
        expect(page.locator("#title")).to_have_text("film")
        expect(page.locator("#url")).to_have_value("film.mkv")
        expect(page.locator("#about")).to_have_text("файл з ПК · 0:10 · до 1080p")
        self.assertEqual(page.locator("#track option").all_inner_texts(), ["Англійська · aac mono", "Українська · aac mono"])
        self.assertEqual(page.locator("#subs option").all_inner_texts(), ["Без субтитрів", "Українська · Повні"])
        page.get_by_label("Звукова доріжка").select_option(label="Українська · aac mono")
        self.shot("file")
        with page.expect_file_chooser() as chooser:
            self.button("Свій файл").click()
        self.assertFalse(chooser.value.is_multiple())
        chooser.value.set_files({"name": "Переклад.srt", "mimeType": "", "buffer": "1\n0:0:0,1 --> 0:0:9,0\nПривіт\n".encode()})
        expect(page.locator("#subs option:checked")).to_have_text("Переклад.srt")
        self.button("Підготувати посилання").click()
        expect(self.cards).to_have_count(1)
        expect(page.locator("#url")).to_have_value("")  # форма вільна для наступного файлу
        expect(page.locator("#found")).to_be_hidden()
        expect(self.button("Скопіювати")).to_be_visible(timeout=40000)
        expect(self.cards).to_contain_text("із субтитрами")
        self.shot("file-ready")

        choose(self.files / "film.mkv")  # мову звуку програма запам'ятала
        expect(page.locator("#track option:checked")).to_have_text("Українська · aac mono")
        page.fill("#url", str(self.files / "tagged.mp3"))  # шлях до файлу
        expect(page.locator("#title")).to_have_text("Океан Ельзи - Обійми")
        expect(page.locator("#sound")).to_be_hidden()
        expect(self.button("Свій файл")).to_be_disabled()
        self.shot("song")
        choose({"name": "нотатки.txt", "mimeType": "text/plain", "buffer": b"abc"})
        expect(page.locator("#message")).to_have_text("Файл пошкоджений, або це не відео й не музика.")
        choose({"name": "порожній.mp4", "mimeType": "", "buffer": b""})
        expect(page.locator("#message")).to_have_text("Файл «порожній.mp4» порожній.")

    def test_drop_several_files(self):
        page = self.page
        drop = """([files, kind]) => {
            const data = new DataTransfer();
            for (const [name, text] of files)
                data.items.add(new File([Uint8Array.from(atob(text), c => c.charCodeAt())], name));
            document.body.dispatchEvent(new DragEvent(kind, { dataTransfer: data, bubbles: true, cancelable: true }));
        }"""
        read = lambda name: base64.b64encode((self.files / name).read_bytes()).decode()
        page.get_by_label("360p").check()
        page.get_by_label("1080p").uncheck()
        files = [["Кіно.webm", read("vertical.webm")], ["Кіно.uk.vtt", read("subs.vtt")], ["song.mp3", read("song.mp3")],
                 ["список.txt", "YWJj"]]
        page.evaluate(drop, [files, "dragover"])
        expect(page.locator("body")).to_have_class("drop")
        self.shot("drop")
        page.evaluate(drop, [files, "drop"])
        expect(page.locator("body")).not_to_have_class("drop")
        expect(page.locator("#message")).to_have_text(
            "Не вдалося додати: список.txt. Файл пошкоджений, або це не відео й не музика.")
        expect(self.cards.locator(".link input")).to_have_count(2)
        expect(self.cards.last).to_contain_text("із субтитрами")
        page.evaluate(drop, [files[1:2], "drop"])
        expect(page.locator("#message")).to_have_text("Спершу додайте відео, а потім субтитри до нього.")
        page.get_by_label("Починати одразу після вставлення").check()
        page.evaluate(drop, [files[:2], "drop"])  # одне відео разом із субтитрами
        expect(page.locator("#message")).to_have_text("Це посилання вже готове, воно нижче.")
        expect(self.cards).to_have_count(2)

    def test_changing_mind_stops_file(self):
        page, held = self.page, []
        page.route(re.compile("/api/files/[0-9a-f]{16}$"), held.append)
        page.set_input_files("#file", self.files / "film.mkv")
        expect(page.locator("#message")).to_have_text("Читаю файл…")
        while not held:
            page.wait_for_timeout(20)
        self.assertEqual(len(self.app.leftovers()), 1)
        with page.expect_event("requestfailed"):
            page.fill("#url", self.site.url + "/film.html")
        expect(page.locator("#title")).to_have_text("Фільм")
        expect(page.locator("#message")).to_be_empty()
        self.assertEqual(self.app.leftovers(), [])

    def test_click_while_link_is_being_checked(self):
        self.page.fill("#url", self.site.url + "/clip.mp4")
        self.page.locator("#url").press("Enter")  # не чекаючи перевірки
        expect(self.cards).to_have_count(1)
        expect(self.button("Скопіювати")).to_be_visible()

    def test_choice_is_remembered(self):
        page = self.page
        page.get_by_label("480p").check()
        page.fill("#url", self.site.url + "/vertical.webm")  # лише 360p
        expect(page.locator("#title")).to_have_text("vertical")
        page.fill("#url", self.site.url + "/film.html")
        expect(page.locator("#title")).to_have_text("Фільм")
        page.locator("#subs").select_option(label="Українська")
        page.fill("#url", self.site.url + "/other.html")
        expect(page.locator("#title")).to_have_text("Інший фільм")
        checked = "[...document.querySelectorAll('#qualities input:checked')].map(b => b.value)"
        self.assertEqual(page.evaluate(checked), ["1080", "480"])
        self.assertEqual(page.locator("#subs").input_value(), "s:uk")
        page.reload()
        self.assertEqual(page.evaluate(checked), ["1080", "480"])

    def test_anime(self):
        page = self.page
        page.fill("#url", "https://mikai.me/anime/377-myslyvets-kh-myslyvets")
        expect(page.locator("#name")).to_have_text("Мисливець х Мисливець")
        expect(page.locator("#credit")).to_have_text("Серії: Mikai · Офіційно: Netflix")
        expect(page.locator("#message")).to_have_text("Виберіть серію.")
        self.assertEqual(page.locator("#voice option").all_text_contents(),
                         ["FanVoxUA · 148 серій", "Amanogawa · 1 серія", "Субтитри: Netflix · 2 серії"])
        parts = page.locator("#parts label")
        expect(parts).to_have_count(148)
        self.button("Підготувати посилання").click()  # без серії не починає
        expect(self.cards).to_have_count(0)

        page.get_by_role("radio", name="2", exact=True).check()
        expect(page.locator("#title")).to_have_text("Мисливець х Мисливець, серія 2 (FanVoxUA)")
        expect(page.locator("#subs")).to_have_value("")
        self.shot("anime")
        page.set_viewport_size({"width": 360, "height": 800})
        self.assertLessEqual(page.evaluate("document.documentElement.scrollWidth"), 360)
        self.shot("anime-narrow")
        page.set_viewport_size({"width": 1000, "height": 1000})
        self.button("Підготувати посилання").click()
        expect(self.cards.locator(".link input")).to_have_count(1)
        expect(page.locator("#parts .done")).to_have_text("2")
        self.button("Наступна серія").click()
        expect(self.cards).to_have_count(2)
        expect(self.cards.first).to_contain_text("серія 4 (FanVoxUA)")
        expect(self.cards.locator(".link input")).to_have_count(2)

        page.select_option("#voice", "1")  # єдина серія вибирається сама
        expect(page.locator("#title")).to_have_text("Мисливець х Мисливець, серія 1 (Amanogawa)")
        page.select_option("#voice", "2")
        expect(page.locator("#found")).to_be_hidden()
        page.get_by_role("radio", name="1", exact=True).check()
        expect(page.locator("#title")).to_have_text("Мисливець х Мисливець, серія 1 (субтитри Netflix)")
        expect(page.locator("#subs")).to_have_value("s:uk")
        page.fill("#url", "https://mikai.me/anime/1")
        expect(page.locator("#message")).to_contain_text("офіційну ліцензію")
        expect(page.locator("#choice")).to_be_hidden()
        page.fill("#url", "https://mikai.me/anime/2")  # фільм: вибирати нема з чого
        expect(page.locator("#title")).to_have_text("Мисливець х Мисливець (FanVoxUA)")
        page.fill("#url", self.site.url + "/clip.mp4")
        expect(page.locator("#title")).to_have_text("clip")
        expect(page.locator("#series")).to_be_hidden()

        page.fill("#url", "https://mikai.me/anime/377")  # продовжує там, де зупинилися
        expect(page.locator("#parts .done")).to_have_count(2)
        self.shot("anime-again")

    def test_cookies(self):
        page, panel = self.page, self.page.locator("#cookies")
        self.assertIsNone(panel.get_attribute("open"))
        page.fill("#url", self.site.url + "/secret.html")
        expect(page.locator("#message")).to_contain_text("Може допомогти файл cookies")
        self.assertIsNotNone(panel.get_attribute("open"))
        page.set_input_files("#cfile", {"name": "photo.txt", "mimeType": "text/plain", "buffer": b"\xff\xd8\xff"})
        expect(page.locator("#cmessage")).to_contain_text("Це не cookies")
        dead = COOKIES.replace("127.0.0.1", ".youtube.com").encode()
        page.set_input_files("#cfile", {"name": "cookies.txt", "mimeType": "text/plain", "buffer": dead})
        expect(page.locator("#cmessage")).to_have_text("Вхід у цих cookies недійсний: youtube.com. Збережіть їх ще раз.")
        expect(page.locator("#csites li")).to_contain_text("youtube.com (вхід недійсний")
        self.shot("cookies-dead")
        self.button("Видалити").click()
        page.set_input_files("#cfile", {"name": "cookies.txt", "mimeType": "text/plain", "buffer": COOKIES.encode()})
        expect(page.locator("#cmessage")).to_have_text("Додано cookies: 127.0.0.1.")
        expect(page.locator("#title")).to_have_text("Лише для своїх")  # посилання перевірилося ще раз саме
        page.get_by_label("Використовувати завжди").check()
        self.shot("cookies")
        page.reload()
        expect(page.locator("#cstate")).to_have_text("Додано: 127.0.0.1")
        page.locator("#cookies summary").click()
        self.assertTrue(page.get_by_label("Використовувати завжди").is_checked())
        self.button("Видалити").click()
        expect(page.locator("#csites li")).to_have_count(0)
        # Так експортує Cookie-Editor: не у файл, а в буфер.
        copied = [{"domain": "127.0.0.1", "hostOnly": True, "httpOnly": True, "name": "session", "path": "/",
                   "sameSite": None, "secure": False, "session": True, "storeId": None, "value": "ok"}]
        page.evaluate("text => navigator.clipboard.writeText(text)", json.dumps(copied, indent=4))
        self.button("Вставити з буфера").click()
        expect(page.locator("#cmessage")).to_have_text(
            "Додано cookies: 127.0.0.1. Вони лишилися в історії буфера, очистьте її.")
        self.shot("cookies-paste")

    def test_errors_and_cancel(self):
        page = self.page
        page.fill("#url", self.site.url + "/nope.mp4")
        expect(page.locator("#message")).to_contain_text("404")
        page.fill("#url", self.site.url + "/slow.mp4")
        expect(page.locator("#title")).to_have_text("slow")
        self.button("Підготувати посилання").click()
        expect(self.cards.locator(".hint")).to_contain_text("Завантажую · ")
        expect(page).to_have_title(re.compile(r"^\d+% · VRC Link$"))
        self.shot("progress")
        self.button("Скасувати").click()
        expect(self.cards).to_have_count(0)
        expect(page.locator("#message")).to_be_empty()
        self.app.stop()
        expect(page.locator("#message")).to_contain_text("Програма не відповідає", timeout=8000)
        self.problems.clear()  # браузер пише в консоль про обірване з'єднання

    def test_retry(self):
        self.page.fill("#url", self.site.url + "/other.html")
        expect(self.page.locator("#title")).to_have_text("Інший фільм")
        self.site.broken.update(["/other.html", "/clip.mp4"])
        self.addCleanup(self.site.broken.clear)
        self.button("Підготувати посилання").click()
        expect(self.cards.locator(".bad")).to_contain_text("На сайті зараз збій")
        self.site.broken.clear()
        self.button("Спробувати ще раз").click()
        expect(self.button("Скопіювати")).to_be_visible()
        expect(self.cards).to_have_count(1)

    def test_narrow_screen(self):
        page = self.page
        page.set_viewport_size({"width": 390, "height": 900})
        page.emulate_media(color_scheme="light")
        page.fill("#url", self.site.url + "/clip.mp4")
        self.button("Підготувати посилання").click()
        expect(self.button("Скопіювати")).to_be_visible()
        page.locator("#cookies summary").click()
        self.assertLessEqual(page.evaluate("document.documentElement.scrollWidth"), 390)
        self.shot("narrow")
        page.set_viewport_size({"width": 360, "height": 900})
        page.fill("#url", str(self.files / "film.mkv"))
        expect(page.locator("#track")).to_be_visible()
        self.assertLessEqual(page.evaluate("document.documentElement.scrollWidth"), 360)
        self.shot("narrow-file")


if __name__ == "__main__":
    unittest.main()
