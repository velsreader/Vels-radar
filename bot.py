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
TELEGRAM_BOT_TOKEN = "9056563999:AAF6eL8F6ktfN8dUg0pwPRzgEz_xC43Diqw"
TELEGRAM_CHAT_ID = "5113037629"

# ==========================================
# 2. 10 LAKH TRADES, SIDEWAYS & WHALE THRESHOLDS
# ==========================================
MAX_TRADES_MEMORY = 1000000
INITIAL_BACKFILL_PAGES = 25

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
    try:
        headers = {"User-Agent": "Mozilla/5.0"}
        res = requests.get(url, headers=headers, timeout=10)
        if res.status_code == 200:
            return res.json()
        elif not silent:
            if res.status_code == 451:
                report_error_with_solution(
                    "geo_block", "Location Block (Error 451)",
                    "Exchange ne is server/IP ko block kiya hai",
                    "1. Render mein Region Frankfurt (Europe) ya Singapore select karein."
                )
            elif res.status_code in [418, 429]:
                report_error_with_solution(
                    "rate_limit", "Rate Limit Warning",
                    f"Zyada requests (Code {res.status_code})",
                    "1. Bot khud speed adjust kar raha hai. Telegram par /fix bhej sakte hain."
                )
    except requests.exceptions.ConnectionError:
        if not silent:
            report_error_with_solution(
                "conn_error", "Connection Issue",
                "Exchange server se connection nahi ban pa raha",
                "1. Server auto-retry kar raha hai."
            )
    except Exception:
        pass
    return None


def fetch_historical_batch(base_url, symbol, pages=25):
    all_trades = []
    end_id = None
    for _ in range(pages):
        url = f"{base_url}?symbol={symbol}&limit=1000"
        if end_id is not None:
            url += f"&fromId={max(0, end_id - 1000)}"
        batch = safe_get_json(url)
        if not isinstance(batch, list) or not batch:
            break
        if end_id is not None:
            batch = [t for t in batch if t['a'] < end_id]
        if not batch:
            break
        all_trades = batch + all_trades
        end_id = batch[0]['a']
        time.sleep(0.2)
    return all_trades


def update_10lakh_multi_exchange_memory(symbol):
    mem = trade_memory[symbol]
    cfg = SYMBOLS[symbol]
    spot_url = "https://api.binance.com/api/v3/aggTrades"
    fut_url = "https://fapi.binance.com/fapi/v1/aggTrades"

    if not mem["initialized"]:
        print(f"⏳ {symbol}: Shuruati 25,000 Institutional Trades load ho rahe hain...")
        s_init = fetch_historical_batch(spot_url, symbol, INITIAL_BACKFILL_PAGES)
        f_init = fetch_historical_batch(fut_url, symbol, INITIAL_BACKFILL_PAGES)

        if not s_init or not f_init:
            return False

        for t in s_init:
            val = float(t['p']) * float(t['q']) * (1 if not t['m'] else -1)
            mem["spot"].append((val, float(t['p'])))
        mem["last_spot_id"] = s_init[-1]['a']

        for t in f_init:
            val = float(t['p']) * float(t['q']) * (1 if not t['m'] else -1)
            mem["fut"].append((val, float(t['p'])))
        mem["last_fut_id"] = f_init[-1]['a']

        mem["initialized"] = True
        print(f"✅ {symbol}: Ready! ({len(mem['spot'])} Spot / {len(mem['fut'])} Fut loaded)")
        return True

    urls = {
        "b_spot": f"{spot_url}?symbol={symbol}&fromId={mem['last_spot_id'] + 1}&limit=1000",
        "b_fut": f"{fut_url}?symbol={symbol}&fromId={mem['last_fut_id'] + 1}&limit=1000",
        "bybit": f"https://api.bybit.com/v5/market/recent-trade?category=linear&symbol={symbol}&limit=1000"
    }
    if cfg["cb_pair"]:
        urls["coinbase"] = f"https://api.exchange.coinbase.com/products/{cfg['cb_pair']}/trades?limit=1000"

    results = {}
    with ThreadPoolExecutor(max_workers=4) as executor:
        future_map = {executor.submit(safe_get_json, u, (k in ["coinbase", "bybit"])): k for k, u in urls.items()}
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

    return len(mem["spot"]) >= 500 and len(mem["fut"]) >= 500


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


def get_slow_structure_data(symbol):
    now = time.time()
    if slow_data_cache[symbol]["data"] and (now - slow_data_cache[symbol]["last_update"] < 30):
        return slow_data_cache[symbol]["data"]

    urls = {
        "c5": f"https://fapi.binance.com/fapi/v1/klines?symbol={symbol}&interval=5m&limit=20",
        "c15": f"https://fapi.binance.com/fapi/v1/klines?symbol={symbol}&interval=15m&limit=210",
        "c1h": f"https://fapi.binance.com/fapi/v1/klines?symbol={symbol}&interval=1h&limit=210",
        "c4h": f"https://fapi.binance.com/fapi/v1/klines?symbol={symbol}&interval=4h&limit=210"
    }
    k_res = {}
    with ThreadPoolExecutor(max_workers=4) as ex:
        f_map = {ex.submit(safe_get_json, u, True): k for k, u in urls.items()}
        for f in f_map:
            k_res[f_map[f]] = f.result()

    c5, c15, c1h, c4h = k_res.get("c5"), k_res.get("c15"), k_res.get("c1h"), k_res.get("c4h")
    if not isinstance(c5, list) or len(c5) < 12 or not isinstance(c15, list) or len(c15) < 20:
        return slow_data_cache[symbol]["data"]

    high_1h_range = max(float(c[2]) for c in c5[-12:])
    low_1h_range = min(float(c[3]) for c in c5[-12:])
    range_1h = high_1h_range - low_1h_range

    prev_5m_high = float(c5[-2][2])
    prev_5m_low = float(c5[-2][3])

    prev_15m_high = max(float(c[2]) for c in c5[-4:-1])
    prev_15m_low = min(float(c[3]) for c in c5[-4:-1])
    curr_high = float(c5[-1][2])
    curr_low = float(c5[-1][3])

    bullish_fvg = float(c5[-2][3]) > float(c5[-4][2])
    bearish_fvg = float(c5[-2][2]) < float(c5[-4][3])
    ema_15m = calculate_ema([float(c[4]) for c in c15], 200)
    avg_atr = sum(float(c[2]) - float(c[3]) for c in c5[-12:]) / 12

    prev_1h_high = max(float(c[2]) for c in c1h[-3:-1]) if (isinstance(c1h, list) and len(c1h) >= 4) else prev_15m_high
    prev_1h_low = min(float(c[3]) for c in c1h[-3:-1]) if (isinstance(c1h, list) and len(c1h) >= 4) else prev_15m_low
    curr_1h_high = float(c1h[-1][2]) if isinstance(c1h, list) and c1h else curr_high
    curr_1h_low = float(c1h[-1][3]) if isinstance(c1h, list) and c1h else curr_low
    ema_1h = calculate_ema([float(c[4]) for c in c1h], 200) if isinstance(c1h, list) and c1h else ema_15m

    prev_2h_high = max(float(c[2]) for c in c1h[-5:-1]) if (isinstance(c1h, list) and len(c1h) >= 6) else prev_1h_high
    prev_2h_low = min(float(c[3]) for c in c1h[-5:-1]) if (isinstance(c1h, list) and len(c1h) >= 6) else prev_1h_low
    c2h_closes = [float(c1h[i][4]) for i in range(1, len(c1h), 2)] if isinstance(c1h, list) else []
    ema_2h = calculate_ema(c2h_closes, 100) if c2h_closes else ema_1h

    prev_4h_high = max(float(c[2]) for c in c4h[-3:-1]) if (isinstance(c4h, list) and len(c4h) >= 4) else prev_2h_high
    prev_4h_low = min(float(c[3]) for c in c4h[-3:-1]) if (isinstance(c4h, list) and len(c4h) >= 4) else prev_2h_low
    curr_4h_high = float(c4h[-1][2]) if isinstance(c4h, list) and c4h else curr_1h_high
    curr_4h_low = float(c4h[-1][3]) if isinstance(c4h, list) and c4h else curr_1h_low
    ema_4h = calculate_ema([float(c[4]) for c in c4h], 200) if isinstance(c4h, list) and c4h else ema_2h

    premium_data = safe_get_json(f"https://fapi.binance.com/fapi/v1/premiumIndex?symbol={symbol}", silent=True)
    funding_rate = float(premium_data.get("lastFundingRate", 0)) if isinstance(premium_data, dict) else 0.0

    oi_hist = safe_get_json(f"https://fapi.binance.com/futures/data/openInterestHist?symbol={symbol}&period=5m&limit=2", silent=True)
    oi_change = (float(oi_hist[-1]['sumOpenInterest']) - float(oi_hist[-2]['sumOpenInterest'])) if (isinstance(oi_hist, list) and len(oi_hist) >= 2) else 0

    result = {
        "range_1h": range_1h, "atr": avg_atr, "funding": funding_rate,
        "oi_change": oi_change, "bull_fvg": bullish_fvg, "bear_fvg": bearish_fvg,
        "ema_15m": ema_15m, "ema_1h": ema_1h, "ema_2h": ema_2h, "ema_4h": ema_4h,
        "prev_5m_high": prev_5m_high, "prev_5m_low": prev_5m_low,
        "prev_15m_high": prev_15m_high, "prev_15m_low": prev_15m_low,
        "prev_1h_high": prev_1h_high, "prev_1h_low": prev_1h_low,
        "prev_2h_high": prev_2h_high, "prev_2h_low": prev_2h_low,
        "prev_4h_high": prev_4h_high, "prev_4h_low": prev_4h_low,
        "curr_high": max(curr_high, curr_1h_high),
        "curr_low": min(curr_low, curr_1h_low),
        "curr_4h_high": curr_4h_high, "curr_4h_low": curr_4h_low
    }
    slow_data_cache[symbol] = {"last_update": now, "data": result}
    return result


def get_full_xray_data(symbol):
    struct = get_slow_structure_data(symbol)
    if not struct:
        return None

    if not update_10lakh_multi_exchange_memory(symbol):
        return None

    book = safe_get_json(f"https://fapi.binance.com/fapi/v1/depth?symbol={symbol}&limit=25")
    if not isinstance(book, dict) or "bids" not in book:
        return None

    mem = trade_memory[symbol]
    spot_dq = mem["spot"]
    fut_dq = mem["fut"]
    cb_dq = mem["cb_spot"]
    bybit_dq = mem["bybit_fut"]

    s_len = len(spot_dq)
    f_len = len(fut_dq)
    price = fut_dq[-1][1]
    total_scanned = s_len + f_len + len(cb_dq) + len(bybit_dq)

    s_mid = s_len // 2
    spot_cvd_old = 0.0
    spot_cvd_new = 0.0
    for i, item in enumerate(spot_dq):
        if i < s_mid:
            spot_cvd_old += item[0]
        else:
            spot_cvd_new += item[0]
    spot_cvd_total = spot_cvd_old + spot_cvd_new

    f_mid = f_len // 2
    fut_cvd_old = 0.0
    fut_cvd_new = 0.0
    for i, item in enumerate(fut_dq):
        if i < f_mid:
            fut_cvd_old += item[0]
        else:
            fut_cvd_new += item[0]
    fut_cvd_total = fut_cvd_old + fut_cvd_new

    cb_spot_cvd = sum(cb_dq)
    bybit_fut_cvd = sum(bybit_dq)

    sustained_buy = (spot_cvd_old > 0 and spot_cvd_new > 0 and fut_cvd_new > 0)
    sustained_sell = (spot_cvd_old < 0 and spot_cvd_new < 0 and fut_cvd_new < 0)

    bid_liq = sum(float(b[0]) * float(b[1]) for b in book['bids'])
    ask_liq = sum(float(a[0]) * float(a[1]) for a in book['asks'])
    book_ratio = round(bid_liq / ask_liq, 2) if ask_liq > 0 else 1.0

    bull_emas = sum([
        price > struct["ema_15m"],
        price > struct["ema_1h"],
        price > struct["ema_2h"],
        price > struct["ema_4h"]
    ])
    bear_emas = sum([
        price < struct["ema_15m"],
        price < struct["ema_1h"],
        price < struct["ema_2h"],
        price < struct["ema_4h"]
    ])

    data = {
        "price": price, "spot_cvd": spot_cvd_total, "fut_cvd": fut_cvd_total,
        "spot_cvd_new": spot_cvd_new, "spot_cvd_old": spot_cvd_old,
        "cb_spot_cvd": cb_spot_cvd, "bybit_fut_cvd": bybit_fut_cvd,
        "sustained_buy": sustained_buy, "sustained_sell": sustained_sell,
        "book_ratio": book_ratio, "total_scanned": total_scanned,
        "bull_emas": bull_emas, "bear_emas": bear_emas
    }
    data.update(struct)
    return data


class ThreadedHTTPServer(ThreadingMixIn, HTTPServer):
    daemon_threads = True


class HealthHandler(BaseHTTPRequestHandler):
    def do_GET(self):
        self.send_response(200)
        self.end_headers()
        self.wfile.write(b"APEX INSTITUTIONAL RADAR ACTIVE!")
    def log_message(self, format, *args):
        pass


threading.Thread(
    target=lambda: ThreadedHTTPServer(("0.0.0.0", int(os.environ.get("PORT", 10000))), HealthHandler).serve_forever(),
    daemon=True
).start()
threading.Thread(target=telegram_remote_listener, daemon=True).start()

print("👑 APEX INSTITUTIONAL RADAR (10-Lakh Multi-TF Engine) Started...")
send_telegram(
    "👑 <b>APEX INSTITUTIONAL RADAR ACTIVE!</b>\n"
    "• Anti-Spam Shield: 5m Lock + Chop Filter (BTC &lt;$800 | Gold &lt;$18)\n"
    "• Double-Sweep &amp; Absorption Reversal Engine ON\n"
    "• Commands: <b>/status</b> | <b>/fix</b> | <b>/set</b> | <b>/help</b>"
)

while True:
    try:
        if manual_pause:
            time.sleep(5)
            continue

        ist_now = get_ist_now()

        if is_mega_news_window():
            time.sleep(30)
            continue

        if ist_now.hour < ACTIVE_START_HOUR_IST or (ist_now.hour == ACTIVE_END_HOUR_IST and ist_now.minute > 30):
            time.sleep(60)
            continue

        for symbol, cfg in SYMBOLS.items():
            now = time.time()
            d = get_full_xray_data(symbol)

            if d is None:
                connection_lost = True
                time.sleep(5)
                continue

            if connection_lost:
                send_telegram("🟢 <b>Connection Restored — Apex Institutional Radar Running!</b>")
                connection_lost = False

            coin = cfg["name"]
            price = d["price"]
            scan_k = f"{d['total_scanned']:,}"
            timestamp = ist_now.strftime("%I:%M %p IST")
            sh = sweep_history[symbol]

            inst_tag = ""
            if cfg["cb_pair"]:
                if d["cb_spot_cvd"] >= cfg["cb_inst_usd"]:
                    inst_tag = f"\n🏦 <b>US Inst / BlackRock Spot:</b> +${d['cb_spot_cvd']:,.0f} (Coinbase Buying)"
                elif d["cb_spot_cvd"] <= -cfg["cb_inst_usd"]:
                    inst_tag = f"\n🏦 <b>US Inst / BlackRock Spot:</b> -${abs(d['cb_spot_cvd']):,.0f} (Coinbase Selling)"

            if active_whale_state[symbol]["dir"] and (now - active_whale_state[symbol]["time"] > WHALE_MEMORY_EXPIRY):
                active_whale_state[symbol] = {"dir": None, "time": 0}

            w_dir = active_whale_state[symbol]["dir"]
            if w_dir == "BUY" and d["fut_cvd"] <= -(cfg["fut_whale_usd"] * 0.75) and d["spot_cvd"] < 0:
                send_telegram(
                    f"🚨 <b>WHALE EXITING LONG / PROFIT BOOKING — {coin}</b>\n"
                    f"━━━━━━━━━━━━━━━━━━━━\n"
                    f"⚠️ <i>Badi whale maal bech kar nikal rahi hai — SL tight karein!</i>\n"
                    f"💰 <b>Price:</b> ${price:,.2f} | <b>Spot Flow:</b> ${d['spot_cvd']:+,.0f}{inst_tag}\n"
                    f"🔍 <b>Scanned:</b> {scan_k} Trades | 🕒 {timestamp}"
                )
                active_whale_state[symbol] = {"dir": None, "time": 0}
                last_alert_time[symbol] = now
                continue

            elif w_dir == "SELL" and d["fut_cvd"] >= (cfg["fut_whale_usd"] * 0.75) and d["spot_cvd"] > 0:
                send_telegram(
                    f"🚨 <b>WHALE COVERING SHORT (EXIT) — {coin}</b>\n"
                    f"━━━━━━━━━━━━━━━━━━━━\n"
                    f"⚠️ <i>Short karne wali badi whale exit le rahi hai!</i>\n"
                    f"💰 <b>Price:</b> ${price:,.2f} | <b>Spot Flow:</b> ${d['spot_cvd']:+,.0f}{inst_tag}\n"
                    f"🔍 <b>Scanned:</b> {scan_k} Trades | 🕒 {timestamp}"
                )
                active_whale_state[symbol] = {"dir": None, "time": 0}
                last_alert_time[symbol] = now
                continue

            if now - last_alert_time[symbol] < DUPLICATE_LOCK_SECONDS:
                continue

            if d["range_1h"] < cfg["min_range_1h"]:
                continue

            swept_lows = []
            if d["curr_low"] < d["prev_5m_low"] and price > (d["prev_5m_low"] + (cfg["sweep_buffer"] * 0.6)):
                swept_lows.append(("5m", d["prev_5m_low"]))
            if d["curr_low"] < d["prev_15m_low"] and price > (d["prev_15m_low"] + cfg["sweep_buffer"]):
                swept_lows.append(("15m", d["prev_15m_low"]))
            if d["curr_low"] < d["prev_1h_low"] and price > (d["prev_1h_low"] + cfg["sweep_buffer"]):
                swept_lows.append(("1H", d["prev_1h_low"]))
            if d["curr_low"] < d["prev_2h_low"] and price > (d["prev_2h_low"] + cfg["sweep_buffer"]):
                swept_lows.append(("2H", d["prev_2h_low"]))
            if min(d["curr_low"], d["curr_4h_low"]) < d["prev_4h_low"] and price > (d["prev_4h_low"] + cfg["sweep_buffer"]):
                swept_lows.append(("4H", d["prev_4h_low"]))

            real_buy_absorption = (d["spot_cvd_new"] > 0 and d["spot_cvd_new"] > d["spot_cvd_old"])

            if swept_lows and (d["spot_cvd"] >= cfg["spot_whale_usd"] or real_buy_absorption) and d["book_ratio"] >= 1.25:
                tf_names = "+".join([x[0] for x in swept_lows])
                lowest_swept = min(x[1] for x in swept_lows)

                is_double_sweep = any(x[0] in ["2H", "4H"] for x in swept_lows) and (now - sh["last_low_sweep_time"] < 7200)
                sh["last_low_sweep_time"] = now

                if d["bear_emas"] == 4 and not any(x[0] in ["2H", "4H"] for x in swept_lows):
                    pass
                else:
                    sl = round(min(d["curr_low"], d["curr_4h_low"]) - (cfg["sweep_buffer"] * 0.4), 2)
                    tp = round(price + (abs(price - sl) * 2.5), 2)
                    title_tag = "👑 DOUBLE-SWEEP REAL REVERSAL (BUY)" if is_double_sweep else f"🦈 {tf_names} LIQUIDITY SWEEP (BUY)"
                    conf_score = 98 if (is_double_sweep or any(x[0] in ["2H", "4H"] for x in swept_lows)) else 95

                    send_telegram(
                        f"<b>{title_tag} — {coin}</b>\n"
                        f"━━━━━━━━━━━━━━━━━━━━\n"
                        f"🎯 <b>Swept Levels:</b> {tf_names} Low (${lowest_swept:,.2f}) + Absorption Reclaim\n"
                        f"🔥 <b>Confidence:</b> {conf_score}/100 | <b>EMA Align:</b> {d['bull_emas']}/4 Bullish\n"
                        f"💰 <b>Ref Price:</b> ${price:,.2f} | 🛑 <b>SL:</b> ${sl:,.2f} | 🎯 <b>1:2.5 TP:</b> ${tp:,.2f}\n"
                        f"📊 <b>Spot CVD:</b> ${d['spot_cvd']:+,.0f} | <b>Fresh Flow:</b> ${d['spot_cvd_new']:+,.0f}{inst_tag}\n"
                        f"⚖️ <b>Book:</b> {d['book_ratio']}x Buyers | 🔍 <b>Scanned:</b> {scan_k}\n"
                        f"🕒 <b>Time:</b> {timestamp}"
                    )
                    active_whale_state[symbol] = {"dir": "BUY", "time": now}
                    last_alert_time[symbol] = now
                    continue

            swept_highs = []
            if d["curr_high"] > d["prev_5m_high"] and price < (d["prev_5m_high"] - (cfg["sweep_buffer"] * 0.6)):
                swept_highs.append(("5m", d["prev_5m_high"]))
            if d["curr_high"] > d["prev_15m_high"] and price < (d["prev_15m_high"] - cfg["sweep_buffer"]):
                swept_highs.append(("15m", d["prev_15m_high"]))
            if d["curr_high"] > d["prev_1h_high"] and price < (d["prev_1h_high"] - cfg["sweep_buffer"]):
                swept_highs.append(("1H", d["prev_1h_high"]))
            if d["curr_high"] > d["prev_2h_high"] and price < (d["prev_2h_high"] - cfg["sweep_buffer"]):
                swept_highs.append(("2H", d["prev_2h_high"]))
            if max(d["curr_high"], d["curr_4h_high"]) > d["prev_4h_high"] and price < (d["prev_4h_high"] - cfg["sweep_buffer"]):
                swept_highs.append(("4H", d["prev_4h_high"]))

            real_sell_absorption = (d["spot_cvd_new"] < 0 and d["spot_cvd_new"] < d["spot_cvd_old"])

            if swept_highs and (d["spot_cvd"] <= -cfg["spot_whale_usd"] or real_sell_absorption) and d["book_ratio"] <= 0.80:
                tf_names = "+".join([x[0] for x in swept_highs])
                highest_swept = max(x[1] for x in swept_highs)

                is_double_sweep = any(x[0] in ["2H", "4H"] for x in swept_highs) and (now - sh["last_high_sweep_time"] < 7200)
                sh["last_high_sweep_time"] = now

                if d["bull_emas"] == 4 and not any(x[0] in ["2H", "4H"] for x in swept_highs):
                    pass
                else:
                    sl = round(max(d["curr_high"], d["curr_4h_high"]) + (cfg["sweep_buffer"] * 0.4), 2)
                    tp = round(price - (abs(sl - price) * 2.5), 2)
                    title_tag = "👑 DOUBLE-SWEEP REAL REVERSAL (SELL)" if is_double_sweep else f"🦈 {tf_names} LIQUIDITY SWEEP (SELL)"
                    conf_score = 98 if (is_double_sweep or any(x[0] in ["2H", "4H"] for x in swept_highs)) else 95

                    send_telegram(
                        f"<b>{title_tag} — {coin}</b>\n"
                        f"━━━━━━━━━━━━━━━━━━━━\n"
                        f"🎯 <b>Swept Levels:</b> {tf_names} High (${highest_swept:,.2f}) + Distribution Reject\n"
                        f"🔥 <b>Confidence:</b> {conf_score}/100 | <b>EMA Align:</b> {d['bear_emas']}/4 Bearish\n"
                        f"💰 <b>Ref Price:</b> ${price:,.2f} | 🛑 <b>SL:</b> ${sl:,.2f} | 🎯 <b>1:2.5 TP:</b> ${tp:,.2f}\n"
                        f"📊 <b>Spot CVD:</b> ${d['spot_cvd']:+,.0f} | <b>Fresh Flow:</b> ${d['spot_cvd_new']:+,.0f}{inst_tag}\n"
                        f"⚖️ <b>Book:</b> {d['book_ratio']}x Sellers | 🔍 <b>Scanned:</b> {scan_k}\n"
                        f"🕒 <b>Time:</b> {timestamp}"
                    )
                    active_whale_state[symbol] = {"dir": "SELL", "time": now}
                    last_alert_time[symbol] = now
                    continue

            score = 0
            if d["fut_cvd"] > 0 and d["spot_cvd"] > 0:
                if abs(d["fut_cvd"]) >= cfg["fut_whale_usd"]: score += 20
                if abs(d["spot_cvd"]) >= cfg["spot_whale_usd"]: score += 25
                if d["sustained_buy"]: score += 15
                score += (d["bull_emas"] * 5)
                if d["funding"] < 0.0003: score += 10
                if d["bull_fvg"] or d["book_ratio"] >= 1.25: score += 10
                if d["oi_change"] > 0: score += 5
                if d["bybit_fut_cvd"] > 0: score += 5
                if cfg["cb_pair"] and d["cb_spot_cvd"] >= cfg["cb_inst_usd"]: score += 10

                if score >= 90:
                    sl = round(price - (d["atr"] * 1.2), 2)
                    tp = round(price + (d["atr"] * 3.0), 2)
                    label = "🏦 MEGA INSTITUTIONAL TREND (BUY)" if (abs(d["spot_cvd"]) >= cfg["mega_whale_usd"] or inst_tag) else "⚡ BIG WHALE MOMENTUM (BUY)"
                    active_whale_state[symbol] = {"dir": "BUY", "time": now}
                    send_telegram(
                        f"<b>{label} — {coin}</b>\n"
                        f"━━━━━━━━━━━━━━━━━━━━\n"
                        f"🔥 <b>Score:</b> {min(score, 100)}/100 | <b>MTF EMA:</b> {d['bull_emas']}/4 Bullish\n"
                        f"💰 <b>Price:</b> ${price:,.2f} | 🛑 <b>SL:</b> ${sl:,.2f} | 🎯 <b>1:2.5 TP:</b> ${tp:,.2f}\n"
                        f"📊 <b>Binance Spot:</b> ${d['spot_cvd']:+,.0f} | <b>Fut:</b> ${d['fut_cvd']:+,.0f}\n"
                        f"🌐 <b>Bybit Fut:</b> ${d['bybit_fut_cvd']:+,.0f}{inst_tag}\n"
                        f"⚖️ <b>Book:</b> {d['book_ratio']}x | <b>FVG:</b> {'Yes' if d['bull_fvg'] else 'No'}\n"
                        f"🔍 <b>Scanned:</b> {scan_k} Trades | 🕒 {timestamp}"
                    )
                    last_alert_time[symbol] = now

            elif d["fut_cvd"] < 0 and d["spot_cvd"] < 0:
                if abs(d["fut_cvd"]) >= cfg["fut_whale_usd"]: score += 20
                if abs(d["spot_cvd"]) >= cfg["spot_whale_usd"]: score += 25
                if d["sustained_sell"]: score += 15
                score += (d["bear_emas"] * 5)
                if d["funding"] > -0.0003: score += 10
                if d["bear_fvg"] or d["book_ratio"] <= 0.80: score += 10
                if d["oi_change"] > 0: score += 5
                if d["bybit_fut_cvd"] < 0: score += 5
                if cfg["cb_pair"] and d["cb_spot_cvd"] <= -cfg["cb_inst_usd"]: score += 10

                if score >= 90:
                    sl = round(price + (d["atr"] * 1.2), 2)
                    tp = round(price - (d["atr"] * 3.0), 2)
                    label = "🏦 MEGA INSTITUTIONAL TREND (SELL)" if (abs(d["spot_cvd"]) >= cfg["mega_whale_usd"] or inst_tag) else "⚡ BIG WHALE MOMENTUM (SELL)"
                    active_whale_state[symbol] = {"dir": "SELL", "time": now}
                    send_telegram(
                        f"<b>{label} — {coin}</b>\n"
                        f"━━━━━━━━━━━━━━━━━━━━\n"
                        f"🔥 <b>Score:</b> {min(score, 100)}/100 | <b>MTF EMA:</b> {d['bear_emas']}/4 Bearish\n"
                        f"💰 <b>Price:</b> ${price:,.2f} | 🛑 <b>SL:</b> ${sl:,.2f} | 🎯 <b>1:2.5 TP:</b> ${tp:,.2f}\n"
                        f"📊 <b>Binance Spot:</b> ${d['spot_cvd']:+,.0f} | <b>Fut:</b> ${d['fut_cvd']:+,.0f}\n"
                        f"🌐 <b>Bybit Fut:</b> ${d['bybit_fut_cvd']:+,.0f}{inst_tag}\n"
                        f"⚖️ <b>Book:</b> {d['book_ratio']}x | <b>FVG:</b> {'Yes' if d['bear_fvg'] else 'No'}\n"
                        f"🔍 <b>Scanned:</b> {scan_k} Trades | 🕒 {timestamp}"
                    )
                    last_alert_time[symbol] = now

    except Exception as fatal_err:
        err_details = traceback.format_exc().splitlines()[-1]
        report_error_with_solution(
            "fatal_crash", "Code Logic Crash", err_details,
            "1. Telegram par /fix bhej kar dekhein.\n2. Bot 10 sec mein khud restart ho jayega."
        )
        time.sleep(10)

    time.sleep(5)
