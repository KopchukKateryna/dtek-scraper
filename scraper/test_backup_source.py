"""Тимчасовий тест: чи читається запасне джерело графіка. Нікуди нічого не надсилає."""
import re, html, requests
UA = {"User-Agent": "dtek-scraper-test/1.0 (+https://github.com/KopchukKateryna/dtek-scraper)"}
BASE = "https://kyivshchyna.info"

def get(url):
    r = requests.get(url, headers=UA, timeout=30)
    print(f"\n=== {url}\nstatus={r.status_code} type={r.headers.get('content-type')} len={len(r.text)} server={r.headers.get('server')}")
    return r.text if r.ok else ""

def text(t):
    t = re.sub(r"(?is)<(script|style)\b.*?</\1>", " ", t)
    return re.sub(r"\s+", " ", html.unescape(re.sub(r"<[^>]+>", " ", t)))

def show(raw, label):
    t = text(raw)
    for q in ("1.1", "5.1", "5.2", "6.2"):
        for m in list(re.finditer(re.escape(q), t))[:4]:
            print(label, q, "|", t[max(0, m.start()-60):m.end()+160])
    for w in ("екстрен", "оновив", "перевірили", "Бучанськ"):
        for m in list(re.finditer(w, t))[:3]:
            print(label, w, "|", t[max(0, m.start()-120):m.end()+180])
    for m in list(re.finditer(r"6\.2", raw))[:6]:
        print(label, "RAW |", re.sub(r"\s+", " ", raw[max(0, m.start()-200):m.end()+500]))

main = get(BASE + "/hrafik-vidkliuchen-svitla-kyivska-oblast/")
show(main, "MAIN")
links = sorted(set(re.findall(r"https://kyivshchyna\.info/hrafik-vidkliuchen-svitla-kyivshchyna-[\w-]+/", main)))
print("LINKS", links)
sm = get(BASE + "/sitemap-news.xml")
slinks = re.findall(r"https://kyivshchyna\.info/[\w-]*(?:hrafik|ekstren|vidkliuch)[\w-]*/", sm)
print("NEWS", slinks[:15])
day = [u for u in links + slinks if "30-hrudnia" in u]
if day:
    show(get(day[0]), "DAY")
