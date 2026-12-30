"""Запасне джерело графіка — kyivshchyna.info. Лише на СЬОГОДНІ і лише коли від ДТЕК графіка немає.

Графік на завтра звідти свідомо не беремо: до публікації ДТЕК його не показуємо.
"""
import html as html_lib
import re
import sys
import urllib.request
from datetime import datetime
from zoneinfo import ZoneInfo

TZ = ZoneInfo("Europe/Kyiv")
BASE = "https://kyivshchyna.info"
MAIN_URL = BASE + "/hrafik-vidkliuchen-svitla-kyivska-oblast/"
UA = "syaivo-scraper/1.0 (+https://github.com/KopchukKateryna/dtek-scraper)"
MONTHS = ("січня", "лютого", "березня", "квітня", "травня", "червня", "липня", "серпня",
          "вересня", "жовтня", "листопада", "грудня")
SLUGS = ("sichnia", "liutoho", "bereznia", "kvitnia", "travnia", "chervnia", "lypnia", "serpnia",
         "veresnia", "zhovtnia", "lystopada", "hrudnia")
T = r"(\d{1,2}):(\d{2})"


def _get(url):
    req = urllib.request.Request(url, headers={"User-Agent": UA, "Accept-Language": "uk"})
    with urllib.request.urlopen(req, timeout=20) as r:
        return r.read().decode("utf-8", "replace")


def _text(page):
    page = re.sub(r"(?is)<(script|style)\b.*?</\1>", " ", page)
    return " ".join(html_lib.unescape(re.sub(r"<[^>]+>", " ", page)).split())


def _ranges(chunk, pattern):
    out = []
    for m in re.finditer(pattern, chunk):
        a, b = int(m[1]) * 60 + int(m[2]), int(m[3]) * 60 + int(m[4])
        if not 0 <= a < b <= 1440:
            return None  # незрозумілі години — краще нічого, ніж хибне
        out.append([a, b, "off"])
    ok = all(out[i][1] <= out[i + 1][0] for i in range(len(out) - 1))
    return out if out and ok else None


def parse_main(page, day, groups):
    """Загальна сторінка: таблиця саме «сьогодні, <день> <місяць>»; вкладку «завтра» відрізаємо."""
    t = _text(page)
    head = f"Погодинний графік відключень, сьогодні, {day.day} {MONTHS[day.month - 1]} "
    i = t.find(head)
    if i < 0:
        return {}
    t = t[i + len(head):]
    t = re.split(r"Погодинний графік відключень, завтра|Ми перевірили", t, maxsplit=1)[0]
    res = {}
    for g in groups:
        m = re.search(rf"Черга {re.escape(g)} [\d,]+ год без світла без світла: ((?:{T}–{T} ?)+)", t)
        iv = _ranges(m[1], rf"{T}–{T}") if m else None
        if iv:
            res[g] = iv
    return res


def parse_day(page, day, groups):
    """Новина дня -> (черги, час оновлення, чи діють екстрені в нашому районі)."""
    t = _text(page)
    if f"на {day.day} {MONTHS[day.month - 1]}" not in t:
        return {}, None, False
    res = {}
    for g in groups:
        m = re.search(rf"Черга {re.escape(g)} ?: ((?:з {T} до {T},? ?)+)", t)
        iv = _ranges(m[1], rf"з {T} до {T}") if m else None
        if iv:
            res[g] = iv
    u = re.search(r"ДТЕК оновлював графік на [^.]{0,60}востаннє – о (\d{2}:\d{2})", t) or \
        re.search(r"ДТЕК оновив графік на [^.]{0,30}? о (\d{2}:\d{2})", t)
    em = any(("бучанськ" in s or "всій області" in s) and "зараз" in s and "діють екстрені" in s
             for s in re.split(r"(?<=[.!?])\s+", t.lower()))
    return res, (u[1] if u else None), em


def fetch_backup(groups, now=None, get=_get):
    """-> {day, groups: {черга: [[від, до, 'off']]}, updated, emergency, at (коли перевірили)} або None."""
    day = (now or datetime.now(TZ)).date()
    main, news, updated, emergency = {}, {}, None, False
    try:
        main = parse_main(get(MAIN_URL), day, groups)
    except Exception as e:  # noqa: BLE001
        print("Київщина Інфо, загальна сторінка:", type(e).__name__, e, file=sys.stderr)
    try:
        url = f"{BASE}/hrafik-vidkliuchen-svitla-kyivshchyna-{day.day}-{SLUGS[day.month - 1]}-{day.year}/"
        news, updated, emergency = parse_day(get(url), day, groups)
    except Exception as e:  # noqa: BLE001  (новина виходить близько 9-ї — до того її немає)
        print("Київщина Інфо, новина дня:", type(e).__name__, e, file=sys.stderr)
    got = {**news, **main}
    if not got and not emergency:
        return None
    return {"day": day.isoformat(), "groups": got, "updated": updated, "emergency": emergency,
            "at": datetime.now(TZ).isoformat()}
