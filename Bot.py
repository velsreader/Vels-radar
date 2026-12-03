import os
import html
import time
import threading
import traceback
import itertools
import requests
from http.server import HTTPServer, BaseHTTPRequestHandler
from socketserver import ThreadingMixIn
from collections import deque
from datetime import datetime, timezone, timedelta
from concurrent.futures import ThreadPoolExecutor

# ==========================================
# 1. ANTI-SPAM WHALE SETTINGS (BTC & GOLD)
# ==========================================
TELEGRAM_BOT_TOKEN = os.environ.get("TELEGRAM_BOT_TOKEN", "9056563999:AAGYtA3DQLWeL3thL_nnxZ5IXdc_ucBiK-Y").strip()
TELEGRAM_CHAT_ID = os.environ.get("TELEGRAM_CHAT_ID", "5113037629").strip()

MAX_TRADES_MEMORY = 1_000_000
INITIAL_BACKFILL_PAGES = 10
API_PAGE_LIMIT = 1000
HTTP_TIMEOUT = 10
RATE_LIMIT_PAUSE_SEC = 30

WHALE_COOLDOWN_SEC = 900       # Kisi bhi pair par 15 min minimum gap
SAME_DIR_LOCK_SEC = 1800      # Same direction (LONG/SHORT) ke liye 30 min lock
SWEEP_WINDOW_SEC = 900        # Sweep valid time window (15 min)
MAX_CANDLE_AGE_SEC = 180      # Stale candle data se alert rokne ke liye

SYMBOLS = {
    "BTCUSDT": {
        "name": "BITCOIN (BTC)",
        "cb_pair": "BTC-USD",
        "single_whale_usd": 1_200_000,
        "spot_whale_usd": 2_000_000,
        "fut_whale_usd": 5_000_000,
        "cb_inst_usd": 1_200_000,
        "mega_whale_usd": 9_000_000,
        "min_flow_usd": 2_500_000,
        "min_range_1h": 650.0,
        "sweep_buffer": 40.0,
    },
    "PAXGUSDT": {
        "name": "GOLD (XAU/PAXG)",
        "cb_pair": None,
        "single_whale_usd": 300_000,
        "spot_whale_usd": 500_000,
        "fut_whale_usd": 1_200_000,
        "cb_inst_usd": 0,
        "mega_whale_usd": 2_500_000,
        "min_flow_usd": 600_000,
        "min_range_1h": 16.0,
        "sweep_buffer": 1.4,
    },
}

SPOT_URL = "https://data-api.binance.vision/api/v3/aggTrades"
FUT_URL = "https://fapi.binance.com/fapi/v1/aggTrades"
CB_URL = "https://api.exchange.coinbase.com/products/{pair}/trades?limit=1000"
BYBIT_URL = "https://api.bybit.com/v5/market/recent-trade?category=linear&symbol={sym}&limit=1000"

IST = timezone(timedelta(hours=5, minutes=30))
last_alert_time = {sym: 0.0 for sym in SYMBOLS}
last_alert_dir = {sym: None for sym in SYMBOLS}
last_same_dir_time = {sym: 0.0 for sym in SYMBOLS}
slow_data_cache = {sym: {"last_update": 0.0, "data": None} for sym in SYMBOLS}
sweep_state = {sym: {"last_low_sweep": 0.0, "last_high_sweep": 0.0} for sym in SYMBOLS}
host_rate_limited_until = {}
state_lock = threading.Lock()


def create_memory():
    return {
        sym: {
            "spot": deque(maxlen=MAX_TRADES_MEMORY),
            "fut": deque(maxlen=MAX_TRADES_MEMORY),
            "cb_spot": deque(maxlen=MAX_TRADES_MEMORY if sym == "BTCUSDT" else 10),
            "bybit_fut": deque(maxlen=MAX_TRADES_MEMORY),
            "big_prints": deque(maxlen=200),
            "last_spot_id": None,
            "last_fut_id": None,
            "last_cb_id": None,
            "seen_bybit_ids": deque(maxlen=5000),
            "seen_bybit_set": set(),
            "single_whale_threshold": 0,
        }
        for sym in SYMBOLS
    }


trade_memory = create_memory()


def get_ist_now():
    return datetime.now(IST)


def last_n(dq, n):
    """Deque ke aakhri n items bina poori copy kiye."""
    return list(itertools.islice(reversed(dq), n))


# ==========================================
# 2. TELEGRAM WHALE ALERT SENDER
# ==========================================
def send_whale_alert(text):
    if not TELEGRAM_BOT_TOKEN or not TELEGRAM_CHAT_ID:
        print("Missing Telegram token or chat ID")
        return
    url = f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/sendMessage"
    payload = {
        "chat_id": TELEGRAM_CHAT_ID,
        "text": text,
        "parse_mode": "HTML",
        "disable_web_page_preview": True,
    }
    for attempt in range(2):
        try:
            r = requests.post(url, data=payload, timeout=HTTP_TIMEOUT)
            if r.status_code == 200:
                return
            print(f"Telegram status {r.status_code}: {r.text[:160]}")
        except Exception as e:
            print(f"Telegram send error: {e}")
        time.sleep(1 + attempt)


# ==========================================
# 3. MARKET DATA & WHALE PRINT TRACKER
# ==========================================
def safe_get_json(url):
    """Har host ka rate-limit alag handle karta hai."""
    host = url.split("/")[2]
    now = time.time()
    with state_lock:
        if now < host_rate_limited_until.get(host, 0.0):
            return None

    try:
        res = requests.get(url, headers={"User-Agent": "Mozilla/5.0"}, timeout=HTTP_TIMEOUT)
        if res.status_code == 200:
            return res.json()
        if res.status_code in (418, 429):
            with state_lock:
                host_rate_limited_until[host] = time.time() + RATE_LIMIT_PAUSE_SEC
            print(f"Rate limited ({res.status_code}) on {host}, {RATE_LIMIT_PAUSE_SEC}s skip")
        else:
            print(f"HTTP {res.status_code} on {host}")
    except Exception as e:
        print(f"Fetch error ({host}): {str(e)[:80]}")
    return None


def record_big_print(mem, venue, notional_usd, is_buy, price, ts_now):
    if notional_usd >= mem["single_whale_threshold"]:
        mem["big_prints"].append({
            "venue": venue,
            "usd": notional_usd,
            "side": "BUY" if is_buy else "SELL",
            "price": price,
            "time": ts_now,
        })


def append_binance_trades(mem, trades, venue, record_prints=True):
    ts_now = time.time()
    for t in trades:
        price = float(t["p"])
        qty = float(t["q"])
        notional = price * qty
        is_buy = not bool(t["m"])
        signed_usd = notional if is_buy else -notional
        mem[venue].append((signed_usd, notional, price))
        if record_prints:
            record_big_print(mem, venue.upper(), notional, is_buy, price, ts_now)


def fetch_historical_batch(base_url, symbol, pages):
    all_trades = []
    end_id = None
    for _ in range(pages):
        url = f"{base_url}?symbol={symbol}&limit={API_PAGE_LIMIT}"
        if end_id is not None:
            url += f"&fromId={max(0, end_id - API_PAGE_LIMIT)}"
        batch = safe_get_json(url)
        if not isinstance(batch, list) or not batch:
            break
        if end_id is not None:
            batch = [t for t in batch if t["a"] < end_id]
            if not batch:
                break
        all_trades = batch + all_trades
        end_id = batch[0]["a"]
        time.sleep(0.05)
    return all_trades


def fetch_new_trades(base_url, symbol, last_id, max_pages=25):
    out = []
    from_id = last_id + 1
    for _ in range(max_pages):
        batch = safe_get_json(f"{base_url}?symbol={symbol}&fromId={from_id}&limit={API_PAGE_LIMIT}")
        if not isinstance(batch, list) or not batch:
            break
        out.extend(batch)
        from_id = batch[-1]["a"] + 1
        if len(batch) < API_PAGE_LIMIT:
            break
        time.sleep(0.05)
    return out


def update_memory(symbol):
    mem = trade_memory[symbol]
    cfg = SYMBOLS[symbol]
    mem["single_whale_threshold"] = cfg["single_whale_usd"]
    ts_now = time.time()

    if mem["last_spot_id"] is None:
        s_init = fetch_historical_batch(SPOT_URL, symbol, INITIAL_BACKFILL_PAGES)
        if s_init:
            append_binance_trades(mem, s_init, "spot", record_prints=False)
            mem["last_spot_id"] = s_init[-1]["a"]

    if mem["last_fut_id"] is None:
        f_init = fetch_historical_batch(FUT_URL, symbol, INITIAL_BACKFILL_PAGES)
        if f_init:
            append_binance_trades(mem, f_init, "fut", record_prints=False)
            mem["last_fut_id"] = f_init[-1]["a"]

    if mem["last_spot_id"] is not None:
        s_new = fetch_new_trades(SPOT_URL, symbol, mem["last_spot_id"])
        if s_new:
            append_binance_trades(mem, s_new, "spot")
            mem["last_spot_id"] = s_new[-1]["a"]

    if mem["last_fut_id"] is not None:
        f_new = fetch_new_trades(FUT_URL, symbol, mem["last_fut_id"])
        if f_new:
            append_binance_trades(mem, f_new, "fut")
            mem["last_fut_id"] = f_new[-1]["a"]

    if cfg["cb_pair"]:
        cb = safe_get_json(CB_URL.format(pair=cfg["cb_pair"]))
        if isinstance(cb, list):
            for t in sorted(cb, key=lambda x: int(x["trade_id"])):
                tid = int(t["trade_id"])
                if mem["last_cb_id"] is None or tid > mem["last_cb_id"]:
                    price = float(t["price"])
                    notional = price * float(t["size"])
                    is_buy = (t["side"] == "buy")
                    signed_usd = notional if is_buy else -notional
                    mem["cb_spot"].append((signed_usd, notional))
                    mem["last_cb_id"] = tid
                    record_big_print(mem, "COINBASE", notional, is_buy, price, ts_now)

    bybit = safe_get_json(BYBIT_URL.format(sym=symbol))
    if isinstance(bybit, dict) and bybit.get("retCode") == 0:
        for t in reversed(bybit.get("result", {}).get("list", [])):
            eid = t.get("execId")
            if not eid or eid in mem["seen_bybit_set"]:
                continue
            if len(mem["seen_bybit_ids"]) == mem["seen_bybit_ids"].maxlen:
                mem["seen_bybit_set"].discard(mem["seen_bybit_ids"][0])
            mem["seen_bybit_ids"].append(eid)
            mem["seen_bybit_set"].add(eid)
            price = float(t["price"])
            notional = price * float(t["size"])
            is_buy = (t["side"] == "Buy")
            signed_usd = notional if is_buy else -notional
            mem["bybit_fut"].append((signed_usd, notional))
            record_big_print(mem, "BYBIT", notional, is_buy, price, ts_now)

    total = len(mem["spot"]) + len(mem["fut"]) + len(mem["bybit_fut"]) + len(mem["cb_spot"])
    return total >= 100


# ==========================================
# 4. STRUCTURE & ANTI-SPAM WHALE DETECTOR
# ==========================================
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


def fetch_klines(symbol, interval_bin, interval_bybit, limit=210):
    res = safe_get_json(
        f"https://data-api.binance.vision/api/v3/klines?symbol={symbol}&interval={interval_bin}&limit={limit}"
    )
    if isinstance(res, list) and len(res) >= 12:
        return [[float(k[1]), float(k[2]), float(k[3]), float(k[4]), float(k[0])] for k in res]

    byb = safe_get_json(
        f"https://api.bybit.com/v5/market/kline?category=linear&symbol={symbol}&interval={interval_bybit}&limit={limit}"
    )
    if isinstance(byb, dict) and byb.get("retCode") == 0:
        raw = list(reversed(byb.get("result", {}).get("list", [])))
        if len(raw) >= 12:
            return [[float(k[1]), float(k[2]), float(k[3]), float(k[4]), float(k[0])] for k in raw]
    return None


def get_structure(symbol):
    now = time.time()
    cached = slow_data_cache[symbol]
    if cached["data"] and (now - cached["last_update"] < 25):
        return cached["data"]

    with ThreadPoolExecutor(max_workers=3) as ex:
        f5 = ex.submit(fetch_klines, symbol, "5m", "5", 25)
        f1h = ex.submit(fetch_klines, symbol, "1h", "60", 210)
        f4h = ex.submit(fetch_klines, symbol, "4h", "240", 210)
        c5, c1h, c4h = f5.result(), f1h.result(), f4h.result()

    if not c5 or not c1h or not c4h:
        return None

    last_5m_open_sec = c5[-1][4] / 1000.0
    if (now - last_5m_open_sec) > (300 + MAX_CANDLE_AGE_SEC):
        return None

    current_price = c5[-1][3]
    recent_5m = c5[-10:-1]

    data = {
        "price": current_price,
        "swing_low_5m": min(x[2] for x in recent_5m),
        "swing_high_5m": max(x[1] for x in recent_5m),
        "last_5m_low": c5[-1][2],
        "last_5m_high": c5[-1][1],
        "range_1h": max(x[1] for x in c1h[-3:]) - min(x[2] for x in c1h[-3:]),
        "ema200_1h": calculate_ema([x[3] for x in c1h], 200),
        "ema200_4h": calculate_ema([x[3] for x in c4h], 200),
    }
    slow_data_cache[symbol] = {"last_update": now, "data": data}
    return data


def can_send_direction_alert(symbol, direction, now):
    if (now - last_alert_time[symbol]) < WHALE_COOLDOWN_SEC:
        return False
    if last_alert_dir[symbol] == direction and (now - last_same_dir_time[symbol]) < SAME_DIR_LOCK_SEC:
        return False
    return True


def detect_big_whale(symbol):
    cfg = SYMBOLS[symbol]
    mem = trade_memory[symbol]
    struct = get_structure(symbol)
    if not struct:
        return

    now = time.time()
    price = struct["price"]
    buf = cfg["sweep_buffer"]

    if struct["last_5m_low"] < (struct["swing_low_5m"] - buf) and price > (struct["swing_low_5m"] + buf * 0.2):
        sweep_state[symbol]["last_low_sweep"] = now
    if struct["last_5m_high"] > (struct["swing_high_5m"] + buf) and price < (struct["swing_high_5m"] - buf * 0.2):
        sweep_state[symbol]["last_high_sweep"] = now

    if (now - last_alert_time[symbol]) < WHALE_COOLDOWN_SEC:
        return
    if struct["range_1h"] < cfg["min_range_1h"]:
        return

    spot_slice = last_n(mem["spot"], 2000)
    fut_slice = last_n(mem["fut"], 2000)
    bybit_slice = last_n(mem["bybit_fut"], 2000)
    cb_slice = last_n(mem["cb_spot"], 800) if cfg["cb_pair"] else []

    spot_cvd = sum(x[0] for x in spot_slice)
    fut_cvd = sum(x[0] for x in fut_slice) + sum(x[0] for x in bybit_slice)
    cb_cvd = sum(x[0] for x in cb_slice)
    total_cvd = spot_cvd + fut_cvd + cb_cvd

    total_turnover = (
        sum(x[1] for x in spot_slice)
        + sum(x[1] for x in fut_slice)
        + sum(x[1] for x in bybit_slice)
        + sum(x[1] for x in cb_slice)
    )
    if total_turnover < cfg["min_flow_usd"]:
        return

    while mem["big_prints"] and (now - mem["big_prints"][0]["time"]) > 300:
        mem["big_prints"].popleft()
    top_print = max(mem["big_prints"], key=lambda p: p["usd"], default=None)

    recent_low_sweep = (now - sweep_state[symbol]["last_low_sweep"]) < SWEEP_WINDOW_SEC
    recent_high_sweep = (now - sweep_state[symbol]["last_high_sweep"]) < SWEEP_WINDOW_SEC

    whale_buy = (
        spot_cvd >= cfg["spot_whale_usd"]
        or fut_cvd >= cfg["fut_whale_usd"]
        or (cfg["cb_inst_usd"] > 0 and cb_cvd >= cfg["cb_inst_usd"])
    )
    whale_sell = (
        spot_cvd <= -cfg["spot_whale_usd"]
        or fut_cvd <= -cfg["fut_whale_usd"]
        or (cfg["cb_inst_usd"] > 0 and cb_cvd <= -cfg["cb_inst_usd"])
    )

    ema_bias = (
        "BULLISH 🟢" if (price > struct["ema200_1h"] and price > struct["ema200_4h"])
        else ("BEARISH 🔴" if (price < struct["ema200_1h"] and price < struct["ema200_4h"]) else "MIXED ⚖️")
    )

    candidates = []
    if recent_low_sweep and whale_buy:
        candidates.append((
            "LONG / BUY 🟢",
            "WHALE LOW SWEEP + BUYING",
            f"5m Low (${struct['swing_low_5m']:,.2f}) sweep aur reclaim ke baad bada whale buy flow!",
        ))
    if recent_high_sweep and whale_sell:
        candidates.append((
            "SHORT / SELL 🔴",
            "WHALE HIGH SWEEP + SELLING",
            f"5m High (${struct['swing_high_5m']:,.2f}) sweep aur rejection ke baad bada whale sell flow!",
        ))
    if abs(total_cvd) >= cfg["mega_whale_usd"]:
        candidates.append((
            "LONG / BUY 🟢" if total_cvd > 0 else "SHORT / SELL 🔴",
            "MEGA WHALE FLOW",
            "Extreme institutional whale volume flow confirm hua hai!",
        ))
    if top_print and (
        (top_print["side"] == "BUY" and total_cvd >= cfg["spot_whale_usd"])
        or (top_print["side"] == "SELL" and total_cvd <= -cfg["spot_whale_usd"])
    ):
        candidates.append((
            "LONG / BUY 🟢" if top_print["side"] == "BUY" else "SHORT / SELL 🔴",
            f"SINGLE WHALE ORDER (${top_print['usd']:,.0f})",
            f"{top_print['venue']} par ${top_print['usd']:,.0f} ka bada {top_print['side']} order + CVD alignment!",
        ))

    direction = None
    event_title = None
    reason = ""
    for cand_dir, cand_title, cand_reason in candidates:
        if can_send_direction_alert(symbol, cand_dir, now):
            direction, event_title, reason = cand_dir, cand_title, cand_reason
            break

    if event_title and direction:
        last_alert_time[symbol] = now
        last_alert_dir[symbol] = direction
        last_same_dir_time[symbol] = now

        print_line = (
            f"🐋 <b>Top Whale Print:</b> <code>${top_print['usd']:,.0f}</code> ({top_print['side']} @ {html.escape(top_print['venue'])})\n"
            if top_print else ""
        )
        msg = (
            f"🚨 <b>{html.escape(cfg['name'])} — {html.escape(event_title)}</b>\n"
            f"━━━━━━━━━━━━━━━━━━━━\n"
            f"📊 <b>Direction:</b> {direction}\n"
            f"💰 <b>Price:</b> <code>${price:,.2f}</code>\n"
            f"🏦 <b>Spot CVD:</b> <code>${spot_cvd:,.0f}</code>\n"
            f"⚡ <b>Futures CVD:</b> <code>${fut_cvd:,.0f}</code>\n"
            f"🇺🇸 <b>Coinbase CVD:</b> <code>${cb_cvd:,.0f}</code>\n"
            f"{print_line}"
            f"📏 <b>1H Range:</b> <code>${struct['range_1h']:,.2f}</code> | <b>EMA:</b> {ema_bias}\n"
            f"🧠 <b>Whale Note:</b> {html.escape(reason)}\n"
            f"🕒 <b>Time:</b> {get_ist_now().strftime('%I:%M:%S %p IST')}"
        )
        send_whale_alert(msg)


# ==========================================
# 5. KEEP-ALIVE SERVER & WHALE LOOP
# ==========================================
class HealthHandler(BaseHTTPRequestHandler):
    def do_GET(self):
        self.send_response(200)
        self.send_header("Content-type", "text/plain")
        self.end_headers()
        self.wfile.write(b"Anti-Spam Whale Radar Active")

    def log_message(self, format, *args):
        return


class ThreadedHTTPServer(ThreadingMixIn, HTTPServer):
    daemon_threads = True


def start_health_server():
    port = int(os.environ.get("PORT", 10000))
    try:
        server = ThreadedHTTPServer(("0.0.0.0", port), HealthHandler)
        server.serve_forever()
    except Exception as e:
        print(f"Health server warning: {e}")


if __name__ == "__main__":
    if not TELEGRAM_BOT_TOKEN or not TELEGRAM_CHAT_ID:
        raise SystemExit("Set TELEGRAM_BOT_TOKEN and TELEGRAM_CHAT_ID")

    threading.Thread(target=start_health_server, daemon=True).start()
    send_whale_alert("🛡️ <b>ANTI-SPAM WHALE RADAR LIVE (BTC & GOLD)</b>\nAb sirf confirmed bade whale alerts aayenge.")

    while True:
        try:
            for sym in SYMBOLS:
                if update_memory(sym):
                    detect_big_whale(sym)
        except Exception as e:
            print("Whale loop error:", e)
            traceback.print_exc()
            time.sleep(5)
        time.sleep(3)
