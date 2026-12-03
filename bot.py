import os
import requests
import time
import threading
import traceback
from http.server import HTTPServer, BaseHTTPRequestHandler
from socketserver import ThreadingMixIn
from collections import deque
from datetime import datetime, timezone, timedelta
from concurrent.futures import ThreadPoolExecutor

# ==========================================
# 1. TELEGRAM SETTINGS
# ==========================================
TELEGRAM_BOT_TOKEN = os.environ.get("TELEGRAM_BOT_TOKEN", "9056563999:AAF6eL8F6ktfN8dUg0pwPRzgEz_xC43Diqw")
TELEGRAM_CHAT_ID = os.environ.get("TELEGRAM_CHAT_ID", "5113037629")

# ==========================================
# 2. 10 LAKH TRADES, SIDEWAYS & WHALE THRESHOLDS
# ==========================================
MAX_TRADES_MEMORY = 1000000
INITIAL_BACKFILL_PAGES = 15

SYMBOLS = {
    "BTCUSDT": {
        "name": "BITCOIN (BTC)",
        "cb_pair": "BTC-USD",
        "fut_whale_usd": 4500000,
        "spot_whale_usd": 1800000,
        "cb_inst_usd": 1000000,
        "mega_whale_usd": 8000000,
        "min_range_1h": 800.0,
        "sweep_buffer": 45.0
    },
    "PAXGUSDT": {
        "name": "GOLD (XAU/PAXG)",
        "cb_pair": None,
        "fut_whale_usd": 1000000,
        "spot_whale_usd": 400000,
        "cb_inst_usd": 0,
        "mega_whale_usd": 2000000,
        "min_range_1h": 18.0,
        "sweep_buffer": 1.8
    }
}

MARKET_MOVING_NEWS = ["CPI", "Non-Farm", "FOMC", "Federal Funds Rate", "Powell", "GDP"]
DUPLICATE_LOCK_SECONDS = 300
WHALE_MEMORY_EXPIRY = 7200
ACTIVE_START_HOUR_IST = 4
ACTIVE_END_HOUR_IST = 23
NEWS_BUFFER_MINUTES = 30

last_alert_time = {"BTCUSDT": 0, "PAXGUSDT": 0}
active_whale_state = {"BTCUSDT": {"dir": None, "time": 0}, "PAXGUSDT": {"dir": None, "time": 0}}
slow_data_cache = {"BTCUSDT": {"last_update": 0, "data": None}, "PAXGUSDT": {"last_update": 0, "data": None}}
sweep_history = {"BTCUSDT": {"last_low_sweep_time": 0, "last_high_sweep_time": 0}, "PAXGUSDT": {"last_low_sweep_time": 0, "last_high_sweep_time": 0}}


def create_empty_memory():
    return {
        "BTCUSDT": {
            "spot": deque(maxlen=MAX_TRADES_MEMORY),
            "fut": deque(maxlen=MAX_TRADES_MEMORY),
            "cb_spot": deque(maxlen=MAX_TRADES_MEMORY),
            "bybit_fut": deque(maxlen=MAX_TRADES_MEMORY),
            "last_spot_id": None,
            "last_fut_id": None,
            "last_cb_id": None,
            "seen_bybit_ids": deque(maxlen=5000),
            "initialized": False
        },
        "PAXGUSDT": {
            "spot": deque(maxlen=MAX_TRADES_MEMORY),
            "fut": deque(maxlen=MAX_TRADES_MEMORY),
            "cb_spot": deque(maxlen=10),
            "bybit_fut": deque(maxlen=MAX_TRADES_MEMORY),
            "last_spot_id": None,
            "last_fut_id": None,
            "last_cb_id": None,
            "seen_bybit_ids": deque(maxlen=5000),
            "initialized": False
        }
    }


trade_memory = create_empty_memory()
cached_mega_news = []
last_news_fetch = 0
news_pause_notified = False
connection_lost = False
manual_pause = False
last_error_alert = {}
last_recorded_error = "Koi error nahi — Sab theek chal raha hai ✅"
bot_start_time = time.time()


def get_ist_now():
    return datetime.now(timezone(timedelta(hours=5, minutes=30)))


def send_telegram(text):
    url = f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN.strip()}/sendMessage"
    payload = {"chat_id": TELEGRAM_CHAT_ID, "text": text, "parse_mode": "HTML"}
    for _ in range(2):
        try:
            r = requests.post(url, data=payload, timeout=10)
            if r.status_code == 200:
                return
        except Exception as e:
            print(f"Telegram Error: {e}")
            time.sleep(1)


def report_error_with_solution(error_key, problem_title, exact_error, solution_text):
    global last_recorded_error
    last_recorded_error = f"{problem_title}: {exact_error}"
    now = time.time()
    if now - last_error_alert.get(error_key, 0) < 900:
        return
    last_error_alert[error_key] = now

    msg = (
        f"🆘 <b>APEX RADAR ERROR — {problem_title}</b>\n"
        f"━━━━━━━━━━━━━━━━━━━━\n"
        f"❌ <b>Gadbad Kya Hai:</b> <code>{exact_error}</code>\n\n"
        f"🛠️ <b>Iska Hal (Solution):</b>\n{solution_text}\n"
        f"💡 <i>Remote Fix ke liye <b>/fix</b> ya check karne ke liye <b>/status</b> bhejein.</i>\n"
        f"🕒 <b>Time:</b> {get_ist_now().strftime('%I:%M %p IST')}"
    )
    print(f"\n[ERROR]: {problem_title} -> {exact_error}\n")
    send_telegram(msg)


def telegram_remote_listener():
    global manual_pause, trade_memory, slow_data_cache, active_whale_state, last_error_alert, last_recorded_error, connection_lost
    offset = 0
    base_url = f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN.strip()}/getUpdates"

    while True:
        try:
            res = requests.get(base_url, params={"offset": offset, "timeout": 20}, timeout=25)
            if res.status_code == 200:
                updates = res.json().get("result", [])
                for upd in updates:
                    offset = upd["update_id"] + 1
                    msg = upd.get("message", {})
                    chat_id = str(msg.get("chat", {}).get("id", ""))
                    text = msg.get("text", "").strip()

                    if chat_id != str(TELEGRAM_CHAT_ID) or not text:
                        continue

                    cmd = text.lower()

                    if cmd in ["/start", "/status"]:
                        uptime_mins = int((time.time() - bot_start_time) / 60)
                        btc_scans = len(trade_memory["BTCUSDT"]["spot"]) + len(trade_memory["BTCUSDT"]["fut"]) + len(trade_memory["BTCUSDT"]["cb_spot"]) + len(trade_memory["BTCUSDT"]["bybit_fut"])
                        gold_scans = len(trade_memory["PAXGUSDT"]["spot"]) + len(trade_memory["PAXGUSDT"]["fut"]) + len(trade_memory["PAXGUSDT"]["bybit_fut"])
                        state_txt = "⏸️ PAUSED (Manual)" if manual_pause else ("🔴 Connection Issue" if connection_lost else "🟢 ACTIVE (Multi-TF Engine)")

                        send_telegram(
                            f"👑 <b>APEX RADAR — LIVE HEALTH REPORT</b>\n"
                            f"━━━━━━━━━━━━━━━━━━━━\n"
                            f"⚡ <b>Status:</b> {state_txt}\n"
                            f"⏱️ <b>Uptime:</b> {uptime_mins} mins\n"
                            f"₿ <b>BTC Scanned:</b> {btc_scans:,} / 10,00,000\n"
                            f"🥇 <b>Gold Scanned:</b> {gold_scans:,} / 10,00,000\n"
                            f"🎯 <b>BTC Limits:</b> Spot ${SYMBOLS['BTCUSDT']['spot_whale_usd']:,} | Fut ${SYMBOLS['BTCUSDT']['fut_whale_usd']:,} | Chop &lt;${SYMBOLS['BTCUSDT']['min_range_1h']}\n"
                            f"🎯 <b>Gold Limits:</b> Spot ${SYMBOLS['PAXGUSDT']['spot_whale_usd']:,} | Fut ${SYMBOLS['PAXGUSDT']['fut_whale_usd']:,} | Chop &lt;${SYMBOLS['PAXGUSDT']['min_range_1h']}\n"
                            f"🩺 <b>Last Error:</b> <code>{last_recorded_error}</code>\n"
                            f"🎮 <b>Commands:</b> /fix | /set | /pause | /resume | /help"
                        )

                    elif cmd == "/fix":
                        slow_data_cache = {"BTCUSDT": {"last_update": 0, "data": None}, "PAXGUSDT": {"last_update": 0, "data": None}}
                        active_whale_state = {"BTCUSDT": {"dir": None, "time": 0}, "PAXGUSDT": {"dir": None, "time": 0}}
                        last_error_alert.clear()
                        connection_lost = False
                        manual_pause = False
                        last_recorded_error = "Koi error nahi — /fix se reset kiya gaya ✅"
                        send_telegram(
                            "🛠️ <b>APEX RADAR — AUTO-HEAL COMPLETE!</b>\n"
                            "• Purana cache, sweep locks aur error memory saaf kar di gayi hai.\n"
                            "• Multi-Timeframe Institutional Engine fresh data ke saath active hai."
                        )

                    elif cmd == "/hardreset":
                        trade_memory = create_empty_memory()
                        last_error_alert.clear()
                        connection_lost = False
                        send_telegram("🔄 <b>FULL MEMORY RESET!</b> 10 Lakh trades memory shuru se reload ho rahi hai...")

                    elif cmd == "/pause":
                        manual_pause = True
                        send_telegram("⏸️ <b>Alerts Paused!</b> Dobara chalu karne ke liye <b>/resume</b> bhejein.")

                    elif cmd == "/resume":
                        manual_pause = False
                        send_telegram("▶️ <b>Alerts Resumed!</b> Apex Institutional Radar waapas active hai.")

                    elif cmd.startswith("/set "):
                        parts = cmd.split()
                        if len(parts) == 3:
                            try:
                                key, val = parts[1], float(parts[2])
                                val = int(val) if val.is_integer() else val
                                mapping = {
                                    "btc_spot": ("BTCUSDT", "spot_whale_usd", "BTC Spot"),
                                    "btc_fut": ("BTCUSDT", "fut_whale_usd", "BTC Futures"),
                                    "btc_cb": ("BTCUSDT", "cb_inst_usd", "BlackRock/Coinbase Spot"),
                                    "btc_chop": ("BTCUSDT", "min_range_1h", "BTC 1H Sideways Range"),
                                    "gold_spot": ("PAXGUSDT", "spot_whale_usd", "Gold Spot"),
                                    "gold_fut": ("PAXGUSDT", "fut_whale_usd", "Gold Futures"),
                                    "gold_chop": ("PAXGUSDT", "min_range_1h", "Gold 1H Sideways Range")
                                }
                                if key in mapping:
                                    sym, field, label = mapping[key]
                                    SYMBOLS[sym][field] = val
                                    send_telegram(f"✅ <b>Setting Updated!</b>\n{label} ka naya limit ab <b>${val:,}</b> set ho gaya hai.")
                                else:
                                    send_telegram("❌ Galat naam! Use karein: <code>btc_spot</code>, <code>btc_fut</code>, <code>btc_cb</code>, <code>btc_chop</code>, <code>gold_spot</code>, <code>gold_fut</code>, ya <code>gold_chop</code>")
                            except ValueError:
                                send_telegram("❌ Number galat hai! Sahi tareeka: <code>/set gold_chop 20</code>")
                        else:
                            send_telegram("❌ Sahi tareeka: <code>/set btc_spot 1500000</code>")

                    elif cmd == "/help":
                        send_telegram(
                            "🎮 <b>APEX RADAR — REMOTE COMMANDS</b>\n"
                            "━━━━━━━━━━━━━━━━━━━━\n"
                            "• <b>/status</b> — Bot health, scan count aur error check karein\n"
                            "• <b>/fix</b> — Atakne par cache aur errors turant theek karein\n"
                            "• <b>/hardreset</b> — 10 Lakh memory ko zero se restart karein\n"
                            "• <b>/pause</b> — Alerts temporary band karein\n"
                            "• <b>/resume</b> — Alerts dobara chalu karein\n"
                            "• <b>/set gold_chop 20</b> — Sideways ya Whale limit badlein"
                        )
        except Exception:
            time.sleep(5)
        time.sleep(1)


def safe_get_json(url, silent=False):
    global last_recorded_error
    try:
        headers = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64)"}
        res = requests.get(url, headers=headers, timeout=10)
        if res.status_code == 200:
            return res.json()
        elif not silent:
            last_recorded_error = f"HTTP {res.status_code} on {url.split('/')[2]}"
            if res.status_code in [418, 429]:
                report_error_with_solution(
                    "rate_limit", "Rate Limit Warning",
                    f"Zyada requests (Code {res.status_code})",
                    "1. Bot khud speed adjust kar raha hai. Telegram par /fix bhej sakte hain."
                )
    except Exception as e:
        if not silent:
            last_recorded_error = f"Fetch Error: {str(e)[:60]}"
    return None


def fetch_historical_batch(base_url, symbol, pages=15):
    all_trades = []
    end_id = None
    for _ in range(pages):
        url = f"{base_url}?symbol={symbol}&limit=1000"
        if end_id is not None:
            url += f"&fromId={max(0, end_id - 1000)}"
        batch = safe_get_json(url, silent=True)
        if not isinstance(batch, list) or not batch:
            break
        if end_id is not None:
            batch = [t for t in batch if t['a'] < end_id]
        if not batch:
            break
        all_trades = batch + all_trades
        end_id = batch[0]['a']
        time.sleep(0.15)
    return all_trades


def update_10lakh_multi_exchange_memory(symbol):
    mem = trade_memory[symbol]
    cfg = SYMBOLS[symbol]
    spot_url = "https://data-api.binance.vision/api/v3/aggTrades"
    fut_url = "https://fapi.binance.com/fapi/v1/aggTrades"

    if not mem["initialized"]:
        print(f"⏳ {symbol}: Shuruati Institutional Trades load ho rahe hain...")
        s_init = fetch_historical_batch(spot_url, symbol, INITIAL_BACKFILL_PAGES)
        f_init = fetch_historical_batch(fut_url, symbol, INITIAL_BACKFILL_PAGES)

        if isinstance(s_init, list) and s_init:
            for t in s_init:
                val = float(t['p']) * float(t['q']) * (1 if not t['m'] else -1)
                mem["spot"].append((val, float(t['p'])))
            mem["last_spot_id"] = s_init[-1]['a']

        if isinstance(f_init, list) and f_init:
            for t in f_init:
                val = float(t['p']) * float(t['q']) * (1 if not t['m'] else -1)
                mem["fut"].append((val, float(t['p'])))
            mem["last_fut_id"] = f_init[-1]['a']

        mem["initialized"] = True
        print(f"✅ {symbol}: Initialized! ({len(mem['spot'])} Spot / {len(mem['fut'])} Fut)")

    urls = {
        "b_spot": f"{spot_url}?symbol={symbol}&fromId={mem['last_spot_id'] + 1}&limit=1000" if mem["last_spot_id"] else f"{spot_url}?symbol={symbol}&limit=1000",
        "b_fut": f"{fut_url}?symbol={symbol}&fromId={mem['last_fut_id'] + 1}&limit=1000" if mem["last_fut_id"] else f"{fut_url}?symbol={symbol}&limit=1000",
        "bybit": f"https://api.bybit.com/v5/market/recent-trade?category=linear&symbol={symbol}&limit=1000"
    }
    if cfg["cb_pair"]:
        urls["coinbase"] = f"https://api.exchange.coinbase.com/products/{cfg['cb_pair']}/trades?limit=1000"

    results = {}
    with ThreadPoolExecutor(max_workers=4) as executor:
        future_map = {executor.submit(safe_get_json, u, True): k for k, u in urls.items()}
        for fut in future_map:
            key = future_map[fut]
            results[key] = fut.result()

    s_new = results.get("b_spot")
    if isinstance(s_new, list) and s_new:
        for t in s_new:
            val = float(t['p']) * float(t['q']) * (1 if not t['m'] else -1)
            mem["spot"].append((val, float(t['p'])))
        mem["last_spot_id"] = s_new[-1]['a']

    f_new = results.get("b_fut")
    if isinstance(f_new, list) and f_new:
        for t in f_new:
            val = float(t['p']) * float(t['q']) * (1 if not t['m'] else -1)
            mem["fut"].append((val, float(t['p'])))
        mem["last_fut_id"] = f_new[-1]['a']

    cb_new = results.get("coinbase")
    if isinstance(cb_new, list) and cb_new:
        cb_sorted = sorted(cb_new, key=lambda x: int(x['trade_id']))
        for t in cb_sorted:
            tid = int(t['trade_id'])
            if mem["last_cb_id"] is None or tid > mem["last_cb_id"]:
                side_mult = 1 if t['side'] == 'buy' else -1
                val = float(t['price']) * float(t['size']) * side_mult
                mem["cb_spot"].append(val)
                mem["last_cb_id"] = tid

    bybit_raw = results.get("bybit")
    if isinstance(bybit_raw, dict) and bybit_raw.get("retCode") == 0:
        b_list = bybit_raw.get("result", {}).get("list", [])
        for t in reversed(b_list):
            eid = t.get("execId")
            if eid and eid not in mem["seen_bybit_ids"]:
                mem["seen_bybit_ids"].append(eid)
                side_mult = 1 if t['side'] == 'Buy' else -1
                val = float(t['price']) * float(t['size']) * side_mult
                mem["bybit_fut"].append(val)

    total_loaded = len(mem["spot"]) + len(mem["fut"]) + len(mem["bybit_fut"]) + len(mem["cb_spot"])
    return total_loaded >= 200


def fetch_market_moving_news():
    global cached_mega_news, last_news_fetch
    now = time.time()
    if now - last_news_fetch < 3600 and cached_mega_news:
        return cached_mega_news

    res = safe_get_json("https://nfs.faireconomy.media/ff_calendar_thisweek.json", silent=True)
    if isinstance(res, list):
        filtered = []
        for item in res:
            try:
                if item.get("country") == "USD" and item.get("impact") == "High":
                    title = item.get("title", "")
                    if any(word.lower() in title.lower() for word in MARKET_MOVING_NEWS):
                        dt = datetime.fromisoformat(item["date"])
                        filtered.append({"title": title, "timestamp": dt.timestamp()})
            except Exception:
                continue
        cached_mega_news = filtered
        last_news_fetch = now
    return cached_mega_news


def is_mega_news_window():
    global news_pause_notified
    events = fetch_market_moving_news()
    now_ts = time.time()
    buffer_sec = NEWS_BUFFER_MINUTES * 60

    for ev in events:
        diff = ev["timestamp"] - now_ts
        if -buffer_sec <= diff <= buffer_sec:
            if not news_pause_notified:
                mins_left = int(diff / 60)
                status = f"{mins_left} min mein aane wali hai" if mins_left > 0 else "abhi release hui hai"
                send_telegram(
                    f"🚨 <b>MEGA NEWS SHIELD — APEX RADAR PAUSED</b>\n"
                    f"💣 <b>Event:</b> {ev['title']} ({status})\n"
                    f"🛡️ <i>Agle {NEWS_BUFFER_MINUTES} min tak alerts band hain.</i>"
                )
                news_pause_notified = True
            return True

    if news_pause_notified:
        send_telegram("✅ <b>Mega News Over — Apex Institutional Radar Resumed!</b>")
        news_pause_notified = False
    return False


def calculate_ema(prices, period=200):
    if not prices:
        return 0.0
    if len(prices) < period:
        return sum(prices) / len(prices)
    mult = 2 / (period + 1)
    ema = sum(prices[:period]) / period
    for p in prices[period:]:
        ema = (p - ema) * mult + ema
    return ema


def fetch_klines_with_fallback(symbol, interval_bin, interval_bybit, limit=210):
    bin_url = f"https://data-api.binance.vision/api/v3/klines?symbol={symbol}&interval={interval_bin}&limit={limit}"
    res = safe_get_json(bin_url, silent=True)
    if isinstance(res, list) and len(res) >= 12:
        return [[float(k[1]), float(k[2]), float(k[3]), float(k[4])] for k in res]

    byb_url = f"https://api.bybit.com/v5/market/kline?category=linear&symbol={symbol}&interval={interval_bybit}&limit={limit}"
    byb = safe_get_json(byb_url, silent=True)
    if isinstance(byb, dict) and byb.get("retCode") == 0:
        raw_list = byb.get("result", {}).get("list", [])
        if len(raw_list) >= 12:
            ordered = list(reversed(raw_list))
            return [[float(k[1]), float(k[2]), float(k[3]), float(k[4])] for k in ordered]
    return None


def get_slow_structure_data(symbol):
    now = time.time()
    if slow_data_cache[symbol]["data"] and (now - slow_data_cache[symbol]["last_update"] < 30):
        return slow_data_cache[symbol]["data"]

    with ThreadPoolExecutor(max_workers=4) as ex:
        f5 = ex.submit(fetch
