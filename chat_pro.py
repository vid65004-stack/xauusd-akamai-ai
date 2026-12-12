"""
Additive Unlimited Market Analysis Chatbot Blueprint (/api/chat_pro).
Supports multi-turn conversation history, full Live MT5 + Fundamental context,
Gemini / OpenRouter AI, and a rich local Market Analysis fallback.
"""
import json
import re
import time
import urllib.error
import urllib.request
from flask import Blueprint, jsonify, request
import MetaTrader5 as mt5

try:
    from fundamental_engine import get_macro_drivers, score_weighted_usd_events
except Exception:
    get_macro_drivers = None
    score_weighted_usd_events = None


def _build_full_context(state, lock, broker_symbols, symbol_cfgs, sym_key="XAUUSD"):
    now = time.time()
    with lock:
        sst = state["symbols"].get(sym_key, state["symbols"]["XAUUSD"])
        age = None if sst["last_ok"] is None else round(now - sst["last_ok"], 1)
        live = sst["error"] is None and age is not None and age < 90
        latest = dict(sst["latest"]) if sst["latest"] else None
        price = dict(sst["price"]) if sst["price"] else None
        candles = list(sst["candles"])
        ca = dict(sst["chart_analyzer"]) if sst["chart_analyzer"] else None
        err = sst["error"]
        usd_high = list(state.get("news", []))
        all_news = list(state.get("all_news", []))
        closed = list(state.get("closed_trades", []))

    next_ev = next((e for e in usd_high if e["ts"] >= int(now) - 300), None)
    macro = get_macro_drivers() if get_macro_drivers else None
    weighted = score_weighted_usd_events(all_news) if score_weighted_usd_events else None

    hi_60 = max((c["high"] for c in candles), default=(price["ask"] if price else 0))
    lo_60 = min((c["low"] for c in candles), default=(price["bid"] if price else 0))

    wins = sum(1 for c in closed if c.get("win"))
    total_c = len(closed)
    win_rate = round((wins / total_c) * 100) if total_c else 0

    lines = [f"Symbol: {sym_key} | MT5 Live: {live}"]
    if live and price and latest:
        lines.append(
            f"Price: Bid={price['bid']:.2f}, Ask={price['ask']:.2f}, Spread={price['ask']-price['bid']:.2f}, "
            f"ATR(14)={latest['atr']:.2f}, 60m_High={hi_60:.2f}, 60m_Low={lo_60:.2f}"
        )
        lines.append(
            f"Technical: Signal={latest['signal']}, H1/M15_Bias={latest['htf_bias']}, "
            f"M5_Bias={latest.get('m5_bias')}, Score=Bull {latest['bull_score']}/Bear {latest['bear_score']}, "
            f"Reason={latest.get('reason')}"
        )
    else:
        lines.append(f"MT5 Status: Offline/Stale ({err or 'waiting'})")

    if ca:
        lines.append(f"Chart Analyzer (M15->M1): {ca.get('side')} {ca.get('order_type')} | {ca.get('note')}")
    if macro:
        lines.append(
            f"Macro Drivers: DXY={macro['dxy']['price']} ({macro['dxy']['chg_pct']}%), "
            f"US10Y={macro['us10y']['price']}% ({macro['us10y']['chg_pct']}%), Tone={macro['gold_macro_tone']}"
        )
    if weighted:
        lines.append(f"Weekly USD Score for Gold: Bull +{weighted['gold_bull_pts']} / Bear -{weighted['gold_bear_pts']}")
    if next_ev:
        lines.append(f"Next High-Impact USD News: {next_ev['title']} (Fc={next_ev.get('forecast')}, Prev={next_ev.get('previous')})")
    lines.append(f"Track Record: {total_c} closed trades, Win Rate {win_rate}%")

    return "\n".join(lines), {
        "live": live,
        "price": price,
        "latest": latest,
        "ca": ca,
        "hi_60": hi_60,
        "lo_60": lo_60,
        "macro": macro,
        "weighted": weighted,
        "next_ev": next_ev,
        "total_c": total_c,
        "win_rate": win_rate,
        "err": err,
    }


def _ask_gemini(gemini_key, sys_prompt, history, question):
    key = (gemini_key or "").strip()
    if not key:
        return None
    contents = []
    for h in (history or [])[-12:]:
        role = "model" if h.get("role") == "assistant" else "user"
        txt = (h.get("content") or "").strip()
        if txt:
            contents.append({"role": role, "parts": [{"text": txt}]})
    contents.append({"role": "user", "parts": [{"text": question}]})

    payload = json.dumps({
        "system_instruction": {"parts": [{"text": sys_prompt}]},
        "contents": contents,
    }).encode("utf-8")

    for model in ("gemini-3.5-flash-lite", "gemini-2.5-flash", "gemini-2.0-flash"):
        url = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"
        req = urllib.request.Request(url, data=payload, headers={"Content-Type": "application/json", "x-goog-api-key": key}, method="POST")
        try:
            with urllib.request.urlopen(req, timeout=18) as resp:
                body = json.loads(resp.read().decode("utf-8"))
            return body["candidates"][0]["content"]["parts"][0]["text"].strip()
        except Exception:
            continue
    return None


def _ask_openai_compat(api_key, base_url, sys_prompt, history, question):
    key = (api_key or "").strip()
    if not key:
        return None
    msgs = [{"role": "system", "content": sys_prompt}]
    for h in (history or [])[-12:]:
        role = "assistant" if h.get("role") == "assistant" else "user"
        txt = (h.get("content") or "").strip()
        if txt:
            msgs.append({"role": role, "content": txt})
    msgs.append({"role": "user", "content": question})

    payload = json.dumps({"model": "openai/gpt-4o-mini", "messages": msgs}).encode("utf-8")
    req = urllib.request.Request(
        base_url.strip(),
        data=payload,
        headers={"Content-Type": "application/json", "Authorization": f"Bearer {key}", "User-Agent": "Mozilla/5.0"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=20) as resp:
            body = json.loads(resp.read().decode("utf-8"))
        return body["choices"][0]["message"]["content"].strip()
    except Exception:
        return None


def _local_market_analyst(question, snap, symbol_cfgs, broker_symbols):
    q = question.lower()
    live = snap["live"]
    price = snap["price"]
    latest = snap["latest"]
    ca = snap["ca"]
    macro = snap["macro"]
    weighted = snap["weighted"]
    next_ev = snap["next_ev"]

    # Educational / Strategy / Market Concept Q&A (works even if MT5 is offline)
    if any(k in q for k in ("fvg", "order block", "ob", "bpr", "choch", "sweep", "smc", "ict", "liquidity")):
        return (
            "📘 ការពន្យល់ SMC / ICT លើ XAUUSD៖\n"
            "• Liquidity Sweep: តម្លៃបោក Wick ហួស High/Low ចាស់ដើម្បីស៊ី Stop Loss រួចទាញចូលវិញ។\n"
            "• CHoCH (Change of Character): ការបំបែករចនាសម្ព័ន្ធផ្ទុយទិសដំបូង បង្ហាញថាទីផ្សារប្តូរទិស។\n"
            "• FVG / Order Block / BPR: តំបន់អតុល្យភាពដែលតម្លៃតែងត្រឡប់មក Retest មុនបន្តដំណើរ។"
        )

    if any(k in q for k in ("dxy", "yield", "us10y", "fundamental", "macro", "ព័ត៌មាន", "fed", "cpi", "nfp", "fomc")):
        dxy_txt = f"{macro['dxy']['price']} ({macro['dxy']['chg_pct']}%)" if macro and macro["dxy"]["ok"] else "N/A"
        y10_txt = f"{macro['us10y']['price']}% ({macro['us10y']['chg_pct']}%)" if macro and macro["us10y"]["ok"] else "N/A"
        tone = macro["gold_macro_tone"] if macro else "Neutral"
        w_txt = f"Bull +{weighted['gold_bull_pts']} / Bear -{weighted['gold_bear_pts']}" if weighted else "—"
        ev_txt = f"{next_ev['title']} (Fc {next_ev.get('forecast') or '—'} / Prev {next_ev.get('previous') or '—'})" if next_ev else "មិនទាន់មាន High-Impact USD ថ្មី"
        return (
            f"🌍 វិភាគ Fundamental XAUUSD៖\n"
            f"• DXY: {dxy_txt} | US10Y Yield: {y10_txt}\n"
            f"• Macro Pressure: {tone}\n"
            f"• Weekly USD Score: {w_txt}\n"
            f"• ព័ត៌មានធំបន្ទាប់: {ev_txt}"
        )

    if any(k in q for k in ("ម៉ោង", "session", "killzone", "ពេលណា", "time")):
        return (
            "🕒 ម៉ោងល្អសម្រាប់ Trade XAUUSD (ម៉ោងកម្ពុជា GMT+7)៖\n"
            "• London Open: 14:00 – 17:00 (ចាប់ផ្តើមមាន Liquidity)\n"
            "• NY Overlap: 19:30 – 23:30 (រត់ខ្លាំង និងច្បាស់បំផុត)\n"
            "• គួរជៀសវាង: 04:00 – 06:00 (Rollover Spread រីកធំ)"
        )

    if any(k in q for k in ("track", "record", "ស្ថិតិ", "win", "ឈ្នះ")):
        return f"📊 ស្ថិតិ Track Record: បិទសរុប {snap['total_c']} trades | Win Rate: {snap['win_rate']}%"

    if any(k in q for k in ("lot", "risk", "ទំហំ", "$")):
        m = re.search(r"\$?\s*(\d+(?:\.\d+)?)", q)
        eq = float(m.group(1)) if m else None
        atr_v = latest["atr"] if latest else 2.5
        sl_d = max(atr_v * symbol_cfgs["XAUUSD"].sl_atr, symbol_cfgs["XAUUSD"].min_sl_dist)
        if eq and eq > 0:
            lots = round(max(0.01, (eq * 0.01) / (sl_d * 100.0)), 2)
            return f"🧮 គណនា Lot (ដើមទុន ${eq:,.2f} • Risk 1% • SL ${sl_d:.2f}) → សមស្រប ~{lots} lots (ហានិភ័យ ~${eq*0.01:,.2f})"

    if not live or not price or not latest:
        return f"⚠️ MT5 មិនទាន់ភ្ជាប់ ({snap['err'] or 'Offline'}) — ប៉ុន្តែអ្នកអាចសួរអំពី Fundamental, SMC/ICT, ឬគណនា Lot ($500...) បាន!"

    bid, ask = price["bid"], price["ask"]
    m15_kh = {1: "ឡើង (Bullish)", -1: "ចុះ (Bearish)", 0: "Sideway"}.get(latest["htf_bias"], "Neutral")
    m5_kh = {1: "ឡើង (Bullish)", -1: "ចុះ (Bearish)", 0: "Sideway"}.get(latest.get("m5_bias", 0), "Neutral")
    ca_txt = f"\n• Chart Analyzer: {ca['side']} {ca['order_type']} ({ca['note']})" if ca else ""
    macro_txt = f"\n• Macro (DXY/US10Y): {macro['gold_macro_tone']}" if macro else ""

    return (
        f"📊 វិភាគផ្សារ XAUUSD Live៖\n"
        f"• តម្លៃ: Bid {bid:,.2f} / Ask {ask:,.2f} (Spread {ask-bid:.2f})\n"
        f"• Support (60m): ${snap['lo_60']:,.2f} | Resistance (60m): ${snap['hi_60']:,.2f}\n"
        f"• Trend: H1/M15 {m15_kh} | M5 {m5_kh} | ATR: {latest['atr']:.2f}\n"
        f"• Signal: {latest['signal']} ({latest.get('reason', '')})"
        f"{ca_txt}{macro_txt}"
    )


def create_chat_pro_blueprint(state, lock, broker_symbols, symbol_cfgs, gemini_api_key="", ai_api_key="", ai_base_url=""):
    bp = Blueprint("chat_pro", __name__)

    @bp.route("/api/chat_pro", methods=["POST"])
    def api_chat_pro():
        data = request.get_json(silent=True) or {}
        question = (data.get("message") or "").strip()
        history = data.get("history") or []
        sym_key = (data.get("symbol") or "XAUUSD").upper()
        if not question:
            return jsonify({"reply": "សូមវាយសំណួរអំពីការវិភាគផ្សារ XAUUSD របស់អ្នក។"})

        ctx_text, snap = _build_full_context(state, lock, broker_symbols, symbol_cfgs, sym_key)
        sys_prompt = (
            "You are AKAMAI AI SIGNAL's unlimited senior XAUUSD (Gold) & Macro Market Analyst. "
            "Answer ANY question related to market analysis, technical analysis (SMC, ICT, Price Action, Indicators), "
            "fundamental/macro analysis (DXY, US10Y, Fed, CPI, NFP), risk management, or trading psychology in the "
            "user's language (usually Khmer or English). Never refuse a market-analysis question; use this live desk context "
            "when relevant:\n" + ctx_text
        )

        reply = _ask_gemini(gemini_api_key, sys_prompt, history, question)
        if not reply and ai_api_key:
            reply = _ask_openai_compat(ai_api_key, ai_base_url, sys_prompt, history, question)
        if not reply:
            reply = _local_market_analyst(question, snap, symbol_cfgs, broker_symbols)

        return jsonify({"reply": reply})

    return bp