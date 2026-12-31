"""Бібліотека готових відео та черга підготовки."""
import errno
import fcntl
import hashlib
import json
import os
import re
import secrets
import shutil
import signal
import subprocess
import sys
import threading
import time
from collections import deque
from contextlib import contextmanager

import files
import media
import series
import sites
from errors import Cancelled, UserError

ID_RE = re.compile(r"[0-9a-f]{16}")
SAVED = ("id", "key", "url", "title", "wanted", "sub", "created", "duration", "bytes", "renditions", "cover", "copied")
RECENT = 600           # с: те, що щойно дивилися, не видаляємо
FORGOTTEN = 3600       # с: копію файлу, з якої так нічого й не готували, прибираємо


class Slots:
    """Кілька місць для важкої роботи. Черга чесна, а скасоване завдання виходить із неї одразу."""

    def __init__(self, count):
        self.free, self.line, self.changed = count, [], threading.Condition()

    @contextmanager
    def take(self, job):
        with self.changed:
            self.line.append(job)
            self.changed.wait_for(lambda: job.cancelled or (self.free and self.line[0] is job))
            self.line.remove(job)
            self.changed.notify_all()
            if job.cancelled:
                raise Cancelled
            self.free -= 1
        try:
            yield
        finally:
            with self.changed:
                self.free += 1
                self.changed.notify_all()

    def busy(self):
        return not self.free or bool(self.line)

    def wake(self):
        with self.changed:
            self.changed.notify_all()


class Job:
    """Підготовка одного посилання. item бачить вебсторінка, решта лише для роботи."""

    def __init__(self, item, info, signed):
        self.item, self.info, self.signed = item, info, signed
        self.proc, self.cancelled = None, False


class Library:
    def __init__(self, data, limit_gb=30, downloads=2):
        data.mkdir(parents=True, exist_ok=True)
        self.guard = open(data / ".lock", "w")
        try:
            fcntl.flock(self.guard, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            self.guard.close()
            raise UserError("Програма вже запущена.")
        self.dir, self.tmp = data / "library", data / "tmp"
        self.limit = limit_gb * 1024**3
        self.lock = threading.RLock()
        self.items, self.jobs, self.probes = {}, {}, {}
        self.downloads, self.packs, self.encodes = Slots(downloads), Slots(2), Slots(1)
        self.cookies = sites.Cookies(data)
        self.files = files.Files(self.tmp)
        self.dir.mkdir(exist_ok=True)
        self.tmp.mkdir(exist_ok=True)
        self._sweep()
        for meta in self.dir.glob("*/meta.json"):
            self._load(meta)

    def _load(self, meta):
        try:
            saved = json.loads(meta.read_text(encoding="utf-8"))
            item = {k: saved[k] for k in SAVED}
            used = meta.stat().st_mtime
        except (OSError, ValueError, KeyError, TypeError):
            return
        if item["id"] == meta.parent.name and (meta.parent / "master.m3u8").exists():
            self.items[item["id"]] = item | {"state": "ready", "used": used}

    def close(self):
        with self.lock:
            jobs = list(self.jobs.values())
        for job in jobs:
            self._cancel(job)
        for _ in range(50):  # даємо потокам прибрати за собою
            if not self.jobs:
                break
            time.sleep(0.1)
        self._sweep()
        self.guard.close()

    def _sweep(self):
        """Прибирає недороблене після вимкнення, зокрема тимчасові копії cookies."""
        for old in self.tmp.iterdir():
            if ID_RE.fullmatch(old.name) or old.name.startswith(("probe-", "copy-")):
                shutil.rmtree(old, ignore_errors=True)

    # ---------- дії людини ----------

    def probe(self, url):
        """(відомості, чи потрібні cookies). Десять хвилин пам'ятаємо, щоб не питати сайт двічі."""
        local = self.files.locate(url) if files.is_local(url) else None
        key = url, local and local[0].stat().st_mtime_ns  # файл на диску могли змінити
        now = time.time()
        with self.lock:
            self.probes = {k: v for k, v in self.probes.items() if now - v[0] < 600}
            if key in self.probes:
                return self.probes[key][1:]
        if local:
            try:
                info, signed = files.describe(*local), False
            except UserError:
                self.release(url)
                raise
        else:
            part = series.episode(url)
            info, signed = sites.extract(part["stream"] if part else url, self.cookies, self.tmp)
            info |= part or {}
        with self.lock:
            self.probes[key] = (time.time(), info, signed)
        return info, signed

    def forget_probes(self):
        """Після зміни cookies сайт може відповісти інакше."""
        with self.lock:
            self.probes.clear()

    def expect(self, name, size):
        """Адреса для файлу, який зараз передасть сторінка."""
        url = self.files.announce(name, size)
        timer = threading.Timer(FORGOTTEN, self.release, [url])
        timer.daemon = True
        timer.start()
        return url

    def release(self, *urls):
        """Прибирає копії файлів, які вже не потрібні жодному завданню."""
        with self.lock:
            needed = {x for i in self.items.values() if i["state"] != "ready" for x in (i["url"], i["sub"])}
        for url in urls:
            if url not in needed:
                self.files.drop(url)

    def add(self, url, qualities, sub=None, voice=None):
        wanted = sorted({int(q) for q in qualities} & set(media.RUNGS), reverse=True)
        if not wanted:
            raise UserError("Виберіть хоча б одну якість.")
        info, signed = self.probe(url)
        known = sites.summary(info)
        words = sub
        if sub and known["audio_only"]:
            raise UserError("До музики субтитри не додаються.")
        if files.is_local(sub):
            words = files.fingerprint(self.files.locate(sub)[0])
        elif sub and sub not in {s["key"] for s in known["subtitles"]}:
            raise UserError("У цього відео немає таких субтитрів.")
        if voice and voice not in {v["key"] for v in known["voices"]}:
            raise UserError("У цього відео немає такої звукової доріжки.")
        if known["audio_only"]:
            wanted = [media.COVER_SIZE[1]]
        elif known["max"]:
            wanted = media.pick_rungs(wanted, known["max"])
        source = [sites.source_key(info, url), wanted, words, *([voice] if voice else [])]
        key = hashlib.sha256(json.dumps(source).encode()).hexdigest()
        with self.lock:
            for old in list(self.items.values()):
                if old["key"] == key:
                    if old["state"] != "error" and (old["state"] != "ready" or self._exists(old)):
                        return dict(old)  # це відео вже є або готується
                    del self.items[old["id"]]
            now = time.time()
            item = {"id": secrets.token_hex(8), "key": key, "url": url, "title": known["title"], "wanted": wanted,
                    "sub": sub, "voice": voice, "created": now, "used": now, "duration": known["duration"],
                    "state": "queued", "stage": "У черзі", "progress": None, "eta": None}
            job = Job(item, info, signed)
            self.items[item["id"]] = item
            self.jobs[item["id"]] = job
            shown = dict(item)
        threading.Thread(target=self._work, args=(job,), daemon=True).start()
        return shown

    def next(self, ident):
        """Готує наступну серію так само, як цю."""
        with self.lock:
            item = dict(self.items.get(ident) or {})
        if not series.is_episode(item.get("url", "")):
            raise UserError("Наступної серії немає.")
        url = series.following(item["url"])
        known, sub = sites.summary(self.probe(url)[0]), item["sub"]
        if sub and sub not in {s["key"] for s in known["subtitles"]}:
            sub = known["preset"] or None
        return self.add(url, item["wanted"], sub)

    def remove(self, ident):
        with self.lock:
            item = self.items.pop(ident, None)
            if item is None:
                return
            job = self.jobs.get(ident)
        if job:
            self._cancel(job)
        shutil.rmtree(self.dir / ident, ignore_errors=True)
        self.release(item["url"], item["sub"])

    def listing(self):
        with self.lock:
            return [i | {"episode": series.is_episode(i["url"])}
                    for i in sorted(self.items.values(), key=lambda i: -i["created"])]

    def touch(self, ident):
        """Запам'ятовує останній перегляд. На диск пише не частіше ніж раз на хвилину."""
        now = time.time()
        with self.lock:
            item = self.items.get(ident)
            if not item or now - item["used"] < 60:
                return
            item["used"] = now
        try:
            os.utime(self.dir / ident / "meta.json", (now, now))
        except OSError:
            pass

    def make_room(self, keep=None):
        """Коли ліміт перевищено, видаляє те, що найдовше не дивилися."""
        with self.lock:
            ready = sorted((i for i in self.items.values() if i["state"] == "ready"), key=lambda i: i["used"])
            total = sum(i["bytes"] for i in ready)
        for i in ready:
            if total <= self.limit:
                break
            if i["id"] != keep and time.time() - i["used"] > RECENT:
                total -= i["bytes"]
                self.remove(i["id"])

    def _exists(self, item):
        return (self.dir / item["id"] / "master.m3u8").exists()

    # ---------- підготовка ----------

    def _cancel(self, job):
        with self.lock:
            job.cancelled = True
            proc = job.proc
        for slots in self.downloads, self.packs, self.encodes:
            slots.wake()
        if proc:
            stop(proc)

    def _show(self, job, **values):
        with self.lock:
            if job.cancelled:
                raise Cancelled
            job.item.update(values)

    def _run(self, job, cmd, on_line, cwd):
        """Запускає програму, яку можна зупинити будь-коли. Повертає (код, кінець stderr)."""
        with self.lock:
            if job.cancelled:
                raise Cancelled
            p = job.proc = subprocess.Popen(cmd, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                            stderr=subprocess.PIPE, encoding="utf-8", errors="replace",
                                            cwd=cwd, start_new_session=True)
        tail = deque(maxlen=100)
        reader = threading.Thread(target=lambda: tail.extend(p.stderr), daemon=True)
        reader.start()
        try:
            for line in p.stdout:
                on_line(line.strip())
            p.wait()
        finally:
            stop(p)
            reader.join(5)
            p.stdout.close()
            p.stderr.close()
            with self.lock:
                job.proc = None
        if job.cancelled:
            raise Cancelled
        return p.returncode, "".join(tail)

    def _work(self, job):
        ident, error = job.item["id"], None
        tmp = self.tmp / ident
        try:
            tmp.mkdir()
            self._prepare(job, tmp)
            self.make_room(ident)
        except Cancelled:
            pass
        except UserError as e:
            error = str(e)
        except Exception as e:
            print("Помилка завдання:", repr(e), file=sys.stderr)
            full = isinstance(e, OSError) and e.errno == errno.ENOSPC
            error = "На диску закінчилося місце." if full else "Внутрішня помилка. Подробиці у вікні термінала."
        finally:
            shutil.rmtree(tmp, ignore_errors=True)
            with self.lock:
                if error:
                    job.item.update(state="error", stage=error, progress=None, eta=None)
                self.jobs.pop(ident, None)
            self.release(job.item["url"])  # маленький файл субтитрів ще може знадобитися

    def _prepare(self, job, tmp):
        if files.is_local(job.item["url"]):
            found, subs, cover = self._open(job, tmp)
        else:
            with self.downloads.take(job):
                found, subs, cover = self._download(job, tmp)
        if not cover and (found.video or found.cover):
            frame = tmp / "frame.png"
            cover = next(filter(None, (self._picture(job, tmp, media.picture_command(found, 720, share, str(frame)), frame)
                                       for share in media.SHARES)), None)
        out = tmp / "out"
        copied = False
        if found.video:
            size = found.video["w"], found.video["h"]
            rungs = media.pick_rungs(job.item["wanted"], media.size_class(*size))
            copy = not subs and media.can_copy(found.video, rungs[0])
            files.check_space(tmp, media.expected_bytes(found, rungs, copy))
            if copy:
                copied = self._copy_top(job, tmp, out, found, rungs)
            if not copied:
                self._encode(job, tmp, out, found, rungs, subs=subs)
        else:
            size, rungs = media.COVER_SIZE, [media.COVER_SIZE[1]]
            self._music(job, tmp, out, found, cover)
        renditions = [media.measure(out, r, *(size if copied and r == rungs[0] else media.scaled(*size, r)))
                      for r in rungs]
        media.write_master(out, renditions)
        small = ["-i", str(cover), "-frames:v", "1", "-vf", "scale='min(480,iw)':-2", "-q:v", "4", str(out / "cover.jpg")]
        self._publish(job, out, duration=sum(media.segment_lengths(out / str(rungs[0]))), renditions=renditions,
                      cover=bool(cover and self._picture(job, tmp, small, out / "cover.jpg")), copied=copied,
                      bytes=sum(f.stat().st_size for f in out.rglob("*") if f.is_file()))

    def _picture(self, job, tmp, args, target):
        """Картинка з ffmpeg або None. Без неї можна обійтися, тому помилок не показуємо."""
        code, _ = self._run(job, ["ffmpeg", "-v", "error", "-nostdin", "-y", *args], lambda _: None, tmp)
        return target if code == 0 and target.exists() else None

    def _publish(self, job, out, **facts):
        item = job.item
        with self.lock:
            if job.cancelled:
                raise Cancelled
            item.update(facts)
            (out / "meta.json").write_text(json.dumps({k: item[k] for k in SAVED}, ensure_ascii=False),
                                           encoding="utf-8")
            out.rename(self.dir / item["id"])
            item.update(state="ready", stage="Готово", progress=100, eta=None, used=time.time())

    def _download(self, job, tmp):
        item = job.item
        picture, sound = formats = sites.pick_formats(job.info, item["wanted"][0])
        files.check_space(tmp, sites.expected_bytes(formats) * 2)  # завантажене і готовий потік лежать на диску водночас
        extra = files.is_local(item["sub"])  # людина додала власний файл субтитрів
        self._show(job, state="working", stage="Завантажую", progress=0)
        (tmp / "info.json").write_text(json.dumps(job.info), encoding="utf-8")
        job.info = None  # більше не потрібно, а це мегабайти

        def on_line(line):
            part = line.split()
            if len(part) != 6 or part[0] != "P":
                return
            got, total, guess, eta = map(media.number, part[2:])
            share = min(1, got / (total or guess)) if total or guess else 0
            if picture and sound:  # звук качається другим і набагато менший
                share = 0.95 + share * 0.05 if part[1] == sound["format_id"] else share * 0.95
            self._show(job, progress=int(share * 100), eta=int(eta) or None)
        # Сторінка буває відкритою для всіх, а сам файл лише після входу.
        for signed in [True] if job.signed else self.cookies.tries():
            login = self.cookies.lend(tmp) if signed else []
            command = sites.download_command(formats, None if extra else item["sub"])
            code, err = self._run(job, [*command, *login], on_line, tmp)
            if code == 0:
                break
            text, kind = sites.explain(err, signed)
            if kind != "login":
                break
        if code:
            raise UserError(text)
        got = sorted(f for f in tmp.glob("src.*") if f.is_file())
        if not got:
            raise UserError("Сайт не віддав відеофайл.")
        if picture:  # файл із картинкою перший
            got.sort(key=lambda f: not f.name.startswith(f"src.{picture['format_id']}."))
        found = media.inspect(got)
        if picture and not found.video:
            raise UserError("Сайт віддав лише звук без картинки. Спробуйте ще раз.")
        subs = self._subtitles(tmp, self.files.locate(item["sub"])[0] if extra else None) if item["sub"] else None
        return found, subs, next(tmp.glob("cover.*"), None)

    def _open(self, job, tmp):
        """Те саме, що _download, але файл уже є на ПК."""
        (path, _), sub = self.files.locate(job.item["url"]), job.item["sub"]
        source = tmp / f"src{files.suffix(path.name)}"  # назву справжнього файлу довелося б екранувати для ffmpeg
        source.symlink_to(path)
        with self.packs.take(job):
            self._show(job, state="working", stage="Читаю файл")
            found = media.inspect([source], job.item["voice"])
        inside = next((s for s in found.subs if f"s:{s['index']}" == sub), None)
        if sub and not inside:
            inside = self._subtitles(tmp, self.files.locate(sub)[0] if files.is_local(sub) else path.parent / sub[2:])
        return found, inside, None

    @staticmethod
    def _subtitles(tmp, source=None):
        """Субтитри з окремого файлу. Якщо source немає, їх уже завантажив yt-dlp."""
        if source:
            shutil.copyfile(source, tmp / f"subs{files.suffix(source.name)}")
        ready = sites.prepare_subs(tmp)
        if not ready:
            raise UserError("Не вдалося прочитати ці субтитри. Виберіть інші або «Без субтитрів».")
        return {"path": ready, "order": 0}

    def _turn(self, slots, job):
        """Місце для роботи. Поки його немає, людина бачить, чому нічого не відбувається."""
        if slots.busy():
            self._show(job, stage="Чекаю, поки завершиться інше відео", progress=None, eta=None)
        return slots.take(job)

    def _copy_top(self, job, tmp, out, found, rungs):
        """Найвищу якість лише перепаковує, а нижчі кодує за її межами сегментів.

        Повертає False, якщо відео для цього не годиться і потрібне повне перекодування.
        """
        top = out / str(rungs[0])
        fresh_dirs(out, rungs[:1])
        with self._turn(self.packs, job):
            self._show(job, stage="Пакую без втрати якості", progress=0, eta=None)
            code, err = self._ffmpeg(job, tmp, media.copy_command(found, out, rungs[0]), found.duration)
        lengths = media.segment_lengths(top) if not code else []
        if not lengths or max(lengths) > media.MAX_SEGMENT or not media.independent(top):
            return False
        if len(rungs) == 1:
            return True
        cuts = media.cut_points(top, found.video["offset"])
        if len(cuts) > 8000:  # понад вісім годин: список не вміститься в команду
            return False
        try:
            self._encode(job, tmp, out, found, rungs[1:], cuts=cuts)
        except UserError:
            return False
        return all(media.aligned(top, out / str(r)) for r in rungs[1:])

    def _music(self, job, tmp, out, found, cover):
        fresh_dirs(out, [media.COVER_SIZE[1]])
        still, sound = tmp / "still.mp4", tmp / "sound.mp4"
        with self._turn(self.packs, job):
            self._show(job, stage="Готую звук", progress=0, eta=None)
            for picture in dict.fromkeys([cover, None]):  # обкладинка буває пошкоджена, тоді темне тло
                if self._ffmpeg(job, tmp, media.still_command(picture, still), None)[0] == 0:
                    break
            code, err = self._ffmpeg(job, tmp, media.sound_command(found, sound), found.duration)
            if not code:
                length = media.inspect([sound]).duration
                code, err = self._ffmpeg(job, tmp, media.music_command(out, still, sound, length), None)
        if code:
            raise self._failure(err)

    def _encode(self, job, tmp, out, found, rungs, **options):
        with self._turn(self.encodes, job):
            first = media.pick_encoder()
            # Якщо відеокарта дасть збій, роботу підхопить процесор.
            for encoder in dict.fromkeys([first, "cpu"]):
                fresh_dirs(out, rungs)
                self._show(job, stage=f"Перекодовую: {media.encoder_label(encoder)}", progress=0, eta=None)
                code, err = self._ffmpeg(
                    job, tmp, media.encode_command(found, out, rungs, encoder, **options), found.duration)
                if code == 0:
                    return
                problem = self._failure(err)
        raise problem

    @staticmethod
    def _failure(err):
        if "no space left" in err.lower():
            return UserError("На диску закінчилося місце.")
        print("ffmpeg:", err[-1500:], file=sys.stderr)
        return UserError("Не вдалося перетворити це відео. Подробиці у вікні термінала.")

    def _ffmpeg(self, job, tmp, args, duration):
        done = 0.0

        def on_line(line):
            nonlocal done
            name, _, value = line.partition("=")
            if name == "out_time_us" and value.isdigit():
                done = int(value) / 1e6
            elif name == "speed" and duration:
                speed = media.number(value.rstrip("x"))  # буває « 417x» і «1.5e+03x»
                self._show(job, progress=min(99, int(done / duration * 100)),
                           eta=int(max(0, duration - done) / speed) if speed else None)
        return self._run(job, ["ffmpeg", "-y", "-nostdin", "-v", "error", "-progress", "pipe:1", *args],
                         on_line, tmp)


def fresh_dirs(out, rungs):
    for r in rungs:
        shutil.rmtree(out / str(r), ignore_errors=True)
        (out / str(r)).mkdir(parents=True)


def stop(p):
    """Зупиняє програму разом з усім, що вона запустила."""
    if p.poll() is None:
        try:
            os.killpg(p.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        p.wait()
