# futsignal.py
# pip install requests pandas numpy
# Env: TG_TOKEN, TG_CHAT_ID. Sirf signal bhejta hai, koi order nahi lagata.

import os, csv, time, logging, threading, datetime as dt
from http.server import BaseHTTPRequestHandler, HTTPServer
from zoneinfo import ZoneInfo
import numpy as np
import pandas as pd
import requests

TG_TOKEN = os.environ["TG_TOKEN"]
TG_CHAT = os.environ["TG_CHAT_ID"]

TZ = ZoneInfo("Asia/Kolkata")
START, END = dt.time(4, 30), dt.time(23, 0)
HOUR = 3600
MAX_PER_DAY = 5
LOOKBACK, ATR_N = 20, 14
ADX_MIN, VOL_MULT, RANGE_ATR, STRONG, RR, MAX_RISK = 25, 2.5, 1.2, 0.7, 2.0, 0.015
MAX_STALE, MAX_SPREAD = 15 * 60, 0.003
POLL, WATCHDOG, HEARTBEAT = 30, 30 * 60, 6 * 3600
NEWS_BEFORE, NEWS_AFTER = 30 * 60, 60 * 60
NEWS_FILE, LOG_FILE = "news_big_events.csv", "signals_log.csv"
COLS = ["t", "open", "high", "low", "close", "volume"]

log = logging.getLogger("futsignal")
logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")


# ---------- Render health server ----------

class Ping(BaseHTTPRequestHandler):
    def do_GET(self):
        self.send_response(200)
        self.end_headers()
        self.wfile.write(b"ok")

    def log_message(self, *args):
        pass


def serve():
    HTTPServer(("0.0.0.0", int(os.environ.get("PORT", 10000))), Ping).serve_forever()


# ---------- Data ----------

def get_json(url, headers=None, **params):
    r = requests.get(url, params=params, headers=headers, timeout=10)
    r.raise_for_status()
    return r.json()


def binance(url, sym, interval="1h"):
    rows = get_json(url, symbol=sym, interval=interval, limit=300)
    df = pd.DataFrame(rows).iloc[:, :6]
    df.columns = COLS
    df = df.astype(float)
    df["t"] = (df["t"] // 1000).astype(int)
    return df


def bybit(sym, interval="60"):
    """Bybit linear (USDT perpetual) kline. Newest pehle aata hai, isliye ulta karte hain."""
    data = get_json("https://api.bybit.com/v5/market/kline",
                    category="linear", symbol=sym, interval=interval, limit=200)
    if data.get("retCode") != 0:
        raise RuntimeError("bybit error")
    rows = data["result"]["list"][::-1]
    df = pd.DataFrame(rows).iloc[:, :6]
    df.columns = COLS
    df = df.astype(float)
    df["t"] = (df["t"] // 1000).astype(int)
    return df


def coinbase(prod):
    rows = get_json(f"https://api.exchange.coinbase.com/products/{prod}/candles",
                    headers={"User-Agent": "futsignal"}, granularity=HOUR)
    df = pd.DataFrame(rows, columns=["t", "low", "high", "open", "close", "volume"])
    df = df.sort_values("t")[COLS].astype(float)
    df["t"] = df["t"].astype(int)
    return df


def kraken(pair):
    data = get_json("https://api.kraken.com/0/public/OHLC", pair=pair, interval=60)
    if data.get("error"):
        raise RuntimeError("kraken error")
    key = next(k for k in data["result"] if k != "last")
    df = pd.DataFrame(data["result"][key]).iloc[:, [0, 1, 2, 3, 4, 6]]
    df.columns = COLS
    df = df.astype(float)
    df["t"] = df["t"].astype(int)
    return df


SPOT = "https://api.binance.com/api/v3/klines"

ASSETS = {
    "BTC": {
        "sources": {
            "fut": lambda: bybit("BTCUSDT"),
            "spot": lambda: binance(SPOT, "BTCUSDT"),
            "cb": lambda: coinbase("BTC-USD"),
            "kr": lambda: kraken("XBTUSD"),
        },
        "need": 3,
        "trend_sym": "BTCUSDT",
    },
    "GOLD": {   # PAXG = gold proxy, sirf ek source
        "sources": {"fut": lambda: bybit("PAXGUSDT")},
        "need": 1,
        "trend_sym": "PAXGUSDT",
    },
}


def fetch_all(sources):
    out = {}
    for name, fn in sources.items():
        try:
            out[name] = fn()
        except Exception as e:
            log.warning("source %s fail (%s)", name, type(e).__name__)
    return out


def closed_row(df):
    """Sirf wo candle jo poori tarah band ho chuki hai."""
    done = df[df["t"] + HOUR <= time.time()]
    return done.iloc[-1] if len(done) else None


def trend(sym):
    """Pichle 20 din ka close average vs aaj ka live price (Bybit daily)."""
    data = get_json("https://api.bybit.com/v5/market/kline",
                    category="linear", symbol=sym, interval="D", limit=21)
    if data.get("retCode") != 0:
        return None
    closes = pd.Series([float(r[4]) for r in data["result"]["list"][::-1]])
    base, live = closes.iloc[:-1].mean(), closes.iloc[-1]
    if live > base:
        return "UP"
    if live < base:
        return "DOWN"
    return None


# ---------- Strategy ----------

def prep(df):
    d = df.copy()
    d["vol_avg"] = d.volume.rolling(LOOKBACK).mean()
    d["hi"] = d.high.rolling(LOOKBACK).max().shift(1)
    d["lo"] = d.low.rolling(LOOKBACK).min().shift(1)
    tr = pd.concat([d.high - d.low,
                    (d.high - d.close.shift()).abs(),
                    (d.low - d.close.shift()).abs()], axis=1).max(axis=1)
    d["atr"] = tr.rolling(ATR_N).mean()

    up, down = d.high.diff(), -d.low.diff()
    plus = pd.Series(np.where((up > down) & (up > 0), up, 0.0), index=d.index)
    minus = pd.Series(np.where((down > up) & (down > 0), down, 0.0), index=d.index)
    a = 1 / ATR_N
    atr_s = tr.ewm(alpha=a, adjust=False).mean()
    pdi = 100 * plus.ewm(alpha=a, adjust=False).mean() / atr_s
    mdi = 100 * minus.ewm(alpha=a, adjust=False).mean() / atr_s
    dx = 100 * (pdi - mdi).abs() / (pdi + mdi).replace(0, np.nan)
    d["adx"] = dx.ewm(alpha=a, adjust=False).mean()
    return d


def signal(c):
    """c = band ho chuki candle. Return LONG, SHORT ya None."""
    if any(pd.isna(v) for v in (c.vol_avg, c.hi, c.lo, c.atr, c.adx)):
        return None
    if c.adx < ADX_MIN:
        return None
    rng = c.high - c.low
    if rng <= 0 or rng < RANGE_ATR * c.atr:
        return None
    if c.volume <= VOL_MULT * c.vol_avg:
        return None
    pos = (c.close - c.low) / rng
    if c.close > c.hi and pos >= STRONG:
        return "LONG"
    if c.close < c.lo and pos <= 1 - STRONG:
        return "SHORT"
    return None


def make_trade(side, c):
    entry = c.close
    stop = c.low if side == "LONG" else c.high
    risk = abs(entry - stop)
    if risk <= 0 or risk / entry > MAX_RISK:
        return None
    tp = entry + RR * risk if side == "LONG" else entry - RR * risk
    return entry, stop, tp


# ---------- Telegram ----------

def tg(text):
    try:
        r = requests.post(f"https://api.telegram.org/bot{TG_TOKEN}/sendMessage",
                          json={"chat_id": TG_CHAT, "text": text[:4000]}, timeout=10)
        if not r.ok:
            log.warning("telegram status %s", r.status_code)
    except Exception as e:
        log.warning("telegram fail (%s)", type(e).__name__)


def updates(offset=None):
    params = {"timeout": 0}
    if offset is not None:
        params["offset"] = offset
    r = requests.get(f"https://api.telegram.org/bot{TG_TOKEN}/getUpdates",
                     params=params, timeout=10)
    return r.json().get("result", [])


def handle_commands(st):
    try:
        ups = updates(st["offset"])
    except Exception as e:
        log.warning("commands fail (%s)", type(e).__name__)
        return
    for u in ups:
        st["offset"] = u["update_id"] + 1
        msg = u.get("message") or {}
        if str(msg.get("chat", {}).get("id")) != str(TG_CHAT):
            continue
        cmd = (msg.get("text") or "").strip().lower()
        if cmd == "/stop":
            st["paused"] = True
            tg("Paused. /resume se chalu karo.")
        elif cmd == "/resume":
            st["paused"] = False
            tg("Chalu.")
        elif cmd == "/status":
            tg(f"Aaj: {st['count']}/{MAX_PER_DAY} | paused: {st['paused']}")


# ---------- News and log ----------

def in_news(now):
    if not os.path.exists(NEWS_FILE):
        return False
    with open(NEWS_FILE) as f:
        for row in csv.DictReader(f):
            try:
                e = dt.datetime.fromisoformat(row["event_time"].strip())
            except Exception:
                log.warning("news file mein galat row: %s", row)
                continue
            if e.tzinfo is None:
                e = e.replace(tzinfo=TZ)
            if e - dt.timedelta(seconds=NEWS_BEFORE) <= now <= e + dt.timedelta(seconds=NEWS_AFTER):
                return True
    return False


def log_signal(row):
    new = not os.path.exists(LOG_FILE)
    with open(LOG_FILE, "a", newline="") as f:
        w = csv.writer(f)
        if new:
            w.writerow(["time_utc", "asset", "side", "entry", "stop", "tp", "trend"])
        w.writerow(row)


# ---------- Check ----------

def check(name, cfg, st):
    frames = {k: prep(v) for k, v in fetch_all(cfg["sources"]).items()}
    closed = {}
    for k, d in frames.items():
        row = closed_row(d)
        if row is not None:
            closed[k] = row
    if "fut" not in closed or len(closed) < cfg["need"]:
        return

    times = {int(c.t) for c in closed.values()}
    if len(times) != 1:
        log.info("%s sources alag candle, skip", name)
        return
    t = times.pop()
    if time.time() - (t + HOUR) > MAX_STALE:
        log.warning("%s data purana, skip", name)
        return

    st["last_data"], st["alerted"] = time.time(), False

    prices = [c.close for c in closed.values()]
    if (max(prices) - min(prices)) / min(prices) > MAX_SPREAD:
        log.info("%s sources ke price mein farak, skip", name)
        return

    if st["seen"].get(name) == t:
        return
    st["seen"][name] = t

    sigs = [signal(c) for c in closed.values()]
    side = next((s for s in ("LONG", "SHORT") if sigs.count(s) >= cfg["need"]), None)
    if side is None:
        return

    tr = trend(cfg["trend_sym"])
    if (side, tr) not in {("LONG", "UP"), ("SHORT", "DOWN")}:
        log.info("%s %s, trend %s, skip", name, side, tr)
        return

    if st["paused"] or st["count"] >= MAX_PER_DAY:
        return

    trade = make_trade(side, closed["fut"])
    if trade is None:
        log.info("%s risk zyada, skip", name)
        return
    entry, stop, tp = trade
    st["count"] += 1
    now = dt.datetime.now(dt.timezone.utc)
    log_signal([now.isoformat(), name, side,
                round(entry, 2), round(stop, 2), round(tp, 2), tr])

    icon = "🟢" if side == "LONG" else "🔴"
    tg(f"{icon} {side} {name} (1h) | {sigs.count(side)}/{len(sigs)} sources\n"
       f"Entry: {entry:.2f}\nSL: {stop:.2f}\nTP ({RR}R): {tp:.2f}\n"
       f"Trend: {tr} | Aaj: {st['count']}/{MAX_PER_DAY}\n"
       f"Sirf signal, decision aapka.")


# ---------- Main ----------

def main():
    st = {"day": None, "count": 0, "paused": False, "offset": None, "seen": {},
          "last_data": time.time(), "alerted": False, "hb": time.time()}
    try:
        ups = updates()
        if ups:
            st["offset"] = ups[-1]["update_id"] + 1
    except Exception:
        pass
    tg(f"FutSignal start (1h). {START:%H:%M}-{END:%H:%M} IST, max {MAX_PER_DAY}/din. Sirf signal.\n"
       "Commands: /stop /resume /status")

    threading.Thread(target=serve, daemon=True).start()

    fails = 0
    while True:
        try:
            handle_commands(st)
            now = dt.datetime.now(TZ)
            if st["day"] != now.date():
                st.update(day=now.date(), count=0)

            active = START <= now.time() <= END and not in_news(now)
            if not active:
                st["last_data"], st["alerted"] = time.time(), False
            else:
                for name, cfg in ASSETS.items():
                    try:
                        check(name, cfg, st)
                    except Exception as e:
                        log.warning("%s error (%s)", name, type(e).__name__)
                if time.time() - st["last_data"] > WATCHDOG and not st["alerted"]:
                    tg("⚠️ 30 min se data nahi mila. Internet ya API check karein.")
                    st["alerted"] = True

            if time.time() - st["hb"] > HEARTBEAT:
                tg(f"✅ Bot zinda hai. Aaj: {st['count']}/{MAX_PER_DAY}")
                st["hb"] = time.time()
            fails = 0
        except Exception as e:
            fails += 1
            log.exception("cycle error")
            if fails in (1, 5):
                tg(f"⚠️ FutSignal error ({fails}): {type(e).__name__}")
            time.sleep(min(60 * fails, 600))
            continue
        time.sleep(POLL)


if __name__ == "__main__":
    main()
