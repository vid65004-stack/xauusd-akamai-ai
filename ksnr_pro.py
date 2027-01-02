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
- Lock (15m / 900s) applies to Limit prices + Auto-Unlock on SL/TP hit.
- Cooldown (300s), $3.00 gap, Same-Candle, and Guard filters REMOVED.
- Additive SMC + ICT + QM + POI MSNR (Classic V, Classic A, OCL, OCL Break, QM)
  + ISC 1.0 (LIT Inducements, QT Quarterly Theory, Unified 5-Pillar Summary)
  + H4 Trend / H1 Structure + Risk Management + V3.0 ULTRA Spec metadata.
"""
import datetime
from concurrent.futures import ThreadPoolExecutor
import json
import logging
import os
import re
import time
import urllib.request
import MetaTrader5 as mt5
from flask import Blueprint, jsonify, request

logger = logging.getLogger(__name__)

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
    closes = [float(r["close"]) for r in rates[:-1]]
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
    rates = mt5.copy_rates_from_pos(symbol, tf, 1, 100)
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

    # [RED-3] disabled forced WAIT->BUY/SELL entry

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


def _build_chart_terminal_signal(
    mt5_sym, disp_sym, tf_label="M15", has_screenshot=False, chart_label="",
    image_b64="", image_mime="image/png", ai_model="consensus-5", use_ai=True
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

    why_lines = [
        f"Watching pullback zone near ${pullback_zone:.{dec}f} (Support ${sup:.{dec}f} / Resistance ${res:.{dec}f}).",
        f"Live Spot ${spot:.{dec}f} • H1 ADX {h1_adx:.0f} • M15 RSI {m15_rsi:.0f} • Vol {vol_ratio:.1f}x • {kz['session']}.",
    ]

    out = {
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
    }
    return apply_smc_ict_to_signal(out, m15_c, symbol=disp_sym, digits=dec)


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


_news_cache = {"ts": 0.0, "events": []}


def _check_mss_and_sweep(m15_c, side):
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


def _check_smt_divergence(m15_c, disp_sym, side):
    if disp_sym != "XAUUSD" or not m15_c or len(m15_c) < 16:
        return False, ""
    try:
        xag_c, _, _ = _get_chart_candles("XAGUSD", "XAGUSD", "M15")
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
    try:
        d1_c, _, _ = _get_chart_candles(mt5_sym, disp_sym, "H1")
        if not d1_c or len(d1_c) < 30:
            return False, ""
        prev_day = d1_c[-30:-6]
        pdh = max(c["high"] for c in prev_day)
        pdl = min(c["low"] for c in prev_day)
        if side == "SELL" and abs(price - pdh) <= tol:
            return True, f"Near PDH Liquidity (${pdh:,.2f})"
        if side == "BUY" and abs(price - pdl) <= tol:
            return True, f"Near PDL Liquidity (${pdl:,.2f})"
    except Exception:
        pass
    return False, ""


def _check_round_number(price, step=10.0, tol=1.50):
    if not price:
        return False, ""
    nearest = round(float(price) / step) * step
    if abs(float(price) - nearest) <= tol:
        return True, f"Round Level (${nearest:,.0f})"
    return False, ""


def _check_breaker_block(m15_c, side, price, atr):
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

    if h1_ema9 > h1_ema21 and h1_adx >= 18:
        side = "BUY"
        h1_lbl = "H1 Bullish"
    elif h1_ema9 < h1_ema21 and h1_adx >= 18:
        side = "SELL"
        h1_lbl = "H1 Bearish"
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
    sc_warns = _check_spread_and_chop(disp_sym, h1_adx, atr, kz["is_dead"])

    if dxy_ok and dxy_note:
        score += 1
        reasons.append("DXY Aligned")
    if fvg_px:
        score += 1
        reasons.append(fvg_lbl or "FVG/OB")
    if kz["is_killzone"]:
        score += 1
        reasons.append(kz["session"])
    if kz["asia_sweep"]:
        score += 1
        reasons.append("Asia Sweep")

    mss_ok, mss_lbl = _check_mss_and_sweep(m15_c, side)
    if mss_ok:
        score += 1
        reasons.append(mss_lbl)

    pd_ok, pd_lbl, _ = _check_premium_discount(sw_low, sw_high, spot, side)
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

    pd_liq_ok, pd_liq_lbl = _check_pdh_pdl(disp_sym, disp_sym, spot, side)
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

    if kz["is_dead"] or news_blocked or score < 6:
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
    out = {
        "ok": True,
        "symbol": disp_sym,
        "decimals": dec,
        "side": side,
        "order_type": "A+ STRONG LIMIT",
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
    return apply_smc_ict_to_signal(out, m15_c, symbol=disp_sym, digits=dec)


_LIMIT_PRICE_LOCK = {}
_LIMIT_LOCK_SECONDS = 900.0


def _is_limit_hit_sl_or_tp(cached_data, cur_price):
    if cur_price is None or not isinstance(cached_data, dict):
        return False
    side = str(cached_data.get("side") or "").upper()
    sl = cached_data.get("sl")
    tp2 = cached_data.get("tp2")
    if sl is None or tp2 is None:
        return False
    px = float(cur_price)
    if "BUY" in side:
        return px <= float(sl) or px >= float(tp2)
    if "SELL" in side:
        return px >= float(sl) or px <= float(tp2)
    return False


def _lock_limit_only(res, symbol, tf_label):
    if not isinstance(res, dict) or not res.get("ok"):
        return res
    side = str(res.get("side") or "").upper()
    if "LIMIT" not in side:
        return res

    key = (str(res.get("symbol") or symbol).upper(), str(tf_label).upper(), side)
    now_t = time.time()
    cached = _LIMIT_PRICE_LOCK.get(key)
    if cached and (now_t - cached["ts"]) < _LIMIT_LOCK_SECONDS:
        cur_px = None
        try:
            tk = mt5.symbol_info_tick(symbol)
            if tk and tk.bid and tk.ask:
                cur_px = (float(tk.bid) + float(tk.ask)) / 2.0
        except Exception:
            pass
        if not _is_limit_hit_sl_or_tp(cached["data"], cur_px):
            return dict(cached["data"])

    _LIMIT_PRICE_LOCK[key] = {"ts": now_t, "data": dict(res)}
    return res


def ksnr_limit_structure_check(payload: dict) -> dict:
    """Strict KSNR LIMIT check with zone, conflict, and low-vol flags."""
    data = payload or {}
    side = str(data.get("side") or "WAIT").upper()
    if side not in ("BUY", "SELL"):
        return {
            "ksnr_limit_ok": False,
            "ksnr_limit_reason": "WAIT",
            "ksnr_limit_score": 0,
            "zone_status": "NO_SIDE",
            "has_conflict": False,
            "low_vol": False,
        }

    bos = data.get("bos_aligned")
    idm = data.get("idm_swept")
    imb = data.get("imb_overlap")
    zone = data.get("in_zone")

    fields = (bos, idm, imb, zone)
    if all(v is None for v in fields):
        return {
            "ksnr_limit_ok": False,
            "ksnr_limit_reason": "UNVERIFIED_HOLD",
            "ksnr_limit_score": None,
            "zone_status": "MISSING_STRUCTURE",
            "has_conflict": bool(data.get("has_conflict")),
            "low_vol": False,
        }

    score = 0
    for val, pts in ((bos, 30), (idm, 25), (imb, 20), (zone, 25)):
        if val is True:
            score += pts

    # ???????????? live ??? entry_low / entry_high ?????
    zone_status = "UNKNOWN"
    zone_penalty = 0
    try:
        spot = data.get("price")
        if spot is None and isinstance(data.get("entry"), dict):
            spot = data["entry"].get("spot")
        entry_low = data.get("entry_low")
        entry_high = data.get("entry_high")
        if entry_low is None and isinstance(data.get("entry"), dict):
            entry_low = data["entry"].get("low")
        if entry_high is None and isinstance(data.get("entry"), dict):
            entry_high = data["entry"].get("high")

        if spot is not None and entry_low is not None and entry_high is not None:
            spot_f, lo_f, hi_f = float(spot), float(entry_low), float(entry_high)
            if lo_f <= spot_f <= hi_f:
                zone_status = "IN_ZONE"
            elif side == "BUY" and spot_f < lo_f:
                zone_status = "BELOW_LIMIT"
                zone_penalty = 10
            elif side == "SELL" and spot_f > hi_f:
                zone_status = "ABOVE_LIMIT"
                zone_penalty = 10
            else:
                zone_status = "PAST_ZONE"
                zone_penalty = 15
    except Exception:
        zone_status = "PARSE_ERR"

    # ??????? conflict (??? CHOCH/LIT ????????)
    has_conflict = bool(data.get("has_conflict"))
    smc_ict = data.get("smc_ict") if isinstance(data.get("smc_ict"), dict) else {}
    choch = str(smc_ict.get("choch") or data.get("choch") or "").upper()
    if side == "BUY" and "BEAR" in choch:
        has_conflict = True
    if side == "SELL" and "BULL" in choch:
        has_conflict = True

    # ??????? low volume (< 0.50x)
    vol_ratio = data.get("vol_ratio")
    if vol_ratio is None and isinstance(data.get("unified_limit_plan"), dict):
        vol_ratio = data["unified_limit_plan"].get("vol_ratio")
    low_vol = False
    try:
        if vol_ratio is not None and float(vol_ratio) < 0.50:
            low_vol = True
    except Exception:
        low_vol = False

    penalty = zone_penalty + (15 if has_conflict else 0) + (10 if low_vol else 0)
    adj_score = max(0, score - penalty)
    ok = (adj_score >= 50) and (zone_status != "PAST_ZONE") and (not has_conflict)

    if has_conflict:
        reason = "CONFLICT_HOLD"
    elif zone_status == "PAST_ZONE":
        reason = "ZONE_MISMATCH"
    elif low_vol and not ok:
        reason = "LOW_VOL_HOLD"
    else:
        reason = "OK" if ok else "WEAK_ZONE"

    return {
        "ksnr_limit_ok": ok,
        "ksnr_limit_reason": reason,
        "ksnr_limit_score": adj_score,
        "zone_status": zone_status,
        "has_conflict": has_conflict,
        "low_vol": low_vol,
    }

def _ksnr_attach_limit_check_resp(resp):
    try:
        from flask import request
        import json as _json
        if "/api/ksnr_signal" in (request.path or ""):
            raw = resp.get_data(as_text=True)
            data = _json.loads(raw)
            if isinstance(data, dict):
                chk = ksnr_limit_structure_check(data) if "ksnr_limit_structure_check" in globals() else {"ksnr_limit_ok": None, "ksnr_limit_reason": "HELPER_MISSING", "ksnr_limit_score": None}
                data["ksnr_limit_check"] = chk
                resp.set_data(_json.dumps(data, ensure_ascii=False))
                resp.mimetype = "application/json"
    except Exception as e:
        resp.headers["X-Ksnr-Limit-Err"] = str(e)[:120]
    return resp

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
        res = _compute_ksnr(sym, tf_label=tf, mode=mode, strategy=strategy, strong_only=strong_only)
        res = _lock_limit_only(res, sym, tf)
        if '_finalize_ksnr_limit_quality' in globals():
            res = _finalize_ksnr_limit_quality(res)
        if isinstance(res, dict) and "ksnr_limit_structure_check" in globals(): res.setdefault("ksnr_limit_check", ksnr_limit_structure_check(res))
        return jsonify(_apply_pro_ksnr_guard(res, sym, tf))

    _ac_pro_limit_lock = {}

    def _lock_analyze_charts_limit(res, mt5_sym, disp_sym, tf_label):
        if not isinstance(res, dict) or not res.get("ok"):
            return res
        key = (str(disp_sym).upper(), str(tf_label).upper())
        now_t = time.time()
        cached = _ac_pro_limit_lock.get(key)
        spot_now = res.get("spot")

        if cached and (now_t - cached["ts"]) < _LIMIT_LOCK_SECONDS:
            c_data = cached["data"]
            c_side = str(c_data.get("side") or "").upper()
            c_sl = c_data.get("sl")
            c_tp1 = c_data.get("tp1")
            invalidated = False
            if spot_now is not None and c_sl is not None and c_tp1 is not None:
                px = float(spot_now)
                if c_side == "BUY" and (px <= float(c_sl) or px >= float(c_tp1)):
                    invalidated = True
                elif c_side == "SELL" and (px >= float(c_sl) or px <= float(c_tp1)):
                    invalidated = True
            if not invalidated:
                locked_out = dict(c_data)
                if spot_now is not None:
                    locked_out["spot"] = spot_now
                return locked_out
            _ac_pro_limit_lock.pop(key, None)

        if str(res.get("side") or "").upper() in ("BUY", "SELL") and res.get("entry_low") is not None and res.get("sl") is not None:
            _ac_pro_limit_lock[key] = {"ts": now_t, "data": dict(res)}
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
        res = _lock_analyze_charts_limit(res, mt5_sym, disp_sym, tf)
        if isinstance(res, dict) and "ksnr_limit_structure_check" in globals(): res.setdefault("ksnr_limit_check", ksnr_limit_structure_check(res))
        return jsonify(_apply_pro_ksnr_guard(res, mt5_sym, tf))

    _sig_4ai_cache = {}
    _ca_pro_cache = {}

    @bp.route("/api/chart_analyzer_pro")
    def api_chart_analyzer_pro():
        sym = _normalize_disp_sym(request.args.get("symbol") or "XAUUSD")
        now_t = time.time()
        cached = _ca_pro_cache.get(sym)
        if cached and (now_t - cached.get("_ts", 0)) < 900.0:
            cur_px = None
            try:
                _, cur_px, _ = _get_chart_candles(sym, sym, "M1")
            except Exception:
                pass
            if not _is_limit_hit_sl_or_tp(cached["data"], cur_px):
                return jsonify(cached["data"])
        res = _build_chart_analyzer_limit(sym)
        if res.get("ok"):
            _ca_pro_cache[sym] = {"_ts": now_t, "data": res}
        if isinstance(res, dict) and "ksnr_limit_structure_check" in globals(): res.setdefault("ksnr_limit_check", ksnr_limit_structure_check(res))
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

    # === ADD-ONLY HOOK: Normalize XAUUSD R:R + SMC/ICT + QM + POI MSNR + ISC 1.0 + H4/H1 + Risk Mgmt + V3.0 ULTRA + Spot/Vol/RSI guard ===
    @bp.after_request
    def _ksnr_after_request_rr_guard(response):
        try:
            path = request.path or ""
            if not path.endswith(("/api/ksnr_signal", "/api/analyze_charts_pro", "/api/chart_analyzer_pro")):
                return response
            if not response.is_json:
                return response
            payload = response.get_json(silent=True)
            if not isinstance(payload, dict):
                return response
            profile = "limit" if path.endswith("/api/chart_analyzer_pro") else "terminal"
            fixed = normalize_xau_signal_rr(payload, profile=profile)
            fixed = apply_ksnr_spot_and_vol_rsi_guard(fixed)
            candles = None
            if isinstance(fixed, dict) and fixed.get("ok"):
                sym_disp = _normalize_disp_sym(fixed.get("symbol") or request.args.get("symbol") or "XAUUSD")
                tf_req = (request.args.get("tf") or fixed.get("timeframe") or "M15").upper()
                candles, _, _ = _get_chart_candles(sym_disp, sym_disp, tf_req)
                if candles and "smc_ict" not in fixed:
                    fixed = apply_smc_ict_to_signal(fixed, candles, symbol=sym_disp, digits=int(fixed.get("decimals") or 2))
                if candles and "qm_context" not in fixed:
                    fixed = apply_qm_to_signal(fixed, candles, digits=int(fixed.get("decimals") or 2))
                if candles and "poi_msnr_context" not in fixed:
                    fixed = apply_poi_msnr_to_signal(fixed, candles, digits=int(fixed.get("decimals") or 2))
                if candles and "isc_lit_qt_context" not in fixed:
                    fixed = apply_isc_lit_qt_to_signal(fixed, candles, digits=int(fixed.get("decimals") or 2))
                if "isc_1_0_summary" not in fixed:
                    fixed = apply_isc_1_0_to_signal(fixed)
                mt5_sym, disp_sym = _resolve_symbol_for_chart(sym_disp, state, lock, broker_symbols)
                if "mtf_context" not in fixed:
                    fixed = apply_h4_h1_context(fixed, mt5_sym, disp_sym)
                if "risk_management" not in fixed:
                    fixed = apply_risk_management_rules(fixed)
                if "_mtf_matrix_live" not in fixed:
                    fixed["_mtf_matrix_live"] = _compute_mtf_matrix(
                        mt5_sym, disp_sym, side=fixed.get("side"), h1_context=fixed.get("mtf_context")
                    )
                if "v3_ultra_spec" not in fixed:
                    fixed = apply_v3_ultra_spec_metadata(fixed, candles=candles)
                fixed.pop("_mtf_matrix_live", None)
            if fixed is not payload:
                response.set_data(json.dumps(fixed, ensure_ascii=False))
        except Exception as exc:
            logger.warning("ksnr after_request guard skipped: %s", exc)
        return response

    bp.after_request(_ksnr_attach_limit_check_resp)
    return bp


# === ADD-ONLY SMC + ICT + PRICE ACTION CONFLUENCE ENGINE ===
def _swings(highs, lows, window=2):
    swing_highs, swing_lows = [], []
    n = min(len(highs), len(lows))
    if n < (window * 2 + 1):
        return {"highs": swing_highs, "lows": swing_lows}
    for i in range(window, n - window):
        h, l = float(highs[i]), float(lows[i])
        if all(h >= float(highs[j]) for j in range(i - window, i + window + 1)):
            swing_highs.append((i, h))
        if all(l <= float(lows[j]) for j in range(i - window, i + window + 1)):
            swing_lows.append((i, l))
    return {"highs": swing_highs, "lows": swing_lows}


def detect_smc_ict_confluence(candles, entry_price=None, side_hint=None, digits=2):
    if not candles or len(candles) < 12:
        return {
            "score": 0,
            "bias": "NEUTRAL",
            "structure": "INSUFFICIENT_DATA",
            "fresh_ob": None,
            "fvg": None,
            "liquidity_sweep": False,
            "sweep_side": None,
            "eq_50": None,
            "zone_tag": "UNKNOWN",
            "limit_suggestion": None,
        }

    opens = [float(c["open"]) for c in candles]
    highs = [float(c["high"]) for c in candles]
    lows = [float(c["low"]) for c in candles]
    closes = [float(c["close"]) for c in candles]

    sw = _swings(highs, lows, window=2)
    last_close, last_high, last_low = closes[-1], highs[-1], lows[-1]

    structure, bias = "RANGE", "NEUTRAL"
    if len(sw["highs"]) >= 2 and len(sw["lows"]) >= 2:
        prev_sh, curr_sh = sw["highs"][-2][1], sw["highs"][-1][1]
        prev_sl, curr_sl = sw["lows"][-2][1], sw["lows"][-1][1]
        if last_close > curr_sh and curr_sl >= prev_sl:
            structure, bias = "BOS_BULL", "BULLISH"
        elif last_close < curr_sl and curr_sh <= prev_sh:
            structure, bias = "BOS_BEAR", "BEARISH"
        elif curr_sh < prev_sh and last_close > curr_sh:
            structure, bias = "CHOCH_BULL", "BULLISH"
        elif curr_sl > prev_sl and last_close < curr_sl:
            structure, bias = "CHOCH_BEAR", "BEARISH"

    fresh_ob = None
    for i in range(len(candles) - 3, 1, -1):
        move_up = (closes[i + 1] - opens[i + 1]) > 0 and (highs[i + 1] > highs[i])
        move_down = (closes[i + 1] - opens[i + 1]) < 0 and (lows[i + 1] < lows[i])
        if closes[i] < opens[i] and move_up:
            ob_low, ob_high = lows[i], highs[i]
            if not any(lows[j] <= ob_high and highs[j] >= ob_low for j in range(i + 2, len(candles))):
                fresh_ob = {"type": "BULLISH_OB", "low": round(ob_low, digits), "high": round(ob_high, digits), "index": i}
                break
        if closes[i] > opens[i] and move_down:
            ob_low, ob_high = lows[i], highs[i]
            if not any(lows[j] <= ob_high and highs[j] >= ob_low for j in range(i + 2, len(candles))):
                fresh_ob = {"type": "BEARISH_OB", "low": round(ob_low, digits), "high": round(ob_high, digits), "index": i}
                break

    fvg = None
    for i in range(len(candles) - 2, 0, -1):
        if highs[i - 1] < lows[i + 1]:
            gap_low, gap_high = highs[i - 1], lows[i + 1]
            if not any(lows[j] <= gap_low for j in range(i + 2, len(candles))):
                fvg = {"type": "BULLISH_FVG", "low": round(gap_low, digits), "high": round(gap_high, digits), "index": i}
                break
        if lows[i - 1] > highs[i + 1]:
            gap_low, gap_high = highs[i + 1], lows[i - 1]
            if not any(highs[j] >= gap_high for j in range(i + 2, len(candles))):
                fvg = {"type": "BEARISH_FVG", "low": round(gap_low, digits), "high": round(gap_high, digits), "index": i}
                break

    liquidity_sweep, sweep_side = False, None
    if sw["lows"] and last_low < sw["lows"][-1][1] and min(opens[-1], closes[-1]) > sw["lows"][-1][1]:
        liquidity_sweep, sweep_side = True, "BUY_SWEEP"
    elif sw["highs"] and last_high > sw["highs"][-1][1] and max(opens[-1], closes[-1]) < sw["highs"][-1][1]:
        liquidity_sweep, sweep_side = True, "SELL_SWEEP"

    range_low = min(lows[-30:]) if len(lows) >= 30 else min(lows)
    range_high = max(highs[-30:]) if len(highs) >= 30 else max(highs)
    eq_50 = (range_low + range_high) / 2.0
    ref_px = float(entry_price) if (entry_price is not None and float(entry_price) > 0) else last_close
    zone_tag = "DISCOUNT" if ref_px < eq_50 else ("PREMIUM" if ref_px > eq_50 else "EQUILIBRIUM")

    target_side = str(side_hint or "").upper() or ("BUY" if bias == "BULLISH" else "SELL" if bias == "BEARISH" else "")
    score = 0
    if structure != "RANGE":
        score += 1
    if fresh_ob and ((target_side == "BUY" and fresh_ob["type"] == "BULLISH_OB") or (target_side == "SELL" and fresh_ob["type"] == "BEARISH_OB") or not target_side):
        score += 1
    if fvg and ((target_side == "BUY" and fvg["type"] == "BULLISH_FVG") or (target_side == "SELL" and fvg["type"] == "BEARISH_FVG") or not target_side):
        score += 1
    if liquidity_sweep:
        score += 1
    if (target_side == "BUY" and zone_tag == "DISCOUNT") or (target_side == "SELL" and zone_tag == "PREMIUM"):
        score += 1

    limit_suggestion = None
    if fresh_ob and target_side in ("BUY", "SELL"):
        ob_mid = (float(fresh_ob["low"]) + float(fresh_ob["high"])) / 2.0
        if target_side == "BUY" and zone_tag == "DISCOUNT":
            limit_suggestion = {"order_type": "BUY_LIMIT", "entry": round(ob_mid, digits), "sl": round(float(fresh_ob["low"]), digits), "eq_50": round(eq_50, digits)}
        elif target_side == "SELL" and zone_tag == "PREMIUM":
            limit_suggestion = {"order_type": "SELL_LIMIT", "entry": round(ob_mid, digits), "sl": round(float(fresh_ob["high"]), digits), "eq_50": round(eq_50, digits)}

    return {
        "score": score,
        "bias": bias,
        "structure": structure,
        "fresh_ob": fresh_ob,
        "fvg": fvg,
        "liquidity_sweep": liquidity_sweep,
        "sweep_side": sweep_side,
        "eq_50": round(eq_50, digits),
        "zone_tag": zone_tag,
        "limit_suggestion": limit_suggestion,
    }


def apply_smc_ict_to_signal(signal_dict, candles, symbol="XAUUSD", digits=2):
    out = dict(signal_dict or {})
    side = str(out.get("side") or "").upper()
    ref_px = out.get("entry") if out.get("entry") is not None else (out.get("price") if out.get("price") is not None else out.get("spot"))
    smc = detect_smc_ict_confluence(candles, entry_price=ref_px, side_hint=side, digits=digits)
    out["smc_ict"] = smc
    out["confluence_score"] = smc["score"]
    notes = out.get("notes")
    if isinstance(notes, list):
        tag = f"🧭 SMC/ICT {smc['score']}/5 ({smc['structure']}, {smc['zone_tag']}, sweep={smc['liquidity_sweep']})"
        if tag not in notes:
            out["notes"] = list(notes) + [tag]
    return out


# === ADD-ONLY PATCH: Quasimodo (QM) Pattern Detector (Non-Blocking Metadata) ===
def detect_qm_pattern(candles, side_hint="", digits=2):
    out = {
        "detected": False,
        "pattern": "NONE",
        "bias": "NEUTRAL",
        "left_shoulder": None,
        "head": None,
        "neckline_or_mpl": None,
        "zone_low": None,
        "zone_high": None,
        "aligned_with_side": None,
    }
    if not candles or len(candles) < 18:
        return out

    highs = [float(c["high"]) for c in candles]
    lows = [float(c["low"]) for c in candles]
    closes = [float(c["close"]) for c in candles]
    sw = _swings(highs, lows, window=2)
    sh = sw.get("highs") or []
    sl = sw.get("lows") or []

    if len(sl) >= 2 and len(sh) >= 2:
        ls_idx, ls_px = sl[-2]
        hd_idx, hd_px = sl[-1]
        prev_hi_px = sh[-2][1]
        curr_hi_px = sh[-1][1]
        if hd_idx > ls_idx and hd_px < ls_px and curr_hi_px > prev_hi_px and closes[-1] > hd_px:
            pad = max((curr_hi_px - hd_px) * 0.04, 10 ** (-digits) * 20)
            out.update({
                "detected": True,
                "pattern": "BULLISH_QM",
                "bias": "BULLISH",
                "left_shoulder": round(ls_px, digits),
                "head": round(hd_px, digits),
                "neckline_or_mpl": round(prev_hi_px, digits),
                "zone_low": round(ls_px - pad, digits),
                "zone_high": round(ls_px + pad, digits),
            })

    if not out["detected"] and len(sh) >= 2 and len(sl) >= 2:
        ls_idx, ls_px = sh[-2]
        hd_idx, hd_px = sh[-1]
        prev_lo_px = sl[-2][1]
        curr_lo_px = sl[-1][1]
        if hd_idx > ls_idx and hd_px > ls_px and curr_lo_px < prev_lo_px and closes[-1] < hd_px:
            pad = max((hd_px - curr_lo_px) * 0.04, 10 ** (-digits) * 20)
            out.update({
                "detected": True,
                "pattern": "BEARISH_QM",
                "bias": "BEARISH",
                "left_shoulder": round(ls_px, digits),
                "head": round(hd_px, digits),
                "neckline_or_mpl": round(prev_lo_px, digits),
                "zone_low": round(ls_px - pad, digits),
                "zone_high": round(ls_px + pad, digits),
            })

    side_u = str(side_hint or "").upper()
    if out["detected"] and side_u in ("BUY", "SELL"):
        want = "BULLISH" if side_u == "BUY" else "BEARISH"
        out["aligned_with_side"] = (out["bias"] == want)
    return out


def apply_qm_to_signal(payload, candles, digits=2):
    if not isinstance(payload, dict) or not payload.get("ok"):
        return payload
    out = dict(payload)
    side_u = str(out.get("side") or "").upper()
    qm = detect_qm_pattern(candles, side_hint=side_u, digits=digits)
    out["qm_context"] = qm
    notes = out.get("notes")
    if isinstance(notes, list) and qm.get("detected"):
        tag = f"📐 QM: {qm['pattern']} (LS={qm['left_shoulder']}, aligned={qm['aligned_with_side']})"
        if tag not in notes:
            out["notes"] = list(notes) + [tag]
    return out


# === ADD-ONLY PATCH: POI MSNR Detector (1. CLASSIC V, 2. CLASSIC A, 3. OCL, 4. OCL BREAK, 5. QM) ===
def detect_poi_msnr_patterns(candles, side_hint="", digits=2):
    out = {
        "classic_v": {"detected": False, "bias": "BULLISH", "apex_price": None, "neckline": None, "recovery_pct": None},
        "classic_a": {"detected": False, "bias": "BEARISH", "apex_price": None, "neckline": None, "drop_pct": None},
        "ocl": {"detected": False, "type": "NONE", "bias": "NEUTRAL", "level": None},
        "ocl_break": {"detected": False, "type": "NONE", "bias": "NEUTRAL", "broken_level": None},
        "qm": detect_qm_pattern(candles, side_hint=side_hint, digits=digits),
        "active_patterns": [],
        "aligned_with_side": None,
    }
    if not candles or len(candles) < 16:
        return out

    bars = candles[-20:]
    opens = [float(c["open"]) for c in bars]
    highs = [float(c["high"]) for c in bars]
    lows = [float(c["low"]) for c in bars]
    closes = [float(c["close"]) for c in bars]
    last_close = closes[-1]
    atr = max(_calc_atr_simple(bars, 14), 1e-6)

    # 1. CLASSIC V (V-Bottom Bullish Reversal)
    v_bars = bars[-16:]
    v_highs = [float(c["high"]) for c in v_bars]
    v_lows = [float(c["low"]) for c in v_bars]
    min_idx = min(range(3, len(v_bars) - 2), key=lambda i: v_lows[i])
    left_hi = max(v_highs[:min_idx]) if min_idx > 0 else v_highs[0]
    right_hi = max(v_highs[min_idx + 1:])
    apex_lo = v_lows[min_idx]
    drop_span = left_hi - apex_lo
    if drop_span > atr * 1.2:
        rec_ratio = (last_close - apex_lo) / drop_span
        if rec_ratio >= 0.72 and right_hi >= (apex_lo + drop_span * 0.68):
            out["classic_v"] = {
                "detected": True,
                "bias": "BULLISH",
                "apex_price": round(apex_lo, digits),
                "neckline": round(left_hi, digits),
                "recovery_pct": round(rec_ratio * 100.0, 1),
            }
            out["active_patterns"].append("CLASSIC_V")

    # 2. CLASSIC A (A-Top / Inverted-V Bearish Reversal)
    max_idx = max(range(3, len(v_bars) - 2), key=lambda i: v_highs[i])
    left_lo = min(v_lows[:max_idx]) if max_idx > 0 else v_lows[0]
    right_lo = min(v_lows[max_idx + 1:])
    apex_hi = v_highs[max_idx]
    spike_span = apex_hi - left_lo
    if spike_span > atr * 1.2:
        drop_ratio = (apex_hi - last_close) / spike_span
        if drop_ratio >= 0.72 and right_lo <= (apex_hi - spike_span * 0.68):
            out["classic_a"] = {
                "detected": True,
                "bias": "BEARISH",
                "apex_price": round(apex_hi, digits),
                "neckline": round(left_lo, digits),
                "drop_pct": round(drop_ratio * 100.0, 1),
            }
            out["active_patterns"].append("CLASSIC_A")

    # 3. OCL (Open-Close Line: key body open/close shelf from recent opposite candles)
    ocl_res_level = None
    ocl_sup_level = None
    tol = max(atr * 0.28, 10 ** (-digits) * 10)
    for i in range(len(bars) - 3, 2, -1):
        if ocl_res_level is None and closes[i - 1] > opens[i - 1] and closes[i] < opens[i]:
            lvl = (closes[i - 1] + opens[i]) / 2.0
            ocl_res_level = lvl
        if ocl_sup_level is None and closes[i - 1] < opens[i - 1] and closes[i] > opens[i]:
            lvl = (closes[i - 1] + opens[i]) / 2.0
            ocl_sup_level = lvl
        if ocl_res_level is not None and ocl_sup_level is not None:
            break

    if ocl_sup_level is not None and abs(last_close - ocl_sup_level) <= tol:
        out["ocl"] = {"detected": True, "type": "BULLISH_OCL_RETEST", "bias": "BULLISH", "level": round(ocl_sup_level, digits)}
        out["active_patterns"].append("OCL")
    elif ocl_res_level is not None and abs(last_close - ocl_res_level) <= tol:
        out["ocl"] = {"detected": True, "type": "BEARISH_OCL_RETEST", "bias": "BEARISH", "level": round(ocl_res_level, digits)}
        out["active_patterns"].append("OCL")

    # 4. OCL BREAK (Decisive close crossing prior OCL boundary)
    prev_close = closes[-2]
    if ocl_res_level is not None and prev_close <= ocl_res_level and last_close > ocl_res_level:
        out["ocl_break"] = {"detected": True, "type": "BULLISH_OCL_BREAK", "bias": "BULLISH", "broken_level": round(ocl_res_level, digits)}
        out["active_patterns"].append("OCL_BREAK")
    elif ocl_sup_level is not None and prev_close >= ocl_sup_level and last_close < ocl_sup_level:
        out["ocl_break"] = {"detected": True, "type": "BEARISH_OCL_BREAK", "bias": "BEARISH", "broken_level": round(ocl_sup_level, digits)}
        out["active_patterns"].append("OCL_BREAK")

    # 5. QM (reuses existing detector)
    if out["qm"].get("detected"):
        out["active_patterns"].append("QM")

    side_u = str(side_hint or "").upper()
    if side_u in ("BUY", "SELL"):
        want = "BULLISH" if side_u == "BUY" else "BEARISH"
        biases = []
        if out["classic_v"]["detected"]:
            biases.append(out["classic_v"]["bias"])
        if out["classic_a"]["detected"]:
            biases.append(out["classic_a"]["bias"])
        if out["ocl"]["detected"]:
            biases.append(out["ocl"]["bias"])
        if out["ocl_break"]["detected"]:
            biases.append(out["ocl_break"]["bias"])
        if out["qm"].get("detected"):
            biases.append(out["qm"].get("bias"))
        if biases:
            out["aligned_with_side"] = (want in biases)

    return out


def apply_poi_msnr_to_signal(payload, candles, digits=2):
    if not isinstance(payload, dict) or not payload.get("ok"):
        return payload
    out = dict(payload)
    side_u = str(out.get("side") or "").upper()
    poi = detect_poi_msnr_patterns(candles, side_hint=side_u, digits=digits)
    out["poi_msnr_context"] = poi
    notes = out.get("notes")
    if isinstance(notes, list) and poi.get("active_patterns"):
        tag = f"📌 POI MSNR: {', '.join(poi['active_patterns'])} (aligned={poi['aligned_with_side']})"
        if tag not in notes:
            out["notes"] = list(notes) + [tag]
    return out


# === ADD-ONLY PATCH: ISC 1.0 - LIT (Liquidity Inducements) & QT (Quarterly Theory) ===
def detect_lit_inducement(candles, side_hint="", digits=2):
    out = {
        "detected": False,
        "type": "NONE",
        "bias": "NEUTRAL",
        "inducement_level": None,
        "swept": False,
        "aligned_with_side": None,
    }
    if not candles or len(candles) < 15:
        return out

    bars = candles[-18:]
    highs = [float(c["high"]) for c in bars]
    lows = [float(c["low"]) for c in bars]
    closes = [float(c["close"]) for c in bars]

    prior_h = highs[:-3]
    prior_l = lows[:-3]
    idm_high = max(prior_h[-6:])
    idm_low = min(prior_l[-6:])

    rec_high = max(highs[-3:])
    rec_low = min(lows[-3:])
    last_close = closes[-1]

    if rec_low < idm_low and last_close > idm_low:
        out.update({
            "detected": True,
            "type": "BULLISH_IDM_SWEEP",
            "bias": "BULLISH",
            "inducement_level": round(idm_low, digits),
            "swept": True,
        })
    elif rec_high > idm_high and last_close < idm_high:
        out.update({
            "detected": True,
            "type": "BEARISH_IDM_SWEEP",
            "bias": "BEARISH",
            "inducement_level": round(idm_high, digits),
            "swept": True,
        })

    side_u = str(side_hint or "").upper()
    if out["detected"] and side_u in ("BUY", "SELL"):
        want = "BULLISH" if side_u == "BUY" else "BEARISH"
        out["aligned_with_side"] = (out["bias"] == want)
    return out


def detect_qt_cycle(now_utc=None):
    if now_utc is None:
        now_utc = datetime.datetime.now(datetime.timezone.utc)
    ny_time = now_utc - datetime.timedelta(hours=5)
    total_mins = ny_time.hour * 60 + ny_time.minute

    block_idx = total_mins // 360
    q_in_block_min = total_mins % 360
    sub_q = (q_in_block_min // 90) + 1

    labels = {
        1: "Q1_ACCUMULATION",
        2: "Q2_MANIPULATION",
        3: "Q3_DISTRIBUTION",
        4: "Q4_CONTINUATION_OR_REVERSAL",
    }
    session_names = {
        0: "NY_AM_ASIA_TRANSITION",
        1: "LONDON_TO_NY_OPEN",
        2: "NY_PM",
        3: "ASIA",
    }
    return {
        "session_block": session_names.get(block_idx, "UNKNOWN"),
        "quarter": f"Q{sub_q}",
        "phase": labels.get(sub_q, "UNKNOWN"),
        "ny_time": ny_time.strftime("%H:%M EST"),
    }


def apply_isc_lit_qt_to_signal(payload, candles, digits=2):
    if not isinstance(payload, dict) or not payload.get("ok"):
        return payload
    out = dict(payload)
    side_u = str(out.get("side") or "").upper()
    lit = detect_lit_inducement(candles, side_hint=side_u, digits=digits)
    qt = detect_qt_cycle()

    out["isc_lit_qt_context"] = {
        "lit": lit,
        "qt": qt,
    }
    notes = out.get("notes")
    if isinstance(notes, list):
        if lit.get("detected"):
            tag_lit = f"🧲 LIT: {lit['type']} (level={lit['inducement_level']}, aligned={lit['aligned_with_side']})"
            if tag_lit not in notes:
                notes = list(notes) + [tag_lit]
        tag_qt = f"⏱️ QT: {qt['quarter']} {qt['phase']} ({qt['ny_time']})"
        if tag_qt not in notes:
            notes = list(notes) + [tag_qt]
        out["notes"] = notes
    return out


# === ADD-ONLY PATCH: ISC 1.0 Unified Checklist Summary (Non-Blocking Metadata) ===
def build_isc_1_0_summary(payload):
    if not isinstance(payload, dict):
        return {}
    side = str(payload.get("side") or "WAIT").upper()
    want_bias = "BULLISH" if "BUY" in side else ("BEARISH" if "SELL" in side else None)

    poi = payload.get("poi_msnr_context") if isinstance(payload.get("poi_msnr_context"), dict) else {}
    smc = payload.get("smc_ict") if isinstance(payload.get("smc_ict"), dict) else {}
    lit_qt = payload.get("isc_lit_qt_context") if isinstance(payload.get("isc_lit_qt_context"), dict) else {}
    lit = lit_qt.get("lit") if isinstance(lit_qt.get("lit"), dict) else {}
    qt = lit_qt.get("qt") if isinstance(lit_qt.get("qt"), dict) else {}

    notes_txt = " ".join(str(x) for x in (payload.get("notes") or []))
    why_txt = " ".join(str(x) for x in (payload.get("why_lines") or []))
    combined = f"{notes_txt} {why_txt}"

    msnr_ok = bool(poi.get("active_patterns"))
    smc_ok = int(smc.get("score") or 0) >= 2 or str(smc.get("structure") or "") not in ("", "RANGE", "INSUFFICIENT_DATA")
    lit_ok = bool(lit.get("detected"))
    killzone_ok = ("Killzone" in combined) and ("Dead Rollover" not in combined)
    smt_ok = ("SMT Divergence" in combined) or (bool(qt.get("quarter")) and (want_bias is None or poi.get("aligned_with_side") is not False))

    pillars = {
        "msnr_entry": msnr_ok,
        "smc_structure": smc_ok,
        "lit_inducement": lit_ok,
        "ict_killzone": killzone_ok,
        "qt_smt_confirmation": smt_ok,
    }
    passed = sum(1 for v in pillars.values() if v)
    grade = "A_PLUS" if passed >= 4 else ("MODERATE" if passed >= 2 else "WAIT_CONFIRMATION")

    return {
        "framework": "ISC 1.0",
        "pillars": pillars,
        "passed_count": passed,
        "total_pillars": 5,
        "grade": grade,
        "qt_quarter": qt.get("quarter"),
        "active_msnr": poi.get("active_patterns") or [],
    }


def apply_isc_1_0_to_signal(payload):
    if not isinstance(payload, dict) or not payload.get("ok"):
        return payload
    out = dict(payload)
    summary = build_isc_1_0_summary(out)
    out["isc_1_0_summary"] = summary
    notes = out.get("notes")
    if isinstance(notes, list):
        tag = f"📘 ISC 1.0: {summary.get('passed_count', 0)}/5 ({summary.get('grade', 'WAIT_CONFIRMATION')})"
        if tag not in notes:
            out["notes"] = list(notes) + [tag]
    return out


# === ADD-ONLY PATCH: H4 Trend + H1 Structure Filter (Non-Blocking Metadata) ===
def _evaluate_h4_h1_mtf_bias(mt5_sym, disp_sym, side_hint=""):
    out = {
        "h4_trend": "UNKNOWN",
        "h4_adx": None,
        "h1_structure": "UNKNOWN",
        "h1_bias": "NEUTRAL",
        "aligned_with_side": None,
        "mtf_summary": "H4/H1 unavailable",
    }
    try:
        h4_c, _, _ = _get_chart_candles(mt5_sym, disp_sym, "H4")
        if h4_c and len(h4_c) >= 55:
            h4_closes = [float(c["close"]) for c in h4_c]
            e20 = _ema_series(h4_closes, 20)[-1]
            e50 = _ema_series(h4_closes, 50)[-1]
            adx4 = _calc_adx_simple(h4_c, 14)
            out["h4_adx"] = adx4
            if adx4 >= 18 and h4_closes[-1] > e20 > e50:
                out["h4_trend"] = "BULLISH"
            elif adx4 >= 18 and h4_closes[-1] < e20 < e50:
                out["h4_trend"] = "BEARISH"
            else:
                out["h4_trend"] = "RANGE"
    except Exception:
        pass

    try:
        h1_c, _, _ = _get_chart_candles(mt5_sym, disp_sym, "H1")
        if h1_c and len(h1_c) >= 12:
            smc_h1 = detect_smc_ict_confluence(h1_c, side_hint=side_hint, digits=_symbol_decimals(disp_sym))
            out["h1_structure"] = smc_h1.get("structure", "RANGE")
            out["h1_bias"] = smc_h1.get("bias", "NEUTRAL")
    except Exception:
        pass

    side_u = str(side_hint or "").upper()
    if side_u in ("BUY", "SELL"):
        want = "BULLISH" if side_u == "BUY" else "BEARISH"
        out["aligned_with_side"] = bool(out["h4_trend"] == want and out["h1_bias"] == want)
    elif out["h4_trend"] != "UNKNOWN" and out["h1_bias"] != "UNKNOWN":
        out["aligned_with_side"] = (out["h4_trend"] == out["h1_bias"])

    out["mtf_summary"] = (
        f"H4={out['h4_trend']}"
        + (f"(ADX {out['h4_adx']})" if out["h4_adx"] is not None else "")
        + f" | H1={out['h1_structure']}({out['h1_bias']})"
    )
    return out


def apply_h4_h1_context(payload, mt5_sym, disp_sym):
    if not isinstance(payload, dict) or not payload.get("ok"):
        return payload
    out = dict(payload)
    side_u = str(out.get("side") or "").upper()
    ctx = _evaluate_h4_h1_mtf_bias(mt5_sym, disp_sym, side_hint=side_u)
    out["mtf_context"] = ctx
    notes = out.get("notes")
    if isinstance(notes, list):
        tag = f"🧱 MTF: {ctx['mtf_summary']} | aligned={ctx['aligned_with_side']}"
        if tag not in notes:
            out["notes"] = list(notes) + [tag]
    return out


# === ADD-ONLY PATCH: Risk Management Rules (Non-Blocking Metadata) ===
def apply_risk_management_rules(payload, risk_min_pct=0.5, risk_max_pct=1.0):
    if not isinstance(payload, dict) or not payload.get("ok"):
        return payload

    out = dict(payload)
    side = str(out.get("side") or "").upper()
    entry = out.get("entry") if out.get("entry") is not None else (out.get("price") if out.get("price") is not None else out.get("spot"))
    sl = out.get("sl")
    tp1 = out.get("tp1")

    mtf = out.get("mtf_context") or {}
    if isinstance(mtf, str):
        try:
            mtf = json.loads(mtf)
        except Exception:
            mtf = {}

    aligned = mtf.get("aligned_with_side")
    h1_struct = str(mtf.get("h1_structure") or "").upper()

    actual_rr = None
    try:
        if entry is not None and sl is not None and tp1 is not None:
            e, s, t = float(entry), float(sl), float(tp1)
            risk_dist = abs(e - s)
            reward_dist = abs(t - e)
            if risk_dist > 0:
                actual_rr = round(reward_dist / risk_dist, 2)
    except Exception:
        actual_rr = None

    wait_confirmation = False
    reason = ""
    if side in ("BUY", "SELL"):
        if aligned is False or h1_struct == "RANGE":
            wait_confirmation = True
            reason = ""
        elif actual_rr is not None and actual_rr < 2.0:
            wait_confirmation = True
            reason = f"RR បច្ចុប្បន្ន {actual_rr} ទាបជាងគោលដៅ 1:2 -> គួរប្រុងប្រយ័ត្ន"

    rules = [
        f"Risk / Order: {risk_min_pct}%–{risk_max_pct}% ក្នុងមួយ Order",
        "RR: 1:2 ឬ 1:3",
        "Zone & Limit: មិនដាក់ Limit Order ច្រើននៅតំបន់តែមួយ",
        "Discipline: មិនបន្ថែម Order ដើម្បីសងការខាត (no revenge/averaging down)",
        "Structure: លុប Pending Order ប្រសិនបើ Market Structure ប្រែប្រួល",
        "ចំណាំ: Limit Order អាចត្រូវបាន Fill ដោយគ្មានការបញ្ជាក់ថាតម្លៃនឹងបត់ត្រឡប់ទេ ដូច្នេះបើ Setup មិនច្បាស់ គួររង់ចាំ Confirmation។",
    ]

    out["risk_management"] = {
        "risk_pct_range": f"{risk_min_pct}%-{risk_max_pct}%",
        "target_rr": "1:2 - 1:3",
        "actual_rr_tp1": actual_rr,
        "max_orders_per_zone": 1,
        "no_revenge_averaging": True,
        "cancel_pending_on_structure_shift": True,
        "wait_confirmation": wait_confirmation,
        "confirmation_note": reason or "Setup ស្របគ្នាជាមួយ MTF — នៅតែប្រើ Risk 0.5%–1% ក្នុងមួយ Order",
        "rules": rules,
    }

    why_lines = out.get("why_lines")
    if isinstance(why_lines, list) and wait_confirmation and reason:
        tag_line = f"[RISK] {reason}"
        if tag_line not in why_lines:
            out["why_lines"] = list(why_lines) + [tag_line]

    notes = out.get("notes")
    if isinstance(notes, list) and reason:
        tag_note = f"🛡️ Risk: {reason}"
        if tag_note not in notes:
            out["notes"] = list(notes) + [tag_note]

    return out


# === ADD-ONLY PATCH: V3.0 ULTRA AI Intelligence & Trading Analysis Spec Metadata ===
_MTF_MATRIX_CACHE = {}
_MTF_MATRIX_TTL = 30.0


def _compute_mtf_matrix(mt5_sym, disp_sym, side="WAIT", h1_context=None):
    side_u = str(side or "WAIT").upper()
    cache_key = (str(mt5_sym or disp_sym).upper(), str(disp_sym).upper())
    now_t = time.time()
    cached = _MTF_MATRIX_CACHE.get(cache_key)
    if cached and (now_t - cached["ts"]) < _MTF_MATRIX_TTL:
        matrix = dict(cached["matrix"])
    else:
        matrix = {}
        h1_ctx = h1_context if isinstance(h1_context, dict) else {}
        for tf_label in ("H4", "H1", "M30", "M15", "M5", "M1"):
            if tf_label == "H4" and h1_ctx.get("h4_trend") in ("BULLISH", "BEARISH", "RANGE"):
                t_val = h1_ctx["h4_trend"]
                matrix[tf_label] = "NEUTRAL" if t_val == "RANGE" else t_val
                continue
            if tf_label == "H1" and h1_ctx.get("h1_bias") in ("BULLISH", "BEARISH", "NEUTRAL"):
                matrix[tf_label] = h1_ctx["h1_bias"]
                continue
            candles, _, _ = _get_chart_candles(mt5_sym, disp_sym, tf_label)
            if not candles or len(candles) < 22:
                matrix[tf_label] = "UNKNOWN"
                continue
            closes = [float(c["close"]) for c in candles]
            e9 = _ema_series(closes, 9)[-1]
            e21 = _ema_series(closes, 21)[-1]
            adx = _calc_adx_simple(candles, 14)
            spread_ratio = abs(e9 - e21) / max(closes[-1], 1e-6)
            if adx < 15.0 and spread_ratio < 0.0005:
                matrix[tf_label] = "NEUTRAL"
            elif e9 > e21 and closes[-1] >= e21:
                matrix[tf_label] = "BULLISH"
            elif e9 < e21 and closes[-1] <= e21:
                matrix[tf_label] = "BEARISH"
            else:
                matrix[tf_label] = "NEUTRAL"
        _MTF_MATRIX_CACHE[cache_key] = {"ts": now_t, "matrix": dict(matrix)}

    if side_u in ("BUY", "SELL") and matrix.get("M15") in ("UNKNOWN", None):
        matrix["M15"] = "BULLISH" if "BUY" in side_u else "BEARISH"
    return matrix


def _detect_market_regime(candles, h1_context=None, smc_ict=None):
    h1_ctx = h1_context if isinstance(h1_context, dict) else {}
    smc = smc_ict if isinstance(smc_ict, dict) else {}
    adx4 = h1_ctx.get("h4_adx")
    struct = str(smc.get("structure") or h1_ctx.get("h1_structure") or "RANGE").upper()

    if not candles or len(candles) < 15:
        return {"regime": "UNKNOWN", "volatility": "NORMAL", "reason": "Insufficient candle data"}

    highs = [float(c["high"]) for c in candles[-20:]]
    lows = [float(c["low"]) for c in candles[-20:]]
    closes = [float(c["close"]) for c in candles[-20:]]
    rng_pct = (max(highs) - min(lows)) / max(closes[-1], 1e-6) * 100.0
    volatility = "VOLATILE" if rng_pct >= 2.5 else ("LOW" if rng_pct < 0.6 else "NORMAL")

    if isinstance(adx4, (int, float)) and adx4 >= 25.0 and "BOS" in struct:
        regime = "TRENDING"
    elif "CHOCH" in struct or volatility == "VOLATILE":
        regime = "VOLATILE"
    elif struct == "RANGE" or (isinstance(adx4, (int, float)) and adx4 < 18.0):
        regime = "SIDEWAYS"
    else:
        regime = "RANGING"

    return {
        "regime": regime,
        "volatility": volatility,
        "range_pct_20": round(rng_pct, 2),
        "structure_ref": struct,
    }


def _compute_ai_confidence_score(payload):
    side = str(payload.get("side") or "WAIT").upper()
    smc = payload.get("smc_ict") if isinstance(payload.get("smc_ict"), dict) else {}
    mtf = payload.get("mtf_context") if isinstance(payload.get("mtf_context"), dict) else {}
    qm = payload.get("qm_context") if isinstance(payload.get("qm_context"), dict) else {}
    risk = payload.get("risk_management") if isinstance(payload.get("risk_management"), dict) else {}

    score = 35
    agree_ratio = None

    ai_cons = payload.get("ai_consensus")
    if isinstance(ai_cons, dict):
        num = ai_cons.get("agree")
        den = ai_cons.get("total")
        if isinstance(num, (int, float)) and isinstance(den, (int, float)) and den > 0:
            agree_ratio = max(0.0, min(1.0, float(num) / float(den)))

    if agree_ratio is None:
        num = payload.get("ai_agree")
        den = payload.get("ai_total")
        if isinstance(num, (int, float)) and isinstance(den, (int, float)) and den > 0:
            agree_ratio = max(0.0, min(1.0, float(num) / float(den)))

    if agree_ratio is None:
        notes = payload.get("notes") if isinstance(payload.get("notes"), list) else []
        joined_notes = " ".join(str(x) for x in notes)
        m = re.search(r"(\d+)\s*/\s*(\d+)\s*Agree", joined_notes, re.IGNORECASE)
        if m:
            num, den = int(m.group(1)), max(1, int(m.group(2)))
            agree_ratio = max(0.0, min(1.0, num / den))

    if agree_ratio is None:
        agree_ratio = 0.5

    score += int(round(agree_ratio * 25))

    smc_score = int(smc.get("score") or 0)
    score += min(20, smc_score * 4)

    if mtf.get("aligned_with_side") is True:
        score += 12
    elif mtf.get("aligned_with_side") is False:
        score -= 8

    if qm.get("detected") and qm.get("aligned_with_side"):
        score += 8

    if risk.get("wait_confirmation") is True:
        score -= 10

    confidence = max(0, min(100, score))
    if side == "WAIT":
        quality = "NO_SETUP"
    elif confidence >= 78:
        quality = "A_PLUS"
    elif confidence >= 60:
        quality = "MODERATE"
    else:
        quality = "CAUTION"

    return {
        "confidence_0_100": confidence,
        "agreement_ratio": round(agree_ratio, 2),
        "signal_quality": quality,
    }


def apply_v3_ultra_spec_metadata(payload, candles=None):
    if not isinstance(payload, dict) or not payload.get("ok"):
        return payload

    out = dict(payload)
    dec = int(out.get("decimals") or 2)
    side = str(out.get("side") or "WAIT").upper()
    mtf = out.get("mtf_context") if isinstance(out.get("mtf_context"), dict) else {}
    smc = out.get("smc_ict") if isinstance(out.get("smc_ict"), dict) else {}

    ai_conf = _compute_ai_confidence_score(out)
    regime_info = _detect_market_regime(candles, h1_context=mtf, smc_ict=smc)

    mtf_matrix = out.get("_mtf_matrix_live")
    if not isinstance(mtf_matrix, dict):
        mtf_matrix = {
            "H4": mtf.get("h4_trend") or "UNKNOWN",
            "H1": mtf.get("h1_bias") or "NEUTRAL",
            "M30": "UNKNOWN",
            "M15": "BULLISH" if "BUY" in side else ("BEARISH" if "SELL" in side else "NEUTRAL"),
            "M5": "UNKNOWN",
            "M1": "UNKNOWN",
        }

    entry_ref = out.get("entry")
    if entry_ref is None:
        entry_ref = out.get("price") if out.get("price") is not None else out.get("spot")

    smart_limit_plan = {
        "side": side,
        "order_type": out.get("order_type"),
        "entry_zone": {
            "low": out.get("entry_low"),
            "high": out.get("entry_high"),
            "anchor": entry_ref,
        },
        "sl": out.get("sl"),
        "tp1": out.get("tp1"),
        "tp2": out.get("tp2"),
        "tp3": out.get("tp3"),
        "rr_tp1": out.get("rr_tp1") or out.get("rr"),
        "decimals": dec,
    }

    out["v3_ultra_spec"] = {
        "version": "V3.0 ULTRA",
        "ai_intelligence": {
            "consensus_engine": {
                "enabled": True,
                "summary_side": side,
                "agreement_ratio": ai_conf["agreement_ratio"],
            },
            "confidence_score": ai_conf,
            "market_regime": regime_info,
        },
        "trading_analysis": {
            "ict_smc_pro": {
                "structure": smc.get("structure"),
                "fresh_ob": smc.get("fresh_ob"),
                "fvg": smc.get("fvg"),
                "liquidity_sweep": smc.get("liquidity_sweep"),
                "zone_tag": smc.get("zone_tag"),
                "score": smc.get("score"),
            },
            "multi_timeframe": mtf_matrix,
            "smart_limit_order_finder": smart_limit_plan,
                "_apply_limit_quality_hook": True,
        },
    }
    return out


# === Cooldown / $3.00 Gap / Same-Candle / HTF Guard REMOVED (Pass-through) ===
def _apply_pro_ksnr_guard(res, symbol, tf_label="M15", cooldown_seconds=0, min_price_distance=0.0):
    if not isinstance(res, dict) or not res.get("ok"):
        return res
    out = dict(res)
    out["guard_status"] = "PASSED"
    out["guard_reason"] = "DISABLED"
    if isinstance(out, dict) and "ksnr_limit_structure_check" in globals(): out.setdefault("ksnr_limit_check", ksnr_limit_structure_check(out))
    return out


# === ADD-ONLY PATCH: XAUUSD SL/TP R:R Normalizer (Does NOT alter legacy code above) ===
def _xau_sl_tp_distances_v2(atr, swing_dist=0.0, profile="terminal"):
    atr_safe = max(float(atr or 1.0), 0.5)
    swing_safe = max(float(swing_dist or 0.0), 0.0)
    if profile == "limit":
        sl_dist = max(6.0, min(max(atr_safe * 1.35, min(swing_safe + atr_safe * 0.25, atr_safe * 2.4)), 22.0))
        r1, r2, r3 = 1.2, 1.8, 2.5
    else:
        sl_dist = max(8.0, min(max(atr_safe * 1.4, swing_safe * 0.65), 24.0))
        r1, r2, r3 = 1.15, 1.75, 2.4
    return round(sl_dist, 2), round(sl_dist * r1, 2), round(sl_dist * r2, 2), round(sl_dist * r3, 2)


def normalize_xau_signal_rr(payload, atr=None, profile="terminal"):
    if not isinstance(payload, dict) or not payload.get("ok"):
        return payload
    sym = str(payload.get("symbol") or "").upper()
    if "XAU" not in sym:
        return payload

    out = dict(payload)
    side = str(out.get("side") or "").upper()
    entry = out.get("entry")
    if entry is None:
        entry = out.get("price") if out.get("price") is not None else out.get("entry_low")
    sl = out.get("sl")
    tp1 = out.get("tp1")
    if entry is None or sl is None or tp1 is None or side == "WAIT":
        return out

    entry_f, sl_f, tp1_f = float(entry), float(sl), float(tp1)
    risk = abs(entry_f - sl_f)
    rew1 = abs(tp1_f - entry_f)
    if risk <= 0:
        return out

    if rew1 < risk * 1.5:
        sl_d, tp1_d, tp2_d, tp3_d = _xau_sl_tp_distances_v2(atr or risk / 1.5, swing_dist=risk, profile=profile)
        if "BUY" in side:
            out["sl"] = round(entry_f - sl_d, 2)
            out["tp1"] = round(entry_f + tp1_d, 2)
            out["tp2"] = round(entry_f + tp2_d, 2)
            if "tp3" in out or out.get("tp3") is not None:
                out["tp3"] = round(entry_f + tp3_d, 2)
        elif "SELL" in side:
            out["sl"] = round(entry_f + sl_d, 2)
            out["tp1"] = round(entry_f - tp1_d, 2)
            out["tp2"] = round(entry_f - tp2_d, 2)
            if "tp3" in out or out.get("tp3") is not None:
                out["tp3"] = round(entry_f - tp3_d, 2)
        out["rr"] = f"1:{tp1_d / sl_d:.2f} / 1:{tp2_d / sl_d:.2f}"
        out["rr_tp1"] = f"1:{tp1_d / sl_d:.2f}"
        out["rr_normalized"] = True
    return out


# === ADD-ONLY PATCH: Spot Sync + Soft Vol/RSI Guard (Does NOT alter legacy code above) ===
def _ksnr_extract_vol_ratio(payload):
    if not isinstance(payload, dict):
        return None
    for k in ("vol_ratio", "volume_ratio"):
        v = payload.get(k)
        if isinstance(v, (int, float)):
            return float(v)
    order_flow = payload.get("order_flow")
    if isinstance(order_flow, dict) and isinstance(order_flow.get("vol_ratio"), (int, float)):
        return float(order_flow["vol_ratio"])
    text = " ".join(
        str(x) for x in (
            payload.get("why") or "",
            payload.get("note") or "",
            " ".join(payload.get("why_lines") or []),
            " ".join(payload.get("notes") or []),
        )
    )
    m = re.search(r"Vol\s*([0-9]+(?:\.[0-9]+)?)x", text, re.IGNORECASE)
    return float(m.group(1)) if m else None


def _ksnr_extract_rsi(payload):
    if not isinstance(payload, dict):
        return None
    for k in ("rsi", "m15_rsi", "h1_rsi"):
        v = payload.get(k)
        if isinstance(v, (int, float)):
            return float(v)
    text = " ".join(
        str(x) for x in (
            payload.get("macro_desc") or "",
            payload.get("why") or "",
            " ".join(payload.get("why_lines") or []),
        )
    )
    m = re.search(r"RSI(?:\s+at)?\s*([0-9]+(?:\.[0-9]+)?)", text, re.IGNORECASE)
    return float(m.group(1)) if m else None


def apply_ksnr_spot_and_vol_rsi_guard(payload, min_vol_ratio=0.5, rsi_hi=75.0, rsi_lo=25.0):
    if not isinstance(payload, dict) or not payload.get("ok"):
        return payload

    out = dict(payload)
    side = str(out.get("side") or "").upper()
    dec = int(out.get("decimals") or 2)

    spot = out.get("spot")
    if isinstance(spot, (int, float)):
        spot_fmt = f"${float(spot):,.{dec}f}"
        why_lines = out.get("why_lines")
        if isinstance(why_lines, list) and why_lines:
            synced_lines = []
            for line in why_lines:
                if "Live Spot" in str(line):
                    line = re.sub(r"Live Spot\s*\$[0-9,]+(?:\.[0-9]+)?", f"Live Spot {spot_fmt}", str(line))
                synced_lines.append(line)
            out["why_lines"] = synced_lines
            out["spot_synced"] = True

    warnings = []
    vol_ratio = _ksnr_extract_vol_ratio(out)
    if vol_ratio is not None and vol_ratio < float(min_vol_ratio):
        warnings.append(f"Low Vol ({vol_ratio:.2f}x < {min_vol_ratio:.2f}x)")

    rsi_val = _ksnr_extract_rsi(out)
    if rsi_val is not None:
        if "BUY" in side and rsi_val >= float(rsi_hi):
            warnings.append(f"HTF/RSI Overbought ({rsi_val:.0f} >= {rsi_hi:.0f})")
        elif "SELL" in side and rsi_val <= float(rsi_lo):
            warnings.append(f"HTF/RSI Oversold ({rsi_val:.0f} <= {rsi_lo:.0f})")

    if warnings:
        out["soft_guard_warnings"] = warnings
        out["soft_guard_status"] = "WARN"
        notes = out.get("notes")
        if isinstance(notes, list):
            tag = "⚠️ Soft Guard: " + " • ".join(warnings)
            if tag not in notes:
                out["notes"] = list(notes) + [tag]
    else:
        out["soft_guard_status"] = "OK"

    return out





def _extract_mtf_aligned(payload: dict) -> bool:
    mtf = payload.get("mtf_context")
    if isinstance(mtf, dict):
        if isinstance(mtf.get("aligned"), bool):
            return mtf["aligned"]
        status = str(mtf.get("status") or mtf.get("alignment") or "").upper()
        if status in ("ALIGNED", "TRUE", "YES"):
            return True
        if status in ("MISALIGNED", "FALSE", "NO", "CONFLICT"):
            return False
        h1 = str(mtf.get("h1_bias") or mtf.get("h1") or "").upper()
        h4 = str(mtf.get("h4_bias") or mtf.get("h4") or "").upper()
        side = str(payload.get("side") or "").upper()
        if side in ("BUY", "SELL") and h1 and h4 and h1 == h4 and side in h1:
            return True
    if isinstance(payload.get("mtf_aligned"), bool):
        return payload["mtf_aligned"]
    return False


def _guard_passed(payload: dict) -> bool:
    for key in ("spot_vol_rsi_guard", "guard", "risk_guard"):
        g = payload.get(key)
        if isinstance(g, dict):
            if isinstance(g.get("passed"), bool):
                return g["passed"]
            if isinstance(g.get("ok"), bool):
                return g["ok"]
    return True


def _extract_msnr_patterns(payload: dict) -> list[str]:
    found = []
    msnr = payload.get("msnr_limit_confluence") or {}
    if isinstance(msnr, dict):
        found.extend(msnr.get("matched") or [])
    poi = payload.get("poi_msnr_context") or {}
    if isinstance(poi, dict):
        found.extend(poi.get("active_patterns") or [])
        found.extend(poi.get("matched") or [])
    s2q = payload.get("signal_2x_quality") or {}
    if isinstance(s2q, dict):
        found.extend(s2q.get("msnr_patterns") or [])
    return sorted({str(x).strip().upper() for x in found if str(x).strip()})


def _analyze_smc(payload: dict, side: str) -> tuple[float, str]:
    smc = payload.get("smc_ict") or payload.get("smc_context") or {}
    bias = "NEUTRAL"
    pts = 0.0
    if isinstance(smc, dict):
        raw_bias = str(smc.get("bias") or smc.get("structure") or smc.get("trend") or "").upper()
        if "BULL" in raw_bias or "BUY" in raw_bias or "UP" in raw_bias:
            bias = "BUY"
        elif "BEAR" in raw_bias or "SELL" in raw_bias or "DOWN" in raw_bias:
            bias = "SELL"
        if isinstance(smc.get("score"), (int, float)):
            pts = min(18.0, max(0.0, (float(smc["score"]) / 5.0) * 18.0))
        else:
            if bias == side and side in ("BUY", "SELL"):
                pts += 8.0
            if bool(smc.get("sweep") or smc.get("idm_sweep") or smc.get("liquidity_sweep")):
                pts += 5.0
            if str(smc.get("zone") or smc.get("poi_type") or "").upper() in ("DISCOUNT", "PREMIUM_CONFIRMED", "POI", "DEMAND", "SUPPLY"):
                pts += 5.0
    return min(18.0, round(pts, 1)), bias


def _analyze_ict(payload: dict, side: str) -> tuple[float, str]:
    ict = payload.get("ict_context") or payload.get("smc_ict") or payload.get("ict") or {}
    bias = "NEUTRAL"
    pts = 0.0
    if isinstance(ict, dict):
        raw_bias = str(ict.get("bias") or ict.get("direction") or "").upper()
        if "BULL" in raw_bias or "BUY" in raw_bias:
            bias = "BUY"
        elif "BEAR" in raw_bias or "SELL" in raw_bias:
            bias = "SELL"
        if isinstance(ict.get("ict_score"), (int, float)):
            pts = min(14.0, max(0.0, float(ict["ict_score"])))
        else:
            if bool(ict.get("fvg") or ict.get("ifvg") or ict.get("has_fvg")):
                pts += 6.0
            if bool(ict.get("killzone") or ict.get("in_killzone")):
                pts += 4.0
            if bool(ict.get("ote") or ict.get("displacement")):
                pts += 4.0
    return min(14.0, round(pts, 1)), bias


def _analyze_crt_light(payload: dict, side: str) -> tuple[float, str]:
    crt = payload.get("crt_context") or payload.get("qt_context") or {}
    bias = "NEUTRAL"
    pts = 0.0
    if isinstance(crt, dict):
        phase = str(crt.get("phase") or crt.get("qt_phase") or "").upper()
        if "BULL" in phase:
            bias = "BUY"
        elif "BEAR" in phase:
            bias = "SELL"
        if any(k in phase for k in ("Q2", "Q3", "CRT", "MANIPULATION", "REVERSAL", "CONTINUATION")):
            pts += 3.0
        if bool(crt.get("sweep") or crt.get("aligned")):
            pts += 2.0
    return min(5.0, round(pts, 1)), bias


def build_unified_limit_order(payload: dict) -> dict:
    out = dict(payload or {})
    side = str(out.get("side") or "").upper()
    entry_low = out.get("entry_low")
    entry_high = out.get("entry_high")
    sl = out.get("sl")
    tp1 = out.get("tp1")
    tp2 = out.get("tp2")
    tp3 = out.get("tp3")

    matched = _extract_msnr_patterns(out)
    s2q = out.get("signal_2x_quality") or {}

    # Core K-SNR / MSNR weights (max 35)
    pattern_weights = {
        "CLASSIC_A": 15.0,
        "CLASSIC_V": 15.0,
        "RBS": 12.0,
        "SBR": 12.0,
        "RBS_SBR": 12.0,
        "QM": 12.0,
        "OCL": 10.0,
    }
    ksnr_pts = min(35.0, round(sum(pattern_weights.get(k, 8.0) for k in matched), 1))

    smc_pts, smc_bias = _analyze_smc(out, side)
    ict_pts, ict_bias = _analyze_ict(out, side)
    crt_pts, crt_bias = _analyze_crt_light(out, side)

    # Light supporting weights
    isc_score = float(out.get("isc_score") or s2q.get("isc_score") or 0)
    isc_pts = min(8.0, round((isc_score / 5.0) * 8.0, 1))

    ai_agree = int(out.get("ai_agree") or s2q.get("ai_agree") or s2q.get("agree_count") or 0)
    ai_pts = min(5.0, round((ai_agree / 6.0) * 5.0, 1))

    mtf_aligned = _extract_mtf_aligned(out)
    mtf_pts = 15.0 if mtf_aligned else 0.0

    guard_ok = _guard_passed(out)
    guard_pts = 4.0 if guard_ok else 0.0

    entry_mid = None
    if isinstance(entry_low, (int, float)) and isinstance(entry_high, (int, float)):
        entry_mid = (float(entry_low) + float(entry_high)) / 2.0
    elif isinstance(out.get("entry"), (int, float)):
        entry_mid = float(out["entry"])

    tp_primary = tp2 if isinstance(tp2, (int, float)) else (tp3 if isinstance(tp3, (int, float)) else tp1)
    rr_primary = None
    if entry_mid is not None and isinstance(sl, (int, float)) and isinstance(tp_primary, (int, float)):
        risk = abs(entry_mid - float(sl))
        if risk > 0:
            rr_primary = round(abs(float(tp_primary) - entry_mid) / risk, 2)

    rr_ok = (rr_primary is not None and rr_primary >= 1.5)
    rr_pts = 4.0 if rr_ok else 0.0

    # Directional conflicts from SMC / ICT only (CRT is light and non-veto)
    conflicts = [b for b in (smc_bias, ict_bias) if b in ("BUY", "SELL") and side in ("BUY", "SELL") and b != side]
    conflict_penalty = min(12.0, len(conflicts) * 6.0)

    total_score = round(
        max(0.0, ksnr_pts + smc_pts + ict_pts + crt_pts + isc_pts + ai_pts + mtf_pts + guard_pts + rr_pts - conflict_penalty),
        1,
    )

    confirmations = sum([
        1 if (smc_pts >= 5.0 and smc_bias in ("NEUTRAL", side)) else 0,
        1 if (ict_pts >= 4.0 and ict_bias in ("NEUTRAL", side)) else 0,
        1 if mtf_aligned else 0,
    ])

    limit_ready = (
        side in ("BUY", "SELL")
        and entry_mid is not None
        and guard_ok
        and len(matched) >= 1
        and len(conflicts) == 0
        and confirmations >= 1
        and rr_ok
        and total_score >= 68.0
    )

    if limit_ready and mtf_aligned and confirmations >= 2 and total_score >= 82.0:
        grade = "A+"
        eligible = True
    elif limit_ready:
        grade = "A"
        eligible = True
    else:
        grade = "WATCH"
        eligible = False

    order_type = f"{side}_LIMIT" if side in ("BUY", "SELL") else "WAIT"

    out["unified_limit_plan"] = {
        "mode": "KSNR_CORE_SMC_ICT_MTF_GATE",
        "order_type": order_type,
        "entry_low": entry_low,
        "entry_high": entry_high,
        "entry_mid": round(entry_mid, 2) if entry_mid is not None else None,
        "sl": sl,
        "tp_primary": tp_primary,
        "rr_primary": rr_primary,
        "rr_target_ok": rr_ok,
        "guard_ok": guard_ok,
        "confirmations": confirmations,
        "conflicts": conflicts,
        "breakdown": {
            "ksnr": ksnr_pts,
            "smc": smc_pts,
            "ict": ict_pts,
            "crt_light": crt_pts,
            "isc_light": isc_pts,
            "ai_light": ai_pts,
            "mtf": mtf_pts,
            "guard": guard_pts,
            "rr": rr_pts,
            "conflict_penalty": -conflict_penalty,
        },
        "msnr_matched": matched,
        "mtf_aligned": mtf_aligned,
        "composite_score": total_score,
        "limit_eligible": eligible,
        "grade": grade,
    }
    if eligible:
        out["order_type"] = order_type
        out["setup_status"] = f"LIMIT_READY_{order_type}_{grade}"
    return out



from datetime import datetime as _dt_sb
from zoneinfo import ZoneInfo as _Zi_sb

def evaluate_silver_bullet(
    side: str,
    spot: float | None = None,
    fvg_bias: str | None = None,
    swept_liquidity: bool = False,
    adx_h1: float | None = None,
    limit_blocked: bool = False,
    now_utc: _dt_sb | None = None,
) -> dict:
    ny_now = (now_utc or _dt_sb.now(_Zi_sb("UTC"))).astimezone(_Zi_sb("America/New_York"))
    hm = ny_now.hour * 60 + ny_now.minute

    windows = [
        ("LONDON_SB", 3 * 60, 4 * 60),
        ("NY_AM_SB", 10 * 60, 11 * 60),
        ("NY_PM_SB", 14 * 60, 15 * 60),
    ]
    active_window = next((name for name, s, e in windows if s <= hm < e), None)

    s_norm = (side or "").upper()
    f_norm = (fvg_bias or "").upper()
    bias_ok = s_norm in ("BUY", "SELL") and f_norm == s_norm
    trend_ok = (adx_h1 is None) or (adx_h1 >= 15.0)
    in_window = active_window is not None

    eligible = bool(in_window and bias_ok and swept_liquidity and trend_ok and not limit_blocked)

    if not in_window:
        status = "OFF_WINDOW"
        note = f"{ny_now.strftime('%H:%M')} EST (outside SB windows)"
    elif limit_blocked:
        status = "BLOCKED_BY_GUARD"
        note = f"{active_window} blocked by limit guard"
    elif not trend_ok:
        status = "WEAK_TREND"
        note = f"{active_window} weak H1 ADX ({adx_h1})"
    elif not (bias_ok and swept_liquidity):
        status = "WATCH_SETUP"
        note = f"{active_window} waiting sweep+FVG alignment"
    else:
        status = "ACTIVE_SETUP"
        note = f"{active_window} {s_norm} FVG+sweep aligned"

    return {
        "active_window": active_window,
        "ny_time": ny_now.strftime("%H:%M EST"),
        "status": status,
        "eligible": eligible,
        "spot": spot,
        "summary_line": f"Silver Bullet: {status} ? {note}",
    }

def _finalize_ksnr_limit_quality(payload, candles=None):
    if not isinstance(payload, dict):
        return payload
    out = dict(payload)
    out.pop("_apply_limit_quality_hook", None)
    try:
        import signal_2x_quality as s2q
        for fn_name in (
            "apply_signal_2x_quality",
            "apply_msnr_limit_confluence",
            "apply_symbol_limit_policy",
            "filter_good_limit_setup_only",
        ):
            fn = getattr(s2q, fn_name, None)
            
            if callable(fn):
                try:
                    out = fn(out, candles=candles)
                except TypeError:
                    out = fn(out)
        ev = getattr(s2q, "evaluate_limit_quality", None)
        if callable(ev):
            lq = ev(out)
            if isinstance(lq, dict):
                prev = dict(out.get("limit_quality") or {})
                prev.update(lq)
                out["limit_quality"] = prev
        out = build_unified_limit_order(out)
        if isinstance(out, dict):
            _cf = out.get("conflicts") or []
            _has_cf = bool(_cf) or bool(out.get("has_conflict"))
            _low_vol = bool(out.get("low_vol"))
            _plan = out.get("unified_limit_plan") if isinstance(out.get("unified_limit_plan"), dict) else {}
            _rr_raw = None
            for _k in ("rr_to_tp1", "rr_tp1", "rr", "effective_rr", "risk_reward"):
                _v = out.get(_k)
                if _v is None:
                    _v = _plan.get(_k)
                if _v is not None:
                    _rr_raw = _v
                    break
            try:
                _rr_val = float(_rr_raw) if _rr_raw is not None else None
            except (TypeError, ValueError):
                _rr_val = None
            _low_rr = (_rr_val is not None and _rr_val < 1.2)
            if _has_cf or _low_vol or _low_rr:
                if _low_rr and _low_vol:
                    _reason = "LOW_RR_AND_LOW_VOL"
                elif _low_rr:
                    _reason = "LOW_RR"
                elif _has_cf and _low_vol:
                    _reason = "CONFLICT_AND_LOW_VOL"
                elif _has_cf:
                    _reason = "CONFLICT"
                else:
                    _reason = "LOW_VOL"
                out["limit_blocked_by_guard"] = True
                out["limit_guard_reason"] = _reason
                out["rr_guard_triggered"] = _low_rr
                if isinstance(out.get("unified_limit_plan"), dict):
                    out["unified_limit_plan"]["limit_eligible"] = False
                    out["unified_limit_plan"]["blocked_reason"] = _reason
        out.pop("limit_quality_error", None)
    except Exception as exc:
        out["limit_quality_error"] = f"{type(exc).__name__}: {exc}"
    _sb = evaluate_silver_bullet(
        side=out.get("side"),
        spot=out.get("spot"),
        fvg_bias=out.get("fvg_bias") or out.get("smc_bias"),
        swept_liquidity=bool(out.get("sweep_detected") or out.get("liquidity_sweep")),
        adx_h1=out.get("adx_h1"),
        limit_blocked=bool(out.get("limit_blocked_by_guard")),
    )
    out["silver_bullet"] = _sb
    _sb_line = _sb.get("summary_line") if isinstance(_sb, dict) else ""
    if _sb_line:
        _why = out.get("why")
        if isinstance(_why, str) and _sb_line not in _why:
            out["why"] = (_why + "\n" + _sb_line).strip()
        _lsr = out.get("lsr_1_0_summary")
        if isinstance(_lsr, str) and _sb_line not in _lsr:
            out["lsr_1_0_summary"] = (_lsr + " | " + _sb_line).strip(" |")
        if isinstance(out.get("limit_quality"), dict):
            out["limit_quality"]["silver_bullet"] = _sb
        if isinstance(out.get("chat_analysis"), dict):
            out["chat_analysis"]["silver_bullet"] = _sb
            _lines = out["chat_analysis"].setdefault("lines", [])
            if isinstance(_lines, list):
                _lines.append(_sb["summary_line"])
        return out


# === RED_1_5_SAFE_HELPERS ===
def enforce_min_rr_levels(side: str, entry_price: float, sl_price: float, tp1: float, tp2: float | None = None, tp3: float | None = None, min_rr: float = 1.5) -> tuple[float, float | None, float | None]:
    """Ensure TP1 distance is at least min_rr * SL distance without shrinking SL."""
    side_u = (side or "").upper()
    if side_u not in ("BUY", "SELL") or entry_price <= 0 or sl_price <= 0:
        return tp1, tp2, tp3
    risk = abs(entry_price - sl_price)
    if risk <= 0:
        return tp1, tp2, tp3
    min_reward = risk * min_rr
    if side_u == "BUY":
        tp1_fixed = max(tp1, entry_price + min_reward)
        tp2_fixed = max(tp2, tp1_fixed + risk * 0.5) if tp2 is not None else None
        tp3_fixed = max(tp3, tp2_fixed + risk * 0.5) if (tp3 is not None and tp2_fixed is not None) else tp3
    else:
        tp1_fixed = min(tp1, entry_price - min_reward)
        tp2_fixed = min(tp2, tp1_fixed - risk * 0.5) if tp2 is not None else None
        tp3_fixed = min(tp3, tp2_fixed - risk * 0.5) if (tp3 is not None and tp2_fixed is not None) else tp3
    return round(tp1_fixed, 5), (round(tp2_fixed, 5) if tp2_fixed is not None else None), (round(tp3_fixed, 5) if tp3_fixed is not None else None)

def should_invalidate_lock(lock_side: str, new_side: str, spot: float, sl: float, tp1: float) -> bool:
    """Invalidate lock on WAIT, opposite side, or SL/TP1 hit (unified rule)."""
    ls = (lock_side or "").upper()
    ns = (new_side or "").upper()
    if ns not in ("BUY", "SELL") or ns != ls:
        return True
    if ls == "BUY" and (spot <= sl or spot >= tp1):
        return True
    if ls == "SELL" and (spot >= sl or spot <= tp1):
        return True
    return False


# === ADD-ONLY PATCH: KSNR_LIMIT_ACCURACY_V1 (no code above is edited) ===
_KSNR_ORIG_GET_CANDLES = _get_chart_candles
_KSNR_ORIG_BUILD_LIMIT = _build_chart_analyzer_limit
_KSNR_MAX_SL_USD = 22.0            # XAUUSD: skip limit setups whose stop is wider than this
_KSNR_TP_R = (1.55, 2.0, 2.5)      # TP1/TP2/TP3 as multiples of the stop distance


def _get_chart_candles(mt5_sym, disp_sym, tf_label):
    """Closed MT5 bars with timestamps, using the broker's own symbol name."""
    try:
        sym = mt5_sym
        if mt5.symbol_info(sym) is None:
            sym, _ = _resolve_symbol_for_chart(disp_sym, None, None)
        rates = mt5.copy_rates_from_pos(sym, TF_MAP.get(tf_label.upper(), mt5.TIMEFRAME_M15), 1, 120)
        if rates is not None and len(rates) >= 35:
            out = [{k: float(r[k]) for k in ("time", "open", "high", "low", "close", "tick_volume")} for r in rates]
            tick = mt5.symbol_info_tick(sym)
            spot = round((float(tick.bid) + float(tick.ask)) / 2.0, 6) if tick and tick.bid and tick.ask else out[-1]["close"]
            return out, spot, f"Live MT5 {disp_sym}"
    except Exception as exc:
        logger.warning("ksnr MT5 candles failed: %s", exc)
    return _KSNR_ORIG_GET_CANDLES(mt5_sym, disp_sym, tf_label)


def _build_chart_analyzer_limit(sym):
    """Original builder, then consistent targets and a maximum stop width for XAUUSD."""
    res = _KSNR_ORIG_BUILD_LIMIT(sym)
    if not isinstance(res, dict) or not res.get("ok") or res.get("side") not in ("BUY", "SELL"):
        return res
    if "XAU" not in str(res.get("symbol") or "").upper():
        return res
    entry, sl = float(res["price"]), float(res["sl"])
    risk = abs(entry - sl)
    out = dict(res)
    if risk > _KSNR_MAX_SL_USD:
        out.update(side="WAIT", order_type="WAIT • STOP TOO WIDE", price=None, sl=None,
                   tp1=None, tp2=None, tp3=None, rr1="—", rr2="—", rr3="—",
                   valid_until_ts=time.time() + 300,
                   note=f"Setup skipped: stop ${risk:,.2f} is wider than ${_KSNR_MAX_SL_USD:,.0f}.")
        return out
    sign = 1 if res["side"] == "BUY" else -1
    for i, r in enumerate(_KSNR_TP_R, start=1):
        out[f"tp{i}"] = round(entry + sign * risk * r, 2)
        out[f"rr{i}"] = f"1:{r:.2f}"
    out["macro_warning"] = str(res.get("macro_warning") or "").replace(
        f"TP2 ${float(res['tp2']):,.2f}", f"TP2 ${out['tp2']:,.2f}")
    return out


# === ADD-ONLY PATCH: KSNR_LIMIT_JOURNAL_V1 + real PDH/PDL (no code above is edited) ===
import threading as _kj_threading

_KJ_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "ksnr_limit_log.json")
_KJ_LOCK = _kj_threading.RLock()
_KJ_STARTED = False
_KJ_ORIG_PDH = _check_pdh_pdl
_KJ_ORIG_BUILD = _build_chart_analyzer_limit
_KJ_ORIG_BLUEPRINT = create_ksnr_blueprint


def _check_pdh_pdl(mt5_sym, disp_sym, price, side, tol=2.0):
    """High/low of the previous completed trading day (broker server day)."""
    try:
        sym = mt5_sym
        if mt5.symbol_info(sym) is None:
            sym, _ = _resolve_symbol_for_chart(disp_sym, None, None)
        rates = mt5.copy_rates_from_pos(sym, mt5.TIMEFRAME_D1, 1, 5)
        if rates is not None:
            days = [r for r in rates
                    if datetime.datetime.fromtimestamp(float(r["time"]), datetime.timezone.utc).weekday() < 5]
            if days:
                pdh, pdl = float(days[-1]["high"]), float(days[-1]["low"])
                if side == "SELL" and abs(price - pdh) <= tol:
                    return True, f"Near PDH Liquidity (${pdh:,.2f})"
                if side == "BUY" and abs(price - pdl) <= tol:
                    return True, f"Near PDL Liquidity (${pdl:,.2f})"
                return False, ""
    except Exception as exc:
        logger.warning("ksnr PDH/PDL failed: %s", exc)
    return _KJ_ORIG_PDH(mt5_sym, disp_sym, price, side, tol)


def _kj_load():
    if not os.path.exists(_KJ_FILE):
        return []
    with open(_KJ_FILE, "r", encoding="utf-8") as f:
        return json.load(f)          # a damaged file raises, so it is never overwritten


def _kj_save(rows):
    with open(_KJ_FILE + ".tmp", "w", encoding="utf-8") as f:
        json.dump(rows, f, ensure_ascii=False, indent=1)
    os.replace(_KJ_FILE + ".tmp", _KJ_FILE)


def _kj_record(res):
    if not (isinstance(res, dict) and res.get("ok") and res.get("side") in ("BUY", "SELL")):
        return
    if not str(res.get("source") or "").startswith("Live MT5") or res.get("price") is None:
        return
    sym, _ = _resolve_symbol_for_chart(res["symbol"], None, None)
    tick = mt5.symbol_info_tick(sym)
    if tick is None:
        return
    entry = float(res["price"])
    note = str(res.get("note") or "")
    score = re.search(r"\((\d+)/15\)", note)
    why = re.search(r"to it\. \((.*)\)\.", note)
    with _KJ_LOCK:
        rows = _kj_load()
        for r in rows:
            if (r["status"] in ("PENDING", "FILLED") and r["symbol"] == res["symbol"]
                    and r["side"] == res["side"] and abs(r["entry"] - entry) < abs(entry - float(res["sl"])) * 0.5):
                return              # same setup is still running
        rows.append({
            "symbol": res["symbol"], "broker_symbol": sym, "side": res["side"], "entry": entry,
            "sl": float(res["sl"]), "tp1": float(res["tp1"]), "tp2": float(res["tp2"]),
            "score": int(score.group(1)) if score else None,
            "conditions": why.group(1).split(" • ") if why else [],
            "created": int(tick.time),      # broker server time, same clock as MT5 bars
            "status": "PENDING", "filled": None, "closed": None, "r": None,
        })
        _kj_save(rows)


def _kj_evaluate(row, bars, point):
    """Replay closed M1 bars. If one bar touches both SL and TP, it counts as SL."""
    buy = row["side"] == "BUY"
    status, filled = "PENDING", None
    for b in bars:
        t = int(b["time"])
        if t <= row["created"]:
            continue
        spread = float(b["spread"]) * point
        high, low = float(b["high"]), float(b["low"])
        just_filled = False
        if status == "PENDING":
            if t - row["created"] > 7200:
                return {"status": "EXPIRED", "closed": t}
            if (low + spread <= row["entry"]) if buy else (high >= row["entry"]):
                status, filled, just_filled = "FILLED", t, True
            elif (high >= row["tp2"]) if buy else (low + spread <= row["tp2"]):
                return {"status": "CANCELLED", "closed": t}
            else:
                continue
        if (low <= row["sl"]) if buy else (high + spread >= row["sl"]):
            return {"status": "LOSS", "filled": filled, "closed": t, "r": -1.0}
        if not just_filled and ((high >= row["tp1"]) if buy else (low + spread <= row["tp1"])):
            rr = abs(row["tp1"] - row["entry"]) / abs(row["entry"] - row["sl"])
            return {"status": "WIN", "filled": filled, "closed": t, "r": round(rr, 2)}
    return {"status": status, "filled": filled}


def _kj_update_once():
    with _KJ_LOCK:
        rows = _kj_load()
        changed = False
        for row in rows:
            if row["status"] not in ("PENDING", "FILLED"):
                continue
            bars = mt5.copy_rates_from_pos(row["broker_symbol"], mt5.TIMEFRAME_M1, 1, 5000)
            info = mt5.symbol_info(row["broker_symbol"])
            if bars is None or len(bars) == 0 or info is None:
                continue
            if int(bars[0]["time"]) > row["created"] + 60:
                new = {"status": "NO_DATA"}     # app was off too long to replay honestly
            else:
                new = _kj_evaluate(row, bars, info.point)
            if any(row.get(k) != v for k, v in new.items()):
                row.update(new)
                changed = True
        if changed:
            _kj_save(rows)


def _kj_group(rows):
    wins = sum(r["status"] == "WIN" for r in rows)
    losses = sum(r["status"] == "LOSS" for r in rows)
    return {"wins": wins, "losses": losses,
            "win_rate_pct": round(100.0 * wins / (wins + losses), 1) if wins + losses else None,
            "total_r": round(sum(r["r"] or 0.0 for r in rows), 2)}


def _kj_stats():
    with _KJ_LOCK:
        rows = _kj_load()
    by_score, by_cond = {}, {}
    for r in rows:
        by_score.setdefault(str(r["score"]), []).append(r)
        for c in {re.sub(r"\s*\(.*?\)|\s+\$?[\d.,]+x?(?=\s|$)", "", c).strip() for c in r["conditions"]}:
            by_cond.setdefault(c, []).append(r)
    statuses = {}
    for r in rows:
        statuses[r["status"]] = statuses.get(r["status"], 0) + 1
    return {"signals": len(rows), "statuses": statuses, "overall": _kj_group(rows),
            "by_score": {k: _kj_group(v) for k, v in by_score.items()},
            "by_condition": {k: _kj_group(v) for k, v in by_cond.items()},
            "latest": rows[-20:]}


def _build_chart_analyzer_limit(sym):
    res = _KJ_ORIG_BUILD(sym)
    try:
        _kj_record(res)
    except Exception as exc:
        logger.warning("ksnr journal record failed: %s", exc)
    return res


def _kj_loop():
    while True:
        time.sleep(60)
        try:
            _kj_update_once()
        except Exception as exc:
            logger.warning("ksnr journal update failed: %s", exc)


def create_ksnr_blueprint(state, lock, broker_symbols=None):
    global _KJ_STARTED
    bp = _KJ_ORIG_BLUEPRINT(state, lock, broker_symbols)

    @bp.route("/api/ksnr_limit_stats")
    def api_ksnr_limit_stats():
        return jsonify(_kj_stats())

    if not _KJ_STARTED:
        _KJ_STARTED = True
        _kj_threading.Thread(target=_kj_loop, daemon=True).start()
    return bp


# === ADD-ONLY PATCH: KSNR_LEVELS_AT_LIMIT_V1 (no code above is edited) ===
# Premium/Discount, PDH/PDL and round number are judged at the LIMIT price, not at spot.
import threading as _kl_threading

_KL_LOCAL = _kl_threading.local()
_KL_ORIG_PD = _check_premium_discount
_KL_ORIG_PDH = _check_pdh_pdl
_KL_ORIG_RN = _check_round_number
_KL_ORIG_BUILD = _KSNR_ORIG_BUILD_LIMIT


def _check_premium_discount(sw_low, sw_high, price, side):
    at = getattr(_KL_LOCAL, "price", None)
    if at == "probe":
        return True, "probe", _KL_ORIG_PD(sw_low, sw_high, price, side)[2]
    return _KL_ORIG_PD(sw_low, sw_high, price if at is None else at, side)


def _check_pdh_pdl(mt5_sym, disp_sym, price, side, tol=2.0):
    at = getattr(_KL_LOCAL, "price", None)
    if at == "probe":
        return True, "probe"
    return _KL_ORIG_PDH(mt5_sym, disp_sym, price if at is None else at, side, tol)


def _check_round_number(price, step=10.0, tol=1.50):
    at = getattr(_KL_LOCAL, "price", None)
    if at == "probe":
        return True, "probe"
    return _KL_ORIG_RN(price if at is None else at, step, tol)


def _kl_build_at_limit(sym):
    """Pass 1 only finds the limit price. Pass 2 scores the three levels at that price."""
    try:
        _KL_LOCAL.price = "probe"
        first = _KL_ORIG_BUILD(sym)
        if not isinstance(first, dict) or first.get("price") is None:
            return first            # rejected for a reason these three checks cannot change
        _KL_LOCAL.price = float(first["price"])
        return _KL_ORIG_BUILD(sym)
    finally:
        _KL_LOCAL.price = None


_KSNR_ORIG_BUILD_LIMIT = _kl_build_at_limit


# === ADD-ONLY PATCH: KSNR_STRONG_LIMIT_V1 (no code above is edited) ===
KSNR_LIMIT_MIN_SCORE = 8          # out of 15 (the original builder accepts 6)
KSNR_REQUIRE_M15_ALIGN = True     # M15 EMA must agree with the H1 direction
_KS_ORIG_BUILD = _KSNR_ORIG_BUILD_LIMIT


def _ks_build_strong(sym):
    res = _KS_ORIG_BUILD(sym)
    if not isinstance(res, dict) or res.get("side") not in ("BUY", "SELL"):
        return res
    note = str(res.get("note") or "")
    m = re.search(r"\((\d+)/15\)", note)
    score = int(m.group(1)) if m else 0
    aligned = "M15 EMA Aligned" in note
    if score >= KSNR_LIMIT_MIN_SCORE and (aligned or not KSNR_REQUIRE_M15_ALIGN):
        return res
    why = (f"score {score}/15 is below {KSNR_LIMIT_MIN_SCORE}" if score < KSNR_LIMIT_MIN_SCORE
           else "M15 EMA is against the H1 direction")
    out = dict(res)
    out.update(side="WAIT", order_type="WAIT • WEAK LIMIT", price=None, sl=None,
               tp1=None, tp2=None, tp3=None, rr1="—", rr2="—", rr3="—",
               valid_until_ts=time.time() + 300, note=f"Strong Limit Only: {why}.",
               macro_warning="Waiting for a stronger limit setup.")
    return out


_KSNR_ORIG_BUILD_LIMIT = _ks_build_strong


# === ADD-ONLY PATCH: KSNR_BTC_LEVELS_V1 (no code above is edited) ===
_KB_ORIG_RN = _check_round_number
_KB_ORIG_PDH = _check_pdh_pdl


def _check_round_number(price, step=10.0, tol=1.50):
    if price >= 10000:              # BTC scale: $500 levels, within $50
        step, tol = 500.0, 50.0
    return _KB_ORIG_RN(price, step, tol)


def _check_pdh_pdl(mt5_sym, disp_sym, price, side, tol=2.0):
    if "BTC" in str(disp_sym).upper():
        tol = price * 0.001         # 0.1% of price
    return _KB_ORIG_PDH(mt5_sym, disp_sym, price, side, tol)