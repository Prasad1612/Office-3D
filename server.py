"""Trading Office 3D - live backend.
Run:  pip install -r requirements.txt && python server.py   ->  http://localhost:5000
NSE live data via NseKit, charts via yfinance. If a source fails, the API returns
clearly flagged DEMO data so the office still runs (UI shows LIVE / DEMO)."""
import os, time, math, random, datetime as dt, functools
import pandas as pd
from flask import Flask, jsonify, request, send_from_directory

try:
    from NseKit import NseKit
    nse = NseKit.Nse()
except Exception as e:
    print("NseKit unavailable ->", e); nse = None
try:
    import yfinance as yf
except Exception as e:
    print("yfinance unavailable ->", e); yf = None

HERE = os.path.dirname(os.path.abspath(__file__))
app = Flask(__name__)
_c = {}

def cached(ttl):
    def deco(fn):
        @functools.wraps(fn)
        def w(*a):
            k = (fn.__name__,) + a; t = time.time()
            if k in _c and t - _c[k][0] < ttl: return _c[k][1]
            v = fn(*a); _c[k] = (t, v); return v
        return w
    return deco

def col(df, *names):
    if df is None or len(df) == 0: return None
    low = {str(c).lower().replace(" ", "").replace("_", ""): c for c in df.columns}
    for n in names:
        c = low.get(n.lower().replace(" ", "").replace("_", ""))
        if c is not None: return c

def num(x):
    try: return float(str(x).replace(",", ""))
    except Exception: return None

# NSE index name -> Yahoo ticker (used for charts)
YF = {"NIFTY 50": "^NSEI", "NIFTY BANK": "^NSEBANK", "NIFTY IT": "^CNXIT", "NIFTY AUTO": "^CNXAUTO",
      "NIFTY FMCG": "^CNXFMCG", "NIFTY PHARMA": "^CNXPHARMA", "NIFTY METAL": "^CNXMETAL",
      "NIFTY ENERGY": "^CNXENERGY", "NIFTY REALTY": "^CNXREALTY", "NIFTY PSU BANK": "^CNXPSUBANK",
      "NIFTY FIN SERVICE": "NIFTY_FIN_SERVICE.NS", "INDIA VIX": "^INDIAVIX"}
SECTORS = [k for k in YF if k not in ("NIFTY 50", "INDIA VIX")]

def ysym(s):
    s = YF.get(s, s)
    return s if s.startswith("^") or s.endswith(".NS") else s + ".NS"

# ---------- demo helpers ----------
def _rng(key): return random.Random(sum(ord(c) * (i + 7) for i, c in enumerate(key)) + int(time.time() // 3600))

DEMO_FNO = {"NIFTY BANK": ["HDFCBANK", "ICICIBANK", "SBIN", "AXISBANK", "KOTAKBANK", "INDUSINDBK", "BANKBARODA", "PNB"],
            "NIFTY IT": ["TCS", "INFY", "HCLTECH", "WIPRO", "TECHM", "LTIM", "PERSISTENT", "COFORGE"]}
DEMO_DEFAULT = ["RELIANCE", "TCS", "HDFCBANK", "INFY", "ICICIBANK", "SBIN", "LT", "ITC", "TATAMOTORS", "AXISBANK"]

def demo_candles(sym, iv, n=90):
    r = _rng(sym); p = r.uniform(300, 3000) if not (sym.startswith("^") or sym in YF) else r.uniform(15000, 52000)
    out = []; t = dt.datetime.now().replace(second=0, microsecond=0)
    step = {"5m": 5, "15m": 15, "1d": 1440}[iv]
    for i in range(n):
        o = p; p = max(1, p * (1 + r.gauss(0.0003, 0.004 if iv != "1d" else 0.01)))
        h = max(o, p) * (1 + abs(r.gauss(0, .0015))); l = min(o, p) * (1 - abs(r.gauss(0, .0015)))
        out.append({"t": (t - dt.timedelta(minutes=step * (n - i))).isoformat(), "o": o, "h": h, "l": l, "c": p, "v": r.randint(10000, 900000)})
    return out

# ---------- data ----------
@cached(300)
def candles(sym, iv):
    per = {"5m": "5d", "15m": "10d", "1d": "1y"}[iv]
    try:
        h = yf.Ticker(ysym(sym)).history(period=per, interval=iv, auto_adjust=False)
        if h is None or h.empty: raise ValueError("empty")
        h = h.tail(120 if iv != "1d" else 160)
        rows = [{"t": i.isoformat(), "o": float(r.Open), "h": float(r.High), "l": float(r.Low), "c": float(r.Close), "v": float(r.Volume)} for i, r in h.iterrows()]
        live = True
    except Exception as e:
        print("yfinance:", sym, e); rows = demo_candles(sym, iv); live = False
    cl = pd.Series([r["c"] for r in rows])
    for n in (20, 50):
        e = cl.ewm(span=n, adjust=False).mean().tolist()
        for r, v in zip(rows, e): r["ema%d" % n] = v
    if iv != "1d":  # session VWAP, resets every day (skipped for indices - no volume)
        cum_pv = cum_v = 0; day = None
        for r in rows:
            d = r["t"][:10]
            if d != day: day, cum_pv, cum_v = d, 0, 0
            tp = (r["h"] + r["l"] + r["c"]) / 3; cum_pv += tp * r["v"]; cum_v += r["v"]
            r["vwap"] = cum_pv / cum_v if cum_v > 0 else None
    return {"symbol": sym, "interval": iv, "live": live, "candles": rows}

@cached(20)
def market():
    out = {"live": False, "gift": None, "nifty": None, "vix": None, "open": None, "trend": None}
    if nse is not None:
        try:
            g = nse.cm_live_gifty_nifty(); r = g.iloc[0]
            out["gift"] = {"price": num(r[col(g, "lastprice")]), "chg": num(r[col(g, "perchange")])}; out["live"] = True
        except Exception as e: print("gift:", e)
        try:
            ai = nse.index_live_all_indices_data(); ci, cp, cl = col(ai, "index", "indexSymbol"), col(ai, "percentChange", "perChange"), col(ai, "last")
            for _, r in ai.iterrows():
                nm = str(r[ci]).upper()
                if nm == "NIFTY 50": out["nifty"] = {"price": num(r[cl]), "chg": num(r[cp])}
                if nm == "INDIA VIX": out["vix"] = {"price": num(r[cl]), "chg": num(r[cp])}
            out["live"] = True
        except Exception as e: print("indices:", e)
        try: out["open"] = bool(nse.nse_is_market_open())
        except Exception: pass
    c = candles("NIFTY 50", "1d")["candles"]; last = c[-1]
    out["trend"] = {"close": last["c"], "ema20": last["ema20"], "ema50": last["ema50"],
                    "state": "bullish" if last["c"] > last["ema20"] > last["ema50"] else "bearish" if last["c"] < last["ema20"] < last["ema50"] else "mixed"}
    if not out["live"]:
        r = _rng("mkt"); out["gift"] = {"price": 24500 + r.uniform(-200, 200), "chg": round(r.uniform(-.8, .8), 2)}
        out["nifty"] = {"price": last["c"], "chg": round(r.uniform(-.8, .8), 2)}; out["vix"] = {"price": round(r.uniform(11, 20), 2), "chg": round(r.uniform(-4, 4), 2)}
    return out

@cached(30)
def sectors():
    rows = []; live = False
    if nse is not None:
        try:
            ai = nse.index_live_all_indices_data(); ci, cp = col(ai, "index", "indexSymbol"), col(ai, "percentChange", "perChange")
            ca, cd = col(ai, "advances"), col(ai, "declines")
            for _, r in ai.iterrows():
                nm = str(r[ci]).upper()
                if nm in SECTORS:
                    a, d = num(r[ca]) if ca else None, num(r[cd]) if cd else None
                    rows.append({"index": nm, "chg": num(r[cp]), "breadth": round(a / (a + d) * 100) if a is not None and d is not None and a + d else None})
            live = len(rows) > 0
        except Exception as e: print("sectors:", e)
    if not live:
        r = _rng("sec"); rows = [{"index": s, "chg": round(r.uniform(-1.6, 1.8), 2), "breadth": r.randint(20, 85)} for s in SECTORS]
    rows.sort(key=lambda x: -(x["chg"] or 0))
    return {"live": live, "sectors": rows}

@cached(25)
def scan(index, bias):
    picks = []; live = False
    if nse is not None:
        try:
            df = nse.index_live_indices_stocks_data(index)
            cs, cpc, cl = col(df, "symbol"), col(df, "pChange", "perChange"), col(df, "lastPrice", "ltp", "last")
            oi = nse.fno_live_change_in_oi()
            os_, oc, ov = col(oi, "Symbol"), col(oi, "chng in OI %", "chngInOIPercent"), col(oi, "Vol", "Volume")
            oi_map = {str(r[os_]).upper(): r for _, r in oi.iterrows()}
            vols = sorted([num(r[ov]) or 0 for r in oi_map.values()]) if ov else []
            for _, r in df.iterrows():
                s = str(r[cs]).upper()
                if s not in oi_map: continue          # keep only F&O stocks
                pc, oc_ = num(r[cpc]), num(oi_map[s][oc]) if oc else None
                if pc is None or oc_ is None: continue
                sig = ("Long buildup" if pc > 0 else "Short buildup") if oc_ > 0 else ("Short covering" if pc > 0 else "Long unwinding")
                v = num(oi_map[s][ov]) if ov else 0
                vr = round(vols.index(v) / max(1, len(vols)) * 100) if vols and v in vols else None
                fit = (sig == "Long buildup" and bias != "short") or (sig == "Short buildup" and bias != "long")
                picks.append({"symbol": s, "ltp": num(r[cl]), "pchg": pc, "oichg": oc_, "signal": sig, "volrank": vr,
                              "score": abs(pc) + .15 * min(abs(oc_), 40) + (1.5 if fit else 0)})
            live = len(picks) > 0
        except Exception as e: print("scan:", e)
    if not live:
        r = _rng("scan" + index)
        for s in DEMO_FNO.get(index, DEMO_DEFAULT):
            pc, oc_ = round(r.uniform(-2.5, 2.5), 2), round(r.uniform(-8, 12), 2)
            sig = ("Long buildup" if pc > 0 else "Short buildup") if oc_ > 0 else ("Short covering" if pc > 0 else "Long unwinding")
            picks.append({"symbol": s, "ltp": round(r.uniform(300, 3000), 1), "pchg": pc, "oichg": oc_, "signal": sig, "volrank": r.randint(30, 99),
                          "score": abs(pc) + .15 * abs(oc_) + (1.5 if (sig == "Long buildup" and bias != "short") or (sig == "Short buildup" and bias != "long") else 0)})
    picks.sort(key=lambda x: -x["score"])
    return {"live": live, "index": index, "picks": picks[:8]}

@cached(600)
def ban():
    if nse is not None:
        for back in range(5):
            d = (dt.date.today() - dt.timedelta(days=back)).strftime("%d-%m-%Y")
            try:
                df = nse.fno_eod_sec_ban(d)
                if df is None: continue
                c = col(df, "Symbol", "Security", "SYMBOL")
                return {"live": True, "date": d, "symbols": [str(x).upper() for x in df[c]] if c and len(df) else []}
            except Exception as e: print("ban:", e)
    return {"live": False, "date": None, "symbols": []}

# ---------- routes ----------
@app.after_request
def cors(r):
    r.headers["Access-Control-Allow-Origin"] = "*"; return r

@app.route("/")
def home(): return send_from_directory(HERE, "index.html")
@app.route("/api/status")
def status(): return jsonify(nse=nse is not None, yf=yf is not None)
@app.route("/api/market")
def r_market(): return jsonify(market())
@app.route("/api/sectors")
def r_sectors(): return jsonify(sectors())
@app.route("/api/scan")
def r_scan(): return jsonify(scan(request.args.get("index", "NIFTY 50").upper(), request.args.get("bias", "auto")))
@app.route("/api/ban")
def r_ban(): return jsonify(ban())
@app.route("/api/chart")
def r_chart():
    iv = request.args.get("interval", "15m"); iv = iv if iv in ("5m", "15m", "1d") else "15m"
    return jsonify(candles(request.args.get("symbol", "NIFTY 50").upper(), iv))

if __name__ == "__main__":
    print("Open http://localhost:5000"); app.run(host="127.0.0.1", port=5000, debug=False)
