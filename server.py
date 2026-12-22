"""Trading Office 3D - live backend.
Run:  pip install -r requirements.txt && python server.py   ->  http://localhost:5000
NSE live data via NseKit, charts via yfinance. If a source fails, the API returns
clearly flagged DEMO data so the office still runs (UI shows LIVE / DEMO)."""
import os, re, time, math, random, json, threading, datetime as dt, functools
import pandas as pd
from flask import Flask, jsonify, request, send_from_directory, has_request_context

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

ALIAS = {"NIFTY": "NIFTY 50", "BANKNIFTY": "NIFTY BANK", "FINNIFTY": "NIFTY FIN SERVICE", "VIX": "INDIA VIX"}
FNO_INDEX = {"NIFTY 50": "NIFTY", "NIFTY BANK": "BANKNIFTY", "NIFTY FIN SERVICE": "FINNIFTY"}

def ysym(s):
    s = ALIAS.get(s, s)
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
            os_, oc, ov = col(oi, "Symbol"), col(oi, "chng in OI %", "chngInOIPercent"), col(oi, "Vol (Cntr)", "Vol", "Volume")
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

def ban_symbols(df):
    """The file is 'Securities in Ban For Trade Date ...:' followed by rows like '1,PNB'."""
    if not len(df.columns): return []
    names = (str(x).strip().upper() for x in df.iloc[:, -1])
    return [n for n in names if re.fullmatch(r"[A-Z0-9&\-]+", n) and not n.isdigit() and n not in ("NIL", "NAN")]

@cached(600)
def ban():
    if nse is not None:
        for back in range(5):
            d = (dt.date.today() - dt.timedelta(days=back)).strftime("%d-%m-%Y")
            try:
                df = nse.fno_eod_sec_ban(d)
                if df is None: continue
                return {"live": True, "date": d, "symbols": ban_symbols(df)}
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

# ======================= market desk reports =======================
# Each report uses LIVE data only. If NSE does not answer, the section says so;
# demo numbers are never used here.
IST = dt.timezone(dt.timedelta(hours=5, minutes=30))

def now_ist(): return dt.datetime.now(IST)

HOLIDAYS = {"2026-12-25"}  # add the NSE holiday list for each year here

def holidays():
    """NSE's own holiday list (refreshed every 12 hours), plus the fixed fallback."""
    try: live = nget(43200, "nse_trading_holidays", True)
    except NoData: return set(HOLIDAYS)
    out = set(HOLIDAYS)
    for x in live:
        try: out.add(dt.datetime.strptime(str(x).strip(), "%d-%b-%Y").date().isoformat())
        except ValueError: pass
    return out

def lot_size(sym):
    """Current-month F&O lot from NSE's lot file, or None."""
    name = FNO_INDEX.get(ALIAS.get(sym, sym), sym)
    try: df = nget(43200, "fno_eom_lot_size", name)
    except NoData: return None
    for x in list(df.iloc[0])[2:]:
        v = num(x)
        if v and v == v: return int(v)
    return None

def lots_text(sym, budget, dist, cap):
    """(lot size, lots allowed by the risk budget). Margin is not checked."""
    lot = lot_size(sym)
    if not lot or not dist: return "-", "-"
    lots = math.floor(budget / (dist * lot))
    return str(lot), str(lots) if lots else f"0 (1 lot risks ₹{dist * lot:,.0f})"

def phase():
    n = now_ist(); m = n.hour * 60 + n.minute
    if n.weekday() > 4 or n.date().isoformat() in holidays(): return "after"
    return ("before" if m < 540 else "preopen" if m < 555 else "market" if m < 900
            else "close" if m < 930 else "cas" if m < 945 else "after")

class NoData(Exception): pass

_raw = {}
def nget(ttl, method, *args):
    """Cached NseKit call. Raises NoData instead of returning nothing."""
    if nse is None: raise NoData("NseKit is not installed")
    k = (method,) + args; hit = _raw.get(k)
    if hit and time.time() - hit[0] < ttl: v = hit[1]
    else:
        try: v = getattr(nse, method)(*args)
        except Exception as e:
            print(method, args, "->", e); v = None
        _raw[k] = (time.time(), v)
    if v is None or (hasattr(v, "__len__") and len(v) == 0): raise NoData(method + ": no data from NSE")
    return v

def key(s): return re.sub(r"[^a-z0-9]", "", str(s).lower())

def pickcol(df, *names):
    low = {key(c): c for c in df.columns}
    for n in names:
        if key(n) in low: return low[key(n)]
    return None

def g(row, *names):
    low = {key(c): c for c in row.index}
    for n in names:
        if key(n) in low: return row[low[key(n)]]
    return None

def fm(x, d=2):
    v = num(x)
    return "-" if v is None or v != v else f"{v:,.{d}f}"

def sg(x, d=2):
    v = num(x)
    return "-" if v is None or v != v else f"{v:+,.{d}f}"

def table(title, cols, rows): return {"title": title, "cols": cols, "rows": [[str(c) for c in r] for r in rows]}

def buildup(pchg, oichg):
    p, o = num(pchg), num(oichg)
    if p is None or o is None: return "-"
    if o > 0: return "Long buildup" if p > 0 else "Short buildup"
    return "Short covering" if p > 0 else "Long unwinding"

def index_row(name):
    ai = nget(20, "index_live_all_indices_data")
    ci = pickcol(ai, "index", "indexSymbol")
    m = ai[ai[ci].astype(str).str.upper() == name]
    if not len(m): raise NoData(name + " not in index list")
    return m.iloc[0]

def futures(sym):
    sym = FNO_INDEX.get(sym, sym)
    df = nget(30, "fno_live_futures_data", sym).copy()
    ce = pickcol(df, "expiryDate")
    df["_x"] = pd.to_datetime(df[ce], format="mixed", dayfirst=True, errors="coerce")
    return df.sort_values("_x")

def fut_table(sym):
    rows = []
    for _, r in futures(sym).head(3).iterrows():
        pc, oc = g(r, "pchange"), g(r, "pchangeinOpenInterest")
        rows.append([g(r, "expiryDate"), fm(g(r, "lastPrice")), sg(pc) + "%", fm(g(r, "openInterest"), 0), sg(oc) + "%", buildup(pc, oc)])
    return table(sym + " futures", ["Expiry", "LTP", "Chg", "OI", "OI chg", "Buildup"], rows)

# ---- individual reports: each returns (title, lines, tables) ----
def rp_gap(sym):
    gf = nget(20, "cm_live_gifty_nifty").iloc[0]
    spot = index_row("NIFTY 50"); near = futures("NIFTY").iloc[0]
    gift = num(g(gf, "lastprice"))
    fprev, sprev = num(g(near, "prevClose")), num(g(spot, "previousClose"))
    if not gift or not fprev or not sprev: raise NoData("GIFT Nifty or previous close missing")
    d = gift - fprev; pc = d / fprev * 100
    call = "GAP UP" if pc > .25 else "GAP DOWN" if pc < -.25 else "FLAT"
    lines = [f"Expected opening: {call} ({sg(d, 0)} pts, {sg(pc)}%) - GIFT Nifty against the near future's last close.",
             f"GIFT {fm(gift)} | near future prev close {fm(fprev)} | Nifty spot prev close {fm(sprev)}.",
             f"GIFT minus spot close: {sg(gift - sprev, 0)} pts (this includes the futures premium).",
             f"USDINR {fm(g(gf, 'usdInr_ltp'), 4)}. GIFT time: {g(gf, 'timestmp')}."]
    if phase() not in ("before", "preopen"): lines.append("The opening gap is only a forecast before 9:15; after that it just compares live prices.")
    return "Gap up / gap down", lines, []

def rp_basis(sym):
    spot = num(g(index_row("NIFTY 50"), "last"))
    rows = []
    for _, r in futures("NIFTY").head(3).iterrows():
        f = num(g(r, "lastPrice"))
        if f and spot: rows.append([g(r, "expiryDate"), fm(f), sg(f - spot), sg((f - spot) / spot * 100) + "%", "Premium" if f > spot else "Discount"])
    if not rows: raise NoData("futures prices missing")
    return "Spot vs future", [f"Nifty spot {fm(spot)}. Near future is at a {rows[0][4].lower()} of {rows[0][2]} pts ({rows[0][3]})."], [table("Basis", ["Expiry", "Future", "Points", "%", "State"], rows)]

def latest_eod(method, days=8):
    for back in range(days):
        d = now_ist().date() - dt.timedelta(days=back)
        if d.weekday() > 4: continue
        ds = d.strftime("%d-%m-%Y")
        try: return ds, nget(3600, method, ds)
        except NoData: continue
    raise NoData(method + ": no file in the last week")

def rp_fiidii(sym):
    lines, tables = [], []
    try:
        df = nget(900, "cm_eod_fii_dii_activity")
        rows = [[g(r, "Category"), g(r, "Date"), fm(g(r, "Buy Value (₹ Cr)")), fm(g(r, "Sell Value (₹ Cr)")), sg(g(r, "Net Value (₹ Cr)"))] for _, r in df.iterrows()]
        tables.append(table("Cash market (₹ Cr)", ["Who", "Date", "Buy", "Sell", "Net"], rows))
        lines += [f"{r[0]} cash net {r[4]} Cr on {r[1]}." for r in rows]
    except NoData as e: lines.append(str(e))
    try:
        d, df = latest_eod("fno_eod_fii_stats")
        rows = []
        for _, r in df.iterrows():
            name = str(r.iloc[0]).strip(); vals = [num(x) for x in r.iloc[1:]]
            vals = [v for v in vals if v is not None and v == v]
            if len(vals) >= 6 and re.search("FUTURES|OPTIONS", name, re.I): rows.append([name, sg(vals[1] - vals[3]), fm(vals[4], 0), fm(vals[5])])
        if rows: tables.append(table(f"FII derivatives {d}", ["Segment", "Net ₹ Cr", "OI contracts", "OI ₹ Cr"], rows))
    except NoData as e: lines.append(str(e))
    try:
        d, df = latest_eod("fno_eod_participant_wise_oi")
        rows = []
        for _, r in df.iterrows():
            who = str(g(r, "Client Type")).strip()
            lo, sh = num(g(r, "Future Index Long")), num(g(r, "Future Index Short"))
            if who.upper() == "TOTAL" or lo is None or sh is None or not lo + sh: continue
            rows.append([who, fm(lo, 0), fm(sh, 0), fm(lo / (lo + sh) * 100, 0) + "%"])
            if who.upper() == "FII": lines.append(f"FII index futures are {lo / (lo + sh) * 100:.0f}% long ({d}).")
        if rows: tables.append(table(f"Index futures OI by participant {d}", ["Who", "Long", "Short", "Long %"], rows))
    except NoData as e: lines.append(str(e))
    if not tables: raise NoData("FII / DII data not available")
    return "FII / DII activity", lines, tables

def rp_ban(sym):
    b = ban(); lines, tables = [], []
    if b["live"]: lines.append(f"In F&O ban ({b['date']}): " + (", ".join(b["symbols"]) or "none") + ".")
    else: lines.append("Ban list not available - check NSE before trading.")
    try:
        d, df = latest_eod("fno_eod_combine_oi")
        cs, cm, co = pickcol(df, "NSE Symbol", "Symbol", "Scrip Name"), pickcol(df, "MWPL"), pickcol(df, "Open Interest", "OpenInterest")
        if not (cs and cm and co): raise NoData("combined OI file has unexpected columns")
        use = sorted(((str(r[cs]), num(r[co]) / num(r[cm]) * 100) for _, r in df.iterrows() if num(r[cm]) and num(r[co]) is not None), key=lambda x: -x[1])[:10]
        tables.append(table(f"Highest MWPL use {d}", ["Symbol", "OI / MWPL"], [[s, f"{u:.1f}%"] for s, u in use]))
    except NoData as e: lines.append(str(e))
    if not b["live"] and not tables: raise NoData("ban and MWPL data not available")
    return "F&O ban and MWPL", lines, tables

def rp_events(sym):
    df = nget(900, "cm_live_today_event_calendar")
    rows = [[g(r, "symbol"), g(r, "purpose"), g(r, "date")] for _, r in df.head(30).iterrows()]
    return "Events calendar", [f"{len(df)} corporate events listed."], [table("Events", ["Symbol", "Purpose", "Date"], rows)]

def rp_preopen(sym):
    df = nget(20, "pre_market_info", "Securities in F&O")
    data = []
    for _, r in df.iterrows():
        pc, b, s = num(g(r, "pChange")), num(g(r, "totalBuyQuantity")), num(g(r, "totalSellQuantity"))
        if pc is None: continue
        data.append((str(g(r, "symbol")), pc, num(g(r, "iep")) or num(g(r, "lastPrice")), b / s if b and s else None, num(g(r, "totalTurnover"))))
    if not data: raise NoData("pre-open has no rows yet")
    cols = ["Symbol", "Gap", "IEP", "Buy/Sell qty"]
    row = lambda x: [x[0], sg(x[1]) + "%", fm(x[2]), fm(x[3])]
    data.sort(key=lambda x: -x[1])
    longs = [x for x in data if .5 <= x[1] <= 3 and x[3] and x[3] > 1.3][:5]
    shorts = [x for x in data[::-1] if -3 <= x[1] <= -.5 and x[3] and x[3] < .77][:5]
    tables = [table("Top gap up", cols, [row(x) for x in data[:6]]), table("Top gap down", cols, [row(x) for x in data[::-1][:6]]),
              table("Watch long: moderate gap, buyers ahead", cols, [row(x) for x in longs]), table("Watch short: moderate gap, sellers ahead", cols, [row(x) for x in shorts])]
    lines = [f"F&O pre-open: {sum(x[1] > 0 for x in data)} up, {sum(x[1] < 0 for x in data)} down.",
             "Best candidates: long " + (", ".join(x[0] for x in longs) or "none") + "; short " + (", ".join(x[0] for x in shorts) or "none") + ". Wait for the first 15 minutes to confirm."]
    for cat in ("Index Futures", "Stock Futures"):
        try:
            f = nget(20, "pre_market_derivatives_info", cat).copy()
            f["_p"] = f[pickcol(f, "pChange")].map(num)
            f = f.dropna(subset=["_p"])
            f = f.reindex(f["_p"].abs().sort_values(ascending=False).index).head(6)
            tables.append(table(cat + " pre-open", ["Symbol", "Expiry", "Chg", "IEP"], [[g(r, "symbol"), g(r, "expiryDate"), sg(r["_p"]) + "%", fm(g(r, "iep"))] for _, r in f.iterrows()]))
        except NoData as e: lines.append(str(e))
    return "Pre-open (9:00-9:15)", lines, tables

def rp_breadth(sym):
    r = nget(30, "cm_live_market_statistics").iloc[0]
    rows = [[c, r[c]] for c in r.index]
    a, d = num(g(r, "Advances")), num(g(r, "Declines"))
    lines = [f"Advances {fm(a, 0)}, declines {fm(d, 0)}" + (f" (ratio {a / d:.2f})." if a and d else ".")]
    return "Market statistics", lines, [table("Capital market", ["Item", "Value"], rows)]

def top(df, n, spec):
    return [[fmt(g(r, *names)) for _, names, fmt in spec] for _, r in df.head(n).iterrows()]

def rp_active(sym):
    lines, tables = [], []
    for title, method, args, spec in (
        ("Most active by value", "cm_live_most_active_equity", ("value",), [("Symbol", ("symbol",), str), ("LTP", ("lastPrice", "ltp"), fm), ("Chg %", ("pChange", "perChange"), sg), ("Value", ("totalTradedValue", "turnover"), fm)]),
        ("Most active by volume", "cm_live_most_active_equity", ("volume",), [("Symbol", ("symbol",), str), ("LTP", ("lastPrice", "ltp"), fm), ("Chg %", ("pChange", "perChange"), sg), ("Volume", ("totalTradedVolume", "quantityTraded", "volume"), fm)]),
        ("Volume spurts", "cm_live_volume_spurts", (), [("Symbol", ("Symbol",), str), ("LTP", ("LTP",), fm), ("Chg %", ("% Change",), sg), ("x 1-week vol", ("1 Week Change (×)",), fm)])):
        try:
            t = top(nget(45, method, *args), 10, spec)
            tables.append(table(title, [s[0] for s in spec], t)); lines.append(title + ": " + ", ".join(x[0] for x in t[:4]) + ".")
        except NoData as e: lines.append(str(e))
    if not tables: raise NoData("activity data not available")
    return "Most active and volume spurts", lines, tables

def rp_extremes(sym):
    lines, tables = [], []
    for title, method in (("52-week highs", "cm_live_52week_high"), ("52-week lows", "cm_live_52week_low"), ("Block deals", "cm_live_block_deal")):
        try:
            df = nget(60, method)
            spec = [("Symbol", ("symbol",), str), ("Price", ("lastPrice", "ltp", "new52WHL", "new52WL"), fm), ("Chg %", ("pchange", "pChange", "perChange"), sg)]
            tables.append(table(title, [s[0] for s in spec], top(df, 10, spec))); lines.append(f"{title}: {len(df)}.")
        except NoData as e: lines.append(str(e))
    if not tables: raise NoData("52-week and block deal data not available")
    return "52-week high / low and block deals", lines, tables

def rp_indexfut(sym):
    t = fut_table("NIFTY"); m = market()
    lines = [f"Nifty daily trend: {m['trend']['state']}." if m["live"] else "Daily trend not available."]
    lines.append(f"Near future: {t['rows'][0][5]} (price {t['rows'][0][2]}, OI {t['rows'][0][4]}).")
    return "Nifty futures", lines, [t]

def chain_data(sym):
    sym = FNO_INDEX.get(sym, sym)
    df = nget(45, "fno_live_option_chain", sym)
    exp = pd.to_datetime(df["Expiry_Date"], format="mixed", dayfirst=True, errors="coerce")
    today = pd.Timestamp(now_ist().date())
    near = exp[exp >= today].min() if (exp >= today).any() else exp.min()
    df = df[exp == near].sort_values("Strike_Price")
    spot = num(df["Underlying_Value"].iloc[0])
    if not spot: raise NoData("option chain has no underlying price")
    ce_oi, pe_oi = df["CALLS_OI"].sum(), df["PUTS_OI"].sum()
    atm = (df["Strike_Price"] - spot).abs().values.argmin()
    res = df.loc[df["CALLS_OI"].idxmax(), "Strike_Price"]; sup = df.loc[df["PUTS_OI"].idxmax(), "Strike_Price"]
    pct = lambda oi, chg: sg(chg / (oi - chg) * 100, 1) + "%" if oi - chg > 0 else "-"
    rows = [[fm(r.CALLS_OI, 0), pct(r.CALLS_OI, r.CALLS_Chng_in_OI), fm(r.CALLS_IV, 1), fm(r.CALLS_LTP), fm(r.Strike_Price, 0),
             fm(r.PUTS_LTP), fm(r.PUTS_IV, 1), pct(r.PUTS_OI, r.PUTS_Chng_in_OI), fm(r.PUTS_OI, 0)] for r in df.iloc[max(0, atm - 5):atm + 6].itertuples()]
    a = df.iloc[atm]
    lines = [f"{sym} {near.strftime('%d-%b-%Y')} expiry, spot {fm(spot)}. PCR (OI) {pe_oi / ce_oi:.2f}." if ce_oi else f"{sym} spot {fm(spot)}.",
             f"Highest call OI {fm(res, 0)} (resistance), highest put OI {fm(sup, 0)} (support).",
             f"ATM {fm(a['Strike_Price'], 0)}: call IV {fm(a['CALLS_IV'], 1)}, put IV {fm(a['PUTS_IV'], 1)}; call OI chg {fm(a['CALLS_Chng_in_OI'], 0)}, put OI chg {fm(a['PUTS_Chng_in_OI'], 0)}."]
    return lines, table(sym + " option chain", ["CE OI", "CE OI%", "CE IV", "CE LTP", "Strike", "PE LTP", "PE IV", "PE OI%", "PE OI"], rows)

def rp_chain(sym):
    lines, t = chain_data(sym or "NIFTY")
    return "Option chain", lines, [t]

def rp_vix(sym):
    v, n = index_row("INDIA VIX"), index_row("NIFTY 50")
    last, spot = num(g(v, "last")), num(g(n, "last"))
    if not last or not spot: raise NoData("VIX missing")
    move = last / (252 ** .5)
    return "India VIX", [f"VIX {fm(last)} ({sg(g(v, 'percentChange'))}%). Implied one-day move about ±{move:.2f}% = ±{spot * move / 100:,.0f} Nifty points.",
                        "Low VIX: options are cheap, ranges narrow." if last < 13 else "High VIX: use smaller size and wider stops." if last > 18 else "VIX is in a middle range."], []

def constituents(idx, n=5):
    df = nget(45, "index_live_indices_stocks_data", idx)
    data = [(str(g(r, "symbol")), num(g(r, "pChange")), num(g(r, "lastPrice"))) for _, r in df.iterrows() if str(g(r, "symbol")).upper() != idx]
    data = sorted((x for x in data if x[1] is not None), key=lambda x: -x[1])
    cols = ["Symbol", "Chg", "LTP"]; row = lambda x: [x[0], sg(x[1]) + "%", fm(x[2])]
    return (table(idx + " top", cols, [row(x) for x in data[:n]]), table(idx + " bottom", cols, [row(x) for x in data[::-1][:n]]), data)

def rp_sectors(sym):
    s = sectors()
    if not s["live"]: raise NoData("sector data not available from NSE")
    l = s["sectors"]; best, worst = l[0], l[-1]
    tables = [table("Sector performance", ["Sector", "Chg", "Advancing"], [[x["index"], sg(x["chg"]) + "%", "-" if x["breadth"] is None else f"{x['breadth']}%"] for x in l])]
    lines = [f"Best: {best['index']} {sg(best['chg'])}%. Worst: {worst['index']} {sg(worst['chg'])}%."]
    for x, which in ((best, 0), (worst, 1)):
        try:
            c = constituents(x["index"]); tables.append(c[which])
            lines.append(("Leaders: " if not which else "Laggards: ") + ", ".join(r[0] for r in c[which]["rows"][:3]) + ".")
        except NoData as e: lines.append(str(e))
    return "Sector performance", lines, tables

def rp_stock(sym):
    sym = sym or "RELIANCE"; lines, tables = [], []
    try:
        tables.append(fut_table(sym)); r = tables[-1]["rows"][0]
        lines.append(f"{sym} near future {r[1]} ({r[2]}), OI {r[4]}: {r[5]}.")
    except NoData as e: lines.append(str(e))
    try:
        cl, t = chain_data(sym); lines += cl; tables.append(t)
    except NoData as e: lines.append(str(e))
    try: tables.append(any_table(sym + " equity info", nget(300, "cm_live_equity_info", sym)))
    except NoData as e: lines.append(str(e))
    try:
        raw = nget(45, "symbol_full_fno_live_data", sym)
        rows = raw.get("data") if isinstance(raw, dict) else None
        if not rows: raise NoData("symbol_full_fno_live_data: no contracts from NSE")
        rows = sorted(rows, key=lambda r: -(num(r.get("openInterest")) or 0))[:12]
        tables.append(table(sym + " F&O contracts with highest OI", ["Expiry", "Type", "Strike", "LTP", "Chg %", "OI", "OI chg"],
                            [[r.get("expiryDate"), r.get("optionType"), r.get("strikePrice"), fm(r.get("lastPrice")), sg(r.get("pchange")),
                              fm(r.get("openInterest"), 0), sg(r.get("changeinOpenInterest"), 0)] for r in rows]))
    except NoData as e: lines.append(str(e))
    if not tables: raise NoData(f"no F&O data for {sym} - check the symbol")
    return sym + " futures and options", lines, tables

def rp_vwap(sym):
    df = nget(30, "index_live_heatmap", "NIFTY 50")
    out = []
    for _, r in df.iterrows():
        p, v = num(g(r, "lastPrice")), num(g(r, "VWAP"))
        if p and v and abs(p - v) / v < .003: out.append((str(g(r, "symbol")), p, v, (p - v) / v * 100, num(g(r, "pchange"))))
    out.sort(key=lambda x: abs(x[3]))
    return "Stocks near VWAP", [f"{len(out)} Nifty 50 stocks are within 0.3% of VWAP."], [table("Near VWAP", ["Symbol", "LTP", "VWAP", "Distance", "Day chg"], [[x[0], fm(x[1]), fm(x[2]), sg(x[3]) + "%", sg(x[4]) + "%"] for x in out[:15]])]

def live_candles(sym, iv="15m"):
    c = candles(sym, iv)
    if not c["live"]: raise NoData(f"no live chart for {sym}")
    return c["candles"]

def volume_profile(rows, bins=30):
    lo, hi = min(r["l"] for r in rows), max(r["h"] for r in rows)
    step = (hi - lo) / bins or 1; vol = [0.0] * bins
    traded = sum(r["v"] for r in rows) > 0
    for r in rows:
        a, b = int((r["l"] - lo) / step), min(bins - 1, int((r["h"] - lo) / step))
        for i in range(a, b + 1): vol[i] += (r["v"] if traded else 1) / (b - a + 1)
    poc = vol.index(max(vol)); a = b = poc; got = vol[poc]
    while got < .7 * sum(vol) and (a > 0 or b < bins - 1):
        left, right = vol[a - 1] if a > 0 else -1, vol[b + 1] if b < bins - 1 else -1
        if right >= left: b += 1; got += right
        else: a -= 1; got += left
    return lo + (poc + .5) * step, lo + (b + 1) * step, lo + a * step, traded

def rp_smc(sym):
    sym = sym or "NIFTY 50"; rows = live_candles(sym)
    last = rows[-1]; poc, vah, val, traded = volume_profile(rows)
    highs = [rows[i]["h"] for i in range(2, len(rows) - 2) if rows[i]["h"] == max(x["h"] for x in rows[i - 2:i + 3])]
    lows = [rows[i]["l"] for i in range(2, len(rows) - 2) if rows[i]["l"] == min(x["l"] for x in rows[i - 2:i + 3])]
    struct = "inside the last swing range"
    if highs and last["c"] > highs[-1]: struct = "bullish break of structure (close above last swing high)"
    elif lows and last["c"] < lows[-1]: struct = "bearish break of structure (close below last swing low)"
    gaps = []
    for i in range(2, len(rows)):
        a, c = rows[i - 2], rows[i]; after = rows[i + 1:]
        if c["l"] > a["h"] and all(x["l"] > a["h"] for x in after): gaps.append(["Bullish FVG", fm(a["h"]), fm(c["l"])])
        if c["h"] < a["l"] and all(x["h"] < a["l"] for x in after): gaps.append(["Bearish FVG", fm(c["h"]), fm(a["l"])])
    levels = [["Price", fm(last["c"])], ["VWAP", fm(last.get("vwap")) if last.get("vwap") else "no volume"], ["POC", fm(poc)], ["Value area high", fm(vah)], ["Value area low", fm(val)],
              ["Swing high", fm(highs[-1]) if highs else "-"], ["Swing low", fm(lows[-1]) if lows else "-"]]
    lines = [f"{sym} (15m, Yahoo, may be delayed): {struct}.",
             "Above value area - buyers in control." if last["c"] > vah else "Below value area - sellers in control." if last["c"] < val else "Inside value area - expect rotation around POC."]
    if not traded: lines.append("No volume for this index, so the profile counts time at price.")
    return "VWAP, volume profile and SMC", lines, [table("Levels", ["Level", "Price"], levels), table("Unfilled fair value gaps", ["Type", "From", "To"], gaps[-4:])]

def rp_opportunities(sym):
    s = scan("SECURITIES IN F&O", "auto")
    if not s["live"]: raise NoData("F&O scan not available from NSE")
    b = ban()
    if not b["live"]: raise NoData("ban list not available, so no trade ideas are given")
    out = []
    for p in s["picks"]:
        if p["symbol"] in b["symbols"] or p["signal"] not in ("Long buildup", "Short buildup"): continue
        try: rows = live_candles(p["symbol"])
        except NoData: continue
        last = rows[-1]; vw = last.get("vwap"); side = "LONG" if p["signal"] == "Long buildup" else "SHORT"
        if not vw or (side == "LONG") != (last["c"] > vw): continue
        risk = max(sum(x["h"] - x["l"] for x in rows[-14:]) / 14 * 1.2, last["c"] * .004); k = 1 if side == "LONG" else -1
        out.append([p["symbol"], side, p["signal"], sg(p["pchg"]) + "%", sg(p["oichg"]) + "%", fm(last["c"]), fm(last["c"] - k * risk), fm(last["c"] + 2 * k * risk), fm(vw)])
        if len(out) == 5: break
    lines = ["Candidates: " + ", ".join(f"{r[0]} ({r[1]})" for r in out) + "." if out else "Nothing lines up (buildup + VWAP side + not banned). No trade is fine.",
             "Study list only, not advice. Charts may be delayed: check the price on your terminal."]
    if phase() not in ("market", "close"): lines.append("Market is not in the live session, so treat levels as yesterday's.")
    return "Trade opportunities", lines, [table("Candidates (1:2)", ["Symbol", "Side", "OI signal", "Price", "OI", "Entry ref", "Stop", "Target", "VWAP"], out)]

def rp_closing(sym):
    n = index_row("NIFTY 50"); chg = num(g(n, "percentChange"))
    a, d = num(g(n, "advances")), num(g(n, "declines"))
    lines = [f"Nifty {fm(g(n, 'last'))} ({sg(chg)}%), day range {fm(g(n, 'low'))} - {fm(g(n, 'high'))}.",
             f"Nifty 50 breadth: {fm(a, 0)} up, {fm(d, 0)} down.",
             "Close intraday positions by 3:15; do not open fresh intraday trades now.",
             "Carry a position overnight only if it was planned as swing and the stop is in place.",
             "Then journal each trade: did it follow the plan?"]
    tables = []
    try: c = constituents("NIFTY 50"); tables = [c[0], c[1]]
    except NoData as e: lines.append(str(e))
    return "Closing hour and today's review", lines, tables

def rp_cas(sym):
    try: df = nget(20, "nse_closing_auction_session")
    except NoData: raise NoData("CAS only reports during the closing auction window")
    if not isinstance(df, pd.DataFrame): raise NoData(str(df)[:120])
    f = df.copy(); f["_p"] = f["perChange"].map(num); f = f.dropna(subset=["_p"]).sort_values("_p", ascending=False)
    cols = ["Symbol", "Ref price", "Final", "Chg", "Value"]
    row = lambda r: [r["symbol"], fm(r["refrencePrice"]), fm(r["finalPrice"] or r["IEP"]), sg(r["_p"]) + "%", fm(r["finalValue"], 0)]
    return "Closing auction (CAS)", [f"{len(f)} symbols reporting."], [table("CAS gainers", cols, [row(r) for _, r in f.head(8).iterrows()]), table("CAS losers", cols, [row(r) for _, r in f.tail(8).iloc[::-1].iterrows()])]

# ---------- sentiment, trade plan, counter trade (live data only) ----------
def sentiment():
    """Weighted vote of live factors. A factor with no live data is left out, never guessed."""
    votes, missing, ph = [], [], phase()

    def vote(name, weight, fn):
        try:
            value, v = fn()
            votes.append((name, value, v, weight))
        except Exception as e:
            print("sentiment", name, "->", e); missing.append(name)

    side = lambda x, up, down: 1 if x >= up else -1 if x <= down else 0

    def need(x):
        if x is None or x != x: raise NoData("missing value")
        return x

    def gap():
        price = need(num(g(nget(20, "cm_live_gifty_nifty").iloc[0], "lastprice")))
        prev = need(num(g(futures("NIFTY").iloc[0], "prevClose")))
        p = (price - prev) / prev * 100
        return f"{p:+.2f}%", side(p, .25, -.25)

    def day():
        p = need(num(g(index_row("NIFTY 50"), "percentChange")))
        return f"{p:+.2f}%", side(p, .25, -.25)

    def breadth():
        r = index_row("NIFTY 50"); a, d = need(num(g(r, "advances"))), need(num(g(r, "declines")))
        share = a / (a + d) * 100
        return f"{a:.0f} up / {d:.0f} down", side(share, 60, 40)

    def sector():
        s = sectors()
        if not s["live"]: raise NoData("no live sectors")
        up = sum((x["chg"] or 0) > 0 for x in s["sectors"]); n = len(s["sectors"])
        return f"{up} of {n} up", side(up / n, .65, .35)

    def trend():
        c = live_candles("NIFTY 50", "1d")[-1]
        v = 1 if c["c"] > c["ema20"] > c["ema50"] else -1 if c["c"] < c["ema20"] < c["ema50"] else 0
        return {1: "above EMA 20 and 50", -1: "below EMA 20 and 50", 0: "mixed"}[v], v

    def vix():
        r = index_row("INDIA VIX"); p = need(num(g(r, "percentChange")))
        return f"{fm(g(r, 'last'))} ({p:+.1f}%)", 1 if p <= -3 else -1 if p >= 3 else 0

    def pcr():
        df = nget(45, "fno_live_option_chain", "NIFTY")
        exp = pd.to_datetime(df["Expiry_Date"], format="mixed", dayfirst=True, errors="coerce")
        today = pd.Timestamp(now_ist().date())
        df = df[exp == (exp[exp >= today].min() if (exp >= today).any() else exp.min())]
        ce, pe = df["CALLS_OI"].sum(), df["PUTS_OI"].sum()
        if not ce: raise NoData("no call OI")
        return f"{pe / ce:.2f}", side(pe / ce, 1.2, .8)

    def fii_fut():
        d, df = latest_eod("fno_eod_participant_wise_oi")
        for _, r in df.iterrows():
            if str(g(r, "Client Type")).strip().upper() == "FII":
                lo, sh = need(num(g(r, "Future Index Long"))), need(num(g(r, "Future Index Short")))
                share = lo / (lo + sh) * 100
                return f"{share:.0f}% long ({d})", side(share, 55, 35)
        raise NoData("no FII row")

    def fii_cash():
        for _, r in nget(900, "cm_eod_fii_dii_activity").iterrows():
            if "FII" in str(g(r, "Category")).upper():
                net = need(num(g(r, "Net Value (₹ Cr)")))
                return f"{net:+,.0f} Cr", side(net, 500, -500)
        raise NoData("no FII row")

    if ph in ("before", "preopen"): vote("GIFT gap", 2, gap)
    last = " (last session)" if ph == "before" else ""
    vote("Nifty change" + last, 2, day)
    vote("Nifty 50 breadth" + last, 2, breadth)
    vote("Sectors" + last, 1, sector)
    vote("Daily trend", 2, trend)
    vote("India VIX" + last, 1, vix)
    vote("Option PCR", 1, pcr)
    vote("FII index futures", 1, fii_fut)
    vote("FII cash", 1, fii_cash)
    live = len(votes) >= 4
    score = round(100 * sum(v * w for _, _, v, w in votes) / sum(w for *_, w in votes)) if live else 0
    label = ("Bullish" if score >= 40 else "Mild bullish" if score >= 15 else "Bearish" if score <= -40
             else "Mild bearish" if score <= -15 else "Neutral") if live else "Unknown"
    bias = "long" if score >= 15 else "short" if score <= -15 else "auto"
    rows = [[n, val, {1: "Bullish", -1: "Bearish", 0: "Neutral"}[v], w] for n, val, v, w in votes]
    return {"live": live, "score": score, "label": label, "bias": bias, "rows": rows, "missing": missing}

def need_sentiment():
    s = sentiment()
    if not s["live"]: raise NoData(f"only {len(s['rows'])} live sentiment factors answered (4 needed)")
    return s

def rp_sentiment(sym):
    s = need_sentiment()
    call = {"long": "Prefer longs on pullbacks or breakouts.", "short": "Prefer shorts on bounces or breakdowns.",
            "auto": "No clear side: trade only range edges at half size, or stay out."}[s["bias"]]
    lines = [f"Sentiment: {s['label']} (score {s['score']:+d} on -100 to +100).", call]
    if s["missing"]: lines.append("Not counted (no data): " + ", ".join(s["missing"]) + ".")
    return "Market sentiment", lines, [table("Factors", ["Factor", "Reading", "Vote", "Weight"], s["rows"])]

def money():
    cap, risk = None, None
    if has_request_context():
        cap, risk = num(request.args.get("cap")), num(request.args.get("risk"))
    cap = cap if cap and 0 < cap < 1e12 else 500000
    risk = risk if risk and 0 < risk <= 5 else .5
    return cap, risk

def setup_rows(sym):
    """15m candles, completed bars only during the session, with ATR."""
    rows = live_candles(sym)
    if phase() in ("market", "close"):
        if rows[-1]["t"][:10] != now_ist().date().isoformat(): raise NoData(sym + ": no candle for today yet (chart is stale)")
        start = dt.datetime.fromisoformat(rows[-1]["t"])
        if start.tzinfo is None: start = start.replace(tzinfo=IST)
        if now_ist() < start + dt.timedelta(minutes=15): rows = rows[:-1]
    if len(rows) < 20: raise NoData(sym + ": not enough candles")
    atr = sum(x["h"] - x["l"] for x in rows[-14:]) / 14
    return rows, atr

def is_index(sym): return ALIAS.get(sym, sym) in YF

def rp_tradeplan(sym):
    s = need_sentiment(); cap, risk = money(); ph = phase()
    head = [f"Sentiment: {s['label']} ({s['score']:+d}).",
            {"before": "Before pre-open: levels come from the last session. Reconfirm after 9:30.",
             "preopen": "Pre-open: do not enter. Wait for the first 15-minute candle.",
             "market": "Live session: enter only if the trigger price trades.",
             "close": "Closing half hour: manage open trades, no fresh intraday entry.",
             "cas": "Closing auction: these levels are for the next session.",
             "after": "Market closed: these levels are for the next session."}[ph]]
    if sym: names = [sym]
    elif s["bias"] == "auto": names = ["NIFTY 50"]
    else:
        sc = scan("SECURITIES IN F&O", s["bias"]); b = ban()
        if not sc["live"]: raise NoData("F&O scan not available from NSE")
        if not b["live"]: raise NoData("ban list not available, so no stock ideas are given")
        want = "Long buildup" if s["bias"] == "long" else "Short buildup"
        names = [p["symbol"] for p in sc["picks"] if p["signal"] == want and p["symbol"] not in b["symbols"]]
        if not names: return "Trade plan", head + [f"No F&O stock shows {want.lower()} right now. No trade."], []
    sides = ["long", "short"] if s["bias"] == "auto" else [s["bias"]]
    if s["bias"] == "auto": head.append("Neutral day: both breakout sides listed at half size. Take only the one that triggers.")
    part = .5 if s["bias"] == "auto" or s["label"].startswith("Mild") else 1
    out, used, banned = [], 0, ban()
    for name in names:
        if used == (1 if sym else 3): break
        if not is_index(name):
            if banned["live"] and name in banned["symbols"]:
                head.append(name + " is in F&O ban: no fresh F&O position."); continue
            if not banned["live"]: head.append("Ban list not available: check " + name + " on NSE before trading.")
        try: rows, atr = setup_rows(name)
        except NoData as e: head.append(str(e)); continue
        used += 1
        for side in sides:
            k = 1 if side == "long" else -1
            entry = rows[-1]["h"] if k == 1 else rows[-1]["l"]
            dist = max(atr * 1.2, entry * .004)
            qty = "points only" if is_index(name) else str(min(math.floor(cap * risk * part / 100 / dist), math.floor(cap / entry)))
            out.append([name, side.upper(), ("above " if k == 1 else "below ") + fm(entry), fm(entry - k * dist), fm(entry + k * dist), fm(entry + 2 * k * dist), qty,
                        *lots_text(name, cap * risk * part / 100, dist, cap)])
    if not out: return "Trade plan", head + ["No usable setup. No trade."], []
    head += [f"Risk per trade {risk * part:.2f}% of ₹{cap:,.0f} = ₹{cap * risk * part / 100:,.0f}.",
             "Cash qty is for shares; F&O lots use the same risk budget (margin not checked).",
             "Book half at T1 and move the stop to entry. Chart data may be delayed: check your terminal. Study plan, not advice."]
    return "Trade plan", head, [table("Plan", ["Symbol", "Side", "Trigger", "Stop", "T1", "T2", "Cash qty", "Lot", "F&O lots"], out)]

def rsi(closes, n=14):
    d = pd.Series(closes).diff().dropna()
    up = d.clip(lower=0).ewm(alpha=1 / n, adjust=False).mean().iloc[-1]
    down = (-d.clip(upper=0)).ewm(alpha=1 / n, adjust=False).mean().iloc[-1]
    return 100 if not down else 100 - 100 / (1 + up / down)

def rp_counter(sym):
    """Mean-reversion trade against the current stretch. Needs stretch AND a reversal candle."""
    sym = sym or "NIFTY 50"; rows, atr = setup_rows(sym); cap, risk = money(); ph = phase()
    if not atr: raise NoData(sym + ": price is not moving")
    last, prev = rows[-1], rows[-2]
    mean = last.get("vwap") or last["ema20"]; mname = "VWAP" if last.get("vwap") else "EMA 20"
    k = -1 if last["c"] > mean else 1          # -1 = short a rally, +1 = buy a fall
    side = "SHORT" if k < 0 else "LONG"
    r = rsi([x["c"] for x in rows]); stretch = (last["c"] - mean) / atr
    _, vah, val, _ = volume_profile(rows)
    checks = [("Stretched from " + mname, f"{stretch:+.1f} ATR", abs(stretch) >= 1.5),
              ("RSI 14 extreme", f"{r:.0f}", r >= 70 if k < 0 else r <= 30),
              ("At value area edge", fm(vah if k < 0 else val), last["c"] >= vah if k < 0 else last["c"] <= val)]
    turned = last["c"] < prev["l"] if k < 0 else last["c"] > prev["h"]
    checks.append(("Reversal candle close", "yes" if turned else "not yet", turned))
    stretched = sum(c[2] for c in checks[:3]) >= 2
    entry = last["c"] if turned else (last["l"] if k < 0 else last["h"])
    extreme = max(x["h"] for x in rows[-5:]) if k < 0 else min(x["l"] for x in rows[-5:])
    stop = extreme - k * .1 * atr
    dist = abs(entry - stop); reward = (mean - entry) * k
    rr = reward / dist if dist else 0
    if not stretched: state = "NO SETUP: price is not stretched enough. Do not take a counter trade."
    elif rr < 1: state = f"SKIP: reward to {mname} is only {max(rr, 0):.1f} times the risk."
    elif not turned: state = f"WAIT: enter {side} only if price trades {'below' if k < 0 else 'above'} {fm(entry)}."
    else: state = f"TRIGGERED: {side} reversal candle is in."
    if ph != "market": state += " (Not a live entry window: treat as study.)"
    lines = [f"{sym} counter trade ({side}, against the current move).", state]
    s = sentiment()
    if s["live"] and s["bias"] != "auto":
        with_it = s["bias"] == side.lower()
        lines.append(f"Sentiment is {s['label']}: this trade goes {'with' if with_it else 'AGAINST'} it.")
    half = cap * risk / 2 / 100
    qty = "points only" if is_index(sym) or not dist else str(min(math.floor(half / dist), math.floor(cap / entry)))
    if not is_index(sym):
        b = ban()
        if b["live"] and sym in b["symbols"]: lines.append(sym + " is in F&O ban: no fresh F&O position.")
    lines.append(f"Counter trades are higher risk: half size (₹{half:,.0f}), no averaging, exit at the stop. Study only, not advice.")
    tables = [table("Checklist", ["Check", "Reading", "OK"], [[a, b, "Yes" if c else "No"] for a, b, c in checks])]
    if stretched and rr >= 1:
        tables.append(table("Levels", ["Side", "Entry", "Stop", "Target (" + mname + ")", "R:R", "Cash qty", "Lot", "F&O lots"],
                            [[side, fm(entry), fm(stop), fm(mean), f"{rr:.1f}", qty, *lots_text(sym, half, dist, cap)]]))
    return "Counter trade", lines, tables

@cached(1800)
def history_15m(sym):
    try:
        h = yf.Ticker(ysym(sym)).history(period="60d", interval="15m", auto_adjust=False)
        return [(i.date().isoformat(), float(r.High), float(r.Low), float(r.Close)) for i, r in h.iterrows()]
    except Exception as e:
        print("history:", sym, e); return []

def simulate(day, k, entry, dist):
    """R result of one breakout trade, or None if never triggered. Stop is assumed hit first inside a bar."""
    stop, half, inside = entry - k * dist, 0.0, False
    for _, h, l, c in day:
        best, worst = (h, l) if k == 1 else (l, h)
        if not inside:
            if (best - entry) * k < 0: continue
            inside = True
        if (worst - stop) * k <= 0: return half + (0.5 if half else 1) * (stop - entry) * k / dist
        if not half and (best - (entry + k * dist)) * k >= 0: half, stop = 0.5, entry
        if half and (best - (entry + 2 * k * dist)) * k >= 0: return half + 1.0
    return half + (0.5 if half else 1) * (day[-1][3] - entry) * k / dist if inside else None

def rp_backtest(sym):
    sym = sym or "NIFTY 50"; bars = history_15m(sym)
    days = {}
    for b in bars: days.setdefault(b[0], []).append(b)
    today = now_ist().date().isoformat()
    keys = [d for d in sorted(days) if d != today or phase() == "after"]
    res, past = {1: [], -1: []}, []
    for d in keys:
        day = days[d]
        if len(past) >= 14 and len(day) > 2:
            first = day[0]
            atr = sum(b[1] - b[2] for b in (past + [first])[-14:]) / 14
            for k in (1, -1):
                entry = first[1] if k == 1 else first[2]
                r = simulate(day[1:], k, entry, max(atr * 1.2, entry * .004))
                if r is not None: res[k].append(r)
        past += day
    if not res[1] and not res[-1]: raise NoData(f"not enough 15m history for {sym}")
    rows = [[name, len(v), f"{sum(x > 0 for x in v) / len(v) * 100:.0f}%" if v else "-", f"{sum(v):+.1f}", f"{sum(v) / len(v):+.2f}" if v else "-"]
            for name, v in (("LONG", res[1]), ("SHORT", res[-1]))]
    total = sum(res[1]) + sum(res[-1])
    return "Rule test", [f"{sym}: opening-candle breakout with the plan's stop and targets, last {len(keys)} sessions: {total:+.1f} R before costs.",
                         "R = money risked on one trade. No brokerage, taxes or slippage, so real results are worse.",
                         "A small sample. It tests the 9:30 version of the plan only, not the sentiment filter or counter trades."], [table("Result", ["Side", "Trades", "Winners", "Total R", "Avg R"], rows)]

def rp_plan(sym):
    lines, tables = [], []
    try:
        c = live_candles("NIFTY 50", "1d")[-1]; p = (c["h"] + c["l"] + c["c"]) / 3
        tables.append(table("Nifty levels for next session", ["R2", "R1", "Pivot", "S1", "S2"], [[fm(p + c["h"] - c["l"]), fm(2 * p - c["l"]), fm(p), fm(2 * p - c["h"]), fm(p - c["h"] + c["l"])]]))
        lines.append(f"Pivot {fm(p)} (from the {c['t'][:10]} candle).")
    except NoData as e: lines.append(str(e))
    for fn in (rp_sectors, rp_fiidii):
        try: _, l, t = fn(None); lines += l[:2]; tables += t[:1]
        except NoData as e: lines.append(str(e))
    s = scan("SECURITIES IN F&O", "auto")
    if s["live"]:
        tables.append(table("Stock watchlist (OI)", ["Symbol", "Signal", "Price", "OI"], [[p["symbol"], p["signal"], sg(p["pchg"]) + "%", sg(p["oichg"]) + "%"] for p in s["picks"]]))
        lines.append("Watchlist: " + ", ".join(p["symbol"] for p in s["picks"][:5]) + ".")
    else: lines.append("F&O scan not available.")
    s = sentiment()
    if s["live"]: lines.insert(0, f"Sentiment now: {s['label']} ({s['score']:+d}).")
    if phase() in ("preopen", "market", "close"): lines.insert(0, "Today's candle is still forming: re-run after 4:00 PM for final levels.")
    if tables and tables[0]["title"].startswith("Nifty levels"):
        r2, r1, pv, s1, s2 = tables[0]["rows"][0]
        tables.insert(1, table("Tomorrow: if / then", ["If Nifty", "Then", "Target", "Wrong if back"], [
            ["Holds above " + r1, "Longs only", r2, "below " + pv],
            ["Stays " + s1 + " to " + r1, "Range: small size or wait", pv, "outside range"],
            ["Holds below " + s1, "Shorts only", s2, "above " + pv]]))
    b = ban()
    if b["live"]: lines.append("Avoid (ban): " + (", ".join(b["symbols"]) or "none") + ".")
    if not tables: raise NoData("no data for a plan")
    return "Next day plan", lines, tables

def any_table(title, data, n=12, width=7):
    if isinstance(data, dict):
        rows = [[k, v] for k, v in data.items() if not isinstance(v, (dict, list))]
        return table(title, ["Item", "Value"], rows)
    df = pd.DataFrame(data) if isinstance(data, list) else data
    df = df.iloc[:n, :width]
    return table(title, list(df.columns), df.values.tolist())

def rp_underlying(sym):
    return "Most active underlyings", [], [any_table("By F&O activity", nget(45, "fno_live_most_active_underlying"))]

def rp_contracts(sym):
    sym = sym or "NIFTY"
    df = pd.DataFrame(nget(45, "fno_live_active_contracts", sym))
    keep = ["Expiry Date", "Option Type", "Strike Price", "Last", "%Change", "Volume (Contracts)", "OI", "% Chng in OI"]
    df = df[[c for c in keep if c in df.columns]]
    return sym + " active contracts", [], [any_table(sym + " options", df, 15, 8)]

def rp_partvol(sym):
    d, df = latest_eod("fno_eod_participant_wise_vol")
    return "Participant-wise volume", [f"File date {d}."], [any_table("Contracts traded", df)]

def rp_mwpl(sym):
    d, df = latest_eod("fno_eod_mwpl_3")
    return "MWPL", [f"File date {d}. First 20 rows."], [any_table("Market wide position limit", df, 20)]

REPORTS = {"underlying": rp_underlying, "contracts": rp_contracts, "partvol": rp_partvol, "mwpl": rp_mwpl, "gap": rp_gap, "basis": rp_basis, "fiidii": rp_fiidii, "ban": rp_ban, "events": rp_events, "preopen": rp_preopen,
           "breadth": rp_breadth, "active": rp_active, "extremes": rp_extremes, "indexfut": rp_indexfut, "chain": rp_chain,
           "vix": rp_vix, "sectors": rp_sectors, "stock": rp_stock, "vwap": rp_vwap, "smc": rp_smc,
           "backtest": rp_backtest, "sentiment": rp_sentiment, "tradeplan": rp_tradeplan, "counter": rp_counter,
           "opportunities": rp_opportunities, "closing": rp_closing, "cas": rp_cas, "plan": rp_plan}

# Pre-open and CAS exist only in short windows, so the last good copy is kept for later.
KEEP = ("preopen", "cas")
SAVED_FILE = os.path.join(HERE, "saved_reports.json")

def load_saved():
    try:
        with open(SAVED_FILE, encoding="utf-8") as fh: return json.load(fh)
    except (OSError, ValueError): return {}

def report(kind, sym):
    r = build_report(kind, sym)
    if kind not in KEEP: return r
    saved = load_saved()
    if r["ok"]:
        saved[kind] = r
        try:
            with open(SAVED_FILE, "w", encoding="utf-8") as fh: json.dump(saved, fh)
        except OSError as e: print("save report:", e)
    elif kind in saved:
        old = saved[kind]
        return dict(old, lines=[f"SAVED COPY from {old['asof']} (not live now)."] + old["lines"], phase=phase())
    elif kind == "cas":
        c = build_report("closing", sym)
        note = ["No CAS result saved yet. Keep server.py running during 3:30-3:40 PM and it saves by itself."]
        if c["ok"]: r = dict(c, kind=kind, title="CAS not saved yet: market summary", lines=note + c["lines"][:2])
        else: r["lines"] = note + r["lines"]
    return r

def capture_loop():
    """Save pre-open and CAS results on trading days, even if nobody asks."""
    while True:
        try:
            n = now_ist(); m = n.hour * 60 + n.minute
            if phase() != "after" and (548 <= m < 555 or 936 <= m < 950): report("preopen" if m < 600 else "cas", "")
        except Exception as e: print("capture:", e)
        time.sleep(60)

def build_report(kind, sym):
    try:
        title, lines, tables = REPORTS[kind](sym)
        ok = True
    except NoData as e:
        title, lines, tables, ok = kind, [f"Not available: {e}."], [], False
    except Exception as e:
        print("report", kind, "failed:", repr(e))
        title, lines, tables, ok = kind, [f"Could not build this report ({type(e).__name__}). See the server window."], [], False
    return {"ok": ok, "kind": kind, "title": title, "lines": lines, "tables": tables, "phase": phase(), "asof": now_ist().strftime("%d-%b %H:%M IST")}

@app.route("/api/sentiment")
def r_sentiment(): return jsonify(sentiment())

@app.route("/api/holidays")
def r_holidays(): return jsonify(sorted(holidays()))

@app.route("/api/report")
def r_report():
    kind = request.args.get("kind", "")
    sym = re.sub(r"[^A-Z0-9&\- ]", "", request.args.get("symbol", "").upper())[:30]
    if kind not in REPORTS: return jsonify(ok=False, title="Unknown report", lines=["Unknown report: " + kind[:30]], tables=[]), 404
    return jsonify(report(kind, sym))

if __name__ == "__main__":
    threading.Thread(target=capture_loop, daemon=True).start()
    print("Open http://localhost:5000"); app.run(host="127.0.0.1", port=5000, debug=False)
