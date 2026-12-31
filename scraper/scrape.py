"""Скрапер графіка ДТЕК -> Cloudflare Worker (/ingest).

Запускається в GitHub Actions кожні ~10 хвилин. Бере графік для адреси з сайту ДТЕК
(потрібен браузер, бо сайт захищений від ботів) і надсилає його Worker-у.
Окрім графіка передає поточне відключення для будинку (аварійне / планові роботи),
якщо ДТЕК його показує: тип, причину, початок і орієнтовний кінець.

Після повної перевірки скрапер «чергує» до кінця запуску (WATCH_SECONDS): щохвилини робить один
легкий запит графіка (без нового браузера й без оголошення) і одразу надсилає, якщо графік чи
відключення змінилися. Так новий графік доходить до Сяйва за 1–2 хв, а не до 10.
"""
import asyncio
import json
import re
import os
import sys
import time
import urllib.request
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

from dtek_client import DtekClient
from dtek_client.exceptions import DtekClientError

from backup import fetch_backup

SITE = os.getenv("DTEK_SITE", "krem")
CITY = os.environ["CITY"]
STREET = os.environ["STREET"]
HOUSE = os.environ["HOUSE"]
GROUP = os.getenv("GROUP", "6.2")  # наша черга — для запасного джерела
WORKER_URL = os.environ["WORKER_URL"].rstrip("/")
INGEST_TOKEN = os.environ["INGEST_TOKEN"]

TZ = ZoneInfo("Europe/Kyiv")
BASE_URL = f"https://www.dtek-{SITE}.com.ua"

# «чергування»: скільки секунд від старту скрипта стежити за змінами (0 — вимкнено) і як часто
WATCH_SECONDS = int(os.getenv("WATCH_SECONDS", "0") or 0)
WATCH_EVERY_S = max(30, int(os.getenv("WATCH_EVERY_SECONDS", "60") or 60))
STARTED = time.monotonic()

_COOKIES = {}   # site -> (cookies, csrf) після браузерної перевірки — щоб не відкривати браузер щохвилини
_PLAIN_OK = {}  # site -> чи спрацював звичайний запит без браузера


async def _browser_client(show_browser: bool, site: str = SITE, reuse: bool = False):
    # dtek-blackout-client 0.2+ працює лише з aiohttp-сесією (curl_cffi більше не підходить)
    import aiohttp
    from dtek_client.browser_auth import DEFAULT_BROWSER_USER_AGENT, get_cleared_cookies

    base_url = f"https://www.dtek-{site}.com.ua"
    schedule_url = f"{base_url}/ua/shutdowns"
    if reuse and site in _COOKIES:
        cookies, csrf = _COOKIES[site]
    else:
        cookies, csrf = await get_cleared_cookies(schedule_url, show_browser=show_browser)
        _COOKIES[site] = (cookies, csrf)
    # браузер іноді повертає cookie з назвою на кшталт «Domain» — aiohttp такі не приймає
    reserved = {"expires", "path", "comment", "domain", "max-age", "secure",
                "httponly", "version", "samesite", "partitioned"}
    skipped = [k for k in cookies if k.lower() in reserved]
    if skipped:
        print(f"[browser] пропущено cookie зі службовими назвами: {skipped}", file=sys.stderr)
    cookies = {k: v for k, v in cookies.items() if k.lower() not in reserved}
    session = aiohttp.ClientSession(
        cookies=cookies,
        headers={"Accept-Language": "uk,en;q=0.9", "Origin": base_url},
        timeout=aiohttp.ClientTimeout(total=15.0),
    )
    # той самий User-Agent, що й у браузера, — інакше захист ДТЕК не прийме його cookies
    return DtekClient(
        site,
        ajax_url=f"{base_url}/ua/ajax",
        session=session,
        user_agent=DEFAULT_BROWSER_USER_AGENT,
        csrf_token=csrf or None,
    )


async def _fetch_with(client, city=CITY, street=STREET, house=HOUSE):
    """Один запит getHomeNum: графік на сьогодні/завтра + поточне відключення будинку."""
    try:
        async with client as c:
            resp = await c.get_home_num(city, street)
    finally:
        # підставлену (браузерну) сесію бібліотека сама не закриває
        sess = getattr(client, "_session", None)
        if sess is not None and not getattr(sess, "closed", True):
            await sess.close()
    entry = resp.houses.get(house)
    today = tomorrow = None
    if entry is not None and entry.primary_group and resp.fact is not None:
        today = resp.fact.get_group_today(entry.primary_group)
        tomorrow = resp.fact.get_group_day(resp.fact.today_ts + 86400, entry.primary_group)
    return today, tomorrow, entry


async def fetch_raw(site=SITE, city=CITY, street=STREET, house=HOUSE):
    """Спершу звичайний запит, потім браузер (headless), потім браузер із вікном (під xvfb)."""
    errors = []
    try:
        res = await _fetch_with(DtekClient(site), city, street, house)
        _PLAIN_OK[site] = True
        return res
    except Exception as e:  # noqa: BLE001
        _PLAIN_OK[site] = False
        errors.append(f"plain: {type(e).__name__}")
    for show in (False, True):
        try:
            return await _fetch_with(await _browser_client(show, site), city, street, house)
        except Exception as e:  # noqa: BLE001
            errors.append(f"browser(show={show}): {type(e).__name__}: {e}")
    raise DtekClientError("; ".join(errors))


async def fetch_quick(site, city, street, house):
    """Легкий повторний запит для «чергування»: тим способом, що вже спрацював, без нового браузера."""
    if _PLAIN_OK.get(site):
        try:
            return await _fetch_with(DtekClient(site), city, street, house)
        except Exception:  # noqa: BLE001
            _PLAIN_OK[site] = False
    if site in _COOKIES:
        try:
            return await _fetch_with(await _browser_client(False, site, reuse=True), city, street, house)
        except Exception:  # noqa: BLE001
            _COOKIES.pop(site, None)  # cookies застаріли — далі повна спроба з браузером
    return await fetch_raw(site, city, street, house)


def to_intervals(slots):
    """{'1': 'yes'|'no'|'first'|'second'|..., ...} -> [[start_min, end_min, 'off'|'maybe'], ...].

    Слот N = година (N-1):00–N:00; 'no' = відключення, 'first'/'second' = перша/друга
    половина години, 'maybe'/'mfirst'/'msecond' = можливе відключення.
    """
    parts = {
        "no": (0, 60, "off"), "first": (0, 30, "off"), "second": (30, 60, "off"),
        "maybe": (0, 60, "maybe"), "mfirst": (0, 30, "maybe"), "msecond": (30, 60, "maybe"),
    }
    segs = []
    for key, status in slots.items():
        try:
            hour = int(key) - 1
        except (TypeError, ValueError):
            continue
        name = str(getattr(status, "value", status)).lower()
        if name in parts:
            a, b, state = parts[name]
            segs.append([hour * 60 + a, hour * 60 + b, state])
    segs.sort()
    result = []
    for seg in segs:
        if result and result[-1][1] == seg[0] and result[-1][2] == seg[2]:
            result[-1][1] = seg[1]
        else:
            result.append(seg)
    return result


def _parse_dt(text):
    """'26.03.2026 09:00' або '14:21 30.10.2026' -> ISO-рядок з київським часом (або None)."""
    text = " ".join(str(text or "").split())
    for fmt in ("%d.%m.%Y %H:%M", "%H:%M %d.%m.%Y", "%d.%m.%Y %H:%M:%S", "%H:%M:%S %d.%m.%Y", "%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M"):
        try:
            return datetime.strptime(text, fmt).replace(tzinfo=TZ).isoformat()
        except ValueError:
            continue
    return None


def to_outage(entry):
    """Поточне відключення будинку з відповіді ДТЕК -> dict або None."""
    if entry is None:
        return None
    reason = (entry.sub_type or "").strip()
    start_raw = (entry.start_date or "").strip()
    end_raw = (entry.end_date or "").strip()
    if not reason and not start_raw:
        return None
    kind_raw = str(entry.outage_type or "").strip()
    low = reason.lower()
    if "авар" in low or "екстр" in low:
        kind = "emergency"
    elif kind_raw == "1" or "план" in low:
        kind = "planned"
    else:
        kind = "other"
    return {
        "kind": kind,
        "reason": reason[:200],
        "start": _parse_dt(start_raw),
        "end": _parse_dt(end_raw),
        "start_raw": start_raw[:40],
        "end_raw": end_raw[:40],
        "type_raw": kind_raw[:10],
    }


NOTICE_START = "шановні клієнти"
NOTICE_END = ("дякуємо",)


def parse_notice(page_text):
    """Текст сторінки відключень -> оголошення ДТЕК (вікно «Шановні клієнти!») або «немає».

    Шукаємо саме це вікно, а не будь-які згадки на сторінці (у довідці теж пишуть про
    екстрені відключення). Повертає {active, noSchedule, text}.
    """
    lines = [" ".join(l.split()) for l in str(page_text or "").splitlines()]
    lines = [l for l in lines if l]
    start = next((i for i, l in enumerate(lines) if l.lower().startswith(NOTICE_START)), None)
    if start is None:
        return {"active": False, "noSchedule": False, "text": ""}
    body = []
    for l in lines[start + 1:start + 20]:
        if l.lower().startswith(NOTICE_END) or l.lower().startswith(NOTICE_START):
            break
        body.append(l)
    text = " ".join(body)[:600]
    low = text.lower()
    # лише справжні екстрені («введені / діють екстрені відключення»), а не «щоб уникнути екстрених»
    emergency = re.search(r"(введен\w*|запроваджен\w*|застосован\w*|діють)\s+(\S+\s+)?екстрен", low) is not None
    no_schedule = emergency and ("не діють" in low or "не діє" in low)
    # показуємо лише важливе: екстрені відключення або аварія (звичайні оголошення — ні)
    active = emergency or "авар" in low
    return {"active": active, "noSchedule": no_schedule, "text": text if active else ""}


NOTICE_JS = """() => {
  const leaf = [...document.querySelectorAll('body *')]
    .filter(e => e.children.length === 0 && /шановні\\s+клієнти/i.test(e.textContent || ''))[0];
  if (!leaf) return null;
  let box = leaf;
  while (box.parentElement && box.parentElement !== document.body && !/дякуємо/i.test(box.textContent || '')
         && (box.textContent || '').length < 5000) box = box.parentElement;
  for (let n = box; n && n !== document.body; n = n.parentElement) {
    if (getComputedStyle(n).display === 'none') n.style.setProperty('display', 'block', 'important');
    n.style.setProperty('visibility', 'visible', 'important');
  }
  return box.innerText || box.textContent || null;
}"""


async def fetch_notice(site=SITE):
    """Відкриває сторінку відключень у браузері (сайт захищений) і читає оголошення ДТЕК.

    None — сторінку прочитати не вдалося (тоді Сяйво лишає попередній стан).
    """
    from playwright.async_api import async_playwright

    url = f"https://www.dtek-{site}.com.ua/ua/shutdowns"
    async with async_playwright() as p:
        browser = await p.chromium.launch(headless=False)
        try:
            page = await browser.new_page(locale="uk-UA")
            await page.goto(url, wait_until="domcontentloaded", timeout=45000)
            text = ""
            for _ in range(20):  # захист сайту спершу показує перевірку — чекаємо справжню сторінку
                await page.wait_for_timeout(1500)
                text = await page.evaluate("document.body ? document.body.innerText : ''")
                if "графік" in text.lower() and len(text) > 2000:
                    break
            else:
                return None
            await page.wait_for_timeout(2500)  # оголошення з'являється вікном трохи пізніше
            # вікно «Шановні клієнти!» може бути приховане (показується пізніше) — знаходимо його в коді
            # сторінки, тимчасово робимо видимим і беремо текст із розбивкою на рядки
            box = await page.evaluate(NOTICE_JS)
            html = await page.content()
            print(f"[{site}] вікно «Шановні клієнти!»:", "знайдено" if box else "не знайдено",
                  "| у коді сторінки:", "є" if NOTICE_START in html.lower() else "немає")
            return parse_notice(box or text)
        finally:
            await browser.close()


def post(payload: dict, path: str = "/ingest") -> None:
    req = urllib.request.Request(
        f"{WORKER_URL}{path}",
        data=json.dumps(payload).encode(),
        headers={
            "Authorization": f"Bearer {INGEST_TOKEN}",
            "Content-Type": "application/json",
            "User-Agent": "dtek-scraper/1.0",
        },
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=30) as r:
        print("Worker:", r.status, r.read().decode()[:200])


def build_payload(today_slots, tomorrow_slots, entry):
    today = datetime.now(TZ).date()
    days = {today.isoformat(): to_intervals(today_slots)}
    if tomorrow_slots:
        days[(today + timedelta(days=1)).isoformat()] = to_intervals(tomorrow_slots)
    outage = None
    try:
        outage = to_outage(entry)
    except Exception as e:  # noqa: BLE001  (поточне відключення — бонус, графік важливіший)
        print("Не вдалося розібрати поточне відключення:", type(e).__name__, e, file=sys.stderr)
    return {"ok": True, "days": days, "outage": outage}


def signature(payload: dict) -> str:
    """Що порівнюємо між перевірками: графік і поточне відключення (оголошення — лише в повній перевірці)."""
    return json.dumps({"days": payload.get("days"), "outage": payload.get("outage")}, sort_keys=True, ensure_ascii=False)


def near_midnight() -> bool:
    """23:55–00:10 за Києвом: ДТЕК може ще віддавати вчорашнє «сьогодні» — у чергуванні пропускаємо."""
    t = datetime.now(TZ)
    return (t.hour == 23 and t.minute >= 55) or (t.hour == 0 and t.minute < 10)


async def watch(spots: list, sent: dict) -> None:
    """Щохвилини легкий запит по кожній адресі; надсилаємо лише коли графік / відключення змінилися."""
    if WATCH_SECONDS <= 0 or not spots:
        return
    deadline = STARTED + WATCH_SECONDS
    checks = changes = 0
    while True:
        next_at = time.monotonic() + WATCH_EVERY_S
        if next_at > deadline:
            break
        await asyncio.sleep(next_at - time.monotonic())
        if near_midnight():
            continue
        checks += 1
        for spot in spots:
            label = spot["label"]
            try:
                today_slots, tomorrow_slots, entry = await asyncio.wait_for(
                    fetch_quick(spot["site"], spot["city"], spot["street"], spot["house"]), timeout=50)
                if not today_slots:
                    print(f"[{label}] чергування: графік не знайдено", file=sys.stderr)
                    continue
                payload = build_payload(today_slots, tomorrow_slots, entry)
                sig = signature(payload)
                if sig == sent.get(label):
                    continue
                print(f"[{label}] чергування: зміна о {datetime.now(TZ):%H:%M:%S}, днів: {len(payload['days'])} — надсилаю")
                post({"id": spot["id"], **payload} if spot["id"] else payload, spot["path"])
                sent[label] = sig
                changes += 1
            except Exception as e:  # noqa: BLE001
                print(f"[{label}] чергування: помилка {type(e).__name__}", file=sys.stderr)
    print(f"Чергування завершено: перевірок {checks}, надіслано змін {changes}")


async def main() -> None:
    sent = {}   # label -> підпис останніх надісланих даних
    spots = [{"label": "наша", "id": None, "path": "/ingest", "site": SITE, "city": CITY, "street": STREET, "house": HOUSE}]
    try:
        today_slots, tomorrow_slots, entry = await fetch_raw()
        if not today_slots:
            # сайт відповів, але графіка на сьогодні немає: це не помилка, аварію й час відновлення передаємо
            payload = {"ok": True, "days": {}, "none": True}
            if entry is not None:
                payload["outage"] = to_outage(entry)
        else:
            payload = build_payload(today_slots, tomorrow_slots, entry)
        print("Графік отримано, днів:", len(payload["days"]), "| поточне відключення:", json.dumps(payload.get("outage"), ensure_ascii=False))
    except Exception as e:  # noqa: BLE001
        payload = {"ok": False, "error": f"{type(e).__name__}: {e}"}
        print("Помилка:", payload["error"], file=sys.stderr)
    if payload.get("ok"):
        # оголошення ДТЕК («екстрені відключення, графіки не діють») — бонус: збій не заважає графіку
        try:
            payload["notice"] = await asyncio.wait_for(fetch_notice(), timeout=90)
            print("Оголошення ДТЕК:", json.dumps(payload["notice"], ensure_ascii=False)[:400])
        except Exception as e:  # noqa: BLE001
            print("Оголошення ДТЕК не прочитано:", type(e).__name__, e, file=sys.stderr)
    if not payload.get("days"):
        # графіка від ДТЕК немає — дивимося запасне джерело (лише сьогодні)
        try:
            payload["backup"] = await asyncio.to_thread(fetch_backup, [GROUP])
            print("Резервний графік:", json.dumps(payload["backup"], ensure_ascii=False))
        except Exception as e:  # noqa: BLE001
            print("Резервний графік не прочитано:", type(e).__name__, e, file=sys.stderr)
    try:
        post(payload)
        if payload.get("days"):
            sent["наша"] = signature(payload)
    except Exception as e:  # noqa: BLE001
        print("Не вдалося надіслати:", type(e).__name__, e, file=sys.stderr)

    await watch(spots, sent)


if __name__ == "__main__":
    asyncio.run(main())
