"""
OLX → Telegram: бесплатная электроника в Черкассах.

Запускается GitHub Actions по расписанию (см. .github/workflows/olx.yml).
За один запуск: смотрит свежие объявления в Черкассах, находит бесплатную
электронику и присылает в Telegram фото + название + район + описание + ссылку.

Нужные секреты в GitHub (Settings → Secrets and variables → Actions):
    TELEGRAM_TOKEN    — токен бота от @BotFather
    TELEGRAM_CHAT_ID  — твой chat id (узнать у @userinfobot)
Необязательно:
    OLX_CITY_ID       — id Черкасс на OLX (если не задан, бот найдёт сам)
"""

import html
import json
import os
import re
import sys
import time
from pathlib import Path

import requests

TOKEN = os.environ.get("TELEGRAM_TOKEN", "")
CHAT_ID = os.environ.get("TELEGRAM_CHAT_ID", "")
CITY_ID = os.environ.get("OLX_CITY_ID", "").strip()

CITY_NAMES = {"черкаси", "черкассы", "cherkasy", "cherkassy"}
MAX_PAGES = 6          # 6 × 50 = 300 самых свежих объявлений Черкасс за запуск
MAX_PHOTOS = 10        # Telegram позволяет до 10 фото в альбоме

STATE_FILE = Path(__file__).parent / "state.json"
API = "https://www.olx.ua/api/v1/offers/"
HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/131.0 Safari/537.36"
    ),
    "Accept": "application/json",
    "Accept-Language": "uk-UA,uk;q=0.9,ru;q=0.8",
}

ELECTRONICS_WORDS = re.compile(
    r"телефон|смартфон|iphone|айфон|samsung|xiaomi|redmi|ноутбук|ноут\b|laptop|макбук|macbook|"
    r"планшет|ipad|комп'?ютер|компьютер|\bпк\b|системн|монітор|монитор|телевізор|телевизор|"
    r"\bтв\b|\btv\b|навушник|наушник|колонк|акустик|роутер|маршрутизатор|модем|приставк|"
    r"playstation|\bps[345]\b|xbox|nintendo|джойстик|геймпад|фотоапарат|фотоаппарат|камер|"
    r"принтер|сканер|клавіатур|клавиатур|мишк|мышк|зарядк|павербанк|powerbank|"
    r"відеокарт|видеокарт|процесор|процессор|материнськ|материнск|оперативн|\bssd\b|\bhdd\b|"
    r"жорстк|жестк|блок живлення|блок питания|магнітол|магнитол|плеєр|плеер|смарт|smart|"
    r"годинник|часы|електрон|электрон|техніка|техника|пральн|стиральн|холодильник|"
    r"мікрохвил|микроволн|пилосос|пылесос|чайник|бойлер|обігрівач|обогреватель|кондиціонер|"
    r"кондиционер|праск|утюг|фен\b|мультиварк|блендер|міксер|миксер|кавоварк|кофеварк|"
    r"tp-?link|asus|lenovo|acer|\bhp\b|dell|sony|lg\b|philips|bosch|кабел|адаптер|ups|\bдбж\b",
    re.IGNORECASE,
)


# ---------------- состояние ----------------

def load_state() -> dict:
    try:
        return json.loads(STATE_FILE.read_text(encoding="utf-8"))
    except Exception:
        return {}


def save_state(state: dict):
    state["seen"] = sorted(set(state.get("seen", [])))[-3000:]
    STATE_FILE.write_text(json.dumps(state, ensure_ascii=False, indent=1), encoding="utf-8")


# ---------------- OLX ----------------

session = requests.Session()
session.headers.update(HEADERS)


def olx_get(**params) -> list[dict]:
    for attempt in range(3):
        try:
            r = session.get(API, params=params, timeout=30)
            if r.status_code == 200:
                return r.json().get("data", [])
            print(f"OLX ответил {r.status_code}: {r.text[:200]}")
        except Exception as e:
            print(f"Ошибка запроса к OLX: {e}")
        time.sleep(3 * (attempt + 1))
    return []


def city_of(offer: dict) -> dict:
    return (offer.get("location") or {}).get("city") or {}


def is_cherkasy(offer: dict) -> bool:
    c = city_of(offer)
    if CITY_ID and str(c.get("id")) == str(CITY_ID):
        return True
    names = {str(c.get("name", "")).lower(), str(c.get("normalized_name", "")).lower()}
    return bool(names & CITY_NAMES)


def find_city_id() -> str:
    """Ищем id Черкасс по объявлениям, где город = Черкаси."""
    for q in ("черкаси", "черкассы", "cherkasy"):
        for o in olx_get(query=q, limit=50, offset=0):
            c = city_of(o)
            names = {str(c.get("name", "")).lower(), str(c.get("normalized_name", "")).lower()}
            if names & CITY_NAMES and c.get("id"):
                return str(c["id"])
        time.sleep(1)
    return ""


def price_info(offer: dict) -> dict:
    for p in offer.get("params", []):
        if p.get("key") == "price":
            return p.get("value") or {}
    return {}


def is_free(offer: dict) -> bool:
    p = price_info(offer)
    ptype = str(p.get("type", "")).lower()
    label = str(p.get("label", "")).lower()
    if ptype == "free":
        return True
    if any(w in label for w in ("безкошт", "бесплат", "даром")):
        return True
    return ptype == "price" and p.get("value") == 0


def is_electronics(offer: dict) -> bool:
    cat = offer.get("category") or {}
    if str(cat.get("type", "")).lower() == "electronics":
        return True
    return bool(ELECTRONICS_WORDS.search(offer.get("title", "")))


def clean_text(s: str) -> str:
    s = re.sub(r"<br\s*/?>", "\n", s or "", flags=re.I)
    s = re.sub(r"<[^>]+>", "", s)
    s = html.unescape(s)
    return re.sub(r"\n{3,}", "\n\n", s).strip()


def photos(offer: dict) -> list[str]:
    out = []
    for ph in (offer.get("photos") or [])[:MAX_PHOTOS]:
        link = ph.get("link", "")
        if link:
            out.append(link.replace("{width}", "1000").replace("{height}", "750"))
    return out


# ---------------- Telegram ----------------

def tg(method: str, **kw):
    r = requests.post(f"https://api.telegram.org/bot{TOKEN}/{method}", timeout=60, **kw)
    if not r.ok:
        print(f"Telegram {method}: {r.status_code} {r.text[:300]}")
    return r


def build_caption(offer: dict, limit: int = 1024) -> tuple[str, str]:
    """Возвращает (подпись к фото, остаток описания, если не влез)."""
    loc = offer.get("location") or {}
    district = (loc.get("district") or {}).get("name", "")
    place = "Черкаси" + (f", {district}" if district else "")
    date = (offer.get("created_time") or "")[:16].replace("T", " ")

    head = (
        f"🆓 <b>{html.escape(offer.get('title', ''))}</b>\n"
        f"📍 {html.escape(place)}   🕒 {html.escape(date)}\n"
    )
    tail = f"\n\n🔗 {html.escape(offer.get('url', ''))}"
    desc = clean_text(offer.get("description", ""))

    room = limit - len(head) - len(tail) - 5
    cut = len(desc)
    while cut > 0 and len(html.escape(desc[:cut])) > room:
        cut -= 20
    cut = max(cut, 0)
    shown = desc[:cut]
    rest = desc[cut:].strip()
    caption = head + "\n" + html.escape(shown) + ("…" if rest else "") + tail
    return caption, rest


def send_offer(offer: dict):
    caption, rest = build_caption(offer)
    urls = photos(offer)

    files, media = {}, []
    for i, url in enumerate(urls):
        try:
            img = session.get(url, timeout=30)
            if img.ok and img.content:
                files[f"p{i}"] = (f"p{i}.jpg", img.content, "image/jpeg")
                media.append({"type": "photo", "media": f"attach://p{i}"})
        except Exception as e:
            print(f"Не скачалось фото {url}: {e}")

    sent = False
    if len(media) == 1:
        r = tg("sendPhoto", data={"chat_id": CHAT_ID, "caption": caption, "parse_mode": "HTML"},
               files={"photo": files["p0"]})
        sent = r.ok
    elif media:
        media[0]["caption"] = caption
        media[0]["parse_mode"] = "HTML"
        r = tg("sendMediaGroup", data={"chat_id": CHAT_ID, "media": json.dumps(media)}, files=files)
        sent = r.ok

    if not sent:
        tg("sendMessage", data={"chat_id": CHAT_ID, "text": caption, "parse_mode": "HTML",
                                "disable_web_page_preview": "false"})
    if rest:
        for i in range(0, len(rest), 4000):
            tg("sendMessage", data={"chat_id": CHAT_ID, "text": "📝 " + rest[i:i + 4000]})
            time.sleep(0.5)


# ---------------- main ----------------

def main():
    global CITY_ID
    if not TOKEN or not CHAT_ID:
        sys.exit("Нет TELEGRAM_TOKEN или TELEGRAM_CHAT_ID в секретах GitHub")

    state = load_state()
    first_run = "seen" not in state
    seen = set(state.get("seen", []))

    if not CITY_ID:
        CITY_ID = state.get("city_id") or find_city_id()
        if not CITY_ID:
            sys.exit("Не удалось определить id Черкасс. Задай секрет OLX_CITY_ID вручную.")
        state["city_id"] = CITY_ID
    print(f"Черкаси city_id = {CITY_ID}")

    matches = []
    for page in range(MAX_PAGES):
        offers = olx_get(city_id=CITY_ID, sort_by="created_at:desc", limit=50, offset=page * 50)
        if not offers:
            break
        for o in offers:
            if is_cherkasy(o) and is_free(o) and is_electronics(o) and o.get("id") not in seen:
                matches.append(o)
        time.sleep(1)

    print(f"Найдено новых бесплатных: {len(matches)}")

    if first_run:
        seen |= {o["id"] for o in matches}
        tg("sendMessage", data={
            "chat_id": CHAT_ID,
            "text": f"✅ Бот запущен. Слежу за бесплатной электроникой в Черкассах.\n"
                    f"Уже висящих объявлений: {len(matches)} (их не присылаю).",
        })
    else:
        for o in reversed(matches):  # от старых к новым
            send_offer(o)
            seen.add(o["id"])
            time.sleep(1)

    state["seen"] = list(seen)
    save_state(state)


if __name__ == "__main__":
    main()
