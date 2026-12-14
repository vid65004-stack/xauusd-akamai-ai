"""
AKAMAI AI SIGNAL — Live Candlestick & Chart Pattern Scanner + Cheat Sheet
==========================================================================
Additive Blueprint (/api/pro/pattern_scan, /api/pro/pattern_library).
Detects real-time Candlestick, Price Action, Reversal, Continuation, Bilateral,
and Trend patterns on all 12 charts using live OHLC data from mt5_cloud_adapter,
with full bilingual English + Khmer explanations.
"""
import datetime
import time
from flask import Blueprint, jsonify, request

import mt5_cloud_adapter as mt5

TZ_KH = datetime.timezone(datetime.timedelta(hours=7))

ALL_12_SYMBOLS = [
    "XAUUSD", "BTC", "ETH", "SOL", "BNB", "XRP",
    "XAGUSD", "USOIL", "NASDAQ", "EURUSD", "GBPUSD", "USDJPY",
]

TF_CONST = {
    "M5": mt5.TIMEFRAME_M5,
    "M15": mt5.TIMEFRAME_M15,
    "H1": mt5.TIMEFRAME_H1,
    "H4": mt5.TIMEFRAME_H4,
}

_scan_cache = {}  # (sym, tf) -> (ts, payload)


def _dec(sym):
    s = str(sym or "XAUUSD").upper()
    if s in ("EURUSD", "GBPUSD"):
        return 5
    if s == "XRP":
        return 4
    if s in ("USDJPY", "XAGUSD"):
        return 3
    return 2


def _candle_metrics(c):
    o = float(c["open"])
    h = float(c["high"])
    l = float(c["low"])
    cl = float(c["close"])
    rng = max(h - l, 1e-9)
    body = abs(cl - o)
    upper = h - max(o, cl)
    lower = min(o, cl) - l
    bull = cl >= o
    return {
        "o": o, "h": h, "l": l, "c": cl,
        "rng": rng, "body": body, "upper": upper, "lower": lower,
        "bull": bull, "body_pct": body / rng,
        "upper_pct": upper / rng, "lower_pct": lower / rng,
    }


def _find_swings(bars, left=2, right=2):
    highs, lows = [], []
    n = len(bars)
    for i in range(left, n - right):
        hi = float(bars[i]["high"])
        lo = float(bars[i]["low"])
        if all(hi >= float(bars[j]["high"]) for j in range(i - left, i + right + 1) if j != i):
            highs.append((i, hi))
        if all(lo <= float(bars[j]["low"]) for j in range(i - left, i + right + 1) if j != i):
            lows.append((i, lo))
    return highs, lows


def _trend_context(bars):
    if len(bars) < 20:
        return "SIDEWAYS", "Sideways Trend", "និន្នាការដើរទទឹង (Sideways)"
    closes = [float(b["close"]) for b in bars]
    avg_early = sum(closes[-20:-10]) / 10.0
    avg_late = sum(closes[-10:]) / 10.0
    diff_pct = ((avg_late - avg_early) / max(avg_early, 1e-9)) * 100.0
    highs, lows = _find_swings(bars[-30:], 2, 2)
    hh = len(highs) >= 2 and highs[-1][1] > highs[-2][1]
    hl = len(lows) >= 2 and lows[-1][1] > lows[-2][1]
    lh = len(highs) >= 2 and highs[-1][1] < highs[-2][1]
    ll = len(lows) >= 2 and lows[-1][1] < lows[-2][1]
    if (hh and hl) or diff_pct > 0.25:
        return "UPTREND", "Uptrend (Higher Highs & Higher Lows)", "និន្នាការឡើង (កំពូលខ្ពស់ជាងមុន & បាតខ្ពស់ជាងមុន)"
    if (lh and ll) or diff_pct < -0.25:
        return "DOWNTREND", "Downtrend (Lower Highs & Lower Lows)", "និន្នាការចុះ (កំពូលទាបជាងមុន & បាតទាបជាងមុន)"
    return "SIDEWAYS", "Sideways / Range Trend", "និន្នាការរេក្នុងប្រអប់ (Sideways)"


def _detect_candlestick_patterns(bars, trend_dir):
    found = []
    if len(bars) < 5:
        return found

    # Check last 3 closed candles for single/multi patterns
    m0 = _candle_metrics(bars[-2])  # latest closed candle
    m1 = _candle_metrics(bars[-3])  # previous closed
    m2 = _candle_metrics(bars[-4])  # 2 bars before

    # 1. Hammer (Bullish)
    if m0["body_pct"] <= 0.35 and m0["lower"] >= max(m0["body"] * 2.0, m0["rng"] * 0.55) and m0["upper_pct"] <= 0.15:
        if trend_dir == "DOWNTREND":
            found.append({
                "name": "Hammer",
                "name_km": "ញញួរ (Hammer)",
                "category": "Single Candle (Bullish)",
                "bias": "BULLISH",
                "confidence": 82,
                "reason": "Small body at top with long lower wick (>=2x body) after downtrend — strong buyer rejection; wait for next bullish confirmation.",
                "reason_km": "ខ្លួនតូចនៅខាងលើ ជើងក្រោមវែង (>=2x ខ្លួន) បន្ទាប់ពីនិន្នាការចុះ — បង្ហាញការរុញទិញឡើងវិញ (រង់ចាំទៀនបៃតងបន្ទាប់បញ្ជាក់)។",
            })
        else:
            found.append({
                "name": "Bullish Pin Bar",
                "name_km": "Pin Bar ឡើង (Bullish Pin Bar)",
                "category": "Price Action",
                "bias": "BULLISH",
                "confidence": 76,
                "reason": "Long lower rejection wick showing strong demand below.",
                "reason_km": "ជើងក្រោមវែងបង្ហាញពីកម្លាំងទិញការពារតម្លៃខាងក្រោម។",
            })

    # 2. Inverted Hammer / Shooting Star
    if m0["body_pct"] <= 0.35 and m0["upper"] >= max(m0["body"] * 2.0, m0["rng"] * 0.55) and m0["lower_pct"] <= 0.15:
        if trend_dir == "DOWNTREND":
            found.append({
                "name": "Inverted Hammer",
                "name_km": "ញញួរផ្កាប់ (Inverted Hammer)",
                "category": "Single Candle (Bullish)",
                "bias": "BULLISH",
                "confidence": 74,
                "reason": "Small body at bottom with long upper wick at support — early buying pressure; confirm with next bullish candle.",
                "reason_km": "ខ្លួនតូចនៅខាងក្រោម កន្ទុយលើវែងនៅតំបន់ Support — ចាប់ផ្ដើមមានកម្លាំងទិញ (រង់ចាំទៀនបៃតងបន្ទាប់)។",
            })
        elif trend_dir == "UPTREND":
            found.append({
                "name": "Shooting Star",
                "name_km": "ផ្កាយធ្លាក់ (Shooting Star)",
                "category": "Single Candle (Bearish)",
                "bias": "BEARISH",
                "confidence": 82,
                "reason": "Long upper wick (>=2x body) after uptrend — rejection of higher prices; wait for bearish confirmation.",
                "reason_km": "កន្ទុយលើវែង (>=2x ខ្លួន) ក្រោយនិន្នាការឡើង — បដិសេធតម្លៃខ្ពស់ អាចត្រឡប់ចុះ (រង់ចាំទៀនក្រហមបញ្ជាក់)។",
            })
        else:
            found.append({
                "name": "Bearish Pin Bar",
                "name_km": "Pin Bar ចុះ (Bearish Pin Bar)",
                "category": "Price Action",
                "bias": "BEARISH",
                "confidence": 74,
                "reason": "Long upper rejection wick showing selling pressure above.",
                "reason_km": "កន្ទុយលើវែងបង្ហាញពីកម្លាំងលក់សង្កត់ពីខាងលើ។",
            })

    # 3. Doji / Dragonfly Doji / Gravestone Doji / Spinning Top
    if m0["body_pct"] <= 0.12:
        if m0["lower_pct"] >= 0.60 and m0["upper_pct"] <= 0.15:
            found.append({
                "name": "Dragonfly Doji",
                "name_km": "Doji កន្ទុំរុយ (Dragonfly Doji)",
                "category": "Single Candle (Bullish)",
                "bias": "BULLISH",
                "confidence": 80,
                "reason": "Open/High/Close near top with long lower wick — strong bullish reversal signal near support.",
                "reason_km": "តម្លៃបើក/ខ្ពស់/បិទនៅលើដូចគ្នា ជើងក្រោមវែង — សញ្ញាត្រឡប់ឡើងខ្លាំងនៅតំបន់ Support ។",
            })
        elif m0["upper_pct"] >= 0.60 and m0["lower_pct"] <= 0.15:
            found.append({
                "name": "Gravestone Doji",
                "name_km": "Doji ផ្នូរ (Gravestone Doji)",
                "category": "Single Candle (Bearish)",
                "bias": "BEARISH",
                "confidence": 80,
                "reason": "Open/Low/Close near bottom with long upper wick — strong bearish reversal signal near resistance.",
                "reason_km": "តម្លៃបើក/ទាប/បិទនៅក្រោមដូចគ្នា កន្ទុយលើវែង — សញ្ញាត្រឡប់ចុះខ្លាំងនៅតំបន់ Resistance ។",
            })
        else:
            found.append({
                "name": "Doji",
                "name_km": "ទៀន Doji (ស្មើគ្នា)",
                "category": "Price Action",
                "bias": "NEUTRAL",
                "confidence": 70,
                "reason": "Market indecision — buyers and sellers balanced; watch breakout of Doji high/low.",
                "reason_km": "ទីផ្សារស្ទាក់ស្ទើរ កម្លាំងទិញ និងលក់ស្មើគ្នា — រង់ចាំបំបែកលើ ឬក្រោមទៀននេះ។",
            })
    elif m0["body_pct"] <= 0.28 and m0["upper_pct"] >= 0.25 and m0["lower_pct"] >= 0.25:
        found.append({
            "name": "Spinning Top",
            "name_km": "ទៀនកូនបង្វិល (Spinning Top)",
            "category": "Price Action",
            "bias": "NEUTRAL",
            "confidence": 68,
            "reason": "Small body with balanced upper/lower wicks indicating consolidation or pause.",
            "reason_km": "ខ្លួនតូច និងកន្ទុយលើក្រោមប្រហែលគ្នា បង្ហាញពីការសម្រាក ឬស្ទាក់ស្ទើរ។",
        })

    # 4. Marubozu
    if m0["body_pct"] >= 0.80:
        if m0["bull"]:
            found.append({
                "name": "Bullish Marubozu",
                "name_km": "ទៀនបៃតងពេញខ្លួន (Bullish Marubozu)",
                "category": "Price Action",
                "bias": "BULLISH",
                "confidence": 84,
                "reason": "Full-bodied bullish candle with minimal wicks — strong buyer dominance.",
                "reason_km": "ទៀនបៃតងពេញខ្លួនគ្មានកន្ទុយវែង — កម្លាំងទិញគ្រប់គ្រងទីផ្សារខ្លាំង។",
            })
        else:
            found.append({
                "name": "Bearish Marubozu",
                "name_km": "ទៀនក្រហមពេញខ្លួន (Bearish Marubozu)",
                "category": "Price Action",
                "bias": "BEARISH",
                "confidence": 84,
                "reason": "Full-bodied bearish candle with minimal wicks — strong seller dominance.",
                "reason_km": "ទៀនក្រហមពេញខ្លួនគ្មានកន្ទុយវែង — កម្លាំងលក់គ្រប់គ្រងទីផ្សារខ្លាំង។",
            })

    # 5. Engulfing & Two-Candle Reversal
    if not m1["bull"] and m0["bull"] and m0["c"] >= m1["o"] and m0["o"] <= m1["c"] and m0["body"] > m1["body"]:
        found.append({
            "name": "Bullish Engulfing",
            "name_km": "ទៀនបៃតងលេបទៀនក្រហម (Bullish Engulfing)",
            "category": "Reversal (Bullish)",
            "bias": "BULLISH",
            "confidence": 85,
            "reason": "Current bullish candle completely engulfs previous bearish body — high-probability bullish reversal.",
            "reason_km": "ទៀនបៃតងបច្ចុប្បន្នលេបគ្របលើទៀនក្រហមមុនទាំងស្រុង — សញ្ញាត្រឡប់ឡើងខ្លាំង។",
        })
    elif m1["bull"] and not m0["bull"] and m0["o"] >= m1["c"] and m0["c"] <= m1["o"] and m0["body"] > m1["body"]:
        found.append({
            "name": "Bearish Engulfing",
            "name_km": "ទៀនក្រហមលេបទៀនបៃតង (Bearish Engulfing)",
            "category": "Reversal (Bearish)",
            "bias": "BEARISH",
            "confidence": 85,
            "reason": "Current bearish candle completely engulfs previous bullish body — high-probability bearish reversal.",
            "reason_km": "ទៀនក្រហមបច្ចុប្បន្នលេបគ្របលើទៀនបៃតងមុនទាំងស្រុង — សញ្ញាត្រឡប់ចុះខ្លាំង។",
        })

    # 6. Piercing Line / Dark Cloud Cover
    mid_m1 = (m1["o"] + m1["c"]) / 2.0
    if not m1["bull"] and m0["bull"] and m0["o"] < m1["c"] and mid_m1 < m0["c"] < m1["o"]:
        found.append({
            "name": "Piercing Line",
            "name_km": "Piercing Line (ចាក់ឡើងវិញ)",
            "category": "Reversal (Bullish)",
            "bias": "BULLISH",
            "confidence": 77,
            "reason": "Bullish candle closes above 50% midpoint of prior red candle.",
            "reason_km": "ទៀនបៃតងបិទលើសពាក់កណ្ដាល (50%) នៃទៀនក្រហមមុន។",
        })
    elif m1["bull"] and not m0["bull"] and m0["o"] > m1["c"] and m1["o"] < m0["c"] < mid_m1:
        found.append({
            "name": "Dark Cloud Cover",
            "name_km": "Dark Cloud Cover (ពពកខ្មៅគ្រប)",
            "category": "Reversal (Bearish)",
            "bias": "BEARISH",
            "confidence": 77,
            "reason": "Bearish candle closes below 50% midpoint of prior green candle.",
            "reason_km": "ទៀនក្រហមបិទក្រោមពាក់កណ្ដាល (50%) នៃទៀនបៃតងមុន។",
        })

    # 7. Morning Star / Evening Star
    if not m2["bull"] and m2["body_pct"] > 0.45 and m1["body_pct"] <= 0.30 and m0["bull"] and m0["c"] >= (m2["o"] + m2["c"]) / 2.0:
        found.append({
            "name": "Morning Star",
            "name_km": "ផ្កាយព្រឹក (Morning Star)",
            "category": "Reversal (Bullish)",
            "bias": "BULLISH",
            "confidence": 86,
            "reason": "3-candle bullish reversal: strong red candle, small indecision star, strong green follow-through.",
            "reason_km": "ទម្រង់ 3 ទៀនត្រឡប់ឡើង៖ ទៀនក្រហមធំ + ទៀនតូចកណ្ដាល + ទៀនបៃតងឡើងវិញខ្លាំង។",
        })
    elif m2["bull"] and m2["body_pct"] > 0.45 and m1["body_pct"] <= 0.30 and not m0["bull"] and m0["c"] <= (m2["o"] + m2["c"]) / 2.0:
        found.append({
            "name": "Evening Star",
            "name_km": "ផ្កាយល្ងាច (Evening Star)",
            "category": "Reversal (Bearish)",
            "bias": "BEARISH",
            "confidence": 86,
            "reason": "3-candle bearish reversal: strong green candle, small indecision star, strong red drop.",
            "reason_km": "ទម្រង់ 3 ទៀនត្រឡប់ចុះ៖ ទៀនបៃតងធំ + ទៀនតូចកណ្ដាល + ទៀនក្រហមធ្លាក់ចុះខ្លាំង។",
        })

    # 8. Inside Bar / Outside Bar
    if m0["h"] <= m1["h"] and m0["l"] >= m1["l"]:
        found.append({
            "name": "Inside Bar",
            "name_km": "ទៀនខាងក្នុង (Inside Bar)",
            "category": "Price Action",
            "bias": "NEUTRAL",
            "confidence": 72,
            "reason": "Candle range contained inside previous bar — volatility squeeze before breakout.",
            "reason_km": "ទៀនថ្មីនៅក្នុងចន្លោះទៀនមុន — សញ្ញាបង្ហាប់តម្លៃមុនពេល Breakout ។",
        })
    elif m0["h"] > m1["h"] and m0["l"] < m1["l"]:
        found.append({
            "name": "Outside Bar",
            "name_km": "ទៀនខាងក្រៅ (Outside Bar)",
            "category": "Price Action",
            "bias": "BULLISH" if m0["bull"] else "BEARISH",
            "confidence": 75,
            "reason": "Engulfing high & low of previous bar with directional close.",
            "reason_km": "ទៀនថ្មីគ្របទាំង High និង Low នៃទៀនមុន បង្ហាញកម្លាំងទិញ/លក់ខ្លាំង។",
        })

    return found


def _detect_chart_patterns(bars, trend_dir):
    found = []
    if len(bars) < 36:
        return found

    recent = bars[-48:]
    highs, lows = _find_swings(recent, 2, 2)
    closes = [float(b["close"]) for b in recent]
    spot = closes[-1]
    tol = max(spot * 0.0022, 1e-6)

    # Double Bottom (W) & Triple Bottom
    if len(lows) >= 2:
        l1, l2 = lows[-2][1], lows[-1][1]
        if abs(l1 - l2) <= tol and (lows[-1][0] - lows[-2][0]) >= 4:
            if len(lows) >= 3 and abs(lows[-3][1] - l2) <= tol * 1.2:
                found.append({
                    "name": "Triple Bottom",
                    "name_km": "បាត ៣ ជាន់ (Triple Bottom)",
                    "category": "Reversal (Bullish)",
                    "bias": "BULLISH",
                    "confidence": 82,
                    "reason": "Three equal swing lows holding major support — strong bullish reversal base.",
                    "reason_km": "បាតតម្លៃ 3 ដងនៅកម្រិត Support ដូចគ្នា — គ្រឹះរឹងមាំសម្រាប់ការឡើងវិញ។",
                })
            else:
                found.append({
                    "name": "Double Bottom (W Pattern)",
                    "name_km": "បាត ២ ជាន់ (W Pattern)",
                    "category": "Reversal (Bullish)",
                    "bias": "BULLISH",
                    "confidence": 80,
                    "reason": "Two matching swing lows forming W-bottom support; watch neckline break.",
                    "reason_km": "បាតតម្លៃ 2 ដងស្មើគ្នាជារាងអក្សរ W នៅតំបន់ Support — រង់ចាំបំបែក Neckline ឡើង។",
                })

    # Double Top (M) & Triple Top
    if len(highs) >= 2:
        h1, h2 = highs[-2][1], highs[-1][1]
        if abs(h1 - h2) <= tol and (highs[-1][0] - highs[-2][0]) >= 4:
            if len(highs) >= 3 and abs(highs[-3][1] - h2) <= tol * 1.2:
                found.append({
                    "name": "Triple Top",
                    "name_km": "កំពូល ៣ ជាន់ (Triple Top)",
                    "category": "Reversal (Bearish)",
                    "bias": "BEARISH",
                    "confidence": 82,
                    "reason": "Three equal swing highs rejected at resistance — bearish reversal risk.",
                    "reason_km": "កំពូលតម្លៃ 3 ដងបុក Resistance មិនបំបែក — អាចត្រឡប់ចុះខ្លាំង។",
                })
            else:
                found.append({
                    "name": "Double Top (M Pattern)",
                    "name_km": "កំពូល ២ ជាន់ (M Pattern)",
                    "category": "Reversal (Bearish)",
                    "bias": "BEARISH",
                    "confidence": 80,
                    "reason": "Two matching swing highs forming M-top resistance; watch neckline break.",
                    "reason_km": "កំពូលតម្លៃ 2 ដងស្មើគ្នាជារាងអក្សរ M នៅ Resistance — រង់ចាំបំបែក Neckline ចុះ។",
                })

    # Head & Shoulders / Inverse Head & Shoulders
    if len(highs) >= 3:
        ls, hd, rs = highs[-3][1], highs[-2][1], highs[-1][1]
        if hd > ls + tol * 0.5 and hd > rs + tol * 0.5 and abs(ls - rs) <= tol * 1.5:
            found.append({
                "name": "Head and Shoulders",
                "name_km": "ក្បាល និងស្មា (Head & Shoulders)",
                "category": "Reversal (Bearish)",
                "bias": "BEARISH",
                "confidence": 83,
                "reason": "Higher central peak flanked by two lower shoulders — classic bearish reversal.",
                "reason_km": "កំពូលកណ្ដាលខ្ពស់ជាងស្មាឆ្វេង-ស្ដាំ — សញ្ញាត្រឡប់ចុះបែបបុរាណ។",
            })
    if len(lows) >= 3:
        ls, hd, rs = lows[-3][1], lows[-2][1], lows[-1][1]
        if hd < ls - tol * 0.5 and hd < rs - tol * 0.5 and abs(ls - rs) <= tol * 1.5:
            found.append({
                "name": "Inverse Head and Shoulders",
                "name_km": "ក្បាល និងស្មាផ្កាប់ (Inverse H&S)",
                "category": "Reversal (Bullish)",
                "bias": "BULLISH",
                "confidence": 83,
                "reason": "Deeper central trough flanked by two higher shoulders — classic bullish reversal.",
                "reason_km": "បាតកណ្ដាលជ្រៅជាងស្មាឆ្វេង-ស្ដាំ — សញ្ញាត្រឡប់ឡើងខ្លាំង។",
            })

    # Triangles, Wedges & Rectangles from last 3 swings
    if len(highs) >= 2 and len(lows) >= 2:
        dh = highs[-1][1] - highs[-2][1]
        dl = lows[-1][1] - lows[-2][1]
        flat_h = abs(dh) <= tol * 0.7
        flat_l = abs(dl) <= tol * 0.7

        if flat_h and dl > tol * 0.6:
            found.append({
                "name": "Ascending Triangle",
                "name_km": "ត្រីកោណឡើង (Ascending Triangle)",
                "category": "Continuation (Bullish)",
                "bias": "BULLISH",
                "confidence": 79,
                "reason": "Flat resistance ceiling with rising higher lows — bullish breakout pressure.",
                "reason_km": "Resistance លើរាបស្មើ ខណៈបាតក្រោមកើនខ្ពស់ឡើងជាលំដាប់ — ត្រៀម Breakout ឡើង។",
            })
        elif flat_l and dh < -tol * 0.6:
            found.append({
                "name": "Descending Triangle",
                "name_km": "ត្រីកោណចុះ (Descending Triangle)",
                "category": "Continuation (Bearish)",
                "bias": "BEARISH",
                "confidence": 79,
                "reason": "Flat support floor with lower highs pressing down — bearish breakdown pressure.",
                "reason_km": "Support ក្រោមរាបស្មើ ខណៈកំពូលលើទាបចុះជាលំដាប់ — ត្រៀម Breakout ចុះ។",
            })
        elif dh < -tol * 0.5 and dl > tol * 0.5:
            found.append({
                "name": "Symmetrical Triangle",
                "name_km": "ត្រីកោណស្មើ (Symmetrical Triangle)",
                "category": "Bilateral (Neutral)",
                "bias": "NEUTRAL",
                "confidence": 75,
                "reason": "Converging lower highs and higher lows — wait for clear breakout direction.",
                "reason_km": "តម្លៃបង្រួមចូលគ្នាទាំងលើទាំងក្រោម — រង់ចាំមើលទិស Breakout ជាក់ស្ដែង។",
            })
        elif flat_h and flat_l:
            found.append({
                "name": "Rectangle / Sideways Range",
                "name_km": "ប្រអប់រេ (Rectangle Range)",
                "category": "Bilateral (Neutral)",
                "bias": "NEUTRAL",
                "confidence": 74,
                "reason": "Price bouncing between horizontal support and resistance.",
                "reason_km": "តម្លៃរេទៅមករវាង Support និង Resistance ស្មើគ្នា។",
            })
        elif dh < -tol * 0.6 and dl < -tol * 0.6 and dh < dl:
            found.append({
                "name": "Falling Wedge",
                "name_km": "ក្រូចឆ្មារធ្លាក់ចុះ (Falling Wedge)",
                "category": "Continuation / Reversal (Bullish)",
                "bias": "BULLISH",
                "confidence": 78,
                "reason": "Downward narrowing channel — selling momentum fading before upside break.",
                "reason_km": "បន្ទាត់ទាំងពីរធ្លាក់ចុះបង្រួមចូលគ្នា — កម្លាំងលក់ខ្សោយ ងាយផ្ទុះឡើងវិញ។",
            })
        elif dh > tol * 0.6 and dl > tol * 0.6 and dl > dh:
            found.append({
                "name": "Rising Wedge",
                "name_km": "ក្រូចឆ្មារកើនឡើង (Rising Wedge)",
                "category": "Continuation / Reversal (Bearish)",
                "bias": "BEARISH",
                "confidence": 78,
                "reason": "Upward narrowing channel — buying momentum fading before downside break.",
                "reason_km": "បន្ទាត់ទាំងពីរឡើងបង្រួមចូលគ្នា — កម្លាំងទិញខ្សោយ ងាយធ្លាក់ចុះវិញ។",
            })

    return found


PATTERN_LIBRARY = [
    {"name": "Hammer", "name_km": "ញញួរ (Hammer)", "group": "Bullish Single", "bias": "BULLISH", "rule": "Small body at top, lower wick >= 2x body after downtrend. Wait for next bullish confirmation.", "rule_km": "ខ្លួនតូចនៅលើ ជើងក្រោមវែង (>=2x ខ្លួន) ក្រោយនិន្នាការចុះ។ រង់ចាំទៀនបៃតងបន្ទាប់បញ្ជាក់។"},
    {"name": "Inverted Hammer", "name_km": "ញញួរផ្កាប់", "group": "Bullish Single", "bias": "BULLISH", "rule": "Small body at bottom, upper wick >= 2x body at support. Needs next green candle confirmation.", "rule_km": "ខ្លួនតូចនៅក្រោម កន្ទុយលើវែងនៅ Support ។ ត្រូវការទៀនបៃតងបន្ទាប់បញ្ជាក់។"},
    {"name": "Dragonfly Doji", "name_km": "Doji កន្ទុំរុយ", "group": "Bullish Single", "bias": "BULLISH", "rule": "Open/High/Close equal at top with long lower shadow at support.", "rule_km": "Open/High/Close នៅលើដូចគ្នា ជើងក្រោមវែងខ្លាំងនៅ Support ។"},
    {"name": "Shooting Star", "name_km": "ផ្កាយធ្លាក់", "group": "Bearish Single", "bias": "BEARISH", "rule": "Small red/green body at bottom, upper wick >= 2x body after uptrend.", "rule_km": "ខ្លួនតូចនៅក្រោម កន្ទុយលើវែង (>=2x ខ្លួន) ក្រោយនិន្នាការឡើង។"},
    {"name": "Gravestone Doji", "name_km": "Doji ផ្នូរ", "group": "Bearish Single", "bias": "BEARISH", "rule": "Open/Low/Close equal at bottom with long upper wick at resistance.", "rule_km": "Open/Low/Close នៅក្រោមដូចគ្នា កន្ទុយលើវែងនៅ Resistance ។"},
    {"name": "Double Bottom (W)", "name_km": "បាត ២ ជាន់ (W)", "group": "Bullish Reversal", "bias": "BULLISH", "rule": "Two equal lows at support; enter on neckline breakout.", "rule_km": "បាត 2 ដងស្មើគ្នានៅ Support; ចូលទិញពេលបំបែក Neckline ឡើង។"},
    {"name": "Inverse Head & Shoulders", "name_km": "ក្បាល និងស្មាផ្កាប់", "group": "Bullish Reversal", "bias": "BULLISH", "rule": "Deeper middle trough with two higher shoulders; bullish on neckline break.", "rule_km": "បាតកណ្ដាលជ្រៅជាងស្មាឆ្វេង-ស្ដាំ; ឡើងខ្លាំងពេលបំបែក Neckline ។"},
    {"name": "Bullish Engulfing / Morning Star", "name_km": "Engulfing / ផ្កាយព្រឹក", "group": "Bullish Reversal", "bias": "BULLISH", "rule": "Strong green candle engulfs prior red candle (or 3-candle Morning Star).", "rule_km": "ទៀនបៃតងលេបទៀនក្រហមមុន (ឬទម្រង់ផ្កាយព្រឹក 3 ទៀន)។"},
    {"name": "Double Top (M)", "name_km": "កំពូល ២ ជាន់ (M)", "group": "Bearish Reversal", "bias": "BEARISH", "rule": "Two equal highs at resistance; sell on neckline breakdown.", "rule_km": "កំពូល 2 ដងស្មើគ្នានៅ Resistance; ចូលលក់ពេលបំបែក Neckline ចុះ។"},
    {"name": "Head and Shoulders", "name_km": "ក្បាល និងស្មា", "group": "Bearish Reversal", "bias": "BEARISH", "rule": "Higher central peak with two lower shoulders; bearish on neckline break.", "rule_km": "កំពូលកណ្ដាលខ្ពស់ជាងស្មាឆ្វេង-ស្ដាំ; ចុះខ្លាំងពេលបំបែក Neckline ។"},
    {"name": "Bearish Engulfing / Evening Star", "name_km": "Engulfing ចុះ / ផ្កាយល្ងាច", "group": "Bearish Reversal", "bias": "BEARISH", "rule": "Strong red candle engulfs prior green candle (or 3-candle Evening Star).", "rule_km": "ទៀនក្រហមលេបទៀនបៃតងមុន (ឬទម្រង់ផ្កាយល្ងាច 3 ទៀន)។"},
    {"name": "Ascending Triangle / Bull Flag / Falling Wedge", "name_km": "ត្រីកោណឡើង / Bull Flag / Falling Wedge", "group": "Bullish Continuation", "bias": "BULLISH", "rule": "Bullish consolidation patterns that usually break upward.", "rule_km": "ទម្រង់សម្រាកក្នុងនិន្នាការឡើង ដែលភាគច្រើនផ្ទុះឡើងបន្ត។"},
    {"name": "Descending Triangle / Bear Flag / Rising Wedge", "name_km": "ត្រីកោណចុះ / Bear Flag / Rising Wedge", "group": "Bearish Continuation", "bias": "BEARISH", "rule": "Bearish consolidation patterns that usually break downward.", "rule_km": "ទម្រង់សម្រាកក្នុងនិន្នាការចុះ ដែលភាគច្រើនធ្លាក់ចុះបន្ត។"},
    {"name": "Symmetrical Triangle / Rectangle / Channel", "name_km": "ត្រីកោណស្មើ / ប្រអប់ / Channel", "group": "Bilateral (Neutral)", "bias": "NEUTRAL", "rule": "Can break either direction — wait for confirmed breakout + retest.", "rule_km": "អាចផ្ទុះបានទាំងពីរទិស — រង់ចាំ Breakout ច្បាស់សិន។"},
    {"name": "Pin Bar / Inside Bar / Marubozu / Doji", "name_km": "Pin Bar / Inside Bar / Marubozu / Doji", "group": "Price Action", "bias": "NEUTRAL", "rule": "Always combine candlestick patterns with Trend, S/R, and Volume — never trade a single candle blindly.", "rule_km": "ប្រើ Candlestick រួមជាមួយ Trend, Support-Resistance និងការបញ្ជាក់ពីទៀនបន្ទាប់ជានិច្ច។"},
]


def create_pattern_scanner_blueprint():
    bp = Blueprint("pattern_scanner_pro", __name__)

    @bp.route("/api/pro/pattern_scan")
    def api_pro_pattern_scan():
        sym = (request.args.get("symbol") or "XAUUSD").strip().upper()
        if sym not in ALL_12_SYMBOLS:
            sym = "XAUUSD"
        tf = (request.args.get("tf") or "M15").strip().upper()
        if tf not in TF_CONST:
            tf = "M15"
        force = request.args.get("force") == "1"

        now = time.time()
        ckey = (sym, tf)
        if not force and ckey in _scan_cache and (now - _scan_cache[ckey][0]) < 20.0:
            return jsonify(_scan_cache[ckey][1])

        try:
            bars = mt5.copy_rates_from_pos(sym, TF_CONST[tf], 0, 80)
        except Exception:
            bars = None

        if not bars or len(bars) < 20:
            return jsonify({"ok": False, "error": f"Live candle data unavailable for {sym} ({tf})."})

        trend_dir, trend_en, trend_km = _trend_context(bars)
        candle_pats = _detect_candlestick_patterns(bars, trend_dir)
        chart_pats = _detect_chart_patterns(bars, trend_dir)
        all_pats = candle_pats + chart_pats

        bull_cnt = sum(1 for p in all_pats if p["bias"] == "BULLISH")
        bear_cnt = sum(1 for p in all_pats if p["bias"] == "BEARISH")
        if bull_cnt > bear_cnt:
            overall = "BULLISH"
        elif bear_cnt > bull_cnt:
            overall = "BEARISH"
        else:
            overall = "NEUTRAL"

        spot = round(float(bars[-1]["close"]), _dec(sym))
        payload = {
            "ok": True,
            "symbol": sym,
            "tf": tf,
            "spot": spot,
            "trend": trend_dir,
            "trend_en": trend_en,
            "trend_km": trend_km,
            "overall_bias": overall,
            "candlestick_patterns": candle_pats,
            "chart_patterns": chart_pats,
            "total_detected": len(all_pats),
            "updated_kh": datetime.datetime.now(TZ_KH).strftime("%Y-%m-%d %H:%M ICT"),
        }
        _scan_cache[ckey] = (now, payload)
        return jsonify(payload)

    @bp.route("/api/pro/pattern_library")
    def api_pro_pattern_library():
        return jsonify({"ok": True, "patterns": PATTERN_LIBRARY})

    return bp