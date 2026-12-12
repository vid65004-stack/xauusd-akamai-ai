"""
Additive K-SNR Auto Signal Blueprint (/api/ksnr_signal) for AKAMAI AI SIGNAL.
- Upgraded A+ Sniper Setup Filter (Strong Only ON by default):
  - Checks real EMA(9)/EMA(21), RSI(14), Tick Volume Ratio, Anti-Chase distance, and H1 Higher-Timeframe Bias.
  - Returns WAIT (No Setup) when market is choppy, sideways, low-volume, or overextended — never forces random entries.
  - Only outputs BUY/SELL Market Orders on high-confluence A+ setups (Liquidity Sweep or aligned Trend + HTF + Volume + RSI).
  - Only outputs BUY LIMIT / SELL LIMIT when HTF trend is clear and price is approaching a verified K-SNR zone.
- Supports 4 selectable entry strategies: instant, tight_sl, mtf, vip_pro.
"""
import datetime
from concurrent.futures import ThreadPoolExecutor
import json
import os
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
    rates = mt5.copy_rates_from_pos(symbol, tf, 0, 100)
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

    # Score Buy vs Sell A+ Confluence (max ~8 pts)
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

    # Penalize overextended / counter-RSI chasing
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

    # Strong Only Gate: NEVER force random entries or weak limit orders in choppy markets!
    if strong_only and (is_dead_chop or score < min_market_score):
        # Only suggest a PENDING LIMIT if Higher-Timeframe trend is clear AND price is pulling back to a clean K-SNR level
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

        # Otherwise stay safely in WAIT mode!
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
        why = f"[{strat_label} • {strength} {score}/7] {conf_str} • Support {recent_low:.2f} • RSI {rsi_val:.0f}."
    else:
        entry = bid
        sl_raw = max(last_high, entry + buf) + (atr * 0.12)
        risk = max(0.8, min(sl_raw - entry, max_risk))
        sl = entry + risk
        tp1 = entry - risk * rr1
        tp2 = entry - risk * rr2
        why = f"[{strat_label} • {strength} {score}/7] {conf_str} • Resistance {recent_high:.2f} • RSI {rsi_val:.0f}."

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


def _resolve_symbol_for_chart(req_sym, state, lock, broker_symbols=None):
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
    if not candles or len(candles) < period + 2:
        return 10.0
    trs, pdms, mdms = [], [], []
    for i in range(1, len(candles)):
        h, l, pc = candles[i]["high"], candles[i]["low"], candles[i - 1]["close"]
        ph, pl = candles[i - 1]["high"], candles[i - 1]["low"]
        trs.append(max(h - l, abs(h - pc), abs(l - pc)))
        up = h - ph
        dn = pl - l
        pdms.append(up if (up > dn and up > 0) else 0.0)
        mdms.append(dn if (dn > up and dn > 0) else 0.0)
    atr_s = sum(trs[-period:]) / float(period)
    if atr_s <= 0:
        return 10.0
    pdi = 100.0 * (sum(pdms[-period:]) / float(period)) / atr_s
    mdi = 100.0 * (sum(mdms[-period:]) / float(period)) / atr_s
    if pdi + mdi <= 0:
        return 10.0
    return round(100.0 * abs(pdi - mdi) / (pdi + mdi), 1)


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
        # Use earlier 16 bars as proxy Asian range if timestamps are absent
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
            # Bullish FVG: c0.high < c2.low
            if c0["high"] < c2["low"]:
                mid = (c0["high"] + c2["low"]) / 2.0
                if mid <= spot and (spot - mid) <= max_dist:
                    best_px = mid
                    best_lbl = "M15 Bullish FVG"
                    break
            # Bullish OB: bearish c1 followed by strong bullish c2
            if c1["close"] < c1["open"] and c2["close"] > c1["high"]:
                mid = (c1["open"] + c1["low"]) / 2.0
                if mid <= spot and (spot - mid) <= max_dist and best_px is None:
                    best_px = mid
                    best_lbl = "M15 Bullish Order Block"
        else:
            # Bearish FVG: c0.low > c2.high
            if c0["low"] > c2["high"]:
                mid = (c0["low"] + c2["high"]) / 2.0
                if mid >= spot and (mid - spot) <= max_dist:
                    best_px = mid
                    best_lbl = "M15 Bearish FVG"
                    break
            # Bearish OB: bullish c1 followed by strong bearish c2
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
    # Inverse USD pairs vs Direct USD pairs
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


_TERMINAL_SETUP_LOCK = {}


def _calc_session_vwap(candles, spot, atr_val, dec=2):
    if not candles:
        return round(spot, dec), "At VWAP", 0.0
    last_ts = candles[-1].get("time") or 0
    day_start = last_ts - (last_ts % 86400) if last_ts else 0
    seg = [c for c in candles if (c.get("time") or 0) >= day_start] if day_start else candles[-24:]
    if len(seg) < 4:
        seg = candles[-24:]
    pv = 0.0
    vol_sum = 0.0
    for c in seg:
        tp = (c["high"] + c["low"] + c["close"]) / 3.0
        v = max(float(c.get("tick_volume") or 1.0), 1.0)
        pv += tp * v
        vol_sum += v
    vwap = round(pv / max(vol_sum, 1.0), dec)
    dist = spot - vwap
    if abs(dist) <= max(atr_val * 0.35, 1e-6):
        lbl = "At VWAP Zone"
    elif dist > 0:
        lbl = "Above VWAP"
    else:
        lbl = "Below VWAP"
    return vwap, lbl, round(dist, dec)


def _calc_rsi_divergence(candles, closes, period=14):
    if len(closes) < period + 20 or len(candles) < 24:
        return "None"
    seg_c = candles[-24:]
    p1 = seg_c[:12]
    p2 = seg_c[12:]
    hi1 = max(c["high"] for c in p1)
    hi2 = max(c["high"] for c in p2)
    lo1 = min(c["low"] for c in p1)
    lo2 = min(c["low"] for c in p2)
    rsi1 = _rsi(closes[:-12], period)
    rsi2 = _rsi(closes, period)
    if hi2 > hi1 and rsi2 < (rsi1 - 2.0):
        return "Bearish Divergence"
    if lo2 < lo1 and rsi2 > (rsi1 + 2.0):
        return "Bullish Divergence"
    return "None"


def _calc_pdh_pdl(h1_c, spot, atr_val, dec=2):
    if not h1_c or len(h1_c) < 12:
        return None, None, "Neutral"
    last_ts = h1_c[-1].get("time") or 0
    if last_ts:
        cur_day = last_ts - (last_ts % 86400)
        prev_day = cur_day - 86400
        prev_bars = [c for c in h1_c if prev_day <= (c.get("time") or 0) < cur_day]
    else:
        prev_bars = []
    if len(prev_bars) < 4:
        prev_bars = h1_c[-36:-12] if len(h1_c) >= 36 else h1_c[:-6]
    if not prev_bars:
        return None, None, "Neutral"
    pdh = round(max(c["high"] for c in prev_bars), dec)
    pdl = round(min(c["low"] for c in prev_bars), dec)
    tol = max(atr_val * 0.45, spot * 0.0008)
    if abs(spot - pdh) <= tol:
        status = "Near PDH Resistance"
    elif abs(spot - pdl) <= tol:
        status = "Near PDL Support"
    elif spot > pdh:
        status = "Above PDH Breakout"
    elif spot < pdl:
        status = "Below PDL Breakdown"
    else:
        status = "Inside PDH/PDL"
    return pdh, pdl, status


def _calc_candle_trigger(candles):
    if len(candles) < 2:
        return "Neutral"
    prev_c = candles[-2]
    cur = candles[-1]
    rng = max(cur["high"] - cur["low"], 1e-6)
    body = abs(cur["close"] - cur["open"])
    upper_w = cur["high"] - max(cur["open"], cur["close"])
    lower_w = min(cur["open"], cur["close"]) - cur["low"]
    if cur["close"] > cur["open"] and prev_c["close"] < prev_c["open"] and cur["close"] >= prev_c["open"] and cur["open"] <= prev_c["close"]:
        return "Bullish Engulfing"
    if cur["close"] < cur["open"] and prev_c["close"] > prev_c["open"] and cur["close"] <= prev_c["open"] and cur["open"] >= prev_c["close"]:
        return "Bearish Engulfing"
    if (lower_w / rng) >= 0.55 and (body / rng) <= 0.35:
        return "Bullish Pin Bar"
    if (upper_w / rng) >= 0.55 and (body / rng) <= 0.35:
        return "Bearish Pin Bar"
    return "Neutral"


def _calc_stoch_rsi(closes, period=14):
    if len(closes) < period + 6:
        return 50.0, "Neutral"
    rsi_series = []
    for i in range(period + 1, len(closes) + 1):
        rsi_series.append(_rsi(closes[:i], period))
    recent = rsi_series[-period:] if len(rsi_series) >= period else rsi_series
    r_min = min(recent)
    r_max = max(recent)
    if (r_max - r_min) < 1e-6:
        k = 50.0
    else:
        k = ((rsi_series[-1] - r_min) / (r_max - r_min)) * 100.0
    k = max(0.0, min(100.0, round(k, 1)))
    if k >= 80:
        lbl = "Overbought"
    elif k <= 20:
        lbl = "Oversold"
    elif k >= 55:
        lbl = "Bullish"
    elif k <= 45:
        lbl = "Bearish"
    else:
        lbl = "Neutral"
    return k, lbl


def _calc_market_structure(candles, lookback=30):
    if len(candles) < 12:
        return "Consolidation"
    seg = candles[-lookback:] if len(candles) >= lookback else candles
    prev = seg[:-3]
    if len(prev) < 6:
        return "Consolidation"
    prev_hi = max(c["high"] for c in prev)
    prev_lo = min(c["low"] for c in prev)
    last_close = seg[-1]["close"]
    mid_close = seg[len(seg) // 2]["close"]
    if last_close > prev_hi:
        return "CHoCH Bullish" if mid_close < prev[0]["close"] else "BOS Bullish"
    if last_close < prev_lo:
        return "CHoCH Bearish" if mid_close > prev[0]["close"] else "BOS Bearish"
    if last_close > (prev_hi + prev_lo) * 0.55:
        return "Higher Low"
    if last_close < (prev_hi + prev_lo) * 0.45:
        return "Lower High"
    return "Range"


def _build_chart_terminal_signal(
    mt5_sym, disp_sym, tf_label="M15", has_screenshot=False, chart_label="",
    image_b64="", image_mime="image/png", ai_model="consensus-6", use_ai=True, fast_mode=True
):
    now_ict = (datetime.datetime.utcnow() + datetime.timedelta(hours=7)).strftime("%Y-%m-%d %H:%M:%S ICT")
    h1_c, _, src_h1 = _get_chart_candles(mt5_sym, disp_sym, "H1")
    m15_c, spot, src_m15 = _get_chart_candles(mt5_sym, disp_sym, tf_label)
    if not h1_c or not m15_c or spot is None:
        return {"ok": False, "error": f"Live feed unavailable for {disp_sym} ({mt5_sym})."}

    dec = _DECIMALS_MAP.get(disp_sym, 2)
    h1_closes = [c["close"] for c in h1_c]
    h1_e20 = _ema_series(h1_closes, 20)[-1]
    h1_e50 = _ema_series(h1_closes, 50)[-1]
    h1_e200 = _ema_series(h1_closes, min(200, max(50, len(h1_closes))))[-1]
    ema200_lbl = "Bullish (>EMA200)" if h1_closes[-1] >= h1_e200 else "Bearish (<EMA200)"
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
        macro_desc = f"Neutral — H1 EMAs are consolidating (RSI at {h1_rsi:.0f}, ADX at {h1_adx:.0f}); waiting for a clear breakout."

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

    # Fast Deep Indicators: MACD (12,26,9) + Bollinger Bands (20,2) + Confluence Score
    e12_s = _ema_series(m15_closes, 12)
    e26_s = _ema_series(m15_closes, 26)
    macd_line = [e12_s[i] - e26_s[i] for i in range(len(m15_closes))]
    sig_line = _ema_series(macd_line, 9)
    macd_hist = macd_line[-1] - sig_line[-1]
    macd_lbl = "Bullish" if macd_hist > 0 else "Bearish"

    bb_win = m15_closes[-20:]
    bb_mid = sum(bb_win) / len(bb_win)
    bb_std = (sum((x - bb_mid) ** 2 for x in bb_win) / len(bb_win)) ** 0.5
    bb_up = bb_mid + 2.0 * bb_std
    bb_lo = bb_mid - 2.0 * bb_std
    bb_pct = int(round(((spot - bb_lo) / max(bb_up - bb_lo, 1e-6)) * 100))
    bb_pct = max(0, min(100, bb_pct))
    bb_width_pct = round(((bb_up - bb_lo) / max(bb_mid, 1e-6)) * 100.0, 2)
    bb_squeeze = bb_width_pct < 0.35
    stoch_k, stoch_lbl = _calc_stoch_rsi(m15_closes, 14)
    structure_lbl = _calc_market_structure(m15_c, 30)
    vwap_px, vwap_lbl, vwap_dist = _calc_session_vwap(m15_c, spot, m15_atr, dec)
    rsi_div = _calc_rsi_divergence(m15_c, m15_closes, 14)
    pdh_px, pdl_px, pdh_status = _calc_pdh_pdl(h1_c, spot, m15_atr, dec)
    candle_trig = _calc_candle_trigger(m15_c)

    side = "WAIT"
    if h1_bias == 1 and h1_adx >= 18 and (m15_e9 > m15_e21 or m15_closes[-1] > m15_e9) and m15_rsi < 75:
        side = "BUY"
    elif h1_bias == -1 and h1_adx >= 18 and (m15_e9 < m15_e21 or m15_closes[-1] < m15_e9) and m15_rsi > 25:
        side = "SELL"



    kz = _analyze_killzone_and_asia(m15_c, spot)
    fvg_px, fvg_lbl = _find_fvg_and_ob(m15_c, side if side in ("BUY", "SELL") else ("BUY" if h1_bias >= 0 else "SELL"), spot, m15_atr)
    both_aligned = side in ("BUY", "SELL")
    if disp_sym == "XAUUSD":
        sl_dist = max(12.0, round(m15_atr * 1.5, 2))
        tp1_d, tp2_d, tp3_d = 10.0, 15.0, 20.0
    else:
        sl_dist = round(max(m15_atr * 1.5, spot * 0.0015), dec)
        tp1_d = round(sl_dist * 1.2, dec)
        tp2_d = round(sl_dist * 1.8, dec)
        tp3_d = round(sl_dist * 2.5, dec)

    # Check if we have an active locked setup (keeps Entry/SL/TP fixed for 15m unless invalidated)
    lock_key = (disp_sym, tf_label.upper())
    now_ts = time.time()
    locked_obj = _TERMINAL_SETUP_LOCK.get(lock_key)
    use_locked = False
    if locked_obj and now_ts < locked_obj.get("expires_at", 0) and locked_obj.get("h1_bias") == h1_bias and locked_obj.get("side") == side:
        l_sl = locked_obj.get("sl")
        l_tp2 = locked_obj.get("tp2")
        if side == "BUY" and l_sl is not None and l_tp2 is not None and l_sl < spot < l_tp2:
            use_locked = True
        elif side == "SELL" and l_sl is not None and l_tp2 is not None and l_tp2 < spot < l_sl:
            use_locked = True

    entry_low = entry_high = sl = tp1 = tp2 = tp3 = None
    order_type = "WAIT • NOT AT ENTRY"
    rr_tp1 = "—"

    if use_locked:
        entry_low = locked_obj["entry_low"]
        entry_high = locked_obj["entry_high"]
        sl = locked_obj["sl"]
        tp1 = locked_obj["tp1"]
        tp2 = locked_obj["tp2"]
        tp3 = locked_obj["tp3"]
        order_type = locked_obj["order_type"]
        rr_tp1 = locked_obj["rr_tp1"]
    elif side == "BUY":
        # Always prefer waiting for a pullback (FVG/OB -> EMA9/21 pullback zone -> ATR pullback)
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
        _TERMINAL_SETUP_LOCK[lock_key] = {
            "side": side, "h1_bias": h1_bias, "expires_at": now_ts + 900,
            "entry_low": entry_low, "entry_high": entry_high,
            "sl": sl, "tp1": tp1, "tp2": tp2, "tp3": tp3,
            "order_type": order_type, "rr_tp1": rr_tp1,
            "locked_at": now_ict,
        }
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
        _TERMINAL_SETUP_LOCK[lock_key] = {
            "side": side, "h1_bias": h1_bias, "expires_at": now_ts + 900,
            "entry_low": entry_low, "entry_high": entry_high,
            "sl": sl, "tp1": tp1, "tp2": tp2, "tp3": tp3,
            "order_type": order_type, "rr_tp1": rr_tp1,
            "locked_at": now_ict,
        }

    notes = []
    if side == "WAIT":
        reasons_w = []
        if h1_bias == 0:
            reasons_w.append("H1 is Neutral/Sideways")
        if h1_adx < 22:
            reasons_w.append(f"Weak trend momentum (ADX {h1_adx:.0f} < 22)")
        if not reasons_w:
            reasons_w.append("M15 trigger not aligned with H1 bias yet")
        notes.append("WAIT MODE: " + "; ".join(reasons_w) + ".")
        notes.append("Only high-probability aligned setups are triggered — staying out until price reaches a strong entry.")
    else:
        notes.append(f"TRIGGERED: H1 ({macro_label}) + M15 EMA9/EMA21 aligned with ADX {h1_adx:.0f}.")
        if "WAIT PULLBACK" in str(order_type):
            notes.append(f"⏳ WAIT PULLBACK: Set {side} LIMIT at ${entry_low:,.{dec}f}–${entry_high:,.{dec}f} (do not chase current spot ${spot:,.{dec}f}).")
        if use_locked and locked_obj:
            notes.append(f"🔒 Locked Setup (from {locked_obj.get('locked_at', now_ict)}): Entry/SL/TP stay fixed for 15m unless SL/TP2 hit or H1 flips.")

    ai_res = None
    dxy_bias, dxy_px = 0, None
    from concurrent.futures import ThreadPoolExecutor as _TPE
    ind_ctx = (
        f"Structure {structure_lbl}, H1 {ema200_lbl}, VWAP ${vwap_px:.{dec}f} ({vwap_lbl}), "
        f"RSI Div {rsi_div}, Candle {candle_trig}, {pdh_status}, "
        f"M15 MACD {macd_lbl} ({macd_hist:+.2f}), BB {bb_pct}% ({'Squeeze' if bb_squeeze else 'Normal'}), "
        f"StochRSI {stoch_k:.0f} ({stoch_lbl}), Vol {vol_ratio:.1f}x, "
        f"Sniper {fvg_lbl or 'EMA Pullback'} @ ${fvg_px or pullback_zone:.{dec}f}"
    )

    def _run_ai_task():
        if not use_ai:
            return None
        from ai_market_mix import analyze_market_mix
        return analyze_market_mix(
            ai_model, image_b64, image_mime, disp_sym, tf_label,
            float(spot), macro_label, float(h1_adx), float(m15_rsi),
            float(sup), float(res), indicators_ctx=ind_ctx, fast_mode=fast_mode
        )

    with _TPE(max_workers=2) as _ex:
        _fut_dxy = _ex.submit(_get_dxy_bias)
        _fut_ai = _ex.submit(_run_ai_task)
        try:
            dxy_bias, dxy_px = _fut_dxy.result(timeout=4.0)
        except Exception:
            dxy_bias, dxy_px = 0, None
        try:
            ai_res = _fut_ai.result(timeout=(6.5 if fast_mode else 12.0))
        except Exception:
            ai_res = None

    if ai_res and ai_res.get("summary"):
        notes.append(f"6-AI Consensus: {ai_res.get('chart_bias', 'NEUTRAL')} — {ai_res.get('summary')}")
    if ai_res and ai_res.get("learning_note"):
        notes.append(f"🧠 {ai_res.get('learning_note')}")

    dxy_note, dxy_ok = _dxy_alignment_note(disp_sym, side, dxy_bias, dxy_px)
    sc_warns = _check_spread_and_chop(mt5_sym, h1_adx, m15_atr, kz["is_dead"])

    struct_ok = ("Bullish" in structure_lbl and (side == "BUY" or h1_bias == 1)) or ("Bearish" in structure_lbl and (side == "SELL" or h1_bias == -1))
    stoch_ok = (side == "BUY" and stoch_k < 80) or (side == "SELL" and stoch_k > 20) or (side == "WAIT" and 20 <= stoch_k <= 80)
    ema_ok = (h1_bias == 1 and m15_e9 > m15_e21) or (h1_bias == -1 and m15_e9 < m15_e21)
    e200_ok = (side == "BUY" and h1_closes[-1] >= h1_e200) or (side == "SELL" and h1_closes[-1] <= h1_e200) or (side == "WAIT" and h1_bias != 0)
    vwap_ok = (side == "BUY" and spot >= vwap_px - m15_atr * 0.4) or (side == "SELL" and spot <= vwap_px + m15_atr * 0.4) or (vwap_lbl == "At VWAP Zone")
    div_ok = not ((side == "BUY" and rsi_div == "Bearish Divergence") or (side == "SELL" and rsi_div == "Bullish Divergence"))
    pd_ok = not ((side == "BUY" and pdh_status == "Near PDH Resistance") or (side == "SELL" and pdh_status == "Near PDL Support"))
    candle_ok = ("Bullish" in candle_trig and side == "BUY") or ("Bearish" in candle_trig and side == "SELL")

    conf_pts = sum([
        1 if h1_bias != 0 else 0,
        1 if h1_adx >= 20 else 0,
        1 if ema_ok else 0,
        1 if e200_ok else 0,
        1 if vwap_ok else 0,
        1 if ((side == "BUY" and macd_hist > 0) or (side == "SELL" and macd_hist < 0) or (side == "WAIT" and h1_bias != 0)) else 0,
        1 if (20 <= bb_pct <= 80 or bb_squeeze) else 0,
        1 if stoch_ok else 0,
        1 if div_ok else 0,
        1 if vol_ratio >= 1.0 else 0,
        1 if fvg_px is not None else 0,
        1 if struct_ok else 0,
        1 if pd_ok else 0,
        1 if candle_ok else 0,
        1 if (kz["is_killzone"] or dxy_ok) else 0,
    ])
    notes.append(
        f"📊 Deep Indicators ({conf_pts}/15): {structure_lbl} • {ema200_lbl} • VWAP ${vwap_px:,.{dec}f} ({vwap_lbl}) • "
        f"MACD {macd_lbl} • BB {bb_pct}%{' (Squeeze)' if bb_squeeze else ''} • StochRSI {stoch_k:.0f} • Candle: {candle_trig}."
    )
    if rsi_div != "None":
        notes.append(f"⚠️ RSI Divergence: {rsi_div} — watch for fakeout/reversal.")
    if pdh_px and pdl_px:
        notes.append(f"🧲 Liquidity Levels: PDH ${pdh_px:,.{dec}f} / PDL ${pdl_px:,.{dec}f} ({pdh_status}).")
    if fvg_px:
        notes.append(f"🎯 Sniper Zone: {fvg_lbl} near ${fvg_px:,.{dec}f}.")
    if kz["asia_sweep"]:
        notes.append(f"⚡ Liquidity: {kz['asia_sweep']} ({kz['session']}).")
    else:
        notes.append(f"🕒 Session: {kz['session']}{' 🔥' if kz['is_killzone'] else ''}.")
    if dxy_note:
        notes.append(f"💵 {dxy_note}.")
    for w in sc_warns:
        notes.append(f"⚠️ {w}.")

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
        "indicators": {
            "confluence_score": conf_pts,
            "confluence_max": 15,
            "vwap": vwap_px,
            "vwap_label": vwap_lbl,
            "ema200_h1": round(h1_e200, dec),
            "ema200_label": ema200_lbl,
            "rsi_divergence": rsi_div,
            "pdh": pdh_px,
            "pdl": pdl_px,
            "pdh_pdl_status": pdh_status,
            "candle_trigger": candle_trig,
            "structure": structure_lbl,
            "macd_label": macd_lbl,
            "macd_hist": round(macd_hist, dec),
            "bb_pct": bb_pct,
            "bb_width_pct": bb_width_pct,
            "bb_squeeze": bb_squeeze,
            "stoch_k": stoch_k,
            "stoch_label": stoch_lbl,
            "rsi_m15": round(m15_rsi, 1),
            "rsi_h1": round(h1_rsi, 1),
            "adx_h1": round(h1_adx, 1),
            "atr": round(m15_atr, dec),
            "vol_ratio": vol_ratio,
            "ema9": round(m15_e9, dec),
            "ema21": round(m15_e21, dec),
            "dxy_bias": ("BULLISH" if dxy_bias == 1 else ("BEARISH" if dxy_bias == -1 else "NEUTRAL")),
            "session": kz["session"],
            "is_killzone": kz["is_killzone"],
        },
        "ai_mix": ai_res or {},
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


def _build_chart_analyzer_limit(sym):
    disp_sym = _normalize_disp_sym(sym)
    dec = _symbol_decimals(disp_sym)
    m15_c, spot_m15, src_m15 = _get_chart_candles(disp_sym, disp_sym, "M15")
    h1_c, spot_h1, _ = _get_chart_candles(disp_sym, disp_sym, "H1")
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

    # Determine directional bias (H1 primary, M15 tie-breaker)
    if h1_ema9 >= h1_ema21 and h1_adx >= 16:
        side = "BUY"
        h1_lbl = "H1 Bullish"
    elif h1_ema9 < h1_ema21 and h1_adx >= 16:
        side = "SELL"
        h1_lbl = "H1 Bearish"
    elif m15_ema9 >= m15_ema21:
        side = "BUY"
        h1_lbl = "M15 Bullish"
    else:
        side = "SELL"
        h1_lbl = "M15 Bearish"

    score = 2
    if h1_adx >= 20:
        score += 1
    if (side == "BUY" and m15_ema9 >= m15_ema21) or (side == "SELL" and m15_ema9 < m15_ema21):
        score += 1

    kz = _analyze_killzone_and_asia(m15_c, spot)
    fvg_px, fvg_lbl = _find_fvg_and_ob(m15_c, side, spot, atr)
    dxy_bias, dxy_px = _get_dxy_bias()
    dxy_note, dxy_ok = _dxy_alignment_note(disp_sym, side, dxy_bias, dxy_px)
    sc_warns = _check_spread_and_chop(disp_sym, h1_adx, atr, kz["is_dead"])
    if dxy_ok and dxy_note:
        score += 1
    if fvg_px:
        score += 1
    if kz["is_killzone"]:
        score += 1

    if side == "BUY":
        # Prefer FVG / Order Block Sniper Zone if valid below spot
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
        macro_warn = ""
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
        macro_warn = ""
        swing_txt = "M15 Supply / Swing High"

    fmt = lambda v: f"${v:,.{dec}f}"
    sniper_tag = f" • {fvg_lbl}" if fvg_lbl else ""
    sess_tag = f" • {kz['session']}"
    sweep_tag = f" • {kz['asia_sweep']}" if kz["asia_sweep"] else ""
    move_verb = "falls" if side == "BUY" else "rises"
    note = (
        f"No entry yet — {side.lower()} limit between {fmt(zone_lo)} and {fmt(zone_hi)}, "
        f"when price {move_verb} to it. ({h1_lbl} • {swing_txt}{sniper_tag}{sess_tag}{sweep_tag} • Score {score})."
    )
    cancel_rule = f"Wrong if price reaches stop {fmt(sl)} • cancelled if price reaches TP2 {fmt(tp2)} before entry fills."
    extra_warns = [w for w in ([cancel_rule] + sc_warns + ([dxy_note] if dxy_note and not dxy_ok else [])) if w]
    macro_warn = " | ".join(extra_warns)
    return {
        "ok": True,
        "symbol": disp_sym,
        "decimals": dec,
        "side": side,
        "order_type": "LIMIT",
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


def create_ksnr_blueprint(state, lock, broker_symbols=None):
    bp = Blueprint("ksnr_pro", __name__)

    @bp.route("/api/ksnr_signal")
    def api_ksnr_signal():
        tf = (request.args.get("tf") or "M5").strip().upper()
        mode = (request.args.get("mode") or "scalping").strip().lower()
        strategy = (request.args.get("strategy") or "instant").strip().lower()
        strong_only = (request.args.get("strong_only", "1").strip() != "0")
        if mode not in ("scalping", "swing"):
            mode = "scalping"
        if strategy not in ("instant", "tight_sl", "mtf", "vip_pro"):
            strategy = "instant"
        sym = _resolve_mt5_symbol(state, lock, broker_symbols)
        return jsonify(_compute_ksnr(sym, tf_label=tf, mode=mode, strategy=strategy, strong_only=strong_only))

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
        ai_model = str(data.get("ai_model") or "consensus-6").strip().lower()
        use_ai = bool(data.get("use_ai", True))
        fast_mode = bool(data.get("fast_mode", True))
        mt5_sym, disp_sym = _resolve_symbol_for_chart(req_sym, state, lock, broker_symbols)
        return jsonify(_build_chart_terminal_signal(
            mt5_sym, disp_sym, tf_label=tf, has_screenshot=has_ss, chart_label=chart_label,
            image_b64=image_b64, image_mime=image_mime, ai_model=ai_model, use_ai=use_ai,
            fast_mode=fast_mode
        ))

    
    _sig_4ai_cache = {}
    _ca_pro_cache = {}


    @bp.route("/api/chart_analyzer_pro")
    def api_chart_analyzer_pro():
        sym = _normalize_disp_sym(request.args.get("symbol") or "XAUUSD")
        now_t = time.time()
        cached = _ca_pro_cache.get(sym)
        if cached and (now_t - cached.get("_ts", 0)) < 8.0:
            return jsonify(cached["data"])
        res = _build_chart_analyzer_limit(sym)
        if res.get("ok"):
            _ca_pro_cache[sym] = {"_ts": now_t, "data": res}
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