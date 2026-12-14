"""
Additive Multi-Timeframe 6-AI Forecast Blueprint (/api/pro/mtf_overview, /api/pro/mtf_ai_forecast).
- Automatically pre-analyzes ALL 12 charts (XAUUSD, XAGUSD, USOIL, NASDAQ, EURUSD, GBPUSD,
  USDJPY, BTC, ETH, SOL, BNB, XRP) on startup, at Market Open, and every 15 minutes
  in a background daemon thread using real cloud OHLCV data + 6-AI Consensus.
- Forecasts Today (1D), This Week (1W), and This Month (1M) direction (UP / DOWN / RANGE).
- Does NOT modify app.py or signal_engine.py.
"""
from concurrent.futures import ThreadPoolExecutor, as_completed
import datetime
import json
import os
import threading
import time
from flask import Blueprint, jsonify, request

import ai_market_mix
import mt5_cloud_adapter as mt5c

ALL_12_SYMBOLS = [
    "XAUUSD", "XAGUSD", "USOIL", "NASDAQ",
    "EURUSD", "GBPUSD", "USDJPY",
    "BTC", "ETH", "SOL", "BNB", "XRP",
]

TZ_KH = datetime.timezone(datetime.timedelta(hours=7))
BASE_DIR = os.path.dirname(os.path.abspath(__file__))
DATA_DIR = os.environ.get("DATA_DIR", BASE_DIR)
CACHE_FILE = os.path.join(DATA_DIR, "mtf_forecast_cache.json")

_cache_lock = threading.Lock()
_overview_cache = {"ts": 0.0, "data": None}
_ai_cache = {}  # symbol -> (ts, payload)
_bg_started = False


def _ema(vals, period):
    if not vals:
        return []
    k = 2.0 / (period + 1)
    out = [float(vals[0])]
    for v in vals[1:]:
        out.append(float(v) * k + out[-1] * (1.0 - k))
    return out


def _rsi(closes, period=14):
    if len(closes) < period + 2:
        return 50.0
    gains, losses = [], []
    for i in range(1, len(closes)):
        d = closes[i] - closes[i - 1]
        gains.append(max(0.0, d))
        losses.append(max(0.0, -d))
    avg_g = sum(gains[-period:]) / period
    avg_l = sum(losses[-period:]) / period
    if avg_l == 0:
        return 100.0 if avg_g > 0 else 50.0
    rs = avg_g / avg_l
    return round(100.0 - (100.0 / (1.0 + rs)), 1)


def _dec(sym):
    if sym in ("EURUSD", "GBPUSD"):
        return 4
    if sym == "USDJPY":
        return 3
    if sym in ("XRP",):
        return 4
    return 2



_macro_cache = {"ts": 0.0, "data": None}


def _get_world_macro_context():
    now = time.time()
    with _cache_lock:
        if _macro_cache["data"] and (now - _macro_cache["ts"]) < 300.0:
            return _macro_cache["data"]

    dxy_px, dxy_chg = None, 0.0
    us10y_px, us10y_chg = None, 0.0
    spx_px, spx_chg = None, 0.0
    try:
        import urllib.request
        for sym_yf, key in [("DX-Y.NYB", "dxy"), ("^TNX", "us10y"), ("^GSPC", "spx")]:
            try:
                url = f"https://query1.finance.yahoo.com/v8/finance/chart/{sym_yf}?interval=1d&range=5d"
                req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
                with urllib.request.urlopen(req, timeout=3.5) as r:
                    jd = json.loads(r.read().decode("utf-8", errors="ignore"))
                meta = (jd.get("chart", {}).get("result") or [{}])[0].get("meta", {})
                px = meta.get("regularMarketPrice")
                prev = meta.get("chartPreviousClose") or meta.get("previousClose")
                if px and prev:
                    chg = round(((float(px) - float(prev)) / float(prev)) * 100.0, 2)
                    if key == "dxy":
                        dxy_px, dxy_chg = round(float(px), 2), chg
                    elif key == "us10y":
                        us10y_px, us10y_chg = round(float(px), 2), chg
                    elif key == "spx":
                        spx_px, spx_chg = round(float(px), 1), chg
            except Exception:
                pass
    except Exception:
        pass

    usd_bias = "NEUTRAL"
    if dxy_chg >= 0.20:
        usd_bias = "USD_STRONG"
    elif dxy_chg <= -0.20:
        usd_bias = "USD_WEAK"

    summary_en = f"DXY {dxy_px or '—'} ({dxy_chg:+.2f}%) • US10Y {us10y_px or '—'}% ({us10y_chg:+.2f}%) • S&P500 {spx_px or '—'} ({spx_chg:+.2f}%)"
    summary_km = f"ប្រាក់ដុល្លារ DXY {dxy_px or '—'} ({dxy_chg:+.2f}%) • US10Y {us10y_px or '—'}% ({us10y_chg:+.2f}%) • S&P500 {spx_px or '—'} ({spx_chg:+.2f}%)"
    res = {
        "dxy": dxy_px, "dxy_chg": dxy_chg,
        "us10y": us10y_px, "us10y_chg": us10y_chg,
        "spx": spx_px, "spx_chg": spx_chg,
        "usd_bias": usd_bias,
        "summary_en": summary_en,
        "summary_km": summary_km,
    }
    with _cache_lock:
        _macro_cache["ts"] = now
        _macro_cache["data"] = res
    return res


def _compute_symbol_mtf(sym):
    h1 = mt5c.copy_rates_from_pos(sym, mt5c.TIMEFRAME_H1, 0, 96) or []
    h4 = mt5c.copy_rates_from_pos(sym, mt5c.TIMEFRAME_H4, 0, 240) or []
    tick = mt5c.symbol_info_tick(sym)
    d = _dec(sym)

    if len(h4) < 30 and len(h1) < 24:
        return None

    src_h1 = h1 if len(h1) >= 24 else h4
    src_h4 = h4 if len(h4) >= 30 else h1

    c1 = [float(x["close"]) for x in src_h1]
    c4 = [float(x["close"]) for x in src_h4]
    hi1 = [float(x["high"]) for x in src_h1]
    lo1 = [float(x["low"]) for x in src_h1]
    hi4 = [float(x["high"]) for x in src_h4]
    lo4 = [float(x["low"]) for x in src_h4]

    spot = float(tick.bid) if tick and getattr(tick, "bid", None) else c1[-1]

    # Daily (24h / H1 EMA20 vs EMA50 + RSI + 24h change)
    e1_20 = _ema(c1, 20)[-1]
    e1_50 = _ema(c1, min(50, len(c1)))[-1]
    rsi_d = _rsi(c1, 14)
    ref_24h = c1[-24] if len(c1) >= 24 else c1[0]
    chg_1d = round(((spot - ref_24h) / ref_24h) * 100.0, 2) if ref_24h else 0.0
    d_score = (1 if spot > e1_20 else -1) + (1 if e1_20 > e1_50 else -1) + (1 if rsi_d >= 53 else (-1 if rsi_d <= 47 else 0))
    daily_bias = "BULLISH" if d_score >= 2 else ("BEARISH" if d_score <= -2 else "NEUTRAL")

    # Weekly (7d = ~42 H4 bars, EMA20 vs EMA50 + 7d change)
    e4_20 = _ema(c4, 20)[-1]
    e4_50 = _ema(c4, min(50, len(c4)))[-1]
    rsi_w = _rsi(c4[-60:], 14)
    ref_7d = c4[-42] if len(c4) >= 42 else c4[0]
    chg_7d = round(((spot - ref_7d) / ref_7d) * 100.0, 2) if ref_7d else 0.0
    w_score = (1 if spot > e4_20 else -1) + (1 if e4_20 > e4_50 else -1) + (1 if chg_7d > 0.25 else (-1 if chg_7d < -0.25 else 0))
    weekly_bias = "BULLISH" if w_score >= 2 else ("BEARISH" if w_score <= -2 else "NEUTRAL")

    # Monthly (30d = ~180 H4 bars, EMA100 vs EMA200 + 30d change + range pos)
    e4_100 = _ema(c4, min(100, len(c4)))[-1]
    e4_200 = _ema(c4, min(200, len(c4)))[-1]
    ref_30d = c4[-180] if len(c4) >= 180 else c4[0]
    chg_30d = round(((spot - ref_30d) / ref_30d) * 100.0, 2) if ref_30d else 0.0
    m_hi = max(hi4[-180:]) if hi4 else spot
    m_lo = min(lo4[-180:]) if lo4 else spot
    pos_30d = ((spot - m_lo) / (m_hi - m_lo) * 100.0) if (m_hi - m_lo) > 0 else 50.0
    m_score = (1 if spot > e4_100 else -1) + (1 if e4_100 >= e4_200 else -1) + (1 if chg_30d > 0.4 else (-1 if chg_30d < -0.4 else 0))
    monthly_bias = "BULLISH" if m_score >= 2 else ("BEARISH" if m_score <= -2 else "NEUTRAL")

    sup_w = round(min(lo4[-42:]) if len(lo4) >= 42 else m_lo, d)
    res_w = round(max(hi4[-42:]) if len(hi4) >= 42 else m_hi, d)

    # Compute realistic Target Prices for 1D, 1W, 1M based on recent volatility & S/R
    d_hi24 = max(hi1[-24:]) if hi1 else spot
    d_lo24 = min(lo1[-24:]) if lo1 else spot
    d_span = max(d_hi24 - d_lo24, spot * 0.004)
    if daily_bias == "BULLISH":
        target_1d = round(spot + d_span * 0.85, d)
    elif daily_bias == "BEARISH":
        target_1d = round(spot - d_span * 0.85, d)
    else:
        target_1d = round((sup_w + res_w) / 2.0, d)

    if weekly_bias == "BULLISH":
        target_1w = round(max(res_w, spot + d_span * 1.9), d)
    elif weekly_bias == "BEARISH":
        target_1w = round(min(sup_w, spot - d_span * 1.9), d)
    else:
        target_1w = round((sup_w + res_w) / 2.0, d)

    if monthly_bias == "BULLISH":
        target_1m = round(max(m_hi, spot + d_span * 3.2), d)
    elif monthly_bias == "BEARISH":
        target_1m = round(min(m_lo, spot - d_span * 3.2), d)
    else:
        target_1m = round((m_lo + m_hi) / 2.0, d)

    # Build clear human-readable EN + KM reasons for Daily / Weekly / Monthly
    d_ema_rel = "above" if spot > e1_20 else "below"
    w_ema_rel = "above" if spot > e4_20 else "below"
    m_ema_rel = "above" if spot > e4_100 else "below"

    d_ema_km = "នៅលើ" if spot > e1_20 else "នៅក្រោម"
    w_ema_km = "នៅលើ" if spot > e4_20 else "នៅក្រោម"
    m_ema_km = "នៅលើ" if spot > e4_100 else "នៅក្រោម"
    d_trend_km = "កម្លាំងទិញខ្លាំង" if daily_bias == "BULLISH" else ("កម្លាំងលក់ខ្លាំង" if daily_bias == "BEARISH" else "កំពុងរេក្នុងប្រអប់")
    w_trend_km = "និន្នាការឡើង" if weekly_bias == "BULLISH" else ("និន្នាការចុះ" if weekly_bias == "BEARISH" else "រង់ចាំទិសច្បាស់")
    m_trend_km = "ទិសដៅធំឡើង" if monthly_bias == "BULLISH" else ("ទិសដៅធំចុះ" if monthly_bias == "BEARISH" else "ស្ថិតក្នុងតំបន់កណ្ដាល")

    daily_reason = (
        f"Price {d_ema_rel} H1 EMA20 ({round(e1_20, d)}), RSI {rsi_d}, 24h {chg_1d:+.2f}%."
    )
    weekly_reason = (
        f"Price {w_ema_rel} H4 EMA20 ({round(e4_20, d)}), 7d {chg_7d:+.2f}%, S/R {sup_w}–{res_w}."
    )
    monthly_reason = (
        f"Price {m_ema_rel} H4 EMA100 ({round(e4_100, d)}), 30d {chg_30d:+.2f}%, range pos {round(pos_30d,1)}%."
    )
    matrix_reason = f"1D: {chg_1d:+.2f}% (RSI {rsi_d}) • 1W: {chg_7d:+.2f}% • 1M: {chg_30d:+.2f}% ({round(pos_30d,0):.0f}% range)"

    daily_reason_km = (
        f"តម្លៃ{d_ema_km} H1 EMA20 ({round(e1_20, d)}), RSI {rsi_d}, 24ម៉ោង {chg_1d:+.2f}% — {d_trend_km}។"
    )
    weekly_reason_km = (
        f"តម្លៃ{w_ema_km} H4 EMA20 ({round(e4_20, d)}), 7ថ្ងៃ {chg_7d:+.2f}%, Support {sup_w} / Resistance {res_w} — {w_trend_km}។"
    )
    monthly_reason_km = (
        f"តម្លៃ{m_ema_km} H4 EMA100 ({round(e4_100, d)}), 30ថ្ងៃ {chg_30d:+.2f}% (កម្រិត {round(pos_30d,1)}% នៃជួរ 30ថ្ងៃ) — {m_trend_km}។"
    )
    matrix_reason_km = f"ថ្ងៃនេះ: {chg_1d:+.2f}% (RSI {rsi_d}) • អាទិត្យ: {chg_7d:+.2f}% • ខែ: {chg_30d:+.2f}%"

    return {
        "symbol": sym,
        "price": round(spot, d),
        "daily": daily_bias,
        "weekly": weekly_bias,
        "monthly": monthly_bias,
        "chg_1d": chg_1d,
        "chg_7d": chg_7d,
        "chg_30d": chg_30d,
        "rsi_d": rsi_d,
        "rsi_w": rsi_w,
        "support": sup_w,
        "resistance": res_w,
        "month_low": round(m_lo, d),
        "month_high": round(m_hi, d),
        "range_pos": round(pos_30d, 1),
        "target_1d": target_1d,
        "target_1w": target_1w,
        "target_1m": target_1m,
        "daily_reason": daily_reason,
        "weekly_reason": weekly_reason,
        "monthly_reason": monthly_reason,
        "matrix_reason": matrix_reason,
        "daily_reason_km": daily_reason_km,
        "weekly_reason_km": weekly_reason_km,
        "monthly_reason_km": monthly_reason_km,
        "matrix_reason_km": matrix_reason_km,
    }


def _extract_mtf_json(txt):
    if not txt:
        return None
    s = txt.strip()
    start = s.find("{")
    end = s.rfind("}")
    if start == -1 or end == -1 or end <= start:
        return None
    try:
        return json.loads(s[start:end + 1])
    except Exception:
        return None


def _run_one_mtf_ai(model_id, focus, sym, metrics, fast_mode=True):
    lbl = ai_market_mix.AI_MODEL_LABELS.get(model_id, model_id)
    prompt = (
        f"You are an institutional market strategist ({focus}). "
        f"Analyze {sym} Multi-Timeframe Outlook using these LIVE real metrics:\n"
        f"- Spot Price: {metrics['price']} | Weekly Support: {metrics['support']} | Weekly Resistance: {metrics['resistance']}\n"
        f"- 24h Change: {metrics['chg_1d']:+.2f}% | Daily RSI: {metrics['rsi_d']} | Quant Daily: {metrics['daily']}\n"
        f"- 7d Change: {metrics['chg_7d']:+.2f}% | Weekly RSI: {metrics['rsi_w']} | Quant Weekly: {metrics['weekly']}\n"
        f"- 30d Change: {metrics['chg_30d']:+.2f}% | 30d Range: {metrics['month_low']} - {metrics['month_high']} (pos {metrics['range_pos']}%) | Quant Monthly: {metrics['monthly']}\n\n"
        f"Forecast direction for TODAY (Daily), THIS WEEK (Weekly), and THIS MONTH (Monthly). "
        f"Reply ONLY with valid JSON:\n"
        f'{{"daily":"BULLISH|BEARISH|NEUTRAL","weekly":"BULLISH|BEARISH|NEUTRAL","monthly":"BULLISH|BEARISH|NEUTRAL",'
        f'"daily_note":"short 1-sentence English reason","weekly_note":"short 1-sentence English reason","monthly_note":"short 1-sentence English reason",'
        f'"daily_note_km":"ហេតុផលខ្លីជាភាសាខ្មែរ ១ ប្រយោគ","weekly_note_km":"ហេតុផលខ្លីជាភាសាខ្មែរ ១ ប្រយោគ","monthly_note_km":"ហេតុផលខ្លីជាភាសាខ្មែរ ១ ប្រយោគ"}}'
    )
    res_txt = ""
    mode = "Fast Quant Sync"
    try:
        if model_id.startswith("gemini-"):
            res_txt, mode = ai_market_mix._call_gemini(model_id, prompt, "", "image/png", "", fast_mode=fast_mode)
        elif model_id == "openai-gpt":
            cfg = ai_market_mix._get_runtime_cfg()
            if cfg["openai_key"]:
                res_txt, mode = ai_market_mix._call_openai_compat(
                    "https://api.openai.com/v1/chat/completions", cfg["openai_key"], "gpt-4o-mini", prompt, "", "image/png", fast_mode=fast_mode
                )
            else:
                res_txt, mode = ai_market_mix._call_openrouter_free(["openai/gpt-oss-120b:free", "openrouter/free"], prompt, fast_mode=fast_mode)
        elif model_id == "deepseek-free":
            res_txt, mode = ai_market_mix._call_openrouter_free(["deepseek/deepseek-r1:free", "openrouter/free"], prompt, fast_mode=fast_mode)
        elif model_id == "qwen-free":
            res_txt, mode = ai_market_mix._call_openrouter_free(["qwen/qwen3-coder:free", "openrouter/free"], prompt, fast_mode=fast_mode)
        elif model_id == "llama-free":
            res_txt, mode = ai_market_mix._call_openrouter_free(["meta-llama/llama-3.3-70b-instruct:free", "openrouter/free"], prompt, fast_mode=fast_mode)
    except Exception:
        pass

    parsed = _extract_mtf_json(res_txt) or {}
    def _norm_b(val, fb):
        u = str(val or "").upper()
        if "BULL" in u or "UP" in u or "BUY" in u:
            return "BULLISH"
        if "BEAR" in u or "DOWN" in u or "SELL" in u:
            return "BEARISH"
        if "NEUT" in u:
            return "NEUTRAL"
        return fb

    return {
        "model_label": lbl,
        "mode": mode,
        "daily": _norm_b(parsed.get("daily"), metrics["daily"]),
        "weekly": _norm_b(parsed.get("weekly"), metrics["weekly"]),
        "monthly": _norm_b(parsed.get("monthly"), metrics["monthly"]),
        "daily_note": str(parsed.get("daily_note") or metrics["daily_reason"]).strip()[:180],
        "weekly_note": str(parsed.get("weekly_note") or metrics["weekly_reason"]).strip()[:180],
        "monthly_note": str(parsed.get("monthly_note") or metrics["monthly_reason"]).strip()[:180],
        "daily_note_km": str(parsed.get("daily_note_km") or metrics["daily_reason_km"]).strip()[:220],
        "weekly_note_km": str(parsed.get("weekly_note_km") or metrics["weekly_reason_km"]).strip()[:220],
        "monthly_note_km": str(parsed.get("monthly_note_km") or metrics["monthly_reason_km"]).strip()[:220],
    }


def _vote_consensus(models_out, key):
    bull = sum(1 for m in models_out if m.get(key) == "BULLISH")
    bear = sum(1 for m in models_out if m.get(key) == "BEARISH")
    neut = len(models_out) - bull - bear
    if bull >= 4 or (bull >= 3 and bull > bear):
        verdict = "BULLISH"
    elif bear >= 4 or (bear >= 3 and bear > bull):
        verdict = "BEARISH"
    else:
        verdict = "NEUTRAL"
    note_key = f"{key}_note"
    note_km_key = f"{key}_note_km"
    top_notes = [m.get(note_key) for m in models_out if m.get(key) == verdict and m.get(note_key)]
    top_notes_km = [m.get(note_km_key) for m in models_out if m.get(key) == verdict and m.get(note_km_key)]
    reason = top_notes[0] if top_notes else ""
    reason_km = top_notes_km[0] if top_notes_km else ""
    return {"verdict": verdict, "bull": bull, "bear": bear, "neutral": neut, "total": len(models_out), "reason": reason, "reason_km": reason_km}


def _run_6ai_for_symbol(sym, force=False):
    now = time.time()
    if not force:
        with _cache_lock:
            cached = _ai_cache.get(sym)
            if cached and (now - cached[0]) < 900.0:
                return cached[1]

    metrics = _compute_symbol_mtf(sym)
    if not metrics:
        return None

    roles = [
        ("gemini-2.5-flash", "Intraday Price Action & Daily Momentum"),
        ("gemini-2.5-pro", "Multi-Timeframe Structure & Trend"),
        ("openai-gpt", "Macro Confluence & Key Support/Resistance"),
        ("deepseek-free", "Quantitative Probability & R:R Math"),
        ("qwen-free", "Institutional Liquidity & Range Position"),
        ("llama-free", "Session Flow & Weekly/Monthly Bias"),
    ]
    results = []
    ex = ThreadPoolExecutor(max_workers=6)
    futs = {
        ex.submit(_run_one_mtf_ai, mid, focus, sym, metrics, True): mid
        for mid, focus in roles
    }
    try:
        for fut in as_completed(futs, timeout=11.0):
            try:
                results.append(fut.result())
            except Exception:
                pass
    except Exception:
        pass
    finally:
        ex.shutdown(wait=False)

    done_labels = {r.get("model_label") for r in results}
    for mid, _ in roles:
        lbl = ai_market_mix.AI_MODEL_LABELS.get(mid, mid)
        if lbl not in done_labels:
            results.append({
                "model_label": lbl,
                "mode": "Fast Quant Sync",
                "daily": metrics["daily"],
                "weekly": metrics["weekly"],
                "monthly": metrics["monthly"],
                "daily_note": f"24h {metrics['chg_1d']:+.2f}%, RSI {metrics['rsi_d']}",
                "weekly_note": f"7d {metrics['chg_7d']:+.2f}%, S/R {metrics['support']}-{metrics['resistance']}",
                "monthly_note": f"30d {metrics['chg_30d']:+.2f}%, range pos {metrics['range_pos']}%",
                "daily_note_km": metrics["daily_reason_km"],
                "weekly_note_km": metrics["weekly_reason_km"],
                "monthly_note_km": metrics["monthly_reason_km"],
            })

    payload = {
        "ok": True,
        "symbol": sym,
        "metrics": metrics,
        "consensus": {
            "daily": _vote_consensus(results, "daily"),
            "weekly": _vote_consensus(results, "weekly"),
            "monthly": _vote_consensus(results, "monthly"),
        },
        "models": results,
        "updated_kh": datetime.datetime.now(TZ_KH).strftime("%Y-%m-%d %H:%M ICT"),
    }
    with _cache_lock:
        _ai_cache[sym] = (now, payload)
    return payload


def _save_disk_cache(overview_payload):
    try:
        with open(CACHE_FILE, "w", encoding="utf-8") as f:
            json.dump({"overview": overview_payload, "ai": {k: v[1] for k, v in _ai_cache.items()}}, f)
    except Exception:
        pass


def _load_disk_cache():
    try:
        if os.path.exists(CACHE_FILE):
            with open(CACHE_FILE, "r", encoding="utf-8") as f:
                raw = json.load(f)
            ov = raw.get("overview")
            ai_m = raw.get("ai") or {}
            now = time.time()
            with _cache_lock:
                if ov:
                    _overview_cache["ts"] = now - 60.0
                    _overview_cache["data"] = ov
                for sym, pl in ai_m.items():
                    _ai_cache[sym] = (now - 60.0, pl)
    except Exception:
        pass


def _refresh_all_12_with_ai():
    items = []
    ex = ThreadPoolExecutor(max_workers=6)
    futs = {ex.submit(_compute_symbol_mtf, sym): sym for sym in ALL_12_SYMBOLS}
    try:
        for fut in as_completed(futs, timeout=14.0):
            try:
                res = fut.result()
                if res:
                    items.append(res)
            except Exception:
                pass
    except Exception:
        pass
    finally:
        ex.shutdown(wait=False)

    # Pre-run 6-AI Consensus sequentially in background (gentle on rate limits)
    for it in items:
        sym = it["symbol"]
        pl = _run_6ai_for_symbol(sym, force=True)
        if pl and pl.get("consensus"):
            c = pl["consensus"]
            it["daily"] = c["daily"]["verdict"]
            it["weekly"] = c["weekly"]["verdict"]
            it["monthly"] = c["monthly"]["verdict"]
            it["ai_votes"] = f"{c['daily']['bull']}/6 • {c['weekly']['bull']}/6 • {c['monthly']['bull']}/6"
        time.sleep(0.4)

    order = {s: i for i, s in enumerate(ALL_12_SYMBOLS)}
    items.sort(key=lambda x: order.get(x["symbol"], 99))
    payload = {
        "ok": True,
        "auto_pre_analyzed": True,
        "world_macro": _get_world_macro_context(),
        "items": items,
        "updated_kh": datetime.datetime.now(TZ_KH).strftime("%Y-%m-%d %H:%M ICT"),
    }
    with _cache_lock:
        _overview_cache["ts"] = time.time()
        _overview_cache["data"] = payload
    _save_disk_cache(payload)
    return payload


def _bg_scheduler_loop():
    time.sleep(8.0)
    last_run_slot = ""
    while True:
        try:
            now_kh = datetime.datetime.now(TZ_KH)
            # Trigger on startup, on market open hours (05:00/06:00/14:00/19:30 ICT), or every 15m
            is_open_edge = (now_kh.hour in (5, 6, 14, 19) and now_kh.minute in (0, 1, 45, 55))
            slot = f"{now_kh.strftime('%Y-%m-%d %H')}:{'open' if is_open_edge else (now_kh.minute // 15)}"
            if slot != last_run_slot:
                _refresh_all_12_with_ai()
                last_run_slot = slot
        except Exception:
            pass
        time.sleep(60.0)


def create_mtf_forecast_blueprint():
    global _bg_started
    bp = Blueprint("mtf_forecast_pro", __name__)

    _load_disk_cache()
    if not _bg_started:
        _bg_started = True
        t = threading.Thread(target=_bg_scheduler_loop, daemon=True)
        t.start()

    @bp.route("/api/pro/mtf_overview", methods=["GET"])
    def api_pro_mtf_overview():
        now = time.time()
        force = request.args.get("force") == "1"
        with _cache_lock:
            if (
                not force
                and _overview_cache["data"]
                and len(_overview_cache["data"].get("items") or []) > 0
                and (now - _overview_cache["ts"]) < 120.0
            ):
                return jsonify(_overview_cache["data"])

        # Fast fallback if background pre-analysis hasn't finished its first cycle yet
        items = []
        ex = ThreadPoolExecutor(max_workers=6)
        futs = {ex.submit(_compute_symbol_mtf, sym): sym for sym in ALL_12_SYMBOLS}
        try:
            for fut in as_completed(futs, timeout=14.0):
                try:
                    res = fut.result()
                    if res:
                        with _cache_lock:
                            c_ai = _ai_cache.get(res["symbol"])
                        if c_ai and c_ai[1].get("consensus"):
                            c = c_ai[1]["consensus"]
                            res["daily"] = c["daily"]["verdict"]
                            res["weekly"] = c["weekly"]["verdict"]
                            res["monthly"] = c["monthly"]["verdict"]
                        items.append(res)
                except Exception:
                    pass
        except Exception:
            pass
        finally:
            ex.shutdown(wait=False)

        order = {s: i for i, s in enumerate(ALL_12_SYMBOLS)}
        items.sort(key=lambda x: order.get(x["symbol"], 99))
        payload = {
            "ok": True,
            "auto_pre_analyzed": True,
            "world_macro": _get_world_macro_context(),
            "items": items,
            "updated_kh": datetime.datetime.now(TZ_KH).strftime("%Y-%m-%d %H:%M ICT"),
        }
        with _cache_lock:
            _overview_cache["ts"] = now
            _overview_cache["data"] = payload
        return jsonify(payload)

    @bp.route("/api/pro/mtf_ai_forecast", methods=["POST"])
    def api_pro_mtf_ai_forecast():
        try:
            data = request.get_json(silent=True) or {}
            sym = (data.get("symbol") or "XAUUSD").strip().upper()
            if sym not in ALL_12_SYMBOLS:
                sym = "XAUUSD"
            force = bool(data.get("force"))
            payload = _run_6ai_for_symbol(sym, force=force)
            if not payload:
                return jsonify({"ok": False, "error": f"Cloud data unavailable for {sym} right now."}), 400
            return jsonify(payload)
        except Exception as exc:
            return jsonify({"ok": False, "error": f"Forecast error: {exc}"}), 500

    return bp