"""
AKAMAI AI SIGNAL — Order Flow Entry Confirmation Engine (Additive Module)
========================================================================
Computes real M1/M5 Order Flow Confirmation (Buy/Sell Volume Delta, Volume Ratio,
Wick Absorption/Rejection, and Entry Alignment) from live MT5/Cloud OHLCV + tick_volume.

Hooks cleanly into:
- /api/pro/order_flow?symbol=XAUUSD
- /api/state (AI Signals) -> injects `order_flow`
- /api/analyze_charts_pro (Chart Analyzer) -> injects `order_flow`
Does NOT modify app.py, signal_engine.py, or ai_market_mix.py.
"""
import json
import time
from flask import Blueprint, jsonify, request
import mt5_cloud_adapter as mt5c

_cache = {}  # sym -> (ts, payload)


def compute_order_flow(sym: str, side_hint: str = ""):
    sym = (sym or "XAUUSD").strip().upper()
    now = time.time()
    cached = _cache.get(sym)
    if cached and (now - cached[0]) < 8.0 and not side_hint:
        return cached[1]

    bars = mt5c.copy_rates_from_pos(sym, mt5c.TIMEFRAME_M1, 0, 30) or []
    if len(bars) < 10:
        return {
            "ok": False,
            "symbol": sym,
            "bias": "NEUTRAL",
            "status": "NO_DATA",
            "label_en": "Order Flow: Waiting for M1 data",
            "label_km": "Order Flow: កំពុងរង់ចាំទិន្នន័យ M1",
        }

    deltas = []
    vols = []
    for b in bars:
        o = float(b.get("open", 0))
        h = float(b.get("high", 0))
        l = float(b.get("low", 0))
        c = float(b.get("close", 0))
        v = float(b.get("tick_volume", 1) or 1)
        rng = h - l
        if rng > 0:
            # Close position in bar [-1..+1] weighted by tick_volume
            pos = ((c - l) - (h - c)) / rng
        else:
            pos = 1.0 if c > o else (-1.0 if c < o else 0.0)
        deltas.append(v * pos)
        vols.append(v)

    avg_vol_20 = sum(vols[-21:-1]) / max(1, len(vols[-21:-1]))
    vol_now = vols[-1]
    vol_ratio = round(vol_now / max(1.0, avg_vol_20), 2)

    sum_v5 = sum(vols[-5:]) or 1.0
    delta_5m = sum(deltas[-5:])
    delta_pct = round((delta_5m / sum_v5) * 100.0, 1)

    sum_v15 = sum(vols[-15:]) or 1.0
    delta_15m_pct = round((sum(deltas[-15:]) / sum_v15) * 100.0, 1)

    # Latest candle wick absorption check
    last = bars[-1]
    o, h, l, c = float(last["open"]), float(last["high"]), float(last["low"]), float(last["close"])
    rng = max(h - l, 1e-9)
    upper_wick = (h - max(o, c)) / rng
    lower_wick = (min(o, c) - l) / rng

    wick_note_en = "Balanced candles"
    wick_note_km = "ទៀនមានលំនឹង"
    if lower_wick >= 0.45 and upper_wick < 0.25:
        wick_note_en = "Lower-wick Buy absorption"
        wick_note_km = "មានកម្លាំងទិញទប់ពីក្រោម (Buy Wick)"
    elif upper_wick >= 0.45 and lower_wick < 0.25:
        wick_note_en = "Upper-wick Sell rejection"
        wick_note_km = "មានកម្លាំងលក់សង្កត់ពីលើ (Sell Wick)"

    # Determine Order Flow Bias
    if delta_pct >= 18.0 and (vol_ratio >= 0.85 or lower_wick >= 0.40):
        bias = "BULLISH"
    elif delta_pct <= -18.0 and (vol_ratio >= 0.85 or upper_wick >= 0.40):
        bias = "BEARISH"
    else:
        bias = "NEUTRAL"

    # Alignment check against side_hint (BUY / SELL)
    sh = (side_hint or "").strip().upper()
    aligned = None
    if sh in ("BUY", "SELL"):
        aligned = (sh == "BUY" and bias == "BULLISH") or (sh == "SELL" and bias == "BEARISH")

    if vol_ratio < 0.55:
        status = "LOW_VOL"
        label_en = f"Low Vol ({vol_ratio}x avg) • Delta {delta_pct:+.0f}% • {wick_note_en}"
        label_km = f"Volume ខ្សោយ ({vol_ratio}x) • Delta {delta_pct:+.0f}% • {wick_note_km}"
    elif bias == "BULLISH":
        status = "BULL_CONFIRMED"
        label_en = f"Bullish Flow ({delta_pct:+.0f}% 5m Delta • {vol_ratio}x Vol • {wick_note_en})"
        label_km = f"Order Flow ឡើង ({delta_pct:+.0f}% Delta • {vol_ratio}x Vol • {wick_note_km})"
    elif bias == "BEARISH":
        status = "BEAR_CONFIRMED"
        label_en = f"Bearish Flow ({delta_pct:+.0f}% 5m Delta • {vol_ratio}x Vol • {wick_note_en})"
        label_km = f"Order Flow ចុះ ({delta_pct:+.0f}% Delta • {vol_ratio}x Vol • {wick_note_km})"
    else:
        status = "NEUTRAL"
        label_en = f"Neutral Flow ({delta_pct:+.0f}% 5m Delta • {vol_ratio}x Vol • {wick_note_en})"
        label_km = f"Order Flow រេ ({delta_pct:+.0f}% Delta • {vol_ratio}x Vol • {wick_note_km})"

    res = {
        "ok": True,
        "symbol": sym,
        "bias": bias,
        "status": status,
        "aligned": aligned,
        "delta_5m_pct": delta_pct,
        "delta_15m_pct": delta_15m_pct,
        "vol_ratio": vol_ratio,
        "wick_note_en": wick_note_en,
        "wick_note_km": wick_note_km,
        "label_en": label_en,
        "label_km": label_km,
    }
    if not side_hint:
        _cache[sym] = (now, res)
    return res


def create_order_flow_blueprint(flask_app=None):
    bp = Blueprint("order_flow_pro", __name__)

    @bp.route("/api/pro/order_flow", methods=["GET"])
    def api_order_flow():
        sym = (request.args.get("symbol") or "XAUUSD").strip().upper()
        side = (request.args.get("side") or "").strip().upper()
        return jsonify(compute_order_flow(sym, side_hint=side))

    if flask_app is not None:
        @flask_app.after_request
        def _inject_order_flow(response):
            try:
                path = request.path or ""
                if response.status_code == 200 and response.is_json and path in ("/api/state", "/api/analyze_charts_pro"):
                    data = response.get_json(silent=True)
                    if isinstance(data, dict):
                        sym = (data.get("symbol") or request.args.get("symbol") or "XAUUSD").upper()
                        side_hint = ""
                        if path == "/api/state" and isinstance(data.get("latest"), dict):
                            side_hint = str(data["latest"].get("side") or "")
                        elif path == "/api/analyze_charts_pro":
                            side_hint = str(data.get("side") or "")
                        of = compute_order_flow(sym, side_hint=side_hint)
                        data["order_flow"] = of
                        response.set_data(json.dumps(data))
            except Exception:
                pass
            return response

    return bp