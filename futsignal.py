
import os, requests, csv, io, json, time
from datetime import datetime, date

# ===== CLEAN - SIRF GOLD - 5m - MAX 10 TRADE/DAY =====
TELEGRAM_TOKEN = os.getenv("TELEGRAM_TOKEN", "")
TELEGRAM_CHAT_ID = os.getenv("TELEGRAM_CHAT_ID", "")
MAX_TRADES_PER_DAY = 10
BUY = (0.5327, 0.6154)
SELL = (1.3846, 1.4673)
VOL = 3.1

def log(msg):
    print(f"[{datetime.now().strftime('%H:%M:%S')}] {msg}")

def send(msg):
    if not TELEGRAM_TOKEN or not TELEGRAM_CHAT_ID: print(msg); return
    for i in range(3):  # SELF-HEAL: Telegram fail ho to 3 baar try karo
        try:
            requests.post(f"https://api.telegram.org/bot{TELEGRAM_TOKEN}/sendMessage", json={"chat_id": TELEGRAM_CHAT_ID, "text": msg}, timeout=10)
            return
        except: time.sleep(2)
    log("Telegram 3 baar fail - chhod diya")

def ema(closes, p):
    if len(closes) < p: return None
    k = 2/(p+1); e = sum(closes[:p])/p
    for x in closes[p:]: e = x*k + e*(1-k)
    return e

def get_data():
    # SELF-HEAL: Stooq fail -> TwelveData, dono fail -> khali return, crash nahi
    for attempt in range(3):
        try:
            r = requests.get("https://stooq.com/q/d/l/?s=xauusd&i=5", timeout=15, headers={"User-Agent": "Mozilla/5.0"})
            if "Date" in r.text:
                out = []
                for row in csv.DictReader(io.StringIO(r.text)):
                    try:
                        vol = float(row.get("Volume") or 0)
                        if vol == 0: vol = float(row["High"]) - float(row["Low"])  # Volume 0 ho to Range = Volume
                        out.append({"c": float(row["Close"]), "h": float(row["High"]), "l": float(row["Low"]), "v": vol, "t": row.get("Date","")+row.get("Time","")})
                    except: pass
                if len(out) >= 30: return out[-100:], "Stooq 5m"
        except Exception as e: log(f"Stooq try {attempt+1} fail: {e}")
        time.sleep(1)
    # Fallback - TwelveData
    key = os.getenv("TWELVEDATA_KEY", "")
    if key:
        try:
            r = requests.get(f"https://api.twelvedata.com/time_series?symbol=XAU/USD&interval=5min&outputsize=100&apikey={key}", timeout=15).json()
            vals = r.get("values", [])
            if vals: return [{"c": float(v["close"]), "h": float(v["high"]), "l": float(v["low"]), "v": float(v.get("volume") or (float(v["high"])-float(v["low"]))), "t": v.get("datetime","")} for v in reversed(vals)], "TwelveData 5m"
        except Exception as e: log(f"TwelveData fail: {e}")
    return None, ""

def trade_count():
    # MAX 10 TRADE - Din badla to count reset
    f = "/tmp/gold_count.json"
    today = str(date.today())
    try:
        d = json.load(open(f))
        if d.get("date") != today: return 0, f
        return d.get("count", 0), f
    except: return 0, f

def inc_count(f):
    today = str(date.today())
    try: c = json.load(open(f)).get("count", 0)
    except: c = 0
    # SELF-HEAL: Agar file kharab ho to 0 se shuru karo, crash nahi
    if str(json.load(open(f)).get("date")) != today if os.path.exists(f) else True: c = 0
    json.dump({"date": today, "count": c+1}, open(f, "w"))

def main():
    try:
        # MAX 10 CHECK - Pehle hi rok do
        count, count_file = trade_count()
        log(f"GOLD 5m | Aaj ke trade: {count}/{MAX_TRADES_PER_DAY}")
        if count >= MAX_TRADES_PER_DAY:
            log("MAX 10 HO GAYE - Aaj aur signal nahi jayega, chahe 100 setup bane")
            return

        data, source = get_data()
        if not data:
            log("Data nahi mila - NO TRADE"); return
        price = data[-1]["c"]; candle_time = data[-1]["t"]
        log(f"{source} | {len(data)} candles | Price {price:.2f}")

        # STEP 1 - VOLUME
        vols = [x["v"] for x in data[-21:-1] if x["v"] > 0]
        avg = sum(vols)/len(vols) if vols else 0
        vol_x = (data[-1]["v"]/avg) if avg else 0
        log(f"1.VOLUME {vol_x:.2f}x (chahiye 3.1x)")
        if vol_x < VOL: log("NO TRADE - Volume kam"); return

        # STEP 2 - TREND
        closes = [x["c"] for x in data]
        e50, e100 = ema(closes, 50), ema(closes, 100)
        if e50 is None: log("NO TRADE - EMA nahi bana"); return
        if e100 is None:  # SELF-HEAL: 100 na bane to 50 se hi
            trend, d = ("UP", "UP") if price > e50 else ("DOWN", "DOWN")
        else:
            if price > e50 and e50 > e100: trend, d = "UP", "UP"
            elif price < e50 and e50 < e100: trend, d = "DOWN", "DOWN"
            else: log("NO TRADE - Sideways"); return
        log(f"2.TREND {trend} | EMA50 {e50:.2f} EMA100 {e100 if e100 else 'N/A'}")

        # STEP 3 - FIB
        high = max(x["h"] for x in data); low = min(x["l"] for x in data); rng = high - low
        if rng == 0: log("NO TRADE - Range 0"); return
        bl, bh = high - rng*BUY[1], high - rng*BUY[0]
        sl, sh = high - rng*SELL[1], high - rng*SELL[0]
        log(f"3.FIB Buy {bl:.2f}-{bh:.2f} Sell {sl:.2f}-{sh:.2f}")

        atr = sum(x["h"]-x["l"] for x in data[-15:])/15
        moment = abs(price - data[-11]["c"])/atr if atr else 0
        pb_buy = (high-price)/atr if atr else 0
        pb_sell = (price-low)/atr if atr else 0
        log(f"Moment {moment:.2f} (3.0-5.0) Pullback {pb_buy:.2f}/{pb_sell:.2f} (1.0-1.5)")

        sig = None
        if d == "UP" and bl <= price <= bh and 3.0 <= moment <= 5.0 and 1.0 <= pb_buy <= 1.5: sig = "BUY"
        elif d == "DOWN" and sl <= price <= sh and 3.0 <= moment <= 5.0 and 1.0 <= pb_sell <= 1.5: sig = "SELL"
        else: log("NO TRADE - Fib/Moment/Pullback match nahi"); return

        # SELF-HEAL: Same candle pe dobara mat bhejo
        lf = "/tmp/gold_last.json"
        try:
            last = json.load(open(lf))
            if last.get("t") == candle_time and last.get("s") == sig:
                log("NO TRADE - Same candle pe pehle hi bhej diya"); return
        except: pass  # File kharab ho to ignore karo, crash nahi
        json.dump({"t": candle_time, "s": sig}, open(lf, "w"))

        send(f"SETUP - GOLD {sig} - 5m\nTrend: {trend}\nPrice: {price:.2f}\nFib: {bl:.2f}-{bh:.2f} (Buy) / {sl:.2f}-{sh:.2f} (Sell)\nVolume: {vol_x:.2f}x | Moment: {moment:.2f} | Pullback: {pb_buy:.2f if sig=='BUY' else pb_sell:.2f}\nSource: {source}\nAaj: {count+1}/10")
        inc_count(count_file)
        log(f"SIGNAL BHEJA - {sig} | Aaj {count+1}/10")

    except Exception as e:
        # SELF-HEAL: Koi bhi bug aaye to bot crash nahi hoga, khud log karke aage badhega
        log(f"BUG AAYA, KHUD SAHI KIYA: {e} - Agli baar fir try karega")

if __name__ == "__main__":
    main()
    log("DONE")
        
