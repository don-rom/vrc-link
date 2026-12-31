"""Аніме з Mikai: сторінка дає озвучення та серії, а серія дає потік і субтитри.

Відкритий API сайту (https://api.mikai.me/public/docs) просить назвати програму в User-Agent, показувати
посилання на mikai.me і назви команд та не копіювати відео масово.
"""
import http.client
import json
import os
import re
import time
import urllib.error
import urllib.request

from errors import UserError

API = os.environ.get("MIKAI_API", "https://api.mikai.me/public/v1")
PLAYER = "ashdi"  # єдиний із плеєрів Mikai, що віддає звичайний потік HLS
FRESH = 300       # с: сам Mikai оновлює відповідь не частіше

# Адреса серії: сторінка аніме, а після # озвучення та номер, наприклад …/anime/377#t_2:voice/5
LINK = re.compile(r"(https?://(?:www\.)?mikai\.me/anime/(\d+)[^?#]*)[^#]*(?:#(.+)/([\d.]+)$)?")
_known = {}


def _get(url, site):
    try:
        with urllib.request.urlopen(urllib.request.Request(url, headers={"User-Agent": "VRC-Link/1.0"}),
                                    timeout=20) as r:
            return r.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as e:
        raise UserError(f"{site} " + {
            404: "не знайшов такої сторінки (404).",
            429: "просить зачекати: забагато запитів. Спробуйте за кілька хвилин.",
        }.get(e.code, f"відповів помилкою {e.code}. Спробуйте пізніше."))
    except (OSError, http.client.HTTPException):
        raise UserError(f"{site} не відповідає. Спробуйте ще раз.")


def _load(ident):
    """Аніме, його озвучення та серії. Беремо лише потрібне."""
    when, anime = _known.get(ident, (0, None))
    if time.time() - when > FRESH:
        text = _get(f"{API}/anime/{ident}/player", "Mikai")
        try:
            anime = _digest(json.loads(text)["result"])
        except (ValueError, LookupError, TypeError, AttributeError):
            raise UserError("Mikai змінив свої дані, і програма їх не розуміє.")
        _known[ident] = time.time(), anime
    return anime


def _digest(data):
    names, licence = data["anime"]["titles"], data.get("license") or {}
    official = {"name": licence.get("licensedBy") or "сайт власника", "link": str(licence.get("link"))}
    poster = ((data["anime"].get("images") or {}).get("poster") or {}).get("medium") or {}
    releases = {}
    for r in data["releases"]:
        parts = {}
        for e in r["episodes"]:
            player = next((s["embedUrl"] for s in e["sources"] if s["provider"] == PLAYER), None)
            if player:
                parts[f"{e['number']:g}"] = {"label": str(e.get("label") or f"{e['number']:g}"), "player": player}
        if parts:
            releases[r["id"]] = {"name": ", ".join(t["name"] for t in r["teams"]) or "Без назви",
                                 "subtitles": r["kind"] == "sub", "episodes": parts}
    return {
        "title": names.get("ua") or names.get("english") or names.get("original") or "Без назви",
        "original": names.get("english") or names.get("original"),
        "poster": poster.get("jpg"),
        "film": data["anime"].get("format") != "tv",
        "official": official if official["link"].startswith("https://") else None,
        "releases": releases,
        "problem": None if releases else
        "Це аніме має офіційну ліцензію, тому на Mikai його немає." if data.get("licensed") else
        "Це аніме є лише в плеєрах, які не віддають відео іншим програмам." if data["releases"] else
        "На Mikai ще немає серій цього аніме.",
    }


def overview(url):
    """Озвучення та серії зі сторінки аніме. None, якщо це інша адреса або вже вибрана серія."""
    m = LINK.match(url)
    if not m or m[3]:
        return None
    anime = _load(m[2])
    # Найповніше озвучення перше, випуски із субтитрами останні.
    releases = sorted(anime["releases"].items(), key=lambda x: (x[1]["subtitles"], -len(x[1]["episodes"])))
    return {k: anime[k] for k in ("title", "original", "poster", "official", "problem")} | {
        "page": m[1],
        "releases": [{"name": r["name"], "subtitles": r["subtitles"], "episodes": [
            {"label": e["label"], "url": f"https://mikai.me/anime/{m[2]}#{ident}/{number}"}
            for number, e in r["episodes"].items()]} for ident, r in releases]}


def is_episode(url):
    m = LINK.match(url)
    return bool(m and m[3])


def _find(url):
    """(адреса на частини, аніме, озвучення) для адреси серії."""
    m = LINK.match(url)
    if not m[3]:
        raise UserError("Виберіть серію.")
    anime = _load(m[2])
    release = anime["releases"].get(m[3])
    if not release:
        raise UserError("Цього озвучення на Mikai вже немає. Вставте сторінку аніме ще раз.")
    return m, anime, release


def episode(url):
    """Потік серії та відомості, яких немає в самому потоці. None, якщо це не Mikai."""
    if not LINK.match(url):
        return None
    m, anime, release = _find(url)
    part = release["episodes"].get(m[4])
    if not part:
        raise UserError("Цієї серії на Mikai вже немає. Вставте сторінку аніме ще раз.")
    page = _get(part["player"], "Плеєр Ashdi")
    stream = _setting(page, "file")
    if not re.match(r"https?://", stream):
        raise UserError("Плеєр Ashdi не віддав відео цієї серії. Спробуйте пізніше.")
    subs = {}
    for name, link in re.findall(r"\[([^\]]+)\](https?://[^,\s]+)", _setting(page, "subtitle")):
        lang = (re.findall(r"_([a-z]{2})\.\w+$", link) or [f"x{len(subs)}"])[0]
        subs.setdefault({"ua": "uk"}.get(lang, lang), [{"url": link, "ext": "vtt", "name": name}])
    single = anime["film"] and len(release["episodes"]) == 1
    picture = _setting(page, "poster") or anime["poster"]
    return {
        "stream": stream,
        "title": anime["title"] + ("" if single else f", серія {part['label']}")
        + f" ({'субтитри ' if release['subtitles'] else ''}{release['name']})",
        "extractor_key": "Mikai", "id": f"{m[2]}/{m[3]}/{m[4]}", "webpage_url_domain": "mikai.me",
        "thumbnail": picture, "thumbnails": [{"url": picture}] if picture else [],
        "subtitles": subs,
        # В озвученні субтитри перекладають лише написи, а без озвучення вони потрібні завжди.
        "preset": "s:" + ("uk" if "uk" in subs else min(subs)) if release["subtitles"] and subs else "",
    }


def _setting(page, name):
    """Значення з налаштувань плеєра Playerjs: file:'…', subtitle:"…"."""
    found = re.search(rf"""\b{name}['"]?\s*:\s*(['"])(.*?)\1""", page)
    return found[2] if found else ""


def following(url):
    """Адреса наступної серії того самого озвучення."""
    m, _, release = _find(url)
    later = [n for n in release["episodes"] if float(n) > float(m[4])]
    if not later:
        raise UserError("Це остання серія цього озвучення на Mikai.")
    return f"https://mikai.me/anime/{m[2]}#{m[3]}/{min(later, key=float)}"
