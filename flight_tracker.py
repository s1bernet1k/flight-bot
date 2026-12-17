import hashlib
import json
import os
from datetime import datetime, timedelta, timezone
from pathlib import Path

import feedparser
import requests
from dotenv import load_dotenv

load_dotenv()

SERPAPI_KEY = os.getenv("SERPAPI_KEY", "").strip()
TELEGRAM_BOT_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
TELEGRAM_CHAT_ID = os.getenv("TELEGRAM_CHAT_ID", "").strip()

DEPARTURE_AIRPORTS = ["ADB", "IST", "SAW"]

# Taranacak Avrupa merkezleri (kalkış x hedef sayısına göre SerpApi kotasını etkiler)
EUROPE_DESTINATIONS = [
    ("AMS", "Amsterdam"),
    ("LON", "Londra"),
    ("PAR", "Paris"),
    ("ROM", "Roma"),
    ("BCN", "Barselona"),
    ("BER", "Berlin"),
    ("VIE", "Viyana"),
    ("FRA", "Frankfurt"),
]

# Tek seferde kalkış başına taranacak şehir sayısı (aylık 250 kotayı korumak için)
MAX_CITIES_PER_ORIGIN = 3

MAX_PRICE_EUR = 260.0
EUR_TO_TRY = 38.0  # Yaklaşık kur; istersen güncel kura göre güncelle
QUERY_CURRENCY = "TRY"  # Testte en güvenilir sonuç veren para birimi

OUTBOUND_OFFSET_DAYS = 45
TRIP_DURATION_DAYS = 7

now_utc = datetime.now(timezone.utc)
OUTBOUND_DATE = (now_utc + timedelta(days=OUTBOUND_OFFSET_DAYS)).strftime("%Y-%m-%d")
RETURN_DATE = (now_utc + timedelta(days=OUTBOUND_OFFSET_DAYS + TRIP_DURATION_DAYS)).strftime("%Y-%m-%d")

RSS_FEEDS = [
    "https://www.turkishairlines.com/tr-int/rss/kampanyalar/",
    "https://www.flypgs.com/rss",
]

CAMPAIGN_KEYWORDS = [
    "avrupa", "europe", "izmir", "istanbul", "kampanya",
    "indirim", "fırsat", "firsat", "bilet", "eur", "€", "euro"
]

HTTP_HEADERS = {
    "User-Agent": "Mozilla/5.0 (compatible; FlightTrackerBot/1.0)"
}

STATE_FILE = Path("seen_alerts.json")
SERPAPI_URL = "https://serpapi.com/search.json"


def log(msg: str) -> None:
    print(msg, flush=True)


def load_seen_alerts() -> set[str]:
    if not STATE_FILE.exists():
        return set()
    try:
        data = json.loads(STATE_FILE.read_text(encoding="utf-8"))
        return set(data.get("seen", []))
    except Exception as exc:
        log(f"[WARN] seen_alerts.json okunamadı: {exc}")
        return set()


def save_seen_alerts(seen: set[str]) -> None:
    payload = {
        "updated_at": datetime.now(timezone.utc).isoformat(),
        "seen": sorted(seen),
    }
    STATE_FILE.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")


def make_fingerprint(raw: str) -> str:
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:16]


def parse_price(raw_price) -> float | None:
    if raw_price is None:
        return None
    cleaned = (
        str(raw_price)
        .replace("₺", "")
        .replace("€", "")
        .replace("$", "")
        .replace("TRY", "")
        .replace("TL", "")
        .replace("EUR", "")
        .replace("\xa0", "")
        .replace(" ", "")
        .replace(",", "")
        .strip()
    )
    try:
        return float(cleaned)
    except ValueError:
        return None


def send_telegram_message(text: str) -> None:
    if not TELEGRAM_BOT_TOKEN or not TELEGRAM_CHAT_ID:
        log("[WARN] Telegram ayarları eksik, konsola yazdırılıyor:\n" + text)
        return

    url = f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/sendMessage"
    payload = {
        "chat_id": TELEGRAM_CHAT_ID,
        "text": text,
        "parse_mode": "HTML",
        "disable_web_page_preview": False,
    }
    try:
        resp = requests.post(url, json=payload, timeout=15)
        resp.raise_for_status()
    except requests.RequestException as exc:
        log(f"[ERROR] Telegram mesajı gönderilemedi: {exc}")


def serpapi_get(params: dict, label: str) -> dict | None:
    try:
        resp = requests.get(SERPAPI_URL, params=params, headers=HTTP_HEADERS, timeout=20)
        resp.raise_for_status()
        data = resp.json()
    except requests.RequestException as exc:
        log(f"[ERROR] {label} SerpApi isteği başarısız: {exc}")
        return None
    except ValueError as exc:
        log(f"[ERROR] {label} JSON parse hatası: {exc}")
        return None

    if data.get("error"):
        log(f"[WARN] {label}: {data['error']}")
        return None

    return data


def fetch_flights_for_route(departure_id: str, dest_code: str, dest_label: str) -> dict | None:
    log(f"[INFO] Sorgulanıyor: {departure_id} -> {dest_code} ({dest_label})...")
    params = {
        "engine": "google_flights",
        "departure_id": departure_id,
        "arrival_id": dest_code,
        "outbound_date": OUTBOUND_DATE,
        "return_date": RETURN_DATE,
        "type": "1",  # 1 = Round trip (Gidiş-Dönüş)
        "currency": QUERY_CURRENCY,
        "hl": "tr",
        "gl": "tr",
        "api_key": SERPAPI_KEY,
    }
    data = serpapi_get(params, f"{departure_id}->{dest_code}")
    if not data:
        return None

    candidates = (data.get("best_flights") or []) + (data.get("other_flights") or [])
    cheapest_raw = None
    airline_name = "Çeşitli Havayolları"

    for flight in candidates:
        p_val = parse_price(flight.get("price"))
        if p_val is None:
            continue
        if cheapest_raw is None or p_val < cheapest_raw:
            cheapest_raw = p_val
            legs = flight.get("flights") or []
            if legs and isinstance(legs[0], dict):
                airline_name = legs[0].get("airline") or airline_name

    if cheapest_raw is None:
        log(f"[INFO] {departure_id} -> {dest_code}: fiyat bulunamadı")
        return None

    if QUERY_CURRENCY == "EUR":
        price_eur = cheapest_raw
        price_try = cheapest_raw * EUR_TO_TRY
    else:
        price_try = cheapest_raw
        price_eur = cheapest_raw / EUR_TO_TRY

    log(
        f"[INFO] {departure_id} -> {dest_code} ({dest_label}): "
        f"en ucuz={price_try:,.0f} TRY (~{price_eur:.0f} EUR) | {airline_name}"
    )

    if price_eur > MAX_PRICE_EUR:
        return None

    return {
        "origin": departure_id,
        "destination": f"{dest_label} ({dest_code})",
        "price_eur": price_eur,
        "price_try": price_try,
        "airline": airline_name,
        "start_date": OUTBOUND_DATE,
        "end_date": RETURN_DATE,
        "link": data.get("search_metadata", {}).get("google_flights_url", ""),
    }


def fetch_roundtrip_europe_deals(departure_id: str) -> list[dict]:
    deals = []
    for dest_code, dest_label in EUROPE_DESTINATIONS[:MAX_CITIES_PER_ORIGIN]:
        deal = fetch_flights_for_route(departure_id, dest_code, dest_label)
        if deal:
            deals.append(deal)
    return deals


def scan_campaign_rss() -> list[dict]:
    campaigns = []

    for feed_url in RSS_FEEDS:
        log(f"[INFO] RSS çekiliyor: {feed_url}...")
        try:
            resp = requests.get(feed_url, headers=HTTP_HEADERS, timeout=15)
            resp.raise_for_status()
            parsed = feedparser.parse(resp.content)
        except Exception as exc:
            log(f"[WARN] RSS okunamadı ({feed_url}): {exc}")
            continue

        feed_title = parsed.feed.get("title", feed_url)
        entries = getattr(parsed, "entries", [])
        log(f"[INFO] RSS ({feed_url}): {len(entries)} kayıt okundu")

        for entry in entries:
            title = (entry.get("title") or "").strip()
            summary = (entry.get("summary") or "").strip()
            link = (entry.get("link") or "").strip()
            haystack = f"{title} {summary}".lower()

            if not any(kw in haystack for kw in CAMPAIGN_KEYWORDS):
                continue

            campaigns.append({
                "source": feed_title,
                "title": title,
                "link": link,
            })

    return campaigns


def run_bot() -> None:
    if not SERPAPI_KEY:
        raise RuntimeError("SERPAPI_KEY tanımlı değil.")

    log(f"[INFO] Tarih penceresi: {OUTBOUND_DATE} -> {RETURN_DATE} | Limit: <= {MAX_PRICE_EUR:.0f} EUR")
    seen = load_seen_alerts()
    new_alerts_count = 0

    for origin in DEPARTURE_AIRPORTS:
        deals = fetch_roundtrip_europe_deals(origin)
        log(f"[INFO] {origin}: limit altı fırsat={len(deals)}")
        for d in deals:
            fp = make_fingerprint(
                f"flight|{d['origin']}|{d['destination']}|{d['price_eur']:.0f}|{d['start_date']}|{d['end_date']}"
            )
            if fp in seen:
                continue

            seen.add(fp)
            new_alerts_count += 1

            link_line = f'\n🔗 <a href="{d["link"]}">Detay / Bağlantı</a>' if d["link"] else ""
            msg = (
                f"✈️ <b>Avrupa Fırsatı (Gidiş-Dönüş)</b>\n"
                f"<b>Rota:</b> {d['origin']} ⇄ {d['destination']}\n"
                f"<b>Fiyat:</b> ~{d['price_eur']:.0f} EUR ({d['price_try']:,.0f} TRY)\n"
                f"<b>Havayolu:</b> {d['airline']}\n"
                f"<b>Tarih:</b> {d['start_date']} → {d['end_date']}"
                f"{link_line}"
            )
            send_telegram_message(msg)

    campaigns = scan_campaign_rss()
    for c in campaigns:
        fp = make_fingerprint(f"rss|{c['title']}|{c['link']}")
        if fp in seen:
            continue

        seen.add(fp)
        new_alerts_count += 1

        link_line = f'\n🔗 <a href="{c["link"]}">Kampanya Bağlantısı</a>' if c["link"] else ""
        msg = (
            f"📣 <b>Yeni Uçuş Kampanyası (RSS)</b>\n"
            f"<b>Kaynak:</b> {c['source']}\n"
            f"<b>Başlık:</b> {c['title']}"
            f"{link_line}"
        )
        send_telegram_message(msg)

    save_seen_alerts(seen)
    log(f"[DONE] Tarama tamamlandı. Yeni bildirim sayısı: {new_alerts_count}")


if __name__ == "__main__":
    run_bot()