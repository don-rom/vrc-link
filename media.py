"""ffmpeg: розбір файлів, вибір кодувальника та створення потоку HLS."""
import json
import re
import subprocess
import threading
from dataclasses import dataclass, field
from functools import lru_cache
from itertools import accumulate
from pathlib import Path

from errors import UserError

RUNGS = [1080, 720, 480, 360]
VIDEO_KBPS = {1080: 4500, 720: 2500, 480: 1200, 360: 700}
SEGMENT = 4        # бажана довжина сегмента, с
MAX_SEGMENT = 12   # з довшими сегментами плеєр надто довго стартує і перемотує
COVER_SIZE = (1280, 720)
HEAVY = 1.8        # у скільки разів готове відео може бути важчим за власне перекодування: далі глядачам забракне інтернету
MAX_FPS = 60
PROFILES = ("Constrained Baseline", "Baseline", "Main", "High")  # решту H.264 відеокарти й шоломи не показують
SHARES = (0.1, 0)  # де брати кадр для обкладинки: на початку часто темно, але в коротких файлах далі кадру може не бути
# Деякі файли довго не показують усіх доріжок, а з диска читати недорого.
OPEN = ["-probesize", "100M", "-analyzeduration", "100M"]
NOT_MEDIA = {"tty", "hls", "dash", "concat", "image2", "lrc"}  # текст, списки та фотографії ffmpeg теж «відкриває»
DRAWN_SUBS = {"hdmv_pgs_subtitle", "dvd_subtitle", "dvb_subtitle", "xsub"}  # не текст, а картинки
# HDR на звичайному екрані блідий. Середні тони лишаються на місці, стискається тільки дуже яскраве.
TO_SDR = ("zscale=tin={}:pin=bt2020:min=bt2020nc:rin=tv:t=linear:p=bt709:m=gbr:npl=150,format=gbrpf32le,"
          "tonemap=mobius:desat=0,zscale=t=bt709:p=bt709:m=bt709:r=tv,format=yuv420p")


def size_class(w, h):
    """«1080p» для 1920x1080, для широкого 1920x800 і для вертикального 1080x1920."""
    return max(min(w, h), round(max(w, h) * 9 / 16))


def pick_rungs(wanted, source):
    """Вибрані якості, що мають сенс для джерела. Найвища з них вміщує його цілком: 576p лишається собою в «720p»."""
    fit = [r for r, lower in zip(RUNGS, [*RUNGS[1:], 0]) if source > lower * 1.05]
    return [r for r in fit if r in wanted] or fit[:1]


def scaled(w, h, rung):
    k = min(1.0, rung / size_class(w, h))
    return max(2, round(w * k / 2) * 2), max(2, round(h * k / 2) * 2)


# ---------- розбір файлів ----------

@dataclass
class Media:
    """Потрібні доріжки. Картинка і звук можуть лежати в різних файлах."""
    video: dict | None = None
    audio: dict | None = None
    duration: float = 0.0
    cover: dict | None = None                    # обкладинка, вбудована в музику
    voices: list = field(default_factory=list)   # усі доріжки звуку
    subs: list = field(default_factory=list)     # усі субтитри
    tags: dict = field(default_factory=dict)


def number(value):
    """Число з виводу ffmpeg або yt-dlp; для «N/A» і порожнього це 0."""
    try:
        return float(value)
    except (TypeError, ValueError):
        return 0.0


def _describe(stream, whole):
    """Доповнює опис відео тим, що справді бачить глядач."""
    w, h = stream["width"], stream["height"]
    num, _, den = (stream.get("sample_aspect_ratio") or "1:1").partition(":")
    pixel = number(num) / (number(den) or 1) or 1  # «0:1» означає «невідомо»
    if abs(pixel - 1) < 0.01:  # 854×480 має пікселі 1280:1281, цього не видно
        pixel = 1
    turn = next((x["rotation"] for x in stream.get("side_data_list", []) if "rotation" in x), 0)
    w = round(w * pixel)
    if abs(int(turn)) % 180 == 90:
        w, h = h, w
    frames, _, seconds = stream.get("avg_frame_rate", "").partition("/")
    stream.update(w=w, h=h, plain=pixel == 1 and not turn,
                  offset=number(stream.get("start_time")) - number(whole.get("start_time")),
                  fps=number(frames) / (number(seconds) or 1), kbps=_kbps(stream),
                  striped=stream.get("field_order", "unknown") not in ("progressive", "unknown"),
                  hdr=stream.get("color_transfer") in ("smpte2084", "arib-std-b67"))
    return stream


def _kbps(stream):
    """Бітрейт доріжки. Файли mkv кажуть його лише в тегах, і то не завжди."""
    return number(stream.get("bit_rate") or next((v for k, v in stream["tags"].items() if k.startswith("bps")), 0)) / 1000


def _probe(path):
    """Усе, що ffprobe знає про файл. Порожньо, якщо не знає нічого."""
    with open(path, "rb") as f:
        if b"#EXTM3U" in f.read(64):  # список прямого ефіру ffprobe перечитував би без кінця
            return {}
    try:
        p = subprocess.run(["ffprobe", "-v", "error", *OPEN, "-show_streams", "-show_format", "-of", "json", str(path)],
                           capture_output=True, encoding="utf-8", errors="replace", timeout=120)
    except subprocess.TimeoutExpired:
        return {}
    return {} if p.returncode else json.loads(p.stdout)


def inspect(files, voice=None):
    """voice: доріжка звуку, яку вибрала людина. Інакше беремо основну."""
    media = Media()
    for path in files:
        data = _probe(path)
        whole = data.get("format") or {}
        kinds = whole.get("format_name", "tty").split(",")
        if NOT_MEDIA.intersection(kinds) or kinds[0].endswith("_pipe"):
            raise UserError("Файл пошкоджений, або це не відео й не музика.")
        media.duration = max(media.duration, number(whole.get("duration")))
        media.tags |= _lower(whole)
        for s in data.get("streams", []):
            kind = s.get("codec_type") if s.get("codec_name") else None
            s |= {"path": path, "tags": _lower(s)}
            if kind == "video" and s["disposition"].get("attached_pic"):
                media.cover = media.cover or s
            elif kind == "video" and not media.video and s.get("width"):
                media.video = _describe(s, whole)
            elif kind == "audio":
                media.voices.append(s)
            elif kind == "subtitle":
                media.subs.append(s | {"order": len(media.subs)})
        if media.video and not media.video["kbps"]:
            media.video["kbps"] = number(whole.get("bit_rate")) / 1000 - sum(map(_kbps, media.voices))
    if not media.video and not media.voices:
        raise UserError("У файлі немає ні відео, ні звуку.")
    main = ([v for v in media.voices if str(v["index"]) == voice]
            or [v for v in media.voices if v["disposition"].get("default")])
    media.audio = (main or media.voices or [None])[0]
    # Довжина самих доріжок надійніша: загальну інколи псують субтитри без кінця.
    media.duration = max(_length(s) for s in (media.video, media.audio) if s) or media.duration
    return media


def _length(stream):
    h, m, s = map(number, ("0:0:" + stream["tags"].get("duration", "0")).split(":")[-3:])
    return number(stream.get("duration")) or h * 3600 + m * 60 + s


def _lower(source):
    return {k.lower(): v for k, v in (source.get("tags") or {}).items()}


def can_copy(video, rung):
    """Чи відтворить VRChat цю картинку без перекодування і чи не заважка вона для глядачів."""
    return (video["codec_name"] == "h264" and video.get("pix_fmt") in ("yuv420p", "yuvj420p")
            and video.get("profile") in PROFILES
            and video["plain"] and not video["striped"] and not video["hdr"] and video["fps"] <= MAX_FPS * 1.02
            and size_class(video["w"], video["h"]) <= rung * 1.05 and video["kbps"] <= VIDEO_KBPS[rung] * HEAVY)


def expected_bytes(media, rungs, copy):
    """Скільки місця займе готовий потік."""
    kbps = [VIDEO_KBPS[r] for r in rungs]
    if copy:
        kbps[0] = media.video["kbps"]
    return sum(k + 160 for k in kbps) * 125 * media.duration


# ---------- кодувальник ----------

_encoder = None
_encoder_lock = threading.Lock()


def pick_encoder():
    """Перевіряє кодувальник справжнім пробним кадром, а не лише за списком."""
    global _encoder
    with _encoder_lock:
        if _encoder:
            return _encoder
        src = ["-f", "lavfi", "-i", "color=s=640x360:d=0.3:r=30"]
        tests = [("nvenc", [*src, "-c:v", "h264_nvenc"])]
        for dev in sorted(Path("/dev/dri").glob("renderD*")):
            tests.append((f"vaapi:{dev}", ["-vaapi_device", str(dev), *src,
                                           "-vf", "format=nv12,hwupload", "-c:v", "h264_vaapi"]))
        for name, args in tests:
            try:
                ok = subprocess.run(["ffmpeg", "-v", "error", "-nostdin", *args, "-f", "null", "-"],
                                    capture_output=True, timeout=20).returncode == 0
            except subprocess.TimeoutExpired:
                ok = False
            if ok:
                _encoder = name
                return name
        _encoder = "cpu"
        return _encoder


def encoder_label(name):
    return {"nvenc": "відеокарта NVIDIA", "cpu": "процесор"}.get(name, "відеокарта (VAAPI)")


# ---------- команди ffmpeg ----------

@lru_cache
def has_filter(name):
    p = subprocess.run(["ffmpeg", "-hide_banner", "-filters"], capture_output=True, encoding="utf-8")
    return f" {name} " in p.stdout


def _normal(video, w, h):
    """Фільтри, після яких будь-яка картинка стає звичайною: потрібний розмір, без смуг і HDR."""
    steps = []
    if video.get("striped"):  # черезрядкове відео: старі DVD, телебачення, відеокамери
        steps.append("bwdif=mode=send_frame:deint=interlaced")
    if video.get("fps", 0) > MAX_FPS * 1.02:
        steps.append(f"fps={MAX_FPS}")
    steps += [f"scale={w}:{h}", "setsar=1"]
    if video.get("hdr") and has_filter("zscale"):
        steps.append(TO_SDR.format(video["color_transfer"]))
    return ",".join(steps)


def _inputs(media):
    """Файли для ffmpeg і адреси потрібних доріжок у них."""
    paths = list(dict.fromkeys(s["path"] for s in (media.video, media.audio) if s))
    args = [x for p in paths for x in (*OPEN, "-i", str(p))]
    video, audio = (f"{paths.index(s['path'])}:{s['index']}" if s else None for s in (media.video, media.audio))
    return args, video, audio


def _audio_args(audio, kbps=160, *filters):
    """filters діють лише тоді, коли звук доводиться перекодувати."""
    if not audio:
        return []
    channels = int(audio.get("channels") or 2)
    if (audio["codec_name"] == "aac" and audio.get("profile", "LC") in ("LC", "HE-AAC", "HE-AACv2")
            and channels <= 2 and int(audio.get("sample_rate") or 48000) <= 48000):
        return ["-c:a", "copy"]
    if channels > 2:  # шість каналів, складені у два, разом гучніші за межу і хриплять
        filters += "aformat=channel_layouts=stereo", "alimiter=limit=0.9:level=0"
    return ["-c:a", "aac", "-b:a", f"{kbps}k", "-ac", "2", "-ar", "48000", *(["-af", ",".join(filters)] if filters else [])]


def _hls_args(out, rungs, has_audio):
    streams = " ".join(f"v:{i}{f',a:{i}' if has_audio else ''},name:{r}" for i, r in enumerate(rungs))
    # Назва, координати та модель телефона з файлу глядачам не потрібні.
    return ["-map_metadata", "-1", "-f", "hls", "-hls_time", str(SEGMENT), "-hls_playlist_type", "vod",
            "-hls_flags", "independent_segments", "-var_stream_map", streams,
            "-hls_segment_filename", str(out / "%v" / "s%05d.ts"), str(out / "%v" / "index.m3u8")]


def copy_command(media, out, rung):
    args, video, audio = _inputs(media)
    args += ["-map", video, *(["-map", audio] if audio else []), "-c:v", "copy", *_audio_args(media.audio)]
    return args + _hls_args(out, [rung], bool(audio))


def encode_command(media, out, rungs, encoder, subs=None, cuts=None):
    """Один запуск готує всі якості з однаковими межами сегментів.

    subs: доріжка субтитрів, яку треба вшити в картинку.
    cuts задає межі явно, щоб нові якості збіглися з уже скопійованою.
    """
    vaapi = encoder.startswith("vaapi:")
    inputs, video, audio = _inputs(media)
    args = (["-vaapi_device", encoder[6:]] if vaapi else []) + inputs
    n = len(rungs)
    sizes = [scaled(media.video["w"], media.video["h"], r) for r in rungs]
    picture = f"[{video}]{_normal(media.video, *sizes[0])}"
    if subs and subs.get("codec_name") in DRAWN_SUBS:
        # Рівняємо по низу: коли чорні смуги з фільму обрізано, по центру такі субтитри опинилися б за кадром.
        picture += f"[p];[0:{subs['index']}]scale={sizes[0][0]}:-2[t];[p][t]overlay=0:H-h:eof_action=pass"
    elif subs:
        picture += f",subtitles={subs['path'].name}:si={subs['order']}"
    graph = [f"{picture},split={n}" + "".join(f"[s{i}]" for i in range(n))]
    for i, (w, h) in enumerate(sizes):
        graph.append(f"[s{i}]scale={w}:{h},setsar=1,format={'nv12,hwupload' if vaapi else 'yuv420p'}[v{i}]")
    args += ["-filter_complex", ";".join(graph)]
    for i in range(n):
        args += ["-map", f"[v{i}]", *(["-map", audio] if audio else [])]
    codec = {"cpu": ["libx264", "-preset", "veryfast", "-sc_threshold", "0"],
             "nvenc": ["h264_nvenc", "-preset", "p4", "-forced-idr", "1"]}
    # Radeon тримає межу бітрейту лише тоді, коли вона дорівнює середньому, але доповнює потік порожніми даними.
    vaapi_codec = ["h264_vaapi", "-bsf:v", "filter_units=remove_types=12"]
    args += ["-c:v", *codec.get(encoder, vaapi_codec), "-profile:v", "high", "-g", "9999"]
    keys = f"expr:gte(t,n_forced*{SEGMENT})" if cuts is None else ",".join(f"{t:.3f}" for t in cuts)
    for i, r in enumerate(rungs):
        k = VIDEO_KBPS[r]
        top = k if vaapi else k * 5 // 4
        args += [f"-b:v:{i}", f"{k}k", f"-maxrate:v:{i}", f"{top}k", f"-bufsize:v:{i}", f"{k * 2}k"]
        if keys:  # окремо для кожної якості: зі спільного списку ffmpeg читає лише перший раз
            args += [f"-force_key_frames:v:{i}", keys]
    return args + _audio_args(media.audio) + _hls_args(out, rungs, bool(audio))


def picture_command(media, rung, share, *target):
    """Обкладинка з музики або кадр із відео. share: у якому місці відео, від 0 до 1."""
    s = media.video or media.cover
    look = _normal(s, *scaled(s.get("w") or s["width"], s.get("h") or s["height"], rung))
    at = media.duration * share if media.video else 0
    return [*OPEN, *(["-ss", f"{at:.2f}"] if at else []), "-i", str(s["path"]),
            "-map", f"0:{s['index']}", "-frames:v", "1", "-vf", look, *target]


def still_command(cover, target):
    """Один сегмент нерухомої картинки для музики: обкладинка або темне тло."""
    w, h = COVER_SIZE
    source = ["-i", str(cover)] if cover else ["-f", "lavfi", "-i", f"color=c=0x12141a:s={w}x{h}:r=1:d=1"]
    return [*source, "-vf", f"scale={w}:{h}:force_original_aspect_ratio=decrease,"
            f"pad={w}:{h}:(ow-iw)/2:(oh-ih)/2:color=0x12141a,setsar=1,loop=loop=-1:size=1:start=0,fps=10,"
            "format=yuv420p", "-t", str(SEGMENT), "-c:v", "libx264", "-preset", "medium", "-tune", "stillimage",
            "-crf", "22", "-bf", "0", "-g", "9999", str(target)]


def sound_command(media, target):
    """Звук окремим файлом. Його довжина точна, а музичні файли часом називають хибну."""
    inputs, _, audio = _inputs(media)
    # У старих форматах звук буває без часу, тому рахуємо його самі.
    return [*inputs, "-map", audio, *_audio_args(media.audio, 256, "asetpts=N/SR/TB"), "-map_metadata", "-1", str(target)]


def music_command(out, still, sound, length):
    """Повторює готовий сегмент картинки без перекодування, тож година музики готується за секунди."""
    return ["-stream_loop", "-1", "-i", str(still), "-i", str(sound), "-map", "0:v", "-map", "1:a", "-c", "copy",
            "-t", f"{length:.3f}", *_hls_args(out, [COVER_SIZE[1]], True)]


# ---------- готовий потік ----------

def segment_lengths(folder):
    lines = (folder / "index.m3u8").read_text().splitlines()
    return [float(x[8:].split(",")[0]) for x in lines if x.startswith("#EXTINF:")]


def independent(folder):
    """Чи можна почати перегляд із будь-якого сегмента скопійованого відео.

    Плеєр на Quest починає лише з кадру IDR. Телеефіри та частина дисків мають інші ключові кадри: після перемотки
    або в того, хто зайшов пізніше, він чекав би вічно.
    """
    def ready(segment):
        video = b""
        with segment.open("rb") as f:
            while p := f.read(188):
                if int.from_bytes(p[1:3], "big") & 0x1FFF == 0x100:  # перша доріжка, тобто відео
                    video += p[4 + (p[3] & 32 and 1 + p[4]):]
                    if found := re.search(rb"\x00\x00\x01[\x01\x21\x41\x61\x25\x45\x65]", video):
                        return found[0][3] & 31 == 5
        return False
    return all(map(ready, folder.glob("*.ts")))


def cut_points(folder, offset):
    """Моменти, де починаються сегменти готової якості. Трохи раніше за кадр, щоб не схибити на округленні."""
    return [offset + t - 0.004 for t in accumulate(segment_lengths(folder)[:-1])]


def aligned(a, b):
    """Плеєр перемикає якість без ривка, лише якщо сегменти починаються одночасно."""
    a, b = segment_lengths(a), segment_lengths(b)
    return len(a) == len(b) and all(abs(x - y) < 0.1 for x, y in zip(a, b))


def measure(out, rung, w, h):
    """Справжній бітрейт за розміром сегментів: плеєр обирає якість за цими числами."""
    folder = out / str(rung)
    lengths = segment_lengths(folder)
    if not lengths:
        raise UserError("Не вдалося створити потік.")
    names = [x for x in (folder / "index.m3u8").read_text().splitlines() if x and not x.startswith("#")]
    bits = [(folder / name).stat().st_size * 8 for name in names]
    # Короткий хвіст дає хибно високий бітрейт, тому рахуємо його, лише якщо іншого немає.
    rates = [b / t for b, t in zip(bits, lengths) if t >= 1] or [b / max(t, 0.1) for b, t in zip(bits, lengths)]
    return {"q": rung, "width": w, "height": h, "peak": int(max(rates)), "average": int(sum(bits) / sum(lengths))}


def write_master(out, renditions):
    lines = ["#EXTM3U", "#EXT-X-VERSION:6", "#EXT-X-INDEPENDENT-SEGMENTS"]
    for r in renditions:
        lines += [f"#EXT-X-STREAM-INF:BANDWIDTH={r['peak']},AVERAGE-BANDWIDTH={r['average']},"
                  f"RESOLUTION={r['width']}x{r['height']}", f"{r['q']}/index.m3u8"]
    (out / "master.m3u8").write_text("\n".join(lines) + "\n")
