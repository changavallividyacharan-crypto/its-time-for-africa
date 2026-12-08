import os
import sqlite3
import urllib.parse
from datetime import datetime, timedelta
import requests

# ==========================================
# IT'S TIME FOR AFRICA - FAMILY DEAL SNIPER
# ==========================================
SERPAPI_KEY = os.environ.get("SERPAPI_KEY")
TELEGRAM_TOKEN = os.environ.get("TELEGRAM_TOKEN")
TELEGRAM_CHAT_ID = os.environ.get("TELEGRAM_CHAT_ID")

ORIGIN = "BLR"

# Target African Gateways
AFRICA_AIRPORTS = {
    "MRU": "Mauritius",
    "SEZ": "Seychelles (Mahé)",
    "CPT": "Cape Town, South Africa",
    "JRO": "Kilimanjaro, Tanzania (Safari)",
    "ZNZ": "Zanzibar, Tanzania (Beach)",
}

# Family passenger count (2 Adults + 1 Child)
ADULTS = 2
CHILDREN = 1

# "1" = Economy, "2" = Premium Economy (Add "3": "Business" if on a high-volume API plan)
CABIN_CLASSES = {
    "1": "Economy",
    "2": "Premium Economy",
}

# Hard Family Total Price Ceilings (INR for 2 Adults + 1 Child)
# Triggers an alert if a fare drops under these targets OR beats typical price by >= 25%
ECONOMY_CEILINGS = {
    "MRU": 125000,   # ~₹41.5k per person round-trip
    "SEZ": 125000,   # ~₹41.5k per person round-trip
    "JRO": 145000,   # ~₹48k per person round-trip
    "ZNZ": 145000,   # ~₹48k per person round-trip
    "CPT": 195000,   # ~₹65k per person round-trip
}

NORMAL_DEAL_PCT = 25          # >= 25% below Google's typical family range
MISTAKE_FARE_PCT = 50         # >= 50% off -> Urgent Mistake Fare banner
TRIP_LENGTH_DAYS = 9          # Ideal 9-day family holiday window
MAX_LAYOVER_MINUTES = 300     # Max 5-hour layover, no overnight airport stays

DB_PATH = "africa_history.db"
TRANSIT_ADVISORY_HUBS = {"LHR", "FRA", "CDG", "AMS", "JNB"}


# ==========================================
# DATABASE (DEDUPLICATION MEMORY)
# ==========================================
def init_db():
    conn = sqlite3.connect(DB_PATH)
    conn.execute("""
        CREATE TABLE IF NOT EXISTS sent_africa_alerts (
            deal_key TEXT PRIMARY KEY,
            route TEXT,
            cabin TEXT,
            total_price INTEGER,
            discount_pct INTEGER,
            sent_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        )
    """)
    conn.commit()
    return conn


# ==========================================
# ROLLING 9-DAY FAMILY WINDOWS (NEXT 7 MONTHS)
# ==========================================
def generate_family_windows():
    """Generates bi-weekly 9-day windows (Tue/Wed departures) over the next 7 months."""
    windows = []
    today = datetime.utcnow().date()
    for days_ahead in range(35, 211, 30):
        out_date = today + timedelta(days=days_ahead)
        # Shift to Tuesday/Wednesday where international promos & error fares load
        while out_date.weekday() not in (1, 2):
            out_date += timedelta(days=1)
        ret_date = out_date + timedelta(days=TRIP_LENGTH_DAYS)
        windows.append((out_date.strftime("%Y-%m-%d"), ret_date.strftime("%Y-%m-%d")))
    return windows


# ==========================================
# GOOGLE FLIGHTS DEEP LINK & TELEGRAM DISPATCH
# ==========================================
def build_google_flights_url(dest: str, out_date: str, ret_date: str, cabin_name: str) -> str:
    cabin_txt = f" in {cabin_name}" if cabin_name != "Economy" else ""
    pax_txt = f" for {ADULTS} adults and {CHILDREN} child" if CHILDREN else f" for {ADULTS} adults"
    query = f"Flights from {ORIGIN} to {dest} on {out_date} return {ret_date}{cabin_txt}{pax_txt}"
    return f"https://www.google.com/travel/flights?q={urllib.parse.quote(query)}&curr=INR&hl=en"


def send_telegram(message: str):
    if not TELEGRAM_TOKEN or not TELEGRAM_CHAT_ID:
        return
    url = f"https://api.telegram.org/bot{TELEGRAM_TOKEN}/sendMessage"
    requests.post(
        url,
        json={
            "chat_id": TELEGRAM_CHAT_ID,
            "text": message,
            "parse_mode": "Markdown",
            "disable_web_page_preview": True,
        },
        timeout=15,
    )


# ==========================================
# FAMILY TRANSIT & ITINERARY VALIDATOR
# ==========================================
def validate_family_itinerary(option: dict):
    """Ensures max 1 stop, layover <= 5 hrs, no overnight layover, and flags transit hubs."""
    flights = option.get("flights", [])
    if not flights or len(flights) > 2:
        return False, ""

    layovers = option.get("layovers", [])
    stop_code = "Direct"
    advisory = ""

    for layover in layovers:
        if layover.get("duration", 0) > MAX_LAYOVER_MINUTES:
            return False, ""
        if layover.get("overnight"):
            return False, ""
        stop_code = layover.get("id", "1 stop")
        if stop_code in TRANSIT_ADVISORY_HUBS:
            advisory = f"\n⚠️ _Note: Transits via {stop_code} (check transit rules if changing terminals)._"

    stop_label = "Nonstop" if not layovers else f"1 stop via {stop_code}"
    return True, f"{stop_label}{advisory}"


# ==========================================
# MAIN SCANNER ENGINE
# ==========================================
def run_africa_scanner():
    if not SERPAPI_KEY:
        raise ValueError("Missing SERPAPI_KEY environment variable.")

    conn = init_db()
    windows = generate_family_windows()
    total_pax = ADULTS + CHILDREN
    print(f"[{datetime.utcnow()}] It's time for Africa scanning {len(windows)} windows for {total_pax} passengers...")

    for dest_code, dest_label in AFRICA_AIRPORTS.items():
        for out_date, ret_date in windows:
            for cabin_code, cabin_name in CABIN_CLASSES.items():
                params = {
                    "engine": "google_flights",
                    "departure_id": ORIGIN,
                    "arrival_id": dest_code,
                    "outbound_date": out_date,
                    "return_date": ret_date,
                    "adults": ADULTS,
                    "children": CHILDREN,
                    "travel_class": cabin_code,
                    "currency": "INR",
                    "stops": "2",  # 1 stop or fewer
                    "api_key": SERPAPI_KEY,
                }

                try:
                    resp = requests.get("https://serpapi.com/search", params=params, timeout=25)
                    data = resp.json()
                except Exception as e:
                    print(f"Error querying {ORIGIN}-{dest_code}: {e}")
                    continue

                insights = data.get("price_insights", {})
                typical_range = insights.get("typical_price_range", [])
                candidates = data.get("best_flights", []) + data.get("other_flights", [])

                if not candidates:
                    continue

                typical_low = typical_range[0] if typical_range else 0
                base_ceiling = ECONOMY_CEILINGS.get(dest_code, 150000)
                ceiling = base_ceiling if cabin_code == "1" else int(base_ceiling * 1.75)

                for option in candidates:
                    is_valid, stop_info = validate_family_itinerary(option)
                    if not is_valid:
                        continue

                    total_price = option.get("price")
                    if not total_price:
                        continue

                    discount_pct = (
                        round(((typical_low - total_price) / typical_low) * 100)
                        if typical_low > total_price
                        else 0
                    )

                    beats_pct = discount_pct >= NORMAL_DEAL_PCT
                    beats_ceiling = total_price <= ceiling

                    if not (beats_pct or beats_ceiling):
                        continue

                    deal_key = f"AFRICA-{dest_code}-{cabin_code}-{out_date}-{ret_date}-{total_price}"
                    if conn.execute("SELECT 1 FROM sent_africa_alerts WHERE deal_key = ?", (deal_key,)).fetchone():
                        continue

                    airline = option["flights"][0].get("airline", "Multiple Airlines")
                    per_person_est = round(total_price / total_pax)
                    booking_url = build_google_flights_url(dest_code, out_date, ret_date, cabin_name)

                    is_mistake = discount_pct >= MISTAKE_FARE_PCT or total_price <= (ceiling * 0.72)
                    header = (
                        "🚨 *IT'S TIME FOR AFRICA — MISTAKE FARE* 🚨"
                        if is_mistake
                        else "🌍 *IT'S TIME FOR AFRICA — AMAZING DEAL*"
                    )
                    tag = f"{discount_pct}% OFF" if discount_pct >= NORMAL_DEAL_PCT else "BELOW TARGET PRICE"
                    typical_txt = f" _(Typical Family: ₹{typical_low:,}+)_" if typical_low else ""

                    msg = (
                        f"{header}\n"
                        f"*{ORIGIN} → {dest_label}* | *{cabin_name}* ({tag})\n\n"
                        f"👨‍👩‍👧 *Family Total ({ADULTS}A + {CHILDREN}C):* ₹{total_price:,}\n"
                        f"👤 *Per Person Avg:* ~₹{per_person_est:,}{typical_txt}\n"
                        f"📅 *Dates ({TRIP_LENGTH_DAYS} Days):* {out_date} → {ret_date}\n"
                        f"🛫 *Carrier:* {airline} ({stop_info})\n\n"
                        f"👉 [Snipe Family Fare on Google Flights]({booking_url})"
                    )

                    send_telegram(msg)
                    conn.execute(
                        "INSERT INTO sent_africa_alerts (deal_key, route, cabin, total_price, discount_pct) VALUES (?, ?, ?, ?, ?)",
                        (deal_key, f"{ORIGIN}-{dest_code}", cabin_name, total_price, discount_pct),
                    )
                    conn.commit()
                    break

    conn.close()


if __name__ == "__main__":
    run_africa_scanner()