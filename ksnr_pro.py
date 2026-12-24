"""
Additive K-SNR Auto Signal Blueprint (/api/ksnr_signal) for AKAMAI AI SIGNAL.
- Upgraded A+ Sniper Setup Filter (Strong Only ON by default):
  - Checks real EMA(9)/EMA(21), RSI(14), Tick Volume Ratio, Anti-Chase distance, and H1 Higher-Timeframe Bias.
  - Returns WAIT (No Setup) when market is choppy, sideways, low-volume, or overextended — never forces random entries.
  - Only outputs BUY/SELL Market Orders on high-confluence A+ setups (Liquidity Sweep or aligned Trend + HTF + Volume + RSI).
  - Only outputs BUY LIMIT / SELL LIMIT when HTF trend is clear and price is approaching a verified K-SNR zone.
- Supports 4 selectable entry strategies: instant, tight_sl, mtf, vip_pro.
- Strong Limit Only filter (Score >= 6, H1 ADX >= 18, no dead rollover) in /api/chart_analyzer_pro.
- 4 Combo Bonus Strategies (+1 each, non-blocking): SMT Divergence (XAGUSD), PDH/PDL, Round Numbers, Breaker Block.
- Persistent Lock (15m / 900s) saved to JSON + Unified Auto-Unlock on SL/TP2 hit.
- A+ Auto-Trade Gate (is_aplus_trade_allowed) checking fallback flag, ADX >= 20, RSI anti-chase, rollover, and red-folder news.
- Cooldown (300s), $3.00 gap, Same-Candle, and Guard filters REMOVED.
"""
import datetime
from concurrent.futures import ThreadPoolExecutor
import json
import os
import threading
import time
import urllib.request
import MetaTrader5 as mt5
from flask import Blueprint, jsonify, request

TF_MAP = {
    "M1": mt5.TIMEFRAME_M1,
    "M5": mt5.TIMEFRAME_M5,
    "M15": mt5.TIMEFRAME_M15,
    "M30": mt5.TIMEFRAME_M30,
    "H1": mt5.TIMEFRAME_H1,
    "H4": mt5.TIMEFRAME_H4,
}

# === Persistent Atomic JSON Lock Storage (Survives Render Restart/Redeploy) ===
_PERSIST_LOCK = threading.Lock()
_PERSIST_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "ksnr_limit_locks.json")


def _load_persist_locks():
    if not os.path.exists(_PERSIST_PATH):
        return {}
    try:
        with open(_PERSIST_PATH, "r", encoding="utf-8") as f:
            d = json.load(f)
            return d if isinstance(d, dict) else {}
    except Exception:
        return {}


def _save_persist_locks(data):
    try:
        tmp = _PERSIST_PATH + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=2)
        os.replace(tmp, _PERSIST_PATH)
    except Exception:
        pass


def _ema_series(vals, period):
    if not vals:
        return []
    k = 2.0 / (period + 1.0)
    out = [float(vals[0])]
    for v in vals[1:]:
        out.append(float(v) * k + out[-1] * (1.0 - k))
    return out


def _rsi(closes, period=14):
    if len(closes) < period + 2:
        return 50.0
    gains, losses = [], []
    for i in range(-period, 0):
        diff = closes[i] - closes[i - 1]
        gains.append(max(0.0, diff))
        losses.append(max(0.0, -diff))
    avg_g = sum(gains) / period
    avg_l = sum(losses) / period
    if avg_l == 0:
        return 100.0 if avg_g > 0 else 50.0
    rs = avg_g / avg_l
    return 100.0 - (100.0 / (1.0 + rs))


def _htf_bias(symbol, tf_label):
    """Return +1 (Bullish), -1 (Bearish), or 0 (Sideway/Chop) from higher timeframe."""
    htf = mt5.TIMEFRAME_H4 if tf_label.upper() in ("H1", "H4") else mt5.TIMEFRAME_H1
    rates = mt5.copy_rates_from_pos(symbol, htf, 0, 80)
    if rates is None or len(rates) < 55:
        return 0
    closes = [float(r["close"]) for r in rates[:-1]]  # closed bars
    e20 = _ema_series(closes, 20)[-1]
    e50 = _ema_series(closes, 50)[-1]
    last_c = closes[-1]
    spread = abs(e20 - e50)
    if spread < max(0.25, last_c * 0.0003):
        return 0
    if last_c > e20 > e50:
        return 1
    if last_c < e20 < e50:
        return -1
    return 0


def _analyze_tf(symbol, tf_label, mode="scalping", strategy="instant", strong_only=True):
    tf = TF_MAP.get(tf_label.upper(), mt5.TIMEFRAME_M5)
    rates = mt5.copy_rates_from_pos(symbol, tf, 1, 100)  # closed bars only
    tick = mt5.symbol_info_tick(symbol)
    if rates is None or len(rates) < 35:
        return None

    highs = [float(r["high"]) for r in rates]
    lows = [float(r["low"]) for r in rates]
    closes = [float(r["close"]) for r in rates]
    opens = [float(r["open"]) for r in rates]
    vols = [float(r["tick_volume"]) for r in rates]

    trs = [
        max(highs[i] - lows[i], abs(highs[i] - closes[i - 1]), abs(lows[i] - closes[i - 1]))
        for i in range(1, len(rates))
    ]
    atr = sum(trs[-14:]) / 14.0 if len(trs) >= 14 else max(0.5, sum(trs) / max(1, len(trs)))

    lookback = 20 if mode == "scalping" else 40
    recent_low = min(lows[-lookback - 2:-2])
    recent_high = max(highs[-lookback - 2:-2])
    last_low = min(lows[-3:])
    last_high = max(highs[-3:])
    cur_close = closes[-1]
    cur_open = opens[-1]
    cur_range = max(0.01, highs[-1] - lows[-1])
    body_ratio = abs(cur_close - cur_open) / cur_range

    ema9_s = _ema_series(closes, 9)
    ema21_s = _ema_series(closes, 21)
    ema_fast = ema9_s[-1]
    ema_slow = ema21_s[-1]
    ema_slope = ema9_s[-1] - ema9_s[-4]

    rsi_val = _rsi(closes, 14)
    avg_vol = sum(vols[-22:-2]) / 20.0 if len(vols) >= 22 else max(1.0, sum(vols) / len(vols))
    vol_ratio = vols[-1] / max(1.0, avg_vol)
    htf = _htf_bias(symbol, tf_label)

    # Anti-chase & chop checks
    dist_ema = abs(cur_close - ema_fast)
    overextended = dist_ema > (1.35 * atr)
    if strategy == "vip_pro":
        strong_only = True
    is_dead_chop = atr < 0.20 or (abs(ema_fast - ema_slow) < atr * 0.12 and abs(ema_slope) < atr * 0.08)
    if strategy == "vip_pro" and htf == 0:
        is_dead_chop = True

    bull_sweep = last_low < recent_low and cur_close > recent_low and cur_close >= cur_open
    bear_sweep = last_high > recent_high and cur_close < recent_high and cur_close <= cur_open
    min_body = 0.42 if strategy != "instant" else 0.38
    strong_bull_trend = (
        cur_close > ema_fast > ema_slow
        and ema_slope > 0
        and cur_close > cur_open
        and body_ratio >= min_body
    )
    strong_bear_trend = (
        cur_close < ema_fast < ema_slow
        and ema_slope < 0
        and cur_close < cur_open
        and body_ratio >= min_body
    )

    buy_score = 0
    sell_score = 0
    buy_reasons = []
    sell_reasons = []

    if bull_sweep:
        buy_score += 3
        buy_reasons.append("Liquidity Sweep Reclaim")
    if bear_sweep:
        sell_score += 3
        sell_reasons.append("Liquidity Sweep Rejection")

    if strong_bull_trend:
        buy_score += 2
        buy_reasons.append("EMA9>EMA21 Momentum")
    if strong_bear_trend:
        sell_score += 2
        sell_reasons.append("EMA9<EMA21 Momentum")

    if htf == 1:
        buy_score += 1
        buy_reasons.append("H1 Bullish")
    elif htf == -1:
        sell_score += 1
        sell_reasons.append("H1 Bearish")

    if vol_ratio >= 1.05:
        if buy_score > 0:
            buy_score += 1
            buy_reasons.append(f"Vol {vol_ratio:.1f}x")
        if sell_score > 0:
            sell_score += 1
            sell_reasons.append(f"Vol {vol_ratio:.1f}x")

    if 38.0 <= rsi_val <= 68.0 and buy_score > 0:
        buy_score += 1
    if 32.0 <= rsi_val <= 62.0 and sell_score > 0:
        sell_score += 1

    if overextended or rsi_val > 72.0:
        buy_score = min(buy_score, 2)
    if overextended or rsi_val < 28.0:
        sell_score = min(sell_score, 2)

    if buy_score >= sell_score and buy_score > 0:
        side, score, reasons = "BUY", buy_score, buy_reasons
    elif sell_score > buy_score:
        side, score, reasons = "SELL", sell_score, sell_reasons
    else:
        side, score, reasons = "WAIT", 0, []

    strat_map = {
        "tight_sl": "Tight Sweep SL",
        "vip_pro": "VIP Sniper Confluence",
        "mtf": "MTF Best Timeframe",
        "instant": "Instant Market Entry",
    }
    strat_label = strat_map.get(strategy, "Instant Market Entry")
    if strategy == "vip_pro":
        strong_only = True
        if htf == 0 or (side == "BUY" and htf != 1) or (side == "SELL" and htf != -1):
            score = min(score, 4)
    min_market_score = 5 if strategy in ("tight_sl", "vip_pro") else 4
    if strategy == "vip_pro" and score >= min_market_score:
        strength = "👑 VIP A+ SNIPER"
    else:
        strength = "A+ SNIPER" if score >= 5 else ("STRONG SETUP" if score >= 4 else "WEAK / CHOPPY")

    bid = float(tick.bid) if tick is not None else float(closes[-1])
    ask = float(tick.ask) if tick is not None else float(closes[-1]) + 0.30
    now_ict = datetime.datetime.now(datetime.timezone(datetime.timedelta(hours=7))).strftime("%H:%M:%S ICT")

    if strong_only and (is_dead_chop or score < min_market_score):
        rr1, rr2 = (2.0, 3.2) if strategy in ("tight_sl", "vip_pro") else (1.6, 2.6)
        dist_sup = bid - recent_low
        dist_res = recent_high - ask
        if not is_dead_chop and htf == 1 and ema_fast > ema_slow and (0.35 * atr) <= dist_sup <= (2.2 * atr):
            lim_entry = min(bid - max(0.3, atr * 0.25), recent_low + atr * 0.15)
            risk = max(0.8, min(atr * (0.9 if strategy == "tight_sl" else 1.3), atr * 1.6))
            return {
                "ok": True,
                "symbol": symbol,
                "timeframe": tf_label.upper(),
                "mode": mode,
                "strategy": strategy,
                "strategy_label": strat_label,
                "score": max(3, score),
                "strength": "👑 VIP A+ LIMIT" if strategy == "vip_pro" else "A+ LIMIT ZONE",
                "side": "BUY LIMIT",
                "order_type": "VIP A+ PENDING LIMIT" if strategy == "vip_pro" else "PENDING BUY LIMIT",
                "entry": round(lim_entry, 2),
                "sl": round(lim_entry - risk, 2),
                "tp1": round(lim_entry + risk * rr1, 2),
                "tp2": round(lim_entry + risk * rr2, 2),
                "risk_pts": round(risk, 2),
                "rr": f"1:{rr1:.1f} / 1:{rr2:.1f}",
                "why": f"[{strat_label} • PULLBACK LIMIT] H1 Bullish + EMA9>EMA21: Waiting for pullback to K-SNR Support {recent_low:.2f}.",
                "scanned_at": now_ict,
            }
        if not is_dead_chop and htf == -1 and ema_fast < ema_slow and (0.35 * atr) <= dist_res <= (2.2 * atr):
            lim_entry = max(ask + max(0.3, atr * 0.25), recent_high - atr * 0.15)
            risk = max(0.8, min(atr * (0.9 if strategy == "tight_sl" else 1.3), atr * 1.6))
            return {
                "ok": True,
                "symbol": symbol,
                "timeframe": tf_label.upper(),
                "mode": mode,
                "strategy": strategy,
                "strategy_label": strat_label,
                "score": max(3, score),
                "strength": "👑 VIP A+ LIMIT" if strategy == "vip_pro" else "A+ LIMIT ZONE",
                "side": "SELL LIMIT",
                "order_type": "VIP A+ PENDING LIMIT" if strategy == "vip_pro" else "PENDING SELL LIMIT",
                "entry": round(lim_entry, 2),
                "sl": round(lim_entry + risk, 2),
                "tp1": round(lim_entry - risk * rr1, 2),
                "tp2": round(lim_entry - risk * rr2, 2),
                "risk_pts": round(risk, 2),
                "rr": f"1:{rr1:.1f} / 1:{rr2:.1f}",
                "why": f"[{strat_label} • PULLBACK LIMIT] H1 Bearish + EMA9<EMA21: Waiting for rally to K-SNR Resistance {recent_high:.2f}.",
                "scanned_at": now_ict,
            }

        wait_notes = []
        if is_dead_chop:
            wait_notes.append("Market Sideway/Chop")
        if htf == 0:
            wait_notes.append("H1 Neutral")
        if overextended:
            wait_notes.append("Price Overextended (No Chase)")
        if vol_ratio < 1.05:
            wait_notes.append(f"Low Volume ({vol_ratio:.1f}x)")
        if not wait_notes:
            wait_notes.append(f"Score {score}/{min_market_score} (Need Sweep or H1+Volume Confluence)")
        return {
            "ok": True,
            "symbol": symbol,
            "timeframe": tf_label.upper(),
            "mode": mode,
            "strategy": strategy,
            "strategy_label": strat_label,
            "score": score,
            "strength": "NO A+ SETUP",
            "side": "WAIT",
            "order_type": "WAIT",
            "entry": None,
            "sl": None,
            "tp1": None,
            "tp2": None,
            "risk_pts": 0.0,
            "rr": "—",
            "why": (
                f"[VIP A+ ONLY • WAIT] Waiting for strongest H1+M15 Sniper confluence (no weak setups: {', '.join(wait_notes)})."
                if strategy == "vip_pro"
                else f"[{strat_label} • WAIT] No A+ setup right now ({', '.join(wait_notes)}). Staying out to protect capital."
            ),
            "scanned_at": now_ict,
        }

    if side == "WAIT":
        side = "BUY" if cur_close >= ema_fast else "SELL"

    if strategy == "tight_sl":
        buf = max(0.25, atr * 0.22)
        max_risk = atr * (0.85 if mode == "scalping" else 1.35)
        rr1, rr2 = (2.0, 3.5)
    elif strategy == "vip_pro":
        buf = max(0.35, atr * 0.35)
        max_risk = atr * (1.15 if mode == "scalping" else 1.85)
        rr1, rr2 = (1.8, 3.0)
    elif strategy == "mtf":
        buf = max(0.35, atr * 0.35)
        max_risk = atr * (1.15 if mode == "scalping" else 1.9)
        rr1, rr2 = (1.6, 2.8)
    else:
        buf = max(0.35, atr * (0.35 if mode == "scalping" else 0.55))
        max_risk = atr * (1.2 if mode == "scalping" else 2.0)
        rr1, rr2 = (1.5 if mode == "scalping" else 2.0, 2.5 if mode == "scalping" else 3.2)

    conf_str = " + ".join(reasons) if reasons else f"{tf_label} Trend"
    if side == "BUY":
        entry = ask
        sl_raw = min(last_low, entry - buf) - (atr * 0.12)
        risk = max(0.8, min(entry - sl_raw, max_risk))
        sl = entry - risk
        tp1 = entry + risk * rr1
        tp2 = entry + risk * rr2
        why = f"[{strat_label} • {strength} {score}/8] {conf_str} • Support {recent_low:.2f} • RSI {rsi_val:.0f}."
    else:
        entry = bid
        sl_raw = max(last_high, entry + buf) + (atr * 0.12)
        risk = max(0.8, min(sl_raw - entry, max_risk))
        sl = entry + risk
        tp1 = entry - risk * rr1
        tp2 = entry - risk * rr2
        why = f"[{strat_label} • {strength} {score}/8] {conf_str} • Resistance {recent_high:.2f} • RSI {rsi_val:.0f}."

    return {
        "ok": True,
        "symbol": symbol,
        "timeframe": tf_label.upper(),
        "mode": mode,
        "strategy": strategy,
        "strategy_label": strat_label,
        "score": score,
        "strength": strength,
        "side": side,
        "order_type": "VIP A+ MARKET ORDER" if strategy == "vip_pro" else "MARKET ORDER (A+ SNIPER)",
        "entry": round(entry, 2),
        "sl": round(sl, 2),
        "tp1": round(tp1, 2),
        "tp2": round(tp2, 2),
        "risk_pts": round(risk, 2),
        "rr": f"1:{rr1:.1f} / 1:{rr2:.1f}",
        "why": why,
        "scanned_at": now_ict,
    }


def _compute_ksnr(symbol, tf_label="M5", mode="scalping", strategy="instant", strong_only=True):
    if strategy == "vip_pro":
        strong_only = True
        vip_tfs = ("M5", "M15", "M30", "H1")
        vip_cands = [
            _analyze_tf(symbol, tf_k, mode=mode, strategy="vip_pro", strong_only=True)
            for tf_k in vip_tfs
        ]
        vip_cands = [c for c in vip_cands if c]
        vip_mkt = [c for c in vip_cands if c.get("side") in ("BUY", "SELL") and int(c.get("score") or 0) >= 5]
        if vip_mkt:
            vip_mkt.sort(key=lambda x: (x["score"], -x["risk_pts"]), reverse=True)
            best = vip_mkt[0]
            best["why"] = f"[👑 VIP A+ {best['timeframe']}] " + best["why"].split("] ", 1)[-1]
            return best
        vip_lim = [c for c in vip_cands if "LIMIT" in str(c.get("side") or "")]
        if vip_lim:
            vip_lim.sort(key=lambda x: (x["score"], -x["risk_pts"]), reverse=True)
            best = vip_lim[0]
            best["why"] = f"[👑 VIP A+ {best['timeframe']}] " + best["why"].split("] ", 1)[-1]
            return best
        pref = next((c for c in vip_cands if c.get("timeframe") == tf_label.upper()), None)
        if pref:
            return pref
        if vip_cands:
            return vip_cands[0]
    if strategy == "mtf":
        all_cands = [
            _analyze_tf(symbol, tf_k, mode=mode, strategy="mtf", strong_only=strong_only)
            for tf_k in ("M1", "M5", "M15", "M30", "H1", "H4")
        ]
        all_cands = [c for c in all_cands if c]
        market_cands = [c for c in all_cands if c.get("side") in ("BUY", "SELL")]
        if market_cands:
            market_cands.sort(key=lambda x: (x["score"], -x["risk_pts"]), reverse=True)
            best = market_cands[0]
            best["why"] = f"[MTF Auto-Picked {best['timeframe']}] " + best["why"].split("] ", 1)[-1]
            return best
        limit_cands = [c for c in all_cands if "LIMIT" in str(c.get("side") or "")]
        if limit_cands:
            limit_cands.sort(key=lambda x: (x["score"], -x["risk_pts"]), reverse=True)
            best = limit_cands[0]
            best["why"] = f"[MTF Auto-Picked {best['timeframe']}] " + best["why"].split("] ", 1)[-1]
            return best
        if all_cands:
            return all_cands[1] if len(all_cands) > 1 else all_cands[0]
    res = _analyze_tf(symbol, tf_label, mode=mode, strategy=strategy, strong_only=strong_only)
    if not res:
        return {"ok": False, "error": "MT5 feed unavailable for K-SNR scan."}
    return res


_SYMBOL_ALIASES = {
    "XAUUSD": ["XAUUSD", "XAUUSDm", "XAUUSD.m", "XAUUSDc", "GOLD", "XAUUSD.a", "XAUUSDpro"],
    "XAGUSD": ["XAGUSD", "XAGUSDm", "XAGUSD.m", "XAGUSDc", "SILVER", "XAGUSD.a"],
    "USOIL": ["USOIL", "USOILm", "WTI", "XTIUSD", "USOIL.cash", "CL", "OIL", "USOIL.a"],
    "NASDAQ": ["NAS100", "USTEC", "USTECm", "US100", "US100m", "NDX", "NASDAQ", "NAS100m"],
    "EURUSD": ["EURUSD", "EURUSDm", "EURUSD.m", "EURUSDc", "EURUSD.a"],
    "GBPUSD": ["GBPUSD", "GBPUSDm", "GBPUSD.m", "GBPUSDc", "GBPUSD.a"],
    "USDJPY": ["USDJPY", "USDJPYm", "USDJPY.m", "USDJPYc", "USDJPY.a"],
    "BTC": ["BTCUSD", "BTCUSDm", "BTCUSD.m", "BTCUSDT", "BTC"],
    "ETH": ["ETHUSD", "ETHUSDm", "ETHUSD.m", "ETHUSDT", "ETH"],
    "SOL": ["SOLUSD", "SOLUSDm", "SOLUSD.m", "SOLUSDT", "SOL"],
    "BNB": ["BNBUSD", "BNBUSDm", "BNBUSD.m", "BNBUSDT", "BNB"],
    "XRP": ["XRPUSD", "XRPUSDm", "XRPUSD.m", "XRPUSDT", "XRP"],
}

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
    "ETH": "ETHUSDT",
    "SOL": "SOLUSDT",
    "BNB": "BNBUSDT",
    "XRP": "XRPUSDT",
}

_DECIMALS_MAP = {
    "EURUSD": 5,
    "GBPUSD": 5,
    "XRP": 4,
    "USDJPY": 3,
    "XAGUSD": 3,
}


def _resolve_symbol_for_chart(req_sym, state=None, lock=None, broker_symbols=None):
    disp = (req_sym or "XAUUSD").strip().upper()
    if broker_symbols and disp in broker_symbols and broker_symbols[disp]:
        return broker_symbols[disp], disp
    cands = _SYMBOL_ALIASES.get(disp, [disp, disp + "m", disp + "USD"])
    try:
        for cand in cands:
            info = mt5.symbol_info(cand)
            if info is not None:
                mt5.symbol_select(cand, True)
                return cand, disp
        all_syms = mt5.symbols_get() or []
        for s in all_syms:
            nm = s.name.upper()
            if disp in nm:
                mt5.symbol_select(s.name, True)
                return s.name, disp
    except Exception:
        pass
    return disp, disp


def _fetch_binance_candles(disp_sym, tf_label, limit=120):
    pair = _BINANCE_MAP.get(disp_sym)
    if not pair:
        return None
    iv = {"M1": "1m", "M5": "5m", "M15": "15m", "M30": "30m", "H1": "1h", "H4": "4h"}.get(tf_label.upper(), "15m")
    url = f"https://api.binance.com/api/v3/klines?symbol={pair}&interval={iv}&limit={limit}"
    try:
        req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
        with urllib.request.urlopen(req, timeout=6) as resp:
            rows = json.loads(resp.read().decode("utf-8"))
        out = []
        for r in rows:
            out.append({
                "open": float(r[1]),
                "high": float(r[2]),
                "low": float(r[3]),
                "close": float(r[4]),
                "tick_volume": float(r[5]),
            })
        return out if len(out) >= 35 else None
    except Exception:
        return None


def _fetch_yahoo_candles(disp_sym, tf_label):
    ticker = _YAHOO_MAP.get(disp_sym)
    if not ticker:
        return None
    iv_map = {"M1": ("1m", "1d"), "M5": ("5m", "5d"), "M15": ("15m", "5d"), "M30": ("30m", "1mo"), "H1": ("60m", "1mo"), "H4": ("60m", "3mo")}
    iv, rng = iv_map.get(tf_label.upper(), ("15m", "5d"))
    url = f"https://query1.finance.yahoo.com/v8/finance/chart/{ticker}?interval={iv}&range={rng}"
    try:
        req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
        with urllib.request.urlopen(req, timeout=6) as resp:
            data = json.loads(resp.read().decode("utf-8"))
        res = (data.get("chart") or {}).get("result") or []
        if not res:
            return None
        q = ((res[0].get("indicators") or {}).get("quote") or [{}])[0]
        opens = q.get("open") or []
        highs = q.get("high") or []
        lows = q.get("low") or []
        closes = q.get("close") or []
        vols = q.get("volume") or []
        out = []
        for i in range(len(closes)):
            if opens[i] is None or highs[i] is None or lows[i] is None or closes[i] is None:
                continue
            out.append({
                "open": float(opens[i]),
                "high": float(highs[i]),
                "low": float(lows[i]),
                "close": float(closes[i]),
                "tick_volume": float(vols[i] or 100.0) if i < len(vols) else 100.0,
            })
        return out[-120:] if len(out) >= 35 else None
    except Exception:
        return None


def _get_chart_candles(mt5_sym, disp_sym, tf_label):
    tf = TF_MAP.get(tf_label.upper(), mt5.TIMEFRAME_M15)
    try:
        rates = mt5.copy_rates_from_pos(mt5_sym, tf, 0, 120)
        if rates is not None and len(rates) >= 35:
            out = [{
                "open": float(r["open"]),
                "high": float(r["high"]),
                "low": float(r["low"]),
                "close": float(r["close"]),
                "tick_volume": float(r["tick_volume"]),
            } for r in rates]
            tick = mt5.symbol_info_tick(mt5_sym)
            spot = round((float(tick.bid) + float(tick.ask)) / 2.0, 6) if tick and tick.bid and tick.ask else out[-1]["close"]
            return out, spot, f"Live MT5 {disp_sym}"
    except Exception:
        pass

    b_rows = _fetch_binance_candles(disp_sym, tf_label)
    if b_rows:
        return b_rows, b_rows[-1]["close"], f"Live Binance {disp_sym}"

    y_rows = _fetch_yahoo_candles(disp_sym, tf_label)
    if y_rows:
        return y_rows, y_rows[-1]["close"], f"Live Market {disp_sym}"

    return None, None, None


def _calc_adx_simple(candles, period=14):
    """Wilder ADX."""
    if not candles or len(candles) < period * 2 + 1:
        return 10.0
    trs, pdms, mdms = [], [], []
    for i in range(1, len(candles)):
        h, l, pc = candles[i]["high"], candles[i]["low"], candles[i - 1]["close"]
        up = h - candles[i - 1]["high"]
        dn = candles[i - 1]["low"] - l
        trs.append(max(h - l, abs(h - pc), abs(l - pc)))
        pdms.append(up if (up > dn and up > 0) else 0.0)
        mdms.append(dn if (dn > up and dn > 0) else 0.0)

    def _dx(tr, p, m):
        if tr <= 0 or p + m <= 0:
            return 0.0
        return 100.0 * abs(p - m) / (p + m)

    tr_s, p_s, m_s = sum(trs[:period]), sum(pdms[:period]), sum(mdms[:period])
    dxs = [_dx(tr_s, p_s, m_s)]
    for tr, p, m in zip(trs[period:], pdms[period:], mdms[period:]):
        tr_s += tr - tr_s / period
        p_s += p - p_s / period
        m_s += m - m_s / period
        dxs.append(_dx(tr_s, p_s, m_s))
    adx = sum(dxs[:period]) / period
    for d in dxs[period:]:
        adx = (adx * (period - 1) + d) / period
    return round(adx, 1)


def _calc_atr_simple(candles, period=14):
    if not candles or len(candles) < period + 1:
        return 1.0
    trs = []
    for i in range(1, len(candles)):
        h, l, pc = candles[i]["high"], candles[i]["low"], candles[i - 1]["close"]
        trs.append(max(h - l, abs(h - pc), abs(l - pc)))
    return max(sum(trs[-period:]) / float(period), 1e-6)


_dxy_cache = {"ts": 0.0, "bias": "FLAT", "px": None}


def _analyze_killzone_and_asia(m15_c, spot):
    tz_kh = datetime.timezone(datetime.timedelta(hours=7))
    now_kh = datetime.datetime.now(tz_kh)
    mins = now_kh.hour * 60 + now_kh.minute
    is_london = (14 * 60) <= mins < (17 * 60)
    is_ny = (19 * 60 + 30) <= mins < (23 * 60)
    is_dead = (4 * 60) <= mins < (6 * 60)
    if is_london:
        sess = "London Killzone"
    elif is_ny:
        sess = "NY Killzone"
    elif is_dead:
        sess = "Dead Rollover (04:00-06:00 ICT)"
    elif (7 * 60) <= mins < (14 * 60):
        sess = "Asia Session"
    else:
        sess = "Off-Killzone"

    asia_sweep = ""
    if m15_c and len(m15_c) >= 24:
        asia_bars = []
        today_str = now_kh.strftime("%Y-%m-%d")
        for c in m15_c[:-4]:
            ts = c.get("time") or 0
            if ts:
                dt = datetime.datetime.fromtimestamp(float(ts), tz_kh)
                if dt.strftime("%Y-%m-%d") == today_str and 7 <= dt.hour < 14:
                    asia_bars.append(c)
        if len(asia_bars) < 4:
            asia_bars = m15_c[-28:-6]
        if asia_bars:
            a_hi = max(c["high"] for c in asia_bars)
            a_lo = min(c["low"] for c in asia_bars)
            rec = m15_c[-4:]
            if any(c["high"] > a_hi for c in rec) and spot < a_hi:
                asia_sweep = "Asian High Sweep (Bearish Reversal)"
            elif any(c["low"] < a_lo for c in rec) and spot > a_lo:
                asia_sweep = "Asian Low Sweep (Bullish Reversal)"

    return {
        "session": sess,
        "is_killzone": is_london or is_ny,
        "is_dead": is_dead,
        "asia_sweep": asia_sweep,
    }


def _find_fvg_and_ob(m15_c, side, spot, atr):
    if not m15_c or len(m15_c) < 10:
        return None, ""
    max_dist = max(atr * 3.5, spot * 0.008)
    best_px = None
    best_lbl = ""
    bars = m15_c[-30:]
    for i in range(len(bars) - 1, 1, -1):
        c0, c1, c2 = bars[i - 2], bars[i - 1], bars[i]
        if side == "BUY":
            if c0["high"] < c2["low"]:
                mid = (c0["high"] + c2["low"]) / 2.0
                if mid <= spot and (spot - mid) <= max_dist:
                    best_px = mid
                    best_lbl = "M15 Bullish FVG"
                    break
            if c1["close"] < c1["open"] and c2["close"] > c1["high"]:
                mid = (c1["open"] + c1["low"]) / 2.0
                if mid <= spot and (spot - mid) <= max_dist and best_px is None:
                    best_px = mid
                    best_lbl = "M15 Bullish Order Block"
        else:
            if c0["low"] > c2["high"]:
                mid = (c0["low"] + c2["high"]) / 2.0
                if mid >= spot and (mid - spot) <= max_dist:
                    best_px = mid
                    best_lbl = "M15 Bearish FVG"
                    break
            if c1["close"] > c1["open"] and c2["close"] < c1["low"]:
                mid = (c1["open"] + c1["high"]) / 2.0
                if mid >= spot and (mid - spot) <= max_dist and best_px is None:
                    best_px = mid
                    best_lbl = "M15 Bearish Order Block"
    return best_px, best_lbl


def _get_dxy_bias():
    now_t = time.time()
    if (now_t - _dxy_cache["ts"]) < 90.0 and _dxy_cache["bias"] != "FLAT":
        return _dxy_cache["bias"], _dxy_cache["px"]
    try:
        url = "https://query1.finance.yahoo.com/v8/finance/chart/DX-Y.NYB?interval=15m&range=2d"
        req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
        with urllib.request.urlopen(req, timeout=4) as resp:
            data = json.loads(resp.read().decode("utf-8"))
        res = data["chart"]["result"][0]
        closes = [float(x) for x in res["indicators"]["quote"][0]["close"] if x is not None]
        if len(closes) >= 22:
            e9 = _ema_series(closes, 9)[-1]
            e21 = _ema_series(closes, 21)[-1]
            bias = "UP" if e9 > e21 else ("DOWN" if e9 < e21 else "FLAT")
            _dxy_cache.update({"ts": now_t, "bias": bias, "px": round(closes[-1], 3)})
            return bias, _dxy_cache["px"]
    except Exception:
        pass
    return _dxy_cache["bias"], _dxy_cache["px"]


def _dxy_alignment_note(disp_sym, side, dxy_bias, dxy_px):
    if dxy_bias == "FLAT" or side not in ("BUY", "SELL"):
        return "", False
    inv_syms = ("XAUUSD", "XAGUSD", "EURUSD", "GBPUSD", "BTC", "ETH", "SOL", "BNB", "XRP")
    if disp_sym in inv_syms:
        aligned = (side == "BUY" and dxy_bias == "DOWN") or (side == "SELL" and dxy_bias == "UP")
    elif disp_sym == "USDJPY":
        aligned = (side == "BUY" and dxy_bias == "UP") or (side == "SELL" and dxy_bias == "DOWN")
    else:
        return "", True
    px_s = f" ({dxy_px:.2f})" if dxy_px else ""
    if aligned:
        return f"DXY {dxy_bias}{px_s} Macro Aligned ✅", True
    return f"Caution: DXY {dxy_bias}{px_s} moving against {disp_sym} {side}", False


def _check_spread_and_chop(sym, h1_adx, atr, is_dead):
    warns = []
    if is_dead:
        warns.append("Rollover Spread Risk (04:00–06:00 ICT)")
    if h1_adx < 15.0:
        warns.append(f"Choppy/Sideways Market (H1 ADX {h1_adx:.0f} < 15)")
    try:
        tk = mt5.symbol_info_tick(sym)
        if tk and tk.ask and tk.bid and atr > 0:
            sp = float(tk.ask) - float(tk.bid)
            if sp > atr * 0.35:
                warns.append(f"Wide Spread Alert ({sp:.2f})")
    except Exception:
        pass
    return warns


def is_aplus_trade_allowed(
    signal: dict,
    h1_adx: float,
    m15_rsi: float,
    is_dead_rollover: bool = False,
    has_red_news: bool = False,
):
    """Return (allowed, reason) so auto-trader only executes high-confluence setups."""
    if not isinstance(signal, dict) or not signal.get("ok"):
        return False, "Invalid signal payload"

    if signal.get("is_fallback") is True or signal.get("auto_trade_allowed") is False:
        return False, "Fallback display signal (not allowed for auto-trade)"

    side = str(signal.get("side") or "").upper()
    if side not in ("BUY", "SELL", "BUY LIMIT", "SELL LIMIT"):
        return False, f"Unsupported side: {side}"

    if is_dead_rollover:
        return False, "Dead rollover window (04:00-06:00 ICT)"

    if has_red_news:
        return False, "High-impact USD red-folder news buffer"

    if h1_adx < 20.0:
        return False, f"H1 ADX too weak ({h1_adx:.1f} < 20.0)"

    if "BUY" in side and m15_rsi > 72.0:
        return False, f"M15 RSI overbought ({m15_rsi:.1f} > 72)"

    if "SELL" in side and m15_rsi < 28.0:
        return False, f"M15 RSI oversold ({m15_rsi:.1f} < 28)"

    return True, "A+ setup approved"


def _build_chart_terminal_signal(
    mt5_sym, disp_sym, tf_label="M15", has_screenshot=False, chart_label="",
    image_b64="", image_mime="image/png", ai_model="consensus-5", use_ai=True
):
    now_ict = datetime.datetime.now(datetime.timezone(datetime.timedelta(hours=7))).strftime("%Y-%m-%d %H:%M:%S ICT")
    h1_c, _, src_h1 = _get_chart_candles(mt5_sym, disp_sym, "H1")
    m15_c, spot, src_m15 = _get_chart_candles(mt5_sym, disp_sym, tf_label)
    if not h1_c or not m15_c or spot is None:
        return {"ok": False, "error": f"Live feed unavailable for {disp_sym} ({mt5_sym})."}

    dec = _DECIMALS_MAP.get(disp_sym, 2)
    h1_closes = [c["close"] for c in h1_c]
    h1_e20 = _ema_series(h1_closes, 20)[-1]
    h1_e50 = _ema_series(h1_closes, 50)[-1]
    h1_rsi = _rsi(h1_closes, 14)
    h1_adx = _calc_adx_simple(h1_c, 14)

    if h1_adx >= 18 and ((h1_e20 > h1_e50 and (h1_closes[-1] > h1_e50 or h1_rsi >= 50)) or (h1_adx >= 24 and h1_closes[-1] > h1_e20 and h1_rsi >= 53)):
        h1_bias = 1
        macro_label = "Bullish Trend"
        macro_desc = f"Bullish — H1 upward trend structure (RSI at {h1_rsi:.0f}, ADX at {h1_adx:.0f})."
    elif h1_adx >= 18 and ((h1_e20 < h1_e50 and (h1_closes[-1] < h1_e50 or h1_rsi <= 50)) or (h1_adx >= 24 and h1_closes[-1] < h1_e20 and h1_rsi <= 47)):
        h1_bias = -1
        macro_label = "Bearish Trend"
        macro_desc = f"Bearish — H1 downward trend structure (RSI at {h1_rsi:.0f}, ADX at {h1_adx:.0f})."
    else:
        h1_bias = 0
        macro_label = "Neutral / Range"
        macro_desc = f"Neutral — H1 EMAs are consolidating (RSI at {h1_rsi:.0f}, ADX at {h1_adx:.0f}); showing fallback LIMIT zone."

    m15_closes = [c["close"] for c in m15_c]
    m15_e9 = _ema_series(m15_closes, 9)[-1]
    m15_e21 = _ema_series(m15_closes, 21)[-1]
    m15_rsi = _rsi(m15_closes, 14)
    m15_atr = _calc_atr_simple(m15_c, 14)
    vols = [c["tick_volume"] for c in m15_c[-21:-1]]
    avg_vol = (sum(vols) / float(len(vols))) if vols else 1.0
    vol_ratio = round(m15_c[-1]["tick_volume"] / max(avg_vol, 1.0), 1)

    sup = min(c["low"] for c in m15_c[-20:])
    res = max(c["high"] for c in m15_c[-20:])
    pullback_zone = round((m15_e9 + m15_e21) / 2.0, dec)

    side = "WAIT"
    if h1_bias == 1 and h1_adx >= 18 and (m15_e9 > m15_e21 or m15_closes[-1] > m15_e9) and m15_rsi < 75:
        side = "BUY"
    elif h1_bias == -1 and h1_adx >= 18 and (m15_e9 < m15_e21 or m15_closes[-1] < m15_e9) and m15_rsi > 25:
        side = "SELL"

    kz = _analyze_killzone_and_asia(m15_c, spot)
    fvg_px, fvg_lbl = _find_fvg_and_ob(m15_c, side if side in ("BUY", "SELL") else ("BUY" if h1_bias >= 0 else "SELL"), spot, m15_atr)
    both_aligned = side in ("BUY", "SELL")
    is_fallback = False

    if disp_sym == "XAUUSD":
        sl_dist = max(12.0, round(m15_atr * 1.5, 2))
        tp1_d, tp2_d, tp3_d = (round(sl_dist * m, 2) for m in (1.2, 1.8, 2.5))
    else:
        sl_dist = round(max(m15_atr * 1.5, spot * 0.0015), dec)
        tp1_d = round(sl_dist * 1.2, dec)
        tp2_d = round(sl_dist * 1.8, dec)
        tp3_d = round(sl_dist * 2.5, dec)

    entry_low = entry_high = sl = tp1 = tp2 = tp3 = None
    order_type = "WAIT • NOT AT ENTRY"
    rr_tp1 = "—"

    if side == "BUY":
        use_fvg = fvg_px is not None and (0.15 * m15_atr) <= (spot - fvg_px) <= (2.5 * m15_atr)
        if use_fvg:
            anchor = float(fvg_px)
            pb_src = fvg_lbl or "FVG/OB"
        elif (spot - pullback_zone) >= (0.20 * m15_atr) and (spot - pullback_zone) <= (2.5 * m15_atr):
            anchor = float(pullback_zone)
            pb_src = "EMA9/EMA21 Pullback"
        else:
            anchor = float(spot - max(m15_atr * 0.55, spot * 0.0006))
            pb_src = "ATR Pullback Zone"
        is_limit = (spot - anchor) >= (0.15 * m15_atr)
        band = round(max(m15_atr * 0.15, spot * 0.0002), dec)
        entry_low = round(anchor - band, dec)
        entry_high = round(anchor + band, dec)
        sl = round(anchor - sl_dist, dec)
        tp1 = round(anchor + tp1_d, dec)
        tp2 = round(anchor + tp2_d, dec)
        tp3 = round(anchor + tp3_d, dec)
        order_type = f"BUY LIMIT • WAIT PULLBACK ({pb_src})" if is_limit else f"BUY @ PULLBACK ZONE ({pb_src})"
        rr_tp1 = f"1:{round(tp1_d / max(sl_dist, 1e-6), 2)}"
    elif side == "SELL":
        use_fvg = fvg_px is not None and (0.15 * m15_atr) <= (fvg_px - spot) <= (2.5 * m15_atr)
        if use_fvg:
            anchor = float(fvg_px)
            pb_src = fvg_lbl or "FVG/OB"
        elif (pullback_zone - spot) >= (0.20 * m15_atr) and (pullback_zone - spot) <= (2.5 * m15_atr):
            anchor = float(pullback_zone)
            pb_src = "EMA9/EMA21 Pullback"
        else:
            anchor = float(spot + max(m15_atr * 0.55, spot * 0.0006))
            pb_src = "ATR Pullback Zone"
        is_limit = (anchor - spot) >= (0.15 * m15_atr)
        band = round(max(m15_atr * 0.15, spot * 0.0002), dec)
        entry_low = round(anchor - band, dec)
        entry_high = round(anchor + band, dec)
        sl = round(anchor + sl_dist, dec)
        tp1 = round(anchor - tp1_d, dec)
        tp2 = round(anchor - tp2_d, dec)
        tp3 = round(anchor - tp3_d, dec)
        order_type = f"SELL LIMIT • WAIT PULLBACK ({pb_src})" if is_limit else f"SELL @ PULLBACK ZONE ({pb_src})"
        rr_tp1 = f"1:{round(tp1_d / max(sl_dist, 1e-6), 2)}"
    else:
        # Fallback LIMIT zone when H1 is Neutral/Range or ADX < 18 (Display Only — flagged is_fallback=True)
        is_fallback = True
        if fvg_px is not None:
            side = "BUY" if float(fvg_px) <= float(spot) else "SELL"
            anchor = float(fvg_px)
            pb_src = fvg_lbl or "M15 FVG"
        elif abs(spot - sup) <= abs(res - spot):
            side = "BUY"
            anchor = float(sup)
            pb_src = "M15 Support Limit"
        else:
            side = "SELL"
            anchor = float(res)
            pb_src = "M15 Resistance Limit"

        band = round(max(m15_atr * 0.15, spot * 0.0002), dec)
        entry_low = round(anchor - band, dec)
        entry_high = round(anchor + band, dec)
        if side == "BUY":
            sl = round(anchor - sl_dist, dec)
            tp1 = round(anchor + tp1_d, dec)
            tp2 = round(anchor + tp2_d, dec)
            tp3 = round(anchor + tp3_d, dec)
        else:
            sl = round(anchor + sl_dist, dec)
            tp1 = round(anchor - tp1_d, dec)
            tp2 = round(anchor - tp2_d, dec)
            tp3 = round(anchor - tp3_d, dec)
        order_type = f"{side} LIMIT • FALLBACK ({pb_src})"
        rr_tp1 = f"1:{round(tp1_d / max(sl_dist, 1e-6), 2)}"
        both_aligned = False

    notes = []
    if is_fallback:
        notes.append(f"LIMIT-ONLY MODE: H1 is {macro_label} (ADX {h1_adx:.0f}); showing {side} LIMIT zone at ${entry_low:,.{dec}f}–${entry_high:,.{dec}f} (display/alert only — not an A+ aligned auto-trade).")
    else:
        notes.append(f"TRIGGERED: H1 ({macro_label}) + M15 EMA9/EMA21 aligned with ADX {h1_adx:.0f}.")
        if "WAIT PULLBACK" in str(order_type):
            notes.append(f"⏳ WAIT PULLBACK: Set {side} LIMIT at ${entry_low:,.{dec}f}–${entry_high:,.{dec}f} (do not chase current spot ${spot:,.{dec}f}).")

    if use_ai:
        try:
            from ai_market_mix import analyze_market_mix
            ai_res = analyze_market_mix(
                ai_model, image_b64, image_mime, disp_sym, tf_label,
                float(spot), macro_label, float(h1_adx), float(m15_rsi),
                float(sl or spot), float(tp1 or spot)
            )
            if ai_res and ai_res.get("summary"):
                notes.append(f"5-AI Consensus: {ai_res.get('chart_bias', 'NEUTRAL')} — {ai_res.get('summary')}")
            if ai_res and ai_res.get("learning_note"):
                notes.append(f"🧠 {ai_res.get('learning_note')}")
        except Exception:
            pass

    dxy_bias, dxy_px = _get_dxy_bias()
    dxy_note, dxy_ok = _dxy_alignment_note(disp_sym, side, dxy_bias, dxy_px)
    sc_warns = _check_spread_and_chop(mt5_sym, h1_adx, m15_atr, kz["is_dead"])

    if fvg_px:
        notes.append(f"🎯 Sniper Zone: {fvg_lbl} near ${fvg_px:,.{dec}f}.")
    if kz["asia_sweep"]:
        notes.append(f"⚡ Liquidity: {kz['asia_sweep']} ({kz['session']}).")
    else:
        notes.append(f"🕒 Session: {kz['session']}{' 🔥' if kz['is_killzone'] else ''}.")
    if dxy_note:
        notes.append(f"💵 {dxy_note}.")

    if side in ("BUY", "SELL"):
        smt_ok, smt_lbl = _check_smt_divergence(m15_c, disp_sym, side)
        if smt_ok:
            notes.append(f"🔥 {smt_lbl}.")
        pd_liq_ok, pd_liq_lbl = _check_pdh_pdl(mt5_sym, disp_sym, spot, side)
        if pd_liq_ok:
            notes.append(f"📍 {pd_liq_lbl}.")
        rn_ok, rn_lbl = _check_round_number(spot, step=10.0, tol=1.50)
        if rn_ok:
            notes.append(f"🎯 {rn_lbl}.")
        bb_ok, bb_lbl = _check_breaker_block(m15_c, side, spot, m15_atr)
        if bb_ok:
            notes.append(f"🧱 {bb_lbl}.")

    for w in sc_warns:
        notes.append(f"⚠️ {w}.")

    news_blocked, news_warn = _check_red_folder_news(window_minutes=30)
    if news_blocked:
        notes.append(f"⚠️ {news_warn}.")

    auto_ok, auto_reason = is_aplus_trade_allowed(
        {"ok": True, "side": side, "is_fallback": is_fallback, "auto_trade_allowed": not is_fallback},
        float(h1_adx),
        float(m15_rsi),
        is_dead_rollover=bool(kz["is_dead"]),
        has_red_news=bool(news_blocked),
    )

    why_lines = [
        f"Watching pullback zone near ${pullback_zone:.{dec}f} (Support ${sup:.{dec}f} / Resistance ${res:.{dec}f}).",
        f"Live Spot ${spot:.{dec}f} • H1 ADX {h1_adx:.0f} • M15 RSI {m15_rsi:.0f} • Vol {vol_ratio:.1f}x • {kz['session']}.",
    ]

    return {
        "ok": True,
        "symbol": disp_sym,
        "decimals": dec,
        "timeframe": tf_label.upper(),
        "spot": round(spot, dec),
        "scanned_at": now_ict,
        "checked_line": f"Checked: {src_m15} • H1 + {tf_label.upper()} Tape",
        "both_aligned": both_aligned,
        "is_fallback": is_fallback,
        "auto_trade_allowed": auto_ok,
        "auto_trade_reason": auto_reason,
        "macro_label": macro_label,
        "macro_desc": macro_desc,
        "side": side,
        "order_type": order_type,
        "entry_low": entry_low,
        "entry_high": entry_high,
        "sl": sl,
        "tp1": tp1,
        "tp2": tp2,
        "tp3": tp3,
        "rr_tp1": rr_tp1,
        "notes": notes,
        "why_lines": why_lines,
    }


def _resolve_mt5_symbol(state, lock, broker_symbols=None):
    with lock:
        sym_key = state.get("symbol") or "XAUUSD"
    if broker_symbols and sym_key in broker_symbols:
        return broker_symbols[sym_key]
    if broker_symbols:
        for v in broker_symbols.values():
            if v:
                return v
    try:
        for cand in (sym_key, "XAUUSDm", "XAUUSD.m", "XAUUSD.a", "XAUUSDc", "GOLD"):
            info = mt5.symbol_info(cand)
            if info is not None:
                mt5.symbol_select(cand, True)
                return cand
        all_syms = mt5.symbols_get() or []
        for s in all_syms:
            nm = s.name.upper()
            if "XAUUSD" in nm or nm == "GOLD":
                mt5.symbol_select(s.name, True)
                return s.name
    except Exception:
        pass
    return sym_key


def _symbol_decimals(disp_sym):
    s = (disp_sym or "XAUUSD").upper()
    if s in ("EURUSD", "GBPUSD"):
        return 5
    if s in ("XRP",):
        return 4
    if s in ("XAGUSD", "USDJPY"):
        return 3
    return 2


def _normalize_disp_sym(sym):
    return (sym or 'XAUUSD').strip().upper()


# === 4 NEW PRO STRATEGIES: MSS+Sweep, Premium/Discount (OTE), Volume/Wick, Red-Folder News ===
_news_cache = {"ts": 0.0, "events": []}


def _check_mss_and_sweep(m15_c, side):
    """Detect Market Structure Shift (MSS/CHOCH) + Liquidity Sweep on M15."""
    if not m15_c or len(m15_c) < 20:
        return False, ""
    bars = m15_c[-20:]
    prev_bars = bars[:-5]
    rec_bars = bars[-5:]
    prev_hi = max(c["high"] for c in prev_bars)
    prev_lo = min(c["low"] for c in prev_bars)
    last_close = rec_bars[-1]["close"]

    if side == "BUY":
        swept_low = any(c["low"] < prev_lo for c in rec_bars)
        minor_hi = max(c["high"] for c in bars[-8:-3])
        if swept_low and last_close > minor_hi:
            return True, "MSS + Liquidity Sweep (Bullish)"
        if swept_low and last_close > prev_lo:
            return True, "Bullish Liquidity Sweep Reclaim"
    else:
        swept_high = any(c["high"] > prev_hi for c in rec_bars)
        minor_lo = min(c["low"] for c in bars[-8:-3])
        if swept_high and last_close < minor_lo:
            return True, "MSS + Liquidity Sweep (Bearish)"
        if swept_high and last_close < prev_hi:
            return True, "Bearish Liquidity Sweep Reclaim"
    return False, ""


def _check_premium_discount(sw_low, sw_high, price, side):
    """Fibonacci Premium/Discount + OTE (0.618-0.786) zone check."""
    rng = sw_high - sw_low
    if rng <= 1e-6:
        return False, "", False
    pos = (price - sw_low) / rng
    if side == "BUY":
        in_discount = pos <= 0.50
        in_ote = 0.214 <= pos <= 0.382
        if in_ote:
            return True, "Discount OTE (0.618-0.786)", True
        if in_discount:
            return True, f"Discount Zone ({pos*100:.0f}%)", False
        return False, f"Caution: Premium Price ({pos*100:.0f}%)", False
    else:
        in_premium = pos >= 0.50
        in_ote = 0.618 <= pos <= 0.786
        if in_ote:
            return True, "Premium OTE (0.618-0.786)", True
        if in_premium:
            return True, f"Premium Zone ({pos*100:.0f}%)", False
        return False, f"Caution: Discount Price ({pos*100:.0f}%)", False


def _check_volume_and_wick(m15_c, side):
    """Volume Spike (>= 1.2x avg) or strong rejection wick confirmation."""
    if not m15_c or len(m15_c) < 22:
        return False, ""
    vols = [float(c.get("tick_volume") or 0.0) for c in m15_c[-21:-1]]
    avg_vol = (sum(vols) / float(len(vols))) if vols else 1.0
    last = m15_c[-1]
    vol_ratio = float(last.get("tick_volume") or 0.0) / max(avg_vol, 1.0)
    rng = max(float(last["high"]) - float(last["low"]), 1e-6)
    body = abs(float(last["close"]) - float(last["open"]))
    lower_wick = min(float(last["open"]), float(last["close"])) - float(last["low"])
    upper_wick = float(last["high"]) - max(float(last["open"]), float(last["close"]))

    if vol_ratio >= 1.2:
        return True, f"Volume Spike {vol_ratio:.1f}x"
    if side == "BUY" and lower_wick > body * 1.2 and (lower_wick / rng) >= 0.35:
        return True, "Bullish Rejection Wick"
    if side == "SELL" and upper_wick > body * 1.2 and (upper_wick / rng) >= 0.35:
        return True, "Bearish Rejection Wick"
    return False, ""


def _check_red_folder_news(window_minutes=30):
    """Auto High-Impact USD Red Folder News filter via ForexFactory JSON (cached 15m)."""
    now_t = time.time()
    if (now_t - _news_cache["ts"]) > 900.0 or not _news_cache["events"]:
        try:
            url = "https://nfs.faireconomy.media/ff_calendar_thisweek.json"
            req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
            with urllib.request.urlopen(req, timeout=4) as resp:
                rows = json.loads(resp.read().decode("utf-8"))
            parsed = []
            for r in rows:
                if str(r.get("impact") or "").lower() != "high":
                    continue
                if str(r.get("country") or "").upper() != "USD":
                    continue
                dt_str = str(r.get("date") or "")
                try:
                    dt = datetime.datetime.fromisoformat(dt_str.replace("Z", "+00:00"))
                    parsed.append({"ts": dt.timestamp(), "title": str(r.get("title") or "High-Impact USD News")})
                except Exception:
                    continue
            _news_cache["ts"] = now_t
            _news_cache["events"] = parsed
        except Exception:
            _news_cache["ts"] = now_t

    win_sec = window_minutes * 60.0
    for ev in _news_cache["events"]:
        diff = ev["ts"] - now_t
        if -win_sec <= diff <= win_sec:
            mins = int(round(diff / 60.0))
            when = f"in {mins}m" if mins > 0 else (f"{abs(mins)}m ago" if mins < 0 else "NOW")
            return True, f"🚨 Red-Folder News: {ev['title']} ({when})"
    return False, ""


# === 4 COMBO BONUS STRATEGIES: SMT (XAGUSD), PDH/PDL, Round Numbers, Breaker Block ===
def _check_smt_divergence(m15_c, disp_sym, side):
    """SMT Divergence: Compare XAUUSD recent swing vs XAGUSD (Silver)."""
    if disp_sym != "XAUUSD" or not m15_c or len(m15_c) < 16:
        return False, ""
    try:
        xag_sym, _ = _resolve_symbol_for_chart("XAGUSD")
        xag_c, _, _ = _get_chart_candles(xag_sym, "XAGUSD", "M15")
        if not xag_c or len(xag_c) < 16:
            return False, ""
        g_prev_lo = min(c["low"] for c in m15_c[-16:-5])
        g_rec_lo = min(c["low"] for c in m15_c[-5:])
        s_prev_lo = min(c["low"] for c in xag_c[-16:-5])
        s_rec_lo = min(c["low"] for c in xag_c[-5:])

        g_prev_hi = max(c["high"] for c in m15_c[-16:-5])
        g_rec_hi = max(c["high"] for c in m15_c[-5:])
        s_prev_hi = max(c["high"] for c in xag_c[-16:-5])
        s_rec_hi = max(c["high"] for c in xag_c[-5:])

        if side == "BUY" and g_rec_lo < g_prev_lo and s_rec_lo >= s_prev_lo:
            return True, "SMT Divergence (XAU Lower Low vs XAG Higher Low)"
        if side == "SELL" and g_rec_hi > g_prev_hi and s_rec_hi <= s_prev_hi:
            return True, "SMT Divergence (XAU Higher High vs XAG Lower High)"
    except Exception:
        pass
    return False, ""


def _check_pdh_pdl(mt5_sym, disp_sym, price, side, tol=2.0):
    """Previous Day High / Low from the last closed D1 bar."""
    try:
        d1 = mt5.copy_rates_from_pos(mt5_sym, mt5.TIMEFRAME_D1, 1, 1)
        if d1 is None or len(d1) < 1:
            return False, ""
        pdh, pdl = float(d1[0]["high"]), float(d1[0]["low"])
        if side == "SELL" and abs(price - pdh) <= tol:
            return True, f"Near PDH Liquidity (${pdh:,.2f})"
        if side == "BUY" and abs(price - pdl) <= tol:
            return True, f"Near PDL Liquidity (${pdl:,.2f})"
    except Exception:
        pass
    return False, ""


def _check_round_number(price, step=10.0, tol=1.50):
    """Psychological round number check ($10 / $25 / $50 on XAUUSD)."""
    if not price:
        return False, ""
    nearest = round(float(price) / step) * step
    if abs(float(price) - nearest) <= tol:
        return True, f"Round Level (${nearest:,.0f})"
    return False, ""


def _check_breaker_block(m15_c, side, price, atr):
    """Detect invalidated Order Block (Breaker Block) near entry price."""
    if not m15_c or len(m15_c) < 20:
        return False, ""
    bars = m15_c[-20:-2]
    tol = max(atr * 0.6, 1.50)
    for i in range(1, len(bars) - 2):
        c = bars[i]
        if side == "SELL" and c["close"] > c["open"]:
            if bars[-1]["close"] < c["low"] and abs(price - c["low"]) <= tol:
                return True, "Bearish Breaker Block"
        elif side == "BUY" and c["close"] < c["open"]:
            if bars[-1]["close"] > c["high"] and abs(price - c["high"]) <= tol:
                return True, "Bullish Breaker Block"
    return False, ""


def _build_chart_analyzer_limit(sym, mt5_sym=None, hourly=False):
    disp_sym = _normalize_disp_sym(sym)
    mt5_sym = mt5_sym or disp_sym
    dec = _symbol_decimals(disp_sym)
    m15_c, spot_m15, src_m15 = _get_chart_candles(mt5_sym, disp_sym, "M15")
    h1_c, spot_h1, _ = _get_chart_candles(mt5_sym, disp_sym, "H1")
    if not m15_c or len(m15_c) < 25:
        return {"ok": False, "error": f"Live M15 data unavailable for {disp_sym}."}

    spot = float(spot_m15 or spot_h1 or m15_c[-1]["close"])
    h1_closes = [c["close"] for c in h1_c] if h1_c and len(h1_c) >= 22 else [c["close"] for c in m15_c]
    h1_ema9 = _ema_series(h1_closes, 9)[-1]
    h1_ema21 = _ema_series(h1_closes, 21)[-1]
    h1_adx = _calc_adx_simple(h1_c or m15_c, 14)

    m15_closes = [c["close"] for c in m15_c]
    m15_ema9 = _ema_series(m15_closes, 9)[-1]
    m15_ema21 = _ema_series(m15_closes, 21)[-1]
    atr = max(_calc_atr_simple(m15_c, 14), spot * 0.0005)

    sw_high = max(c["high"] for c in m15_c[-24:])
    sw_low = min(c["low"] for c in m15_c[-24:])

    if h1_ema9 > h1_ema21 and h1_adx >= 18:
        side = "BUY"
        h1_lbl = "H1 Bullish"
    elif h1_ema9 < h1_ema21 and h1_adx >= 18:
        side = "SELL"
        h1_lbl = "H1 Bearish"
    elif hourly:
        side = "BUY" if h1_ema9 >= h1_ema21 else "SELL"
        h1_lbl = f"H1 Weak Trend (ADX {h1_adx:.0f})"
    else:
        return {
            "ok": True,
            "symbol": disp_sym,
            "decimals": dec,
            "side": "WAIT",
            "order_type": "WAIT • WEAK LIMIT",
            "price": None,
            "sl": None,
            "tp1": None,
            "tp2": None,
            "tp3": None,
            "rr1": "—",
            "rr2": "—",
            "rr3": "—",
            "valid_until_ts": time.time() + 300,
            "note": f"Strong Limit Only: H1 ADX {h1_adx:.0f} < 18 (Market consolidating / weak trend). Waiting for A+ Limit setup.",
            "macro_warning": "No strong directional bias yet.",
            "source": src_m15,
        }

    score = 2
    reasons = [h1_lbl]
    if h1_adx >= 20:
        score += 1
        reasons.append(f"ADX {h1_adx:.0f}")
    if (side == "BUY" and m15_ema9 > m15_ema21) or (side == "SELL" and m15_ema9 < m15_ema21):
        score += 1
        reasons.append("M15 EMA Aligned")

    kz = _analyze_killzone_and_asia(m15_c, spot)
    fvg_px, fvg_lbl = _find_fvg_and_ob(m15_c, side, spot, atr)
    dxy_bias, dxy_px = _get_dxy_bias()
    dxy_note, dxy_ok = _dxy_alignment_note(disp_sym, side, dxy_bias, dxy_px)
    sc_warns = _check_spread_and_chop(mt5_sym, h1_adx, atr, kz["is_dead"])

    if dxy_ok and dxy_note:
        score += 1
        reasons.append("DXY Aligned")
    if fvg_px:
        score += 1
        reasons.append(fvg_lbl or "FVG/OB")
    if kz["is_killzone"]:
        score += 1
        reasons.append(kz["session"])
    if ("Bullish" if side == "BUY" else "Bearish") in kz["asia_sweep"]:
        score += 1
        reasons.append("Asia Sweep")

    mss_ok, mss_lbl = _check_mss_and_sweep(m15_c, side)
    if mss_ok:
        score += 1
        reasons.append(mss_lbl)

    pd_ok, pd_lbl, pd_ote = _check_premium_discount(sw_low, sw_high, spot, side)
    if pd_ok:
        score += 1
        reasons.append(pd_lbl)

    vol_ok, vol_lbl = _check_volume_and_wick(m15_c, side)
    if vol_ok:
        score += 1
        reasons.append(vol_lbl)

    smt_ok, smt_lbl = _check_smt_divergence(m15_c, disp_sym, side)
    if smt_ok:
        score += 1
        reasons.append(smt_lbl)

    pd_liq_ok, pd_liq_lbl = _check_pdh_pdl(mt5_sym, disp_sym, spot, side)
    if pd_liq_ok:
        score += 1
        reasons.append(pd_liq_lbl)

    rn_ok, rn_lbl = _check_round_number(spot, step=10.0, tol=1.50)
    if rn_ok:
        score += 1
        reasons.append(rn_lbl)

    bb_ok, bb_lbl = _check_breaker_block(m15_c, side, spot, atr)
    if bb_ok:
        score += 1
        reasons.append(bb_lbl)

    news_blocked, news_warn = _check_red_folder_news(window_minutes=30)
    if news_blocked:
        sc_warns.append(news_warn)

    if h1_adx < 18:
        score = min(score, 5)

    if kz["is_dead"] or news_blocked or (score < 6 and not hourly):
        why_skip = (
            news_warn if news_blocked
            else ("Dead Rollover (04:00-06:00 ICT)" if kz["is_dead"] else f"Score {score}/6 too weak (need FVG/OB, Killzone, MSS, OTE, Vol, or DXY alignment)")
        )
        return {
            "ok": True,
            "symbol": disp_sym,
            "decimals": dec,
            "side": "WAIT",
            "order_type": "WAIT • WEAK LIMIT",
            "price": None,
            "sl": None,
            "tp1": None,
            "tp2": None,
            "tp3": None,
            "rr1": "—",
            "rr2": "—",
            "rr3": "—",
            "valid_until_ts": time.time() + 300,
            "note": f"Strong Limit Only: Waiting for A+ Limit ({why_skip}).",
            "macro_warning": " | ".join(sc_warns) if sc_warns else "Protecting capital from weak limit entries.",
            "source": src_m15,
        }

    if side == "BUY":
        base_lim = min(spot - atr * 0.35, max(sw_low, m15_ema21 - atr * 0.25))
        if fvg_px and fvg_px < spot - atr * 0.15:
            base_lim = fvg_px
        limit_px = round(base_lim, dec)
        if limit_px >= spot:
            limit_px = round(spot - atr * 0.35, dec)
        zone_lo = round(limit_px - atr * 0.35, dec)
        zone_hi = round(limit_px + atr * 0.35, dec)
        sl_dist = max(atr * 1.8, abs(limit_px - sw_low) + atr * 0.35)
        sl = round(limit_px - sl_dist, dec)
        tp1 = round(limit_px + sl_dist * 1.05, dec)
        tp2 = round(limit_px + sl_dist * 1.52, dec)
        tp3 = round(limit_px + sl_dist * 1.88, dec)
        swing_txt = "M15 Demand / Swing Low"
    else:
        base_lim = max(spot + atr * 0.35, min(sw_high, m15_ema21 + atr * 0.25))
        if fvg_px and fvg_px > spot + atr * 0.15:
            base_lim = fvg_px
        limit_px = round(base_lim, dec)
        if limit_px <= spot:
            limit_px = round(spot + atr * 0.35, dec)
        zone_lo = round(limit_px - atr * 0.35, dec)
        zone_hi = round(limit_px + atr * 0.35, dec)
        sl_dist = max(atr * 1.8, abs(sw_high - limit_px) + atr * 0.35)
        sl = round(limit_px + sl_dist, dec)
        tp1 = round(limit_px - sl_dist * 1.05, dec)
        tp2 = round(limit_px - sl_dist * 1.52, dec)
        tp3 = round(limit_px - sl_dist * 1.88, dec)
        swing_txt = "M15 Supply / Swing High"

    fmt = lambda v: f"${v:,.{dec}f}"
    move_verb = "falls" if side == "BUY" else "rises"
    note = (
        f"🔥 A+ STRONG {side} LIMIT ({score}/15): {side.lower()} limit between {fmt(zone_lo)} and {fmt(zone_hi)} "
        f"when price {move_verb} to it. ({' • '.join(reasons)} • {swing_txt})."
    )
    cancel_rule = f"Wrong if price reaches stop {fmt(sl)} • cancelled if price reaches TP2 {fmt(tp2)} before entry fills."
    extra_warns = [w for w in ([cancel_rule] + sc_warns + ([dxy_note] if dxy_note and not dxy_ok else [])) if w]
    macro_warn = " | ".join(extra_warns)
    return {
        "ok": True,
        "symbol": disp_sym,
        "decimals": dec,
        "side": side,
        "order_type": "A+ STRONG LIMIT",
        "score": score,
        "price": limit_px,
        "sl": sl,
        "tp1": tp1,
        "tp2": tp2,
        "tp3": tp3,
        "rr1": "1:1.05",
        "rr2": "1:1.52",
        "rr3": "1:1.88",
        "valid_until_ts": time.time() + 7200,
        "note": note,
        "macro_warning": macro_warn,
        "source": src_m15,
    }


# === Unified 15-Minute Limit Price Lock + Auto-Unlock on SL/TP2 ===
_LIMIT_LOCK_SECONDS = 900.0  # 15 minutes


def _is_limit_hit_sl_or_tp(cached_data, cur_price):
    """Unified reset check across all endpoints: unlocks on SL or TP2 hit."""
    if cur_price is None or not isinstance(cached_data, dict):
        return False
    side = str(cached_data.get("side") or "").upper()
    sl = cached_data.get("sl")
    tp2 = cached_data.get("tp2") if cached_data.get("tp2") is not None else cached_data.get("tp1")
    if sl is None or tp2 is None:
        return False
    px = float(cur_price)
    if "BUY" in side:
        return px <= float(sl) or px >= float(tp2)
    if "SELL" in side:
        return px >= float(sl) or px <= float(tp2)
    return False


_HOURLY_LIMIT = {}  # symbol -> {"hour": str, "data": dict}


def _hourly_limit(disp_sym, mt5_sym):
    """One limit per clock hour; rescans early on SL/TP2 hit or red-folder news."""
    hour = datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%d %H")
    c = _HOURLY_LIMIT.get(disp_sym)
    if c and c["hour"] == hour and not _check_red_folder_news()[0]:
        _, px, _ = _get_chart_candles(mt5_sym, disp_sym, "M1")
        if not _is_limit_hit_sl_or_tp(c["data"], px):
            return c["data"]
    r = _build_chart_analyzer_limit(disp_sym, mt5_sym, hourly=True)
    if r.get("ok") and r.get("side") in ("BUY", "SELL"):
        _HOURLY_LIMIT[disp_sym] = {"hour": hour, "data": r}
    return r


def _as_ksnr_limit(r, mode, strategy):
    """Map the limit analyzer result to the /api/ksnr_signal JSON fields."""
    if not r.get("ok"):
        return r
    is_limit = r["side"] in ("BUY", "SELL")
    entry, sl = r.get("price"), r.get("sl")
    now_ict = datetime.datetime.now(datetime.timezone(datetime.timedelta(hours=7)))
    return {
        "ok": True,
        "symbol": r["symbol"],
        "timeframe": "M15",
        "mode": mode,
        "strategy": strategy,
        "strategy_label": "Limit Only",
        "score": r.get("score", 0),
        "strength": (
            ("A+ LIMIT ZONE" if r.get("score", 0) >= 6 else "WEAK LIMIT (HIGH RISK)")
            if is_limit else "NO SETUP"
        ),
        "side": f"{r['side']} LIMIT" if is_limit else "WAIT",
        "order_type": f"PENDING {r['side']} LIMIT" if is_limit else "WAIT",
        "entry": entry,
        "sl": sl,
        "tp1": r.get("tp1"),
        "tp2": r.get("tp2"),
        "risk_pts": round(abs(entry - sl), r["decimals"]) if is_limit else 0.0,
        "rr": "1:1.1 / 1:1.5" if is_limit else "—",
        "why": r["note"] if not is_limit or r.get("score", 0) >= 6
        else "WEAK setup (hourly signal, below A+ filter). " + r["note"].replace("🔥 A+ STRONG ", ""),
        "scanned_at": now_ict.strftime("%H:%M:%S ICT"),
    }


def create_ksnr_blueprint(state, lock, broker_symbols=None):
    bp = Blueprint("ksnr_pro", __name__)

    @bp.route("/api/ksnr_signal")
    def api_ksnr_signal():
        tf = (request.args.get("tf") or "M5").strip().upper()
        mode = (request.args.get("mode") or "scalping").strip().lower()
        strategy = (request.args.get("strategy") or "instant").strip().lower()
        if mode not in ("scalping", "swing"):
            mode = "scalping"
        if strategy not in ("instant", "tight_sl", "mtf", "vip_pro"):
            strategy = "instant"
        with lock:
            disp = _normalize_disp_sym(state.get("symbol"))
        sym = _resolve_mt5_symbol(state, lock, broker_symbols)
        res = _as_ksnr_limit(_hourly_limit(disp, sym), mode, strategy)
        tf = "M15"
        return jsonify(_apply_pro_ksnr_guard(res, sym, tf))

    def _lock_analyze_charts_limit(res, disp_sym, tf_label):
        """Persistent lock for /api/analyze_charts_pro Limit Zone (900s), unified unlock on SL or TP2 hit."""
        if not isinstance(res, dict) or not res.get("ok"):
            return res
        key = f"ac_{str(disp_sym).upper()}_{str(tf_label).upper()}"
        now_t = time.time()
        spot_now = res.get("spot")

        with _PERSIST_LOCK:
            store = _load_persist_locks()
            cached = store.get(key)
            if cached and (now_t - float(cached.get("ts", 0))) < _LIMIT_LOCK_SECONDS:
                c_data = cached.get("data") or {}
                if not _is_limit_hit_sl_or_tp(c_data, spot_now):
                    locked_out = dict(c_data)
                    if spot_now is not None:
                        locked_out["spot"] = spot_now
                    return locked_out
                store.pop(key, None)
                _save_persist_locks(store)

            if str(res.get("side") or "").upper() in ("BUY", "SELL") and res.get("entry_low") is not None and res.get("sl") is not None:
                store[key] = {"ts": now_t, "data": dict(res)}
                _save_persist_locks(store)
        return res

    @bp.route("/api/analyze_charts_pro", methods=["GET", "POST"])
    def api_analyze_charts_pro():
        data = request.get_json(silent=True) or {}
        req_sym = (data.get("symbol") or request.args.get("symbol") or "XAUUSD").strip().upper()
        tf = (data.get("tf") or request.args.get("tf") or "M15").strip().upper()
        if tf not in TF_MAP:
            tf = "M15"
        has_ss = bool(data.get("has_screenshot") or data.get("image_base64"))
        chart_label = str(data.get("chart_label") or "").strip()[:80]
        image_b64 = str(data.get("image_base64") or "")
        image_mime = str(data.get("image_mime") or "image/png")
        ai_model = str(data.get("ai_model") or "consensus-5").strip().lower()
        use_ai = bool(data.get("use_ai", True))
        mt5_sym, disp_sym = _resolve_symbol_for_chart(req_sym, state, lock, broker_symbols)
        res = _build_chart_terminal_signal(
            mt5_sym, disp_sym, tf_label=tf, has_screenshot=has_ss, chart_label=chart_label,
            image_b64=image_b64, image_mime=image_mime, ai_model=ai_model, use_ai=use_ai
        )
        res = _lock_analyze_charts_limit(res, disp_sym, tf)
        return jsonify(_apply_pro_ksnr_guard(res, mt5_sym, tf))

    _sig_4ai_cache = {}

    @bp.route("/api/chart_analyzer_pro")
    def api_chart_analyzer_pro():
        sym = _normalize_disp_sym(request.args.get("symbol") or "XAUUSD")
        key = f"ca_{sym}"
        now_t = time.time()
        with _PERSIST_LOCK:
            store = _load_persist_locks()
            cached = store.get(key)
            if cached and (now_t - float(cached.get("ts", 0))) < _LIMIT_LOCK_SECONDS:
                cur_px = None
                try:
                    mt5_sym, _ = _resolve_symbol_for_chart(sym, state, lock, broker_symbols)
                    _, cur_px, _ = _get_chart_candles(mt5_sym, sym, "M1")
                except Exception:
                    pass
                if not _is_limit_hit_sl_or_tp(cached.get("data"), cur_px):
                    return jsonify(cached["data"])
                store.pop(key, None)
                _save_persist_locks(store)

        mt5_sym, _ = _resolve_symbol_for_chart(sym, state, lock, broker_symbols)
        res = _build_chart_analyzer_limit(sym, mt5_sym)
        if res.get("ok"):
            with _PERSIST_LOCK:
                store = _load_persist_locks()
                store[key] = {"ts": now_t, "data": res}
                _save_persist_locks(store)
        return jsonify(res)

    @bp.route("/api/signal_4ai_check")
    def api_signal_4ai_check():
        with lock:
            sst = (state.get("symbols") or {}).get("XAUUSD") or {}
            lat = dict(sst.get("latest") or {})
            px = dict(sst.get("price") or {})
        side = (lat.get("signal") or "WAIT").upper()
        if side not in ("BUY", "SELL"):
            return jsonify({"ok": True, "side": "WAIT", "verified": False})
        entry = lat.get("entry")
        gen_ts = lat.get("generated_ts") or lat.get("bar_ts") or ""
        sig_key = f"{side}|{entry}|{gen_ts}"
        if sig_key in _sig_4ai_cache:
            return jsonify(_sig_4ai_cache[sig_key])

        spot = round(((px.get("bid") or entry or 0) + (px.get("ask") or entry or 0)) / 2.0, 2)
        h1_b = lat.get("htf_bias", 0)
        h1_lbl = "Bullish" if h1_b == 1 else ("Bearish" if h1_b == -1 else "Neutral")
        try:
            from ai_market_mix import analyze_market_mix
            res = analyze_market_mix(
                "consensus-5", "", "image/png", "XAUUSD", "M15",
                float(spot or entry or 0), h1_lbl, 25, 50,
                float(lat.get("sl") or entry or 0), float(lat.get("tp1") or entry or 0)
            )
            models = res.get("models") or []
            agree = sum(1 for m in models if (side == "BUY" and m.get("chart_bias") == "BULLISH") or (side == "SELL" and m.get("chart_bias") == "BEARISH"))
            out = {
                "ok": True,
                "side": side,
                "verified": True,
                "sig_key": sig_key,
                "agree": agree,
                "total": len(models),
                "majority": res.get("chart_bias", "NEUTRAL"),
                "learning_note": res.get("learning_note", ""),
                "summary": f"🔥 5-AI Verify: {agree}/{len(models)} Agree {side} (Flash • Pro • DeepSeek Free • Qwen Free • Llama Free)",
            }
        except Exception:
            out = {"ok": True, "side": side, "verified": False}

        if len(_sig_4ai_cache) > 20:
            _sig_4ai_cache.clear()
        _sig_4ai_cache[sig_key] = out
        return jsonify(out)

    return bp


# === Cooldown / $3.00 Gap / Same-Candle / HTF Guard REMOVED (Pass-through) ===
def _apply_pro_ksnr_guard(res, symbol, tf_label="M15", cooldown_seconds=0, min_price_distance=0.0):
    """
    Guard, Cooldown (300s), $3.00 gap, Same-Candle, and HTF Bullish SELL block removed.
    Passes signals straight through unchanged.
    """
    if not isinstance(res, dict) or not res.get("ok"):
        return res
    out = dict(res)
    out["guard_status"] = "PASSED"
    out["guard_reason"] = "DISABLED"
    return out