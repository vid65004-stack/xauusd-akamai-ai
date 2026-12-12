"""
Additive Fundamental Engine for XAUUSD Signal Desk.
Zero modifications to existing signal/news logic.
"""
import json
import re
import threading
import time
import urllib.request
from flask import Blueprint, jsonify

_cache_lock = threading.Lock()
_macro_cache = {"ts": 0, "data": None}
_ai_cache = {"ts": 0, "text": "", "sig": ""}

MACRO_TTL_SEC = 300   # refresh DXY & US10Y every 5 minutes
AI_TTL_SEC = 1800     # refresh Gemini brief every 30 minutes

TIER1_KEYWORDS = (
    "non-farm", "nonfarm", "nfp", "cpi", "core pce", "pce price",
    "fomc", "federal funds", "interest rate", "gdp", "powell"
)
TIER2_KEYWORDS = (
    "ppi", "retail sales", "ism", "pmi", "unemployment", "jobless", "jolts", "adp"
)


def _parse_num(val):
    if not val:
        return None
    m = re.search(r"-?\d+(?:\.\d+)?", str(val).replace(",", ""))
    return float(m.group(0)) if m else None


def _is_inverse_usd(title):
    t = (title or "").lower()
    return "unemployment" in t or "jobless" in t or "claims" in t


def _event_weight(title):
    t = (title or "").lower()
    if any(k in t for k in TIER1_KEYWORDS):
        return 3
    if any(k in t for k in TIER2_KEYWORDS):
        return 1
    return 1


def _fetch_yahoo_quote(symbol):
    url = f"https://query1.finance.yahoo.com/v8/finance/chart/{urllib.request.quote(symbol)}?interval=1d&range=5d"
    req = urllib.request.Request(
        url,
        headers={"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36"},
    )
    try:
        with urllib.request.urlopen(req, timeout=8) as resp:
            data = json.loads(resp.read().decode("utf-8"))
        meta = data["chart"]["result"][0]["meta"]
        price = float(meta.get("regularMarketPrice") or 0)
        prev = float(meta.get("chartPreviousClose") or meta.get("previousClose") or price)
        chg_pct = round(((price - prev) / prev) * 100, 2) if prev else 0.0
        return {"price": round(price, 3), "chg_pct": chg_pct, "ok": price > 0}
    except Exception:
        return {"price": None, "chg_pct": 0.0, "ok": False}


def get_macro_drivers():
    now = time.time()
    with _cache_lock:
        if _macro_cache["data"] is not None and now - _macro_cache["ts"] < MACRO_TTL_SEC:
            return _macro_cache["data"]

    dxy = _fetch_yahoo_quote("DX-Y.NYB")
    us10y = _fetch_yahoo_quote("^TNX")

    # DXY up / US10Y up => Bearish pressure on XAUUSD
    pressure_score = 0
    if dxy["ok"]:
        pressure_score += -1 if dxy["chg_pct"] > 0.10 else (1 if dxy["chg_pct"] < -0.10 else 0)
    if us10y["ok"]:
        pressure_score += -1 if us10y["chg_pct"] > 0.35 else (1 if us10y["chg_pct"] < -0.35 else 0)

    if pressure_score > 0:
        gold_macro_tone = "BUY (DXY/Yield ធ្លាក់)"
    elif pressure_score < 0:
        gold_macro_tone = "SELL (DXY/Yield ឡើង)"
    else:
        gold_macro_tone = "NEUTRAL"

    result = {
        "dxy": dxy,
        "us10y": us10y,
        "pressure_score": pressure_score,
        "gold_macro_tone": gold_macro_tone,
    }
    with _cache_lock:
        _macro_cache["ts"] = now
        _macro_cache["data"] = result
    return result


def score_weighted_usd_events(all_events):
    gold_bull_pts = 0
    gold_bear_pts = 0
    surprises = []

    for ev in reversed(all_events):
        if ev.get("country") != "USD":
            continue
        act_v = _parse_num(ev.get("actual"))
        fc_v = _parse_num(ev.get("forecast"))
        if act_v is None or fc_v is None:
            continue

        weight = _event_weight(ev.get("title", ""))
        diff = act_v - fc_v
        surprise_pct = round((diff / abs(fc_v)) * 100, 1) if fc_v != 0 else 0.0

        if diff == 0:
            side = "NEUTRAL"
        else:
            usd_stronger = diff > 0
            if _is_inverse_usd(ev.get("title", "")):
                usd_stronger = not usd_stronger
            if usd_stronger:
                gold_bear_pts += weight
                side = "SELL"
            else:
                gold_bull_pts += weight
                side = "BUY"

        if len(surprises) < 5:
            surprises.append({
                "title": ev.get("title", ""),
                "weight": f"Tier {1 if weight == 3 else 2}",
                "actual": ev.get("actual", ""),
                "forecast": ev.get("forecast", ""),
                "surprise_pct": surprise_pct,
                "gold_side": side,
            })

    return {
        "gold_bull_pts": gold_bull_pts,
        "gold_bear_pts": gold_bear_pts,
        "surprises": surprises,
    }


def _generate_ai_brief(gemini_api_key, macro, weighted, tech_bias, next_news_title):
    now = time.time()
    sig = f"{macro['gold_macro_tone']}|{weighted['gold_bull_pts']}|{weighted['gold_bear_pts']}|{tech_bias}|{next_news_title}"
    with _cache_lock:
        if _ai_cache["text"] and _ai_cache["sig"] == sig and (now - _ai_cache["ts"] < AI_TTL_SEC):
            return _ai_cache["text"]

    fallback = (
        f"• DXY & US10Y: {macro['gold_macro_tone']} | Weighted USD Score: "
        f"Bull +{weighted['gold_bull_pts']} / Bear -{weighted['gold_bear_pts']}។\n"
        f"• ព័ត៌មានបន្ទាប់: {next_news_title or 'មិនទាន់មាន High-Impact USD ថ្មី'} — រង់ចាំការបញ្ជាក់ M1 មុនចូល Order។"
    )
    if not gemini_api_key or not gemini_api_key.strip():
        return fallback

    prompt = (
        "អ្នកជាអ្នកវិភាគមាស (XAUUSD)។ សូមសរសេរសេចក្តីសង្ខេបខ្លីៗ ៣ ចំណុចជាភាសាខ្មែរ (មិនបាច់មាន Markdown header) ផ្អែកលើទិន្នន័យនេះ៖\n"
        f"- DXY: {macro['dxy']['price']} ({macro['dxy']['chg_pct']}%)\n"
        f"- US10Y Yield: {macro['us10y']['price']}% ({macro['us10y']['chg_pct']}%)\n"
        f"- Weighted USD News Score for Gold: Bull +{weighted['gold_bull_pts']}, Bear -{weighted['gold_bear_pts']}\n"
        f"- Technical M15 Bias: {tech_bias}\n"
        f"- Next High-Impact USD Event: {next_news_title or 'None'}"
    )
    url = "https://generativelanguage.googleapis.com/v1beta/models/gemini-3.5-flash-lite:generateContent"
    payload = json.dumps({"contents": [{"parts": [{"text": prompt}]}]}).encode("utf-8")
    req = urllib.request.Request(url, data=payload, headers={"Content-Type": "application/json", "x-goog-api-key": gemini_api_key.strip()}, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            body = json.loads(resp.read().decode("utf-8"))
        text = body["candidates"][0]["content"]["parts"][0]["text"].strip()
        with _cache_lock:
            _ai_cache["ts"] = now
            _ai_cache["text"] = text
            _ai_cache["sig"] = sig
        return text
    except Exception:
        return fallback


def create_fundamental_blueprint(state, lock, gemini_api_key=""):
    bp = Blueprint("fundamental_pro", __name__)

    @bp.route("/api/fundamental_pro")
    def api_fundamental_pro():
        now_ts = time.time()
        with lock:
            all_events = list(state.get("all_news", []))
            usd_high = list(state.get("news", []))
            xau_lat = dict(state["symbols"]["XAUUSD"]["latest"] or {})

        macro = get_macro_drivers()
        weighted = score_weighted_usd_events(all_events)

        net_fund = (weighted["gold_bull_pts"] - weighted["gold_bear_pts"]) + macro["pressure_score"]
        fund_dir = "BUY" if net_fund > 0 else ("SELL" if net_fund < 0 else "NEUTRAL")

        htf = xau_lat.get("htf_bias", 0)
        tech_dir = "BUY" if htf == 1 else ("SELL" if htf == -1 else "NEUTRAL")

        if tech_dir != "NEUTRAL" and tech_dir == fund_dir:
            confluence = f"HIGH CONVICTION {tech_dir} (Technical + Fundamental ស្របគ្នា)"
            conf_level = "ALIGNED"
        elif tech_dir != "NEUTRAL" and fund_dir != "NEUTRAL" and tech_dir != fund_dir:
            confluence = f"CONFLICT (Tech {tech_dir} vs Macro {fund_dir} • ប្រយ័ត្ន/កាត់បន្ថយ Lot)"
            conf_level = "CONFLICT"
        else:
            confluence = f"MIXED / WAIT (Tech: {tech_dir}, Macro: {fund_dir})"
            conf_level = "NEUTRAL"

        next_ev = next((e["title"] for e in usd_high if e["ts"] >= now_ts - 300), None)
        ai_brief = _generate_ai_brief(gemini_api_key, macro, weighted, tech_dir, next_ev)

        return jsonify({
            "macro": macro,
            "weighted": weighted,
            "fund_dir": fund_dir,
            "tech_dir": tech_dir,
            "confluence": confluence,
            "conf_level": conf_level,
            "ai_brief": ai_brief,
        })

    return bp