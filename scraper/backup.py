"""Резервний графік — відкритий проєкт outage-data-ua (GitHub). Лише на СЬОГОДНІ і лише коли від ДТЕК графіка немає.

Графік на завтра звідти свідомо не беремо: до публікації ДТЕК його не показуємо.
Дані неофіційні: сторінка показує їх із позначкою «резервний графік».
"""
import json
import sys
import urllib.request
from datetime import datetime
from zoneinfo import ZoneInfo

TZ = ZoneInfo("Europe/Kyiv")
URL = "https://raw.githubusercontent.com/uapowerguardkit/outage-data-ua/main/data/kyiv-region.json"
UA = "syaivo-scraper/1.0"
PARTS = {
    "yes": None,
    "no": (0, 60, "off"), "first": (0, 30, "off"), "second": (30, 60, "off"),
    "maybe": (0, 60, "maybe"), "mfirst": (0, 30, "maybe"), "msecond": (30, 60, "maybe"),
}


def _get(url):
    req = urllib.request.Request(url, headers={"User-Agent": UA})
    with urllib.request.urlopen(req, timeout=20) as r:
        return r.read().decode("utf-8")


def _intervals(slots):
    """24 години -> [[від, до, стан]]; None, якщо годин бракує чи позначка незнайома (краще нічого, ніж хибне)."""
    out = []
    for h in range(24):
        status = slots.get(str(h + 1))
        if status not in PARTS:
            return None
        part = PARTS[status]
        if part is None:
            continue
        a, b, state = h * 60 + part[0], h * 60 + part[1], part[2]
        if out and out[-1][1] == a and out[-1][2] == state:
            out[-1][1] = b
        else:
            out.append([a, b, state])
    return out


def parse(data, now, groups):
    day = now.date()
    # екстрені відключення: графік лишається орієнтиром, сторінка показує його з попередженням
    emergency = bool((data.get("meta") or {}).get("emergency"))
    slots = None
    for ts, value in ((data.get("fact") or {}).get("data") or {}).items():
        if datetime.fromtimestamp(int(ts), TZ).date() == day:
            slots = value
    if not slots:
        return None
    got = {}
    for g in groups:
        iv = _intervals(slots.get("GPV" + g) or {})
        if iv:
            got[g] = iv
    if not got:
        return None
    updated = None
    try:
        at = datetime.fromisoformat(data["lastUpdated"].replace("Z", "+00:00")).astimezone(TZ)
        updated = at.strftime("%H:%M") if at.date() == day else None
    except (KeyError, ValueError, AttributeError):
        pass
    return {"day": day.isoformat(), "groups": got, "updated": updated, "emergency": emergency, "at": now.isoformat()}


def fetch_backup(groups, now=None, get=_get):
    """-> {day, groups: {черга: [[від, до, стан]]}, updated, emergency, at (коли перевірили)} або None."""
    now = now or datetime.now(TZ)
    res = parse(json.loads(get(URL)), now, groups)
    if res is None:
        print("Резервний графік: на сьогодні немає", file=sys.stderr)
    return res
