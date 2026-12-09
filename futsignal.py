
# GOLD ONLY - TERA SETUP + BUG-PROOF + FIB BODY TO BODY
# Koi extra cheez nahi, Sirf Tera Setup + Bug na aaye iske liye Protection
import pandas as pd, time, requests, yfinance as yf, ccxt, traceback, logging, datetime

# LOG - Agar kabhi bug aaya to pata chalega kya hua
logging.basicConfig(filename="gold_bot.log", level=logging.INFO, format="%(asctime)s - %(message)s")
def log(msg):
    print(msg)
    logging.info(msg)

TELEGRAM_TOKEN = "APNA_TELEGRAM_BOT_TOKEN_YAHAN"
TELEGRAM_CHAT_ID = "APNA_CHAT_ID_YAHAN"
TIMEFRAME = "15m"
FIB_BUY_ZONE = (-0.4673, -0.3846)
FIB_SELL_ZONE = (1.3846, 1.4673)
VOLUME_MIN = 3.1
MOMENT_MIN = 3.0
MOMENT_MAX = 5.0
PULLBACK_MIN = 1.0
PULLBACK_MAX = 1.5

exchange = ccxt.binance()

# ============ BUG FIX 1: TELEGRAM RETRY - 3 BAAR TRY KAREGA ============
def send_telegram(msg):
    for attempt in range(3):  # 1 baar fail hua to 2 baar aur try karega
        try:
            r = requests.post(f"https://api.telegram.org/bot{TELEGRAM_TOKEN}/sendMessage",
                json={"chat_id": TELEGRAM_CHAT_ID, "text": msg, "parse_mode": "Markdown"}, timeout=15)
            if r.status_code == 200:
                log(f"Telegram OK: {msg[:40]}")
                return True
            else:
                log(f"Telegram fail attempt {attempt+1}: {r.text[:100]}")
        except Exception as e:
            log(f"Telegram error attempt {attempt+1}: {e}")
        time.sleep(2)
    log("Telegram 3 baar fail - message skip, bot rukega nahi")
    return False

# ============ BUG FIX 2: DATA - HAR SOURCE KO TRY-EXCEPT ============
def get_data():
    # Yahoo
    try:
        df = yf.download("GC=F", period="5d", interval="15m", progress=False)
        if df is not None and not df.empty and len(df) > 50:
            df.columns = [c[0] if isinstance(c, tuple) else c for c in df.columns]
            df = df.reset_index()
            df = df.rename(columns={"Datetime":"time","Open":"open","High":"high","Low":"low","Close":"close","Volume":"volume"})
            df = df.dropna()
            if len(df) > 50:
                return df[["time","open","high","low","close","volume"]]
    except Exception as e:
        log(f"Yahoo bug: {e}")
    # Binance
    try:
        ohlcv = exchange.fetch_ohlcv("XAU/USDT", timeframe=TIMEFRAME, limit=100)
        df = pd.DataFrame(ohlcv, columns=["time","open","high","low","close","volume"])
        if len(df) > 50: return df
    except Exception as e:
        log(f"Binance bug: {e}")
    # Kraken
    try:
        r = requests.get("https://api.kraken.com/0/public/OHLC?pair=XAUUSD&interval=15", timeout=10).json()
        key = list(r["result"].keys())[0]
        df = pd.DataFrame(r["result"][key], columns=["time","open","high","low","close","vwap","volume","count"])
        df[["open","high","low","close","volume"]] = df[["open","high","low","close","volume"]].astype(float)
        if len(df) > 50: return df[["time","open","high","low","close","volume"]]
    except Exception as e:
        log(f"Kraken bug: {e}")
    return None

# ============ BUG FIX 3: SETUP CHECK - HAR STEP KO TRY-EXCEPT ============
def check_setup(df):
    try:
        if df is None or len(df) < 30:
            return None
        last = df.iloc[-2]
        price = float(last["close"])
        if price <= 0: return None
        # 1. Volume 3.1x
        try:
            avg_vol = df.iloc[-21:-1]["volume"].mean()
            vol = float(last["volume"]) / avg_vol if avg_vol>0 else 0
        except: return None
        if vol < VOLUME_MIN: return None
        # 2. Moment 30-50
        recent = df.iloc[-7:-2]
        move = float(recent.iloc[-1]["close"]) - float(recent.iloc[0]["open"])
        if not (MOMENT_MIN <= abs(move) <= MOMENT_MAX): return None
        # 3. Pullback 10-15 Up
        up = float(last["close"]) - float(recent.iloc[-1]["close"])
        if not (PULLBACK_MIN <= up <= PULLBACK_MAX): return None
        # 4. Trend
        df["ema50"] = df["close"].ewm(span=50, adjust=False).mean()
        df["ema100"] = df["close"].ewm(span=100, adjust=False).mean()
        ema50 = float(df.iloc[-2]["ema50"]); ema100 = float(df.iloc[-2]["ema100"])
        uptrend = price > ema50 and ema50 > ema100
        downtrend = price < ema50 and ema50 < ema100
        if not uptrend and not downtrend: return None
        # 5. Fib - BODY TO BODY - Wick ko chhod diya
        # Swing High = Body ka sabse upar wala Close/Open, Swing Low = Body ka sabse neeche wala Close/Open
        # High/Low wali Wick ko nahi lena hai
        window_body = df.iloc[-7:]
        sh = float(max(window_body["open"].max(), window_body["close"].max()))
        sl = float(min(window_body["open"].min(), window_body["close"].min()))
        diff = sh-sl
        if diff==0 or diff<=0: return None
        bl = sl + diff*FIB_BUY_ZONE[0]; bh = sl + diff*FIB_BUY_ZONE[1]
        sl1 = sl + diff*FIB_SELL_ZONE[0]; sh1 = sl + diff*FIB_SELL_ZONE[1]
        if uptrend and bl <= price <= bh:
            return {"type":"BUY","price":round(price,2),"vol":round(vol,2),"zone":f"{round(bl,2)} - {round(bh,2)}","move":round(move,2),"up":round(up,2)}
        if downtrend and sl1 <= price <= sh1:
            return {"type":"SELL","price":round(price,2),"vol":round(vol,2),"zone":f"{round(sl1,2)} - {round(sh1,2)}","move":round(move,2),"up":round(up,2)}
        return None
    except Exception as e:
        log(f"Setup check bug: {e} - {traceback.format_exc()[:200]}")
        return None

# ============ BUG FIX 4: MAIN LOOP - BOT KABHI CRASH NAHI HOGA ============
def main():
    log("Bot Start - Bug Proof Mode")
    send_telegram("GOLD Bot ON - Bug Proof - Sirf Tera Setup")
    sent=set()
    error_count=0
    while True:
        try:
            df=get_data()
            if df is None:
                log("Data nahi mila, 60 sec baad fir try")
                time.sleep(60); continue
            s=check_setup(df)
            if s:
                k=str(df.iloc[-2]["time"])+s["type"]
                if k not in sent:
                    sent.add(k)
                    msg=f"""SETUP - GOLD {s['type']}
Price: {s['price']}
Fib Zone: {s['zone']}
Volume: {s['vol']}x | Moment: {s['move']} | Pullback Up: {s['up']}"""
                    # Telegram fail bhi hua to bot rukega nahi
                    send_telegram(msg)
            error_count=0  # sab sahi hua to error count reset
            time.sleep(60)
        except KeyboardInterrupt:
            log("Bot band kiya user ne")
            break
        except Exception as e:
            # BUG AAYA TO BOT BAND NAHI HOGA, 10 sec ruk ke fir chalega
            error_count+=1
            log(f"MAIN LOOP BUG #{error_count}: {e}")
            log(traceback.format_exc()[:500])
            if error_count >= 5:
                send_telegram(f"⚠️ Bot me 5 baar bug aaya, par bot chal raha hai. Last bug: {str(e)[:100]}")
                error_count=0
            time.sleep(10)  # thoda ruk ke fir try karo

if __name__=="__main__":
    main()
    
