"""
Cloud MetaTrader5 Adapter for Linux / Render.com ($0 Free Cloud Hosting).
Provides live market candles & ticks from Binance (Crypto) and Yahoo Finance
(XAUUSD, XAGUSD, USOIL, NASDAQ, EURUSD, GBPUSD, USDJPY) when Windows MT5
is not available, with zero edits to app.py.
"""
import os
import json
import fnmatch
import time
import threading
import urllib.request
from types import SimpleNamespace

TIMEFRAME_M1 = 1
TIMEFRAME_M5 = 5
TIMEFRAME_M15 = 15
TIMEFRAME_M30 = 30
TIMEFRAME_H1 = 16385
TIMEFRAME_H4 = 16388

_YAHOO_MAP = {
    "XAUUSD": "GC=F",
    "XAGUSD": "SI=F",
    "USOIL": "CL=F",
    "NASDAQ": "NQ=F",
    "EURUSD": "EURUSD=X",
    "GBPUSD": "GBPUSD=X",
    "USDJPY": "USDJPY=X",
    "BTC": "BTC-USD",
    "ETH": "ETH-USD",
    "SOL": "SOL-USD",
    "BNB": "BNB-USD",
    "XRP": "XRP-USD",
}

_BINANCE_MAP = {
    "BTC": "BTCUSDT",
    "BTCUSD": "BTCUSDT",
    "ETH": "ETHUSDT",
    "ETHUSD": "ETHUSDT",
    "SOL": "SOLUSDT",
    "SOLUSD": "SOLUSDT",
    "BNB": "BNBUSDT",
    "BNBUSD": "BNBUSDT",
    "XRP": "XRPUSDT",
    "XRPUSD": "XRPUSDT",
}

_SWISSQUOTE_MAP = {
    "XAUUSD": ("XAU", "USD"),
    "XAGUSD": ("XAG", "USD"),
    "EURUSD": ("EUR", "USD"),
    "GBPUSD": ("GBP", "USD"),
    "USDJPY": ("USD", "JPY"),
}

_DIGITS_MAP = {
    "EURUSD": 5,
    "GBPUSD": 5,
    "XRP": 4,
    "USDJPY": 3,
    "XAGUSD": 3,
}

_cache_lock = threading.Lock()
_rates_cache = {}   # (sym, tf) -> (ts, _RatesArray)
_tick_cache = {}    # sym -> (ts, SimpleNamespace)
_fail_cache = {}    # (sym, tf) -> ts


class _ColumnProxy:
    def __init__(self, vals):
        self._vals = list(vals)

    def tolist(self):
        return list(self._vals)

    def __iter__(self):
        return iter(self._vals)

    def __len__(self):
        return len(self._vals)

    def __getitem__(self, idx):
        return self._vals[idx]


class _RatesArray:
    """Mimics MetaTrader5 numpy structured array for app.py & signal_engine.py."""
    def __init__(self, rows):
        self._rows = list(rows)

    def __len__(self):
        return len(self._rows)

    def __getitem__(self, key):
        if isinstance(key, str):
            return _ColumnProxy([r[key] for r in self._rows])
        if isinstance(key, slice):
            return _RatesArray(self._rows[key])
        return self._rows[key]

    def __iter__(self):
        return iter(self._rows)


def _norm_sym(sym):
    s = (sym or "XAUUSD").strip().upper()
    for base in ("XAUUSD", "XAGUSD", "USOIL", "NASDAQ", "EURUSD", "GBPUSD", "USDJPY", "BTC", "ETH", "SOL", "BNB", "XRP"):
        if s.startswith(base):
            return base
    if s in ("GOLD",):
        return "XAUUSD"
    if s in ("SILVER",):
        return "XAGUSD"
    if s in ("WTI", "XTIUSD", "CL"):
        return "USOIL"
    if s in ("NAS100", "USTEC", "US100", "NDX"):
        return "NASDAQ"
    return s


def _tf_to_str(tf):
    return {
        TIMEFRAME_M1: "M1",
        TIMEFRAME_M5: "M5",
        TIMEFRAME_M15: "M15",
        TIMEFRAME_M30: "M30",
        TIMEFRAME_H1: "H1",
        TIMEFRAME_H4: "H4",
    }.get(tf, "M5")



_KRAKEN_MAP = {
    "BTC": "XBTUSD",
    "ETH": "ETHUSD",
    "SOL": "SOLUSD",
    "BNB": "BNBUSD",
    "XRP": "XRPUSD",
}

_COINBASE_MAP = {
    "BTC": "BTC-USD",
    "ETH": "ETH-USD",
    "SOL": "SOL-USD",
    "XRP": "XRP-USD",
}


def _fetch_kraken(base_sym, tf_label, count):
    pair = _KRAKEN_MAP.get(base_sym)
    if not pair:
        return None
    iv = {"M1": 1, "M5": 5, "M15": 15, "M30": 30, "H1": 60, "H4": 240}.get(tf_label, 5)
    url = f"https://api.kraken.com/0/public/OHLC?pair={pair}&interval={iv}"
    try:
        req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
        with urllib.request.urlopen(req, timeout=2.5) as resp:
            data = json.loads(resp.read().decode("utf-8"))
        if data.get("error"):
            return None
        res = data.get("result") or {}
        rows = None
        for k, v in res.items():
            if k != "last" and isinstance(v, list):
                rows = v
                break
        if not rows:
            return None
        out = [{
            "time": int(r[0]),
            "open": float(r[1]),
            "high": float(r[2]),
            "low": float(r[3]),
            "close": float(r[4]),
            "tick_volume": float(r[6]),
        } for r in rows[-int(count):]]
        return out if out else None
    except Exception:
        return None


def _fetch_coinbase(base_sym, tf_label, count):
    pair = _COINBASE_MAP.get(base_sym)
    if not pair:
        return None
    gran = {"M1": 60, "M5": 300, "M15": 900, "H1": 3600}.get(tf_label)
    if not gran:
        return None
    url = f"https://api.exchange.coinbase.com/products/{pair}/candles?granularity={gran}"
    try:
        req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
        with urllib.request.urlopen(req, timeout=2.5) as resp:
            rows = json.loads(resp.read().decode("utf-8"))
        if not isinstance(rows, list) or not rows:
            return None
        rows = list(reversed(rows))[-int(count):]
        out = [{
            "time": int(r[0]),
            "low": float(r[1]),
            "high": float(r[2]),
            "open": float(r[3]),
            "close": float(r[4]),
            "tick_volume": float(r[5]),
        } for r in rows]
        return out if out else None
    except Exception:
        return None


def _fetch_binance(base_sym, tf_label, count):
    pair = _BINANCE_MAP.get(base_sym)
    if not pair:
        return None
    iv = {"M1": "1m", "M5": "5m", "M15": "15m", "M30": "30m", "H1": "1h", "H4": "4h"}.get(tf_label, "5m")
    lim = min(max(int(count), 10), 500)
    for host in ("https://data-api.binance.vision", "https://api.binance.com"):
        url = f"{host}/api/v3/klines?symbol={pair}&interval={iv}&limit={lim}"
        try:
            req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
            with urllib.request.urlopen(req, timeout=2.5) as resp:
                rows = json.loads(resp.read().decode("utf-8"))
            out = []
            for r in rows:
                out.append({
                    "time": int(r[0] // 1000),
                    "open": float(r[1]),
                    "high": float(r[2]),
                    "low": float(r[3]),
                    "close": float(r[4]),
                    "tick_volume": float(r[5]),
                })
            if out:
                return out
        except Exception:
            continue
    return None


def _fetch_yahoo(base_sym, tf_label, count):
    ticker = _YAHOO_MAP.get(base_sym)
    if not ticker:
        return None
    iv_map = {
        "M1": ("1m", "5d"),
        "M5": ("5m", "5d"),
        "M15": ("15m", "5d"),
        "M30": ("30m", "1mo"),
        "H1": ("60m", "1mo"),
        "H4": ("60m", "3mo"),
    }
    iv, rng = iv_map.get(tf_label, ("5m", "5d"))
    url = f"https://query1.finance.yahoo.com/v8/finance/chart/{ticker}?interval={iv}&range={rng}"
    try:
        req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
        with urllib.request.urlopen(req, timeout=2.5) as resp:
            data = json.loads(resp.read().decode("utf-8"))
        res = (data.get("chart") or {}).get("result") or []
        if not res:
            return None
        ts_list = res[0].get("timestamp") or []
        q = ((res[0].get("indicators") or {}).get("quote") or [{}])[0]
        opens = q.get("open") or []
        highs = q.get("high") or []
        lows = q.get("low") or []
        closes = q.get("close") or []
        vols = q.get("volume") or []
        out = []
        for i in range(min(len(ts_list), len(closes))):
            if opens[i] is None or highs[i] is None or lows[i] is None or closes[i] is None:
                continue
            out.append({
                "time": int(ts_list[i]),
                "open": float(opens[i]),
                "high": float(highs[i]),
                "low": float(lows[i]),
                "close": float(closes[i]),
                "tick_volume": float(vols[i] or 100.0) if i < len(vols) else 100.0,
            })
        return out[-int(count):] if out else None
    except Exception:
        return None


_sq_cache = {}  # base_sym -> (ts, bid, ask)


def _fetch_swissquote_tick(base_sym):
    pair = _SWISSQUOTE_MAP.get(base_sym)
    if not pair:
        return None
    now = time.time()
    with _cache_lock:
        cached = _sq_cache.get(base_sym)
        if cached and (now - cached[0]) < 3.0:
            return cached[1], cached[2]

    b_ccy, q_ccy = pair
    url = f"https://forex-data-feed.swissquote.com/public-quotes/bboquotes/instrument/{b_ccy}/{q_ccy}"
    try:
        req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
        with urllib.request.urlopen(req, timeout=2.5) as resp:
            data = json.loads(resp.read().decode("utf-8"))
        if isinstance(data, list) and data:
            profiles = data[0].get("spreadProfilePrices") or []
            chosen = next((p for p in profiles if str(p.get("spreadProfile", "")).lower() in ("standard", "prime")), None)
            if not chosen and profiles:
                chosen = profiles[0]
            if chosen and chosen.get("bid") is not None and chosen.get("ask") is not None:
                bid = float(chosen["bid"])
                ask = float(chosen["ask"])
                with _cache_lock:
                    _sq_cache[base_sym] = (now, bid, ask)
                return bid, ask
    except Exception:
        pass

    # Fallback for XAUUSD / XAGUSD: Gold-API & GoldPrice.org live spot endpoints
    if base_sym in ("XAUUSD", "XAGUSD"):
        sym_code = "XAU" if base_sym == "XAUUSD" else "XAG"
        spread_half = 0.18 if base_sym == "XAUUSD" else 0.02
        try:
            req = urllib.request.Request(f"https://api.gold-api.com/price/{sym_code}", headers={"User-Agent": "Mozilla/5.0"})
            with urllib.request.urlopen(req, timeout=2.5) as resp:
                gd = json.loads(resp.read().decode("utf-8"))
            px = float(gd.get("price") or 0)
            if px > (500 if base_sym == "XAUUSD" else 5):
                bid, ask = px - spread_half, px + spread_half
                with _cache_lock:
                    _sq_cache[base_sym] = (now, bid, ask)
                return bid, ask
        except Exception:
            pass
        try:
            req = urllib.request.Request("https://data-asg.goldprice.org/dbXRates/USD", headers={"User-Agent": "Mozilla/5.0"})
            with urllib.request.urlopen(req, timeout=2.5) as resp:
                gp = json.loads(resp.read().decode("utf-8"))
            items = gp.get("items") or []
            if items:
                px = float(items[0].get("xauPrice" if base_sym == "XAUUSD" else "xagPrice") or 0)
                if px > (500 if base_sym == "XAUUSD" else 5):
                    bid, ask = px - spread_half, px + spread_half
                    with _cache_lock:
                        _sq_cache[base_sym] = (now, bid, ask)
                    return bid, ask
        except Exception:
            pass
    return None


def initialize(*args, **kwargs):
    return True


def last_error():
    return (1, "Cloud Live Feed OK")


def account_info():
    return SimpleNamespace(
        balance=10000.0,
        equity=10000.0,
        leverage=100,
        currency="USD",
        server="AKAMAI-CLOUD-FEED",
    )


def symbols_get(group=None):
    names = list(_YAHOO_MAP.keys())
    if group:
        patterns = [p.strip().upper() for p in str(group).split(",") if p.strip()]
        if patterns:
            names = [
                s for s in names
                if any(fnmatch.fnmatch(s.upper(), pat) for pat in patterns)
            ]
    return [SimpleNamespace(name=s) for s in names]


def symbol_select(symbol, enable=True):
    return True


def symbol_info(symbol):
    base = _norm_sym(symbol)
    digits = _DIGITS_MAP.get(base, 2)
    pt = 10.0 ** (-digits)
    return SimpleNamespace(
        name=base,
        point=pt,
        digits=digits,
        trade_tick_value=1.0,
        trade_tick_size=pt,
        trade_contract_size=100.0 if base == "XAUUSD" else 1.0,
        volume_min=0.01,
        volume_max=100.0,
        volume_step=0.01,
        visible=True,
    )


def copy_rates_from_pos(symbol, timeframe, start_pos=0, count=100):
    base = _norm_sym(symbol)
    tf_label = _tf_to_str(timeframe)
    key = (base, tf_label)
    now = time.time()
    with _cache_lock:
        cached = _rates_cache.get(key)
        if cached and (now - cached[0]) < 25.0 and len(cached[1]) >= min(count, 30):
            arr = cached[1]
            return _RatesArray(arr._rows[-int(count):])
        fail_ts = _fail_cache.get(key)
        if fail_ts and (now - fail_ts) < 120.0:
            if cached:
                return _RatesArray(cached[1]._rows[-int(count):])
            return None

    if base == "XAUUSD":
        if os.environ.get("BINANCE_GOLD", "").strip().lower() in ("1", "true", "yes"):
            _BINANCE_MAP["XAUUSD"] = "PAXGUSDT"
            rows = _fetch_binance("XAUUSD", tf_label, max(count, 120)) or _fetch_yahoo("XAUUSD", tf_label, max(count, 120))
        else:
            rows = _fetch_yahoo("XAUUSD", tf_label, max(count, 120))
            if not rows:
                _BINANCE_MAP["XAUUSD"] = "PAXGUSDT"
                rows = _fetch_binance("XAUUSD", tf_label, max(count, 120))
    else:
        rows = (
            _fetch_kraken(base, tf_label, max(count, 120))
            or _fetch_coinbase(base, tf_label, max(count, 120))
            or _fetch_binance(base, tf_label, max(count, 120))
            or _fetch_yahoo(base, tf_label, max(count, 120))
        )
    if not rows:
        with _cache_lock:
            _fail_cache[key] = now
            cached = _rates_cache.get(key)
        if cached:
            return _RatesArray(cached[1]._rows[-int(count):])
        return None
    # Calibrate candle prices to live Swissquote/Spot MT5 quote so Futures/PAXG offset disappears
    if base in _SWISSQUOTE_MAP:
        sq = _fetch_swissquote_tick(base)
        if sq:
            mid_live = (sq[0] + sq[1]) / 2.0
            offset = mid_live - float(rows[-1]["close"])
            if 0.01 < abs(offset) < 150.0:
                digits = _DIGITS_MAP.get(base, 2)
                rows = [
                    {
                        "time": r["time"],
                        "open": round(r["open"] + offset, digits),
                        "high": round(r["high"] + offset, digits),
                        "low": round(r["low"] + offset, digits),
                        "close": round(r["close"] + offset, digits),
                        "tick_volume": r["tick_volume"],
                    }
                    for r in rows
                ]
    arr = _RatesArray(rows)
    with _cache_lock:
        _rates_cache[key] = (now, arr)
    return _RatesArray(rows[-int(count):])


def symbol_info_tick(symbol):
    base = _norm_sym(symbol)
    now = time.time()
    with _cache_lock:
        cached = _tick_cache.get(base)
        if cached and (now - cached[0]) < 4.0:
            return cached[1]

    digits = _DIGITS_MAP.get(base, 2)
    sq = _fetch_swissquote_tick(base)
    if sq:
        tick = SimpleNamespace(
            bid=round(sq[0], digits),
            ask=round(sq[1], digits),
            time=int(now),
        )
        with _cache_lock:
            _tick_cache[base] = (now, tick)
        return tick

    rates = copy_rates_from_pos(base, TIMEFRAME_M1, 0, 5)
    if not rates or len(rates) == 0:
        return None
    last_px = float(rates[-1]["close"])
    digits = _DIGITS_MAP.get(base, 2)
    half_spread = 0.15 if base == "XAUUSD" else (last_px * 0.0001)
    tick = SimpleNamespace(
        bid=round(last_px - half_spread, digits),
        ask=round(last_px + half_spread, digits),
        time=int(now),
    )
    with _cache_lock:
        _tick_cache[base] = (now, tick)
    return tick


def warm_symbols_parallel(symbols, max_workers=6):
    from concurrent.futures import ThreadPoolExecutor
    tfs = (TIMEFRAME_M1, TIMEFRAME_M5, TIMEFRAME_M15, TIMEFRAME_H1)

    def _warm_one(sym):
        try:
            symbol_info_tick(sym)
            for tf in tfs:
                cnt = 1000 if tf == TIMEFRAME_M1 else (120 if tf == TIMEFRAME_H1 else 300)
                copy_rates_from_pos(sym, tf, 0, cnt)
        except Exception:
            pass

    with ThreadPoolExecutor(max_workers=max_workers) as pool:
        list(pool.map(_warm_one, list(symbols)))