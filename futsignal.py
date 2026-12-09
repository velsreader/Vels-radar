import os
import time
import logging
import requests
import pandas as pd
import yfinance as yf
import ccxt
from datetime import datetime, timezone

logging.basicConfig(level=logging.INFO, format="%(asctime)s | %(levelname)s | %(message)s", datefmt="%H:%M:%S")
log = logging.getLogger("futsignal")

TELEGRAM_TOKEN = os.getenv("TG_TOKEN", "").strip()
TELEGRAM_CHAT_ID = os.getenv("TG_CHAT_ID", "").strip()

if not TELEGRAM_TOKEN or not TELEGRAM_CHAT_ID:
    log.warning("TG_TOKEN / TG_CHAT_ID env me nahi mila. Telegram skip hoga.")

SYMBOLS = {"GOLD": "GC=F", "BTC": "BTC/USDT", "ETH": "ETH/USDT", "SOL": "SOL/USDT"}

def normalize_ohlc(df: pd.DataFrame) -> pd.DataFrame:
    df = df.copy()
    df.columns = [str(c).lower() for c in df.columns]
    if "time" in df.columns:
        s = pd.to_numeric(df["time"], errors="coerce")
        if s.notna().all() and (s > 1e12).all():
            df["time"] = pd.to_datetime(s, unit="ms", utc=True)
        elif s.notna().all() and (s > 1e9).all():
            df["time"] = pd.to_datetime(s, unit="s", utc=True)
        else:
            df["time"] = pd.to_datetime(df["time"], utc=True, errors="coerce")
    df = df.dropna(subset=["time"])
    for c in ["open", "high", "low", "close", "volume"]:
        df[c] = pd.to_numeric(df[c], errors="coerce")
    df = df.dropna(subset=["open", "high", "low", "close"]).sort_values("time")
    return df[["time", "open", "high", "low", "close", "volume"]].reset_index(drop=True)

def get_data(symbol: str):
    try:
        raw = yf.Ticker(symbol).history(period="5d", interval="15m", auto_adjust=False)
        if raw is not None and len(raw) >= 50:
            raw = raw.reset_index()
            raw.columns = [str(c).lower() for c in raw.columns]
            tcol = "datetime" if "datetime" in raw.columns else "date"
            df = pd.DataFrame({"time": raw[tcol], "open": raw["open"], "high": raw["high"], "low": raw["low"], "close": raw["close"], "volume": raw.get("volume", 0)})
            df = normalize_ohlc(df)
            if len(df) >= 50:
                log.info(f"{symbol}: Yahoo se {len(df)} candles mile")
                return df
    except Exception as e:
        log.warning(f"{symbol}: Yahoo fail -> {e}")
    if "/" in symbol:
        try:
            ex = ccxt.binance({"enableRateLimit": True, "timeout": 15000})
            ohlcv = ex.fetch_ohlcv(symbol, timeframe="15m", limit=480)
            if ohlcv and len(ohlcv) >= 50:
                df = pd.DataFrame(ohlcv, columns=["time", "open", "high", "low", "close", "volume"])
                df = normalize_ohlc(df)
                log.info(f"{symbol}: Binance se {len(df)} candles mile")
                return df
        except Exception as e:
            log.warning(f"{symbol}: Binance fail -> {e}")
    if "/" in symbol:
        try:
            ex = ccxt.kraken({"enableRateLimit": True, "timeout": 15000})
            ohlcv = ex.fetch_ohlcv(symbol, timeframe="15m", limit=480)
            if ohlcv and len(ohlcv) >= 50:
                df = pd.DataFrame(ohlcv, columns=["time", "open", "high", "low", "close", "volume"])
                df = normalize_ohlc(df)
                log.info(f"{symbol}: Kraken se {len(df)} candles mile")
                return df
        except Exception as e:
            log.warning(f"{symbol}: Kraken fail -> {e}")
    log.error(f"{symbol}: Teenon source fail, data nahi mila")
    return None

def add_indicators(df: pd.DataFrame) -> pd.DataFrame:
    df = df.copy()
    df["ema9"] = df["close"].ewm(span=9, adjust=False).mean()
    df["ema21"] = df["close"].ewm(span=21, adjust=False).mean()
    df["ema50"] = df["close"].ewm(span=50, adjust=False).mean()
    delta = df["close"].diff()
    gain = delta.where(delta > 0, 0).rolling(14).mean()
    loss = (-delta.where(delta < 0, 0)).rolling(14).mean()
    rs = gain / loss.replace(0, float("nan"))
    df["rsi"] = 100 - (100 / (1 + rs))
    df["rsi"] = df["rsi"].fillna(50)
    tr = pd.concat([df["high"] - df["low"], (df["high"] - df["close"].shift()).abs(), (df["low"] - df["close"].shift()).abs()], axis=1).max(axis=1)
    df["atr"] = tr.rolling(14).mean()
    return df

def fib_levels(df: pd.DataFrame, lookback: int = 60):
    window = df.tail(lookback)
    hi = window["high"].max()
    lo = window["low"].min()
    diff = hi - lo
    if diff <= 0:
        return None
    return {"high": hi, "low": lo, "0.0": hi, "0.236": hi - 0.236 * diff, "0.382": hi - 0.382 * diff, "0.5": hi - 0.5 * diff, "0.618": hi - 0.618 * diff, "0.786": hi - 0.786 * diff, "1.0": lo}

def make_signal(name: str, df: pd.DataFrame):
    df = add_indicators(df)
    last = df.iloc[-1]
    prev = df.iloc[-2]
    price = float(last["close"])
    atr = float(last["atr"]) if pd.notna(last["atr"]) else price * 0.001
    if atr <= 0:
        atr = price * 0.001
    fib = fib_levels(df)
    near_fib = ""
    if fib:
        closest = min(fib.items(), key=lambda kv: abs(kv[1] - price))
        if abs(closest[1] - price) / price < 0.003:
            near_fib = f"Fib {closest[0]} ({closest[1]:,.2f}) ke paas"
    bullish = last["ema9"] > last["ema21"] > last["ema50"] and last["close"] > prev["close"]
    bearish = last["ema9"] < last["ema21"] < last["ema50"] and last["close"] < prev["close"]
    if bullish and last["rsi"] < 70:
        side, emoji = "LONG", "🟢"
        sl = price - 1.5 * atr
        tp1 = price + 1.5 * atr
        tp2 = price + 3.0 * atr
    elif bearish and last["rsi"] > 30:
        side, emoji = "SHORT", "🔴"
        sl = price + 1.5 * atr
        tp1 = price - 1.5 * atr
        tp2 = price - 3.0 * atr
    else:
        return None
    extra = f"\n📐 {near_fib}" if near_fib else ""
    msg = (f"{emoji} *{name} {side} | 15m*\n" f"💰 Entry: `{price:,.2f}`\n" f"🛑 SL: `{sl:,.2f}`\n" f"🎯 TP1: `{tp1:,.2f}`\n" f"🎯 TP2: `{tp2:,.2f}`\n" f"📊 RSI: `{last['rsi']:.1f}` | EMA9/21/50: `{last['ema9']:,.2f} / {last['ema21']:,.2f} / {last['ema50']:,.2f}`" f"{extra}\n" f"⏰ {datetime.now(timezone.utc).strftime('%d %b, %H:%M UTC')}")
    return msg

def send_telegram(msg: str) -> bool:
    if not TELEGRAM_TOKEN or not TELEGRAM_CHAT_ID:
        log.warning("Telegram config nahi hai, message skip.")
        return False
    url = f"https://api.telegram.org/bot{TELEGRAM_TOKEN}/sendMessage"
    for attempt in range(1, 4):
        try:
            r = requests.post(url, json={"chat_id": TELEGRAM_CHAT_ID, "text": msg, "parse_mode": "Markdown", "disable_web_page_preview": True}, timeout=20)
            if r.status_code == 200:
                log.info("Telegram bhej diya ✅")
                return True
            log.warning(f"Telegram attempt {attempt} fail: {r.status_code} {r.text[:200]}")
        except Exception as e:
            log.warning(f"Telegram attempt {attempt} error: {e}")
        time.sleep(2)
    log.error("Telegram 3 baar fail ❌")
    return False

def main():
    log.info("=== FUT SIGNAL RUN START ===")
    sent = 0
    for name, symbol in SYMBOLS.items():
        try:
            df = get_data(symbol)
            if df is None or len(df) < 60:
                log.warning(f"{name}: Data kam hai ({0 if df is None else len(df)}), skip")
                continue
            msg = make_signal(name, df)
            if msg:
                if send_telegram(msg):
                    sent += 1
                time.sleep(1)
            else:
                log.info(f"{name}: NO TRADE (condition match nahi hui)")
        except Exception as e:
            log.exception(f"{name}: Error -> {e}")
    log.info(f"=== DONE. {sent} signal bheje ===")

if __name__ == "__main__":
    main()
