"""
Dedicated 6-AI Market Analysis Mix Engine (ai_market_mix.py) for AKAMAI AI SIGNAL.
Supports BOTH shared free-tier keys (GEMINI_API_KEY + AI_API_KEY/OPENROUTER_API_KEY)
AND individual per-model API keys (GEMINI_FLASH_KEY, GEMINI_PRO_KEY, OPENAI_API_KEY,
DEEPSEEK_API_KEY, QWEN_API_KEY, LLAMA_API_KEY / GROQ_API_KEY):
1. Gemini 2.5 Flash (Chart Vision & Candlestick/FVG/Sweep)
2. Gemini 2.5 Pro (H1 + M15 Multi-Timeframe Structure)
3. ChatGPT / GPT (OpenAI GPT-4o-mini or OpenRouter Free fallback — Macro & Entry Timing)
4. DeepSeek R1 (Quant Risk-to-Reward Math)
5. Qwen 72B (Institutional Trade Plan)
6. Llama 3.3 70B (Orderflow & Session Liquidity)
"""
from concurrent.futures import ThreadPoolExecutor
import json
import os
import re
import sys
import urllib.error
import urllib.request

GEMINI_API_KEY_MIX = os.getenv("GEMINI_API_KEY", "")
OPENROUTER_API_KEY_MIX = os.getenv("AI_API_KEY", "") or os.getenv("OPENROUTER_API_KEY", "")
OPENROUTER_URL_MIX = os.getenv("AI_BASE_URL", "https://openrouter.ai/api/v1/chat/completions")

AI_MODEL_LABELS = {
    "consensus-6": "6-AI Mix (Flash + Pro + ChatGPT + DeepSeek + Qwen + Llama)",
    "consensus-5": "6-AI Mix (Flash + Pro + ChatGPT + DeepSeek + Qwen + Llama)",
    "consensus-4": "6-AI Mix (Flash + Pro + ChatGPT + DeepSeek + Qwen + Llama)",
    "gemini-2.5-flash": "Gemini 2.5 Flash",
    "gemini-2.5-pro": "Gemini 2.5 Pro",
    "openai-gpt": "ChatGPT (GPT)",
    "deepseek-free": "DeepSeek R1",
    "qwen-free": "Qwen 72B",
    "llama-free": "Llama 3.3 70B",
}


def _get_runtime_cfg():
    main_mod = sys.modules.get("__main__")
    gem_key = (GEMINI_API_KEY_MIX or getattr(main_mod, "GEMINI_API_KEY", "") or "").strip()
    ai_key = (
        OPENROUTER_API_KEY_MIX
        or os.getenv("OPENROUTER_API_KEY", "")
        or getattr(main_mod, "AI_API_KEY", "")
        or getattr(main_mod, "OPENROUTER_API_KEY", "")
        or ""
    ).strip()
    ai_url = (OPENROUTER_URL_MIX or getattr(main_mod, "AI_BASE_URL", "") or "https://openrouter.ai/api/v1/chat/completions").strip()
    return gem_key, ai_key, ai_url


def _get_env_or_main(*names):
    main_mod = sys.modules.get("__main__")
    for n in names:
        val = (os.getenv(n, "") or getattr(main_mod, n, "") or "").strip()
        if val:
            return val
    return ""


def _extract_json(txt):
    txt = (txt or "").strip()
    if not txt:
        return None
    try:
        return json.loads(txt)
    except Exception:
        pass
    m = re.search(r"\{.*\}", txt, re.S)
    if m:
        try:
            return json.loads(m.group(0))
        except Exception:
            pass
    up = txt.upper()
    bias = "BULLISH" if "BULLISH" in up else ("BEARISH" if "BEARISH" in up else "NEUTRAL")
    return {"chart_bias": bias, "pattern": "AI Price Action", "vision_note": txt[:200]}


def _call_gemini(model_name, prompt, image_b64="", image_mime="image/png", custom_key="", fast_mode=True):
    shared_key, _, _ = _get_runtime_cfg()
    key = (custom_key or shared_key or "").strip()
    if not key:
        return None
    parts = [{"text": prompt}]
    if image_b64:
        raw_b64 = image_b64.split(",", 1)[-1].strip()
        mime = (image_mime or "image/png").split(";")[0].strip()
        parts.append({"inline_data": {"mime_type": mime, "data": raw_b64}})
    candidates = [model_name]
    if "pro" in model_name:
        candidates = ["gemini-2.5-pro", "gemini-3.5-flash-lite", "gemini-2.5-flash"]
    elif "flash" in model_name:
        candidates = ["gemini-3.5-flash-lite", "gemini-2.5-flash"]

    for cand in candidates:
        gen_cfg = {
            "temperature": 0.1 if fast_mode else 0.15,
            "maxOutputTokens": 320 if fast_mode else 480,
            "responseMimeType": "application/json",
        }
        if "2.5-flash" in cand or "3.5-flash" in cand:
            gen_cfg["thinkingConfig"] = {"thinkingBudget": 384 if fast_mode else 1024}
        elif "2.5-pro" in cand:
            gen_cfg["thinkingConfig"] = {"thinkingBudget": 512 if fast_mode else 2048}

        for use_thinking in (True, False):
            cfg = dict(gen_cfg)
            if not use_thinking:
                cfg.pop("thinkingConfig", None)
            payload = json.dumps({
                "contents": [{"parts": parts}],
                "generationConfig": cfg,
            }).encode("utf-8")
            url = f"https://generativelanguage.googleapis.com/v1beta/models/{cand}:generateContent?key={key}"
            try:
                req = urllib.request.Request(url, data=payload, headers={"Content-Type": "application/json"}, method="POST")
                with urllib.request.urlopen(req, timeout=(5.5 if fast_mode else 10.0)) as resp:
                    body = json.loads(resp.read().decode("utf-8"))
                c_parts = body["candidates"][0]["content"]["parts"]
                txt = "".join(p.get("text", "") for p in c_parts if not p.get("thought"))
                if not txt and c_parts:
                    txt = c_parts[-1].get("text", "")
                parsed = _extract_json(txt)
                if parsed:
                    return parsed
            except urllib.error.HTTPError as he:
                if he.code == 400 and use_thinking:
                    continue
                break
            except Exception:
                break
    return None


def _call_openai_compat(url, api_key, model_name, prompt, image_b64="", image_mime="image/png", fast_mode=True):
    if not api_key:
        return None
    if image_b64 and ("openai.com" in url or "gpt-4" in model_name):
        raw_b64 = image_b64.split(",", 1)[-1].strip()
        mime = (image_mime or "image/png").split(";")[0].strip()
        user_content = [
            {"type": "text", "text": prompt},
            {"type": "image_url", "image_url": {"url": f"data:{mime};base64,{raw_b64}"}},
        ]
    else:
        user_content = prompt

    payload = json.dumps({
        "model": model_name,
        "messages": [{"role": "user", "content": user_content}],
        "temperature": 0.2,
        "max_tokens": 320 if fast_mode else 480,
    }).encode("utf-8")
    try:
        req = urllib.request.Request(
            url,
            data=payload,
            headers={"Content-Type": "application/json", "Authorization": f"Bearer {api_key}", "HTTP-Referer": "https://xauusd-akamai-ai.onrender.com", "X-Title": "AKAMAI AI SIGNAL"},
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=(4.0 if fast_mode else 11.0)) as resp:
            body = json.loads(resp.read().decode("utf-8"))
        msg = body["choices"][0]["message"]
        txt = (msg.get("content") or msg.get("reasoning") or msg.get("reasoning_content") or "")
        return _extract_json(txt)
    except Exception:
        return None


def _call_openrouter_free(candidates, prompt, custom_key="", fast_mode=True):
    _, shared_key, ai_url = _get_runtime_cfg()
    ai_key = (custom_key or shared_key or "").strip()
    if not ai_key:
        return None, "Gemini Free Fallback"
    ordered = ["openrouter/free"] if fast_mode else (["openrouter/free"] + [m for m in candidates if m != "openrouter/free"])
    for m in ordered:
        if not (m.endswith(":free") or m == "openrouter/free"):
            continue
        res = _call_openai_compat(ai_url, ai_key, m, prompt, fast_mode=fast_mode)
        if res:
            return res, f"Free ({m})"
    return None, "Gemini Free Fallback"


def _run_one(model_id, prompt, image_b64, image_mime, fallback_bias, fallback_note, fast_mode=True):
    res = None
    label = AI_MODEL_LABELS.get(model_id, "Gemini 2.5 Flash")
    mode = "Free AI"

    if model_id == "gemini-2.5-flash":
        res = _call_gemini("gemini-2.5-flash", prompt, image_b64, image_mime, fast_mode=fast_mode)
    elif model_id == "gemini-2.5-pro":
        res = _call_gemini("gemini-2.5-pro", prompt, image_b64, image_mime, fast_mode=fast_mode)
        if not res:
            res = _call_gemini("gemini-2.5-flash", prompt, image_b64, image_mime, fast_mode=fast_mode)
            mode = "Flash Free Fallback"
    elif model_id == "openai-gpt":
        k_gpt = _get_env_or_main("OPENAI_API_KEY", "CHATGPT_API_KEY", "GPT_API_KEY")
        k_gh = _get_env_or_main("GITHUB_TOKEN", "GH_TOKEN")
        gpt_model = _get_env_or_main("OPENAI_MODEL") or "gpt-4o-mini"
        if k_gpt:
            res = _call_openai_compat("https://api.openai.com/v1/chat/completions", k_gpt, gpt_model, prompt, image_b64, image_mime, fast_mode=fast_mode)
            mode = f"OpenAI ({gpt_model})"
        if not res and k_gh:
            gh_model = gpt_model if "/" in gpt_model else f"openai/{gpt_model}"
            res = _call_openai_compat("https://models.github.ai/inference/chat/completions", k_gh, gh_model, prompt, image_b64, image_mime, fast_mode=fast_mode)
            if res:
                mode = f"GitHub Free ({gh_model})"
        if not res:
            res, mode = _call_openrouter_free(["openai/gpt-oss-120b:free", "openrouter/free"], prompt, fast_mode=fast_mode)
        if not res:
            res = _call_gemini("gemini-2.5-flash", prompt, image_b64, image_mime, fast_mode=fast_mode)
    elif model_id == "deepseek-free":
        res, mode = _call_openrouter_free(["deepseek/deepseek-r1:free", "openrouter/free"], prompt, fast_mode=fast_mode)
        if not res:
            res = _call_gemini("gemini-2.5-flash", prompt, image_b64, image_mime, fast_mode=fast_mode)
    elif model_id == "qwen-free":
        res, mode = _call_openrouter_free(["qwen/qwen-2.5-72b-instruct:free", "qwen/qwen3-235b-a22b:free", "openrouter/free"], prompt, fast_mode=fast_mode)
        if not res:
            res = _call_gemini("gemini-2.5-pro", prompt, image_b64, image_mime, fast_mode=fast_mode) or _call_gemini("gemini-2.5-flash", prompt, image_b64, image_mime, fast_mode=fast_mode)
    elif model_id == "llama-free":
        res, mode = _call_openrouter_free(["meta-llama/llama-3.3-70b-instruct:free", "openrouter/free"], prompt, fast_mode=fast_mode)
        if not res:
            res = _call_gemini("gemini-2.5-flash", prompt, image_b64, image_mime, fast_mode=fast_mode)

    if not isinstance(res, dict):
        return {
            "model_label": label,
            "chart_bias": fallback_bias,
            "pattern": "MT5 Quant Sync",
            "vision_note": fallback_note,
            "mode": "Quant Sync",
        }

    return {
        "model_label": label,
        "chart_bias": str(res.get("chart_bias", fallback_bias)).upper(),
        "pattern": str(res.get("pattern", "Structure")),
        "vision_note": str(res.get("vision_note", fallback_note)),
        "mode": mode,
    }


_AI_MIX_FAST_CACHE = {}


def analyze_market_mix(model_id, image_b64, image_mime, sym, tf_label, spot, h1_label, h1_adx, h1_rsi, recent_low, recent_high, indicators_ctx="", fast_mode=True):
    model_id = (model_id or "consensus-6").strip().lower()
    if model_id not in AI_MODEL_LABELS:
        model_id = "consensus-6"

    fallback_bias = "BULLISH" if "BULL" in h1_label.upper() else ("BEARISH" if "BEAR" in h1_label.upper() else "NEUTRAL")
    fallback_note = f"H1 {h1_label} (ADX {h1_adx}, RSI {h1_rsi}) near ${spot:,.2f} (S ${recent_low:,.2f} / R ${recent_high:,.2f})."
    has_img = bool(image_b64)

    learning_note = ""
    try:
        from daily_journal_pro import get_learning_insights
        ins = get_learning_insights(30)
        learning_note = str(ins.get("learning_context") or "").strip()
    except Exception:
        learning_note = ""

    import time as _t
    cache_key = (model_id, sym, tf_label, round(float(spot or 0), 1), h1_label, bool(image_b64), indicators_ctx[:60], bool(fast_mode))
    t0 = _t.time()
    now_t = _t.time()
    cached_res = _AI_MIX_FAST_CACHE.get(cache_key)
    if cached_res and (now_t - cached_res[0]) < 20.0:
        return cached_res[1]

    base_prompt = (
        f"You are an institutional Gold/Forex quant analyst. Analyze {sym} ({tf_label}) "
        f"{'using chart screenshot + live data' if has_img else 'using live multi-indicator data'}. "
        f"Spot ${spot:,.2f} | H1 {h1_label} (ADX {h1_adx:.0f}, RSI {h1_rsi:.0f}) | S ${recent_low:,.2f} / R ${recent_high:,.2f}. "
        + (f"Deep Indicators: {indicators_ctx}. " if indicators_ctx else "")
        + (f"Track Record Self-Correction: {learning_note}. " if learning_note else "")
        + "Reason deeply on trend, pullback zone, MACD/BB/FVG & fakeout risk, then reply ONLY in compact JSON: "
        '{"chart_bias": "BULLISH|BEARISH|NEUTRAL", "pattern": "short setup name", "vision_note": "1 crisp sentence on confluence & entry."}'
    )

    if model_id not in ("consensus-4", "consensus-5", "consensus-6"):
        one = _run_one(model_id, base_prompt, image_b64, image_mime, fallback_bias, fallback_note)
        return {
            "chart_bias": one["chart_bias"],
            "pattern": one["pattern"],
            "model_label": one["model_label"],
            "vision_note": one["vision_note"],
            "summary": f"{one['model_label']} [{one['chart_bias']}] — {one['vision_note']}",
            "models": [one],
            "breakdown": [f"• {one['model_label']} [{one['chart_bias']}]: {one['vision_note']}"],
        }

    roles = [
        ("gemini-2.5-flash", "Focus on Candlestick/FVG/Sweep & Chart Vision."),
        ("gemini-2.5-pro", "Focus on H1+M15 Multi-Timeframe structure & trend."),
        ("openai-gpt", "Focus on Macro Confluence, Pullback Timing & Fakeout Risk."),
        ("deepseek-free", "Focus on Quant Risk-to-Reward & probability math."),
        ("qwen-free", "Focus on Institutional Trade Plan & liquidity."),
        ("llama-free", "Focus on Orderflow, Session Liquidity & Macro Confluence."),
    ]
    from concurrent.futures import as_completed
    results = []
    ex = ThreadPoolExecutor(max_workers=6)
    fut_map = {
        ex.submit(_run_one, mid, base_prompt + " " + focus, image_b64, image_mime, fallback_bias, fallback_note, fast_mode): mid
        for mid, focus in roles
    }
    try:
        for fut in as_completed(fut_map, timeout=(9.5 if fast_mode else 15.0)):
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
        lbl = AI_MODEL_LABELS.get(mid, mid)
        if lbl not in done_labels:
            results.append({
                "model_label": lbl,
                "chart_bias": fallback_bias,
                "pattern": "Fast Quant Sync",
                "vision_note": fallback_note,
                "mode": "Fast Sync",
            })

    bull_v = sum(1 for r in results if r["chart_bias"] == "BULLISH")
    bear_v = sum(1 for r in results if r["chart_bias"] == "BEARISH")
    neut_v = len(results) - bull_v - bear_v
    needed = max(2, (len(results) // 2) + 1) if results else 4
    if bull_v > bear_v and bull_v >= needed:
        maj = "BULLISH"
    elif bear_v > bull_v and bear_v >= needed:
        maj = "BEARISH"
    else:
        maj = "NEUTRAL"

    latency_ms = int((_t.time() - t0) * 1000)
    out_mix = {
        "chart_bias": maj,
        "pattern": f"{max(bull_v, bear_v, neut_v)}/{len(results)} Agree {maj}",
        "model_label": "6-AI Mix Consensus",
        "vision_note": f"6-Model Vote → {bull_v} Bullish / {bear_v} Bearish / {neut_v} Neutral.",
        "summary": f"{max(bull_v, bear_v, neut_v)}/{len(results)} Agree {maj} ({bull_v} Bull / {bear_v} Bear / {neut_v} Neut)",
        "learning_note": learning_note,
        "fast_mode": bool(fast_mode),
        "latency_ms": latency_ms,
        "models": results,
        "breakdown": [f"• {r['model_label']} [{r['chart_bias']}]: {r['vision_note']}" for r in results],
    }
    if len(_AI_MIX_FAST_CACHE) > 24:
        _AI_MIX_FAST_CACHE.clear()
    _AI_MIX_FAST_CACHE[cache_key] = (now_t, out_mix)
    return out_mix


def analyze_fundamental_news_mix(events_text, spot, h1_bias, m5_bias, macro_ctx=""):
    """
    6-AI Fundamental Consensus for High-Impact USD News Releases (Stage 1: 10m pre-news).
    Returns {"side": "BUY"|"SELL"|"NEUTRAL", "votes": "4/6", "summary": "..."}
    """
    h1_str = "Bullish" if h1_bias == 1 else ("Bearish" if h1_bias == -1 else "Neutral")
    m5_str = "Bullish" if m5_bias == 1 else ("Bearish" if m5_bias == -1 else "Neutral")
    fallback_side = "BULLISH" if h1_bias == 1 else ("BEARISH" if h1_bias == -1 else "NEUTRAL")

    prompt = (
        f"You are an institutional Macro & Gold (XAUUSD) Fundamental Analyst. "
        f"A High-Impact USD news release is in 10 minutes:\n{events_text}\n"
        f"XAUUSD Spot: ${spot:,.2f} | H1 Bias: {h1_str} | M5 Bias: {m5_str}"
        + (f" | Macro: {macro_ctx}" if macro_ctx else "")
        + "\nDetermine the expected Gold (XAUUSD) fundamental reaction (remember: stronger USD = Gold SELL, weaker USD = Gold BUY). "
        'Reply ONLY in valid JSON: {"chart_bias": "BULLISH|BEARISH|NEUTRAL", "pattern": "Fundamental Edge", "vision_note": "1 concise sentence explaining USD impact on Gold."}'
    )

    roles = [
        ("gemini-2.5-flash", "Focus on Forecast vs Previous surprise direction."),
        ("gemini-2.5-pro", "Focus on Fed rate/inflation & USD macro impact on Gold."),
        ("openai-gpt", "Focus on consensus market reaction & whipsaw risk."),
        ("deepseek-free", "Focus on probability & asymmetric risk at release."),
        ("qwen-free", "Focus on institutional liquidity & news reaction."),
        ("llama-free", "Focus on USD macro surprise & Gold session flow."),
    ]
    results = []
    with ThreadPoolExecutor(max_workers=6) as ex:
        futs = [
            ex.submit(_run_one, mid, prompt + " " + focus, "", "image/png", fallback_side, f"USD News fundamental check at ${spot:,.2f}.")
            for mid, focus in roles
        ]
        for fut in futs:
            try:
                results.append(fut.result(timeout=10))
            except Exception:
                pass

    bull_v = sum(1 for r in results if r["chart_bias"] == "BULLISH")
    bear_v = sum(1 for r in results if r["chart_bias"] == "BEARISH")
    needed = max(2, (len(results) // 2) + 1) if results else 4
    if bull_v > bear_v and bull_v >= needed:
        side = "BUY"
        agree = bull_v
    elif bear_v > bull_v and bear_v >= needed:
        side = "SELL"
        agree = bear_v
    else:
        side = "NEUTRAL"
        agree = max(bull_v, bear_v)

    return {
        "side": side,
        "votes": f"{agree}/{len(results)}",
        "bull": bull_v,
        "bear": bear_v,
        "summary": f"6-AI Fundamental Vote: {bull_v} BUY / {bear_v} SELL",
        "models": results,
    }