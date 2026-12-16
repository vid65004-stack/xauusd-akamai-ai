"""
Dedicated 6-AI Market Analysis Mix Engine (ai_market_mix.py) for AKAMAI AI SIGNAL.
1. Gemini 2.5 Flash
2. Gemini 2.5 Pro
3. ChatGPT (GPT)
4. DeepSeek R1
5. Qwen 72B
6. Llama 3.3 70B
"""
from concurrent.futures import ThreadPoolExecutor, as_completed
import json
import os
import re
import sys
import time as _t
import urllib.error
import urllib.request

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

_JUNK_PATTERNS = (
    "your concise 1-sentence market analysis here",
    "1 crisp sentence on confluence & entry",
    "the user wants a json response",
    "weak adx range between support and resistance; wait for breakout",
    "range consolidation",
)


def _get_env_or_main(*names):
    main_mod = sys.modules.get("__main__")
    for n in names:
        val = (os.getenv(n, "") or getattr(main_mod, n, "") or "").strip()
        if val:
            return val
    return ""


def _get_runtime_cfg():
    gem_key = _get_env_or_main("GEMINI_API_KEY")
    ai_key = _get_env_or_main("AI_API_KEY", "OPENROUTER_API_KEY")
    ai_url = _get_env_or_main("AI_BASE_URL") or "https://openrouter.ai/api/v1/chat/completions"
    return gem_key, ai_key, ai_url


def _clean_text(s):
    s = re.sub(r"\*\*|__|`", "", str(s or ""))
    s = re.sub(r"\s+", " ", s).strip()
    return s


def _is_junk(s):
    low = _clean_text(s).lower()
    if not low or low in (".", "..", "...", "none", "null", "n/a"):
        return True
    if low.startswith(("here's a thinking process", "we are given:")):
        return True
    return any(p in low for p in _JUNK_PATTERNS)


def _normalize_bias(val, fallback="NEUTRAL"):
    up = str(val or "").upper().strip()
    if "|" in up:
        for part in up.split("|"):
            p = part.strip()
            if p in ("BULLISH", "BEARISH", "NEUTRAL"):
                return p
    if up in ("BULLISH", "BEARISH", "NEUTRAL"):
        return up
    if "BULL" in up:
        return "BULLISH"
    if "BEAR" in up:
        return "BEARISH"
    return fallback


def _extract_json(txt, fallback_bias="NEUTRAL"):
    raw = (txt or "").strip()
    if not raw:
        return None
    cleaned = re.sub(r"^```(?:json)?\s*|\s*```$", "", raw, flags=re.I | re.S).strip()

    obj = None
    for cand in (cleaned, raw):
        try:
            loaded = json.loads(cand)
            if isinstance(loaded, dict):
                obj = loaded
                break
        except Exception:
            pass
        for m in reversed(list(re.finditer(r"\{.*?\}", cand, re.S))):
            try:
                loaded = json.loads(m.group(0))
                if isinstance(loaded, dict) and ("chart_bias" in loaded or "vision_note" in loaded or "pattern" in loaded):
                    obj = loaded
                    break
            except Exception:
                pass
        if obj:
            break

    if isinstance(obj, dict):
        bias = _normalize_bias(obj.get("chart_bias"), fallback_bias)
        note = _clean_text(obj.get("vision_note", ""))
        pat = _clean_text(obj.get("pattern", ""))
        if _is_junk(note):
            note = pat if not _is_junk(pat) else ""
        if not note or len(note) < 8:
            return None
        return {
            "chart_bias": bias,
            "pattern": (pat if not _is_junk(pat) else "Price Structure")[:50],
            "vision_note": note[:180],
        }

    # Plain-text fallback if model didn't return strict JSON
    line = _clean_text(cleaned)
    if _is_junk(line) or len(line) < 12:
        return None
    up = line.upper()
    if "BULLISH" in up and "BEARISH" not in up:
        bias = "BULLISH"
    elif "BEARISH" in up and "BULLISH" not in up:
        bias = "BEARISH"
    else:
        bias = fallback_bias
    return {
        "chart_bias": bias,
        "pattern": "Price Action",
        "vision_note": line[:180],
    }


def _call_gemini(model_name, prompt, image_b64="", image_mime="image/png", custom_key="", fast_mode=True, fallback_bias="NEUTRAL"):
    shared_key, _, _ = _get_runtime_cfg()
    key = (custom_key or shared_key or "").strip()
    if not key:
        return None
    parts = [{"text": prompt}]
    if image_b64:
        raw_b64 = image_b64.split(",", 1)[-1].strip()
        mime = (image_mime or "image/png").split(";")[0].strip()
        parts.append({"inline_data": {"mime_type": mime, "data": raw_b64}})

    candidates = ["gemini-2.5-pro", "gemini-2.5-flash"] if "pro" in model_name else ["gemini-2.5-flash"]
    is_aq_key = key.startswith("AQ.")

    for cand in candidates:
        gen_cfg = {
            "temperature": 0.15,
            "maxOutputTokens": 280 if fast_mode else 420,
            "responseMimeType": "application/json",
        }
        payload = json.dumps({
            "contents": [{"parts": parts}],
            "generationConfig": gen_cfg,
        }).encode("utf-8")

        base_url = f"https://generativelanguage.googleapis.com/v1beta/models/{cand}:generateContent"
        endpoints = (
            [
                (base_url, {"Content-Type": "application/json", "x-goog-api-key": key}),
                (f"{base_url}?key={key}", {"Content-Type": "application/json"}),
            ]
            if is_aq_key
            else [
                (f"{base_url}?key={key}", {"Content-Type": "application/json"}),
                (base_url, {"Content-Type": "application/json", "x-goog-api-key": key}),
            ]
        )

        for url, headers in endpoints:
            try:
                req = urllib.request.Request(url, data=payload, headers=headers, method="POST")
                with urllib.request.urlopen(req, timeout=(6.0 if fast_mode else 10.0)) as resp:
                    body = json.loads(resp.read().decode("utf-8"))
                c_parts = body["candidates"][0]["content"]["parts"]
                txt = "".join(p.get("text", "") for p in c_parts if not p.get("thought"))
                if not txt and c_parts:
                    txt = c_parts[-1].get("text", "")
                parsed = _extract_json(txt, fallback_bias)
                if parsed:
                    return parsed
            except urllib.error.HTTPError as he:
                if he.code in (400, 401, 403, 404):
                    continue
                break
            except Exception:
                break
    return None


def _call_openai_compat(url, api_key, model_name, prompt, image_b64="", image_mime="image/png", fast_mode=True, fallback_bias="NEUTRAL"):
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
        "max_tokens": 280 if fast_mode else 420,
    }).encode("utf-8")

    timeout_sec = 5.5 if fast_mode else 10.0
    for attempt in range(2):
        try:
            req = urllib.request.Request(
                url,
                data=payload,
                headers={
                    "Content-Type": "application/json",
                    "Authorization": f"Bearer {api_key}",
                    "HTTP-Referer": "https://xauusd-akamai-ai.onrender.com",
                    "X-Title": "AKAMAI AI SIGNAL",
                },
                method="POST",
            )
            with urllib.request.urlopen(req, timeout=timeout_sec) as resp:
                body = json.loads(resp.read().decode("utf-8"))
            msg = body["choices"][0]["message"]
            txt = msg.get("content") or msg.get("reasoning") or msg.get("reasoning_content") or ""
            parsed = _extract_json(txt, fallback_bias)
            if parsed:
                return parsed
        except urllib.error.HTTPError as he:
            if he.code in (429, 502, 503, 504) and attempt == 0:
                _t.sleep(0.5)
                continue
            return None
        except Exception:
            if attempt == 0:
                _t.sleep(0.4)
                continue
            return None
    return None


def _call_openrouter_free(candidates, prompt, custom_key="", fast_mode=True, fallback_bias="NEUTRAL"):
    _, shared_key, ai_url = _get_runtime_cfg()
    ai_key = (custom_key or shared_key or "").strip()
    if not ai_key:
        return None, "Gemini Free Fallback"

    pool = []
    for m in (["openrouter/free"] + list(candidates)):
        if (m.endswith(":free") or m == "openrouter/free") and m not in pool:
            pool.append(m)

    for m in pool[:2]:
        res = _call_openai_compat(ai_url, ai_key, m, prompt, fast_mode=fast_mode, fallback_bias=fallback_bias)
        if res:
            return res, f"Free ({m})"
    return None, "Gemini Free Fallback"


def _run_one(model_id, prompt, image_b64, image_mime, fallback_bias, fallback_note, fast_mode=True):
    res = None
    label = AI_MODEL_LABELS.get(model_id, "Gemini 2.5 Flash")
    mode = "Free AI"

    if model_id == "gemini-2.5-flash":
        res = _call_gemini(
            "gemini-2.5-flash", prompt, image_b64, image_mime,
            custom_key=_get_env_or_main("GEMINI_FLASH_KEY"),
            fast_mode=fast_mode, fallback_bias=fallback_bias,
        )
    elif model_id == "gemini-2.5-pro":
        res = _call_gemini(
            "gemini-2.5-pro", prompt, image_b64, image_mime,
            custom_key=_get_env_or_main("GEMINI_PRO_KEY"),
            fast_mode=fast_mode, fallback_bias=fallback_bias,
        )
        if not res:
            res = _call_gemini("gemini-2.5-flash", prompt, image_b64, image_mime, fast_mode=fast_mode, fallback_bias=fallback_bias)
            if res:
                mode = "Flash Free Fallback"
    elif model_id == "openai-gpt":
        k_gpt = _get_env_or_main("OPENAI_API_KEY", "CHATGPT_API_KEY", "GPT_API_KEY")
        k_gh = _get_env_or_main("GITHUB_TOKEN", "GH_TOKEN")
        gpt_model = _get_env_or_main("OPENAI_MODEL") or "gpt-4o-mini"
        if k_gpt:
            res = _call_openai_compat("https://api.openai.com/v1/chat/completions", k_gpt, gpt_model, prompt, image_b64, image_mime, fast_mode=fast_mode, fallback_bias=fallback_bias)
            if res:
                mode = f"OpenAI ({gpt_model})"
        if not res and k_gh:
            gh_model = gpt_model if "/" in gpt_model else f"openai/{gpt_model}"
            res = _call_openai_compat("https://models.github.ai/inference/chat/completions", k_gh, gh_model, prompt, image_b64, image_mime, fast_mode=fast_mode, fallback_bias=fallback_bias)
            if res:
                mode = f"GitHub Free ({gh_model})"
        if not res:
            res, mode = _call_openrouter_free(["openai/gpt-oss-120b:free", "openrouter/free"], prompt, fast_mode=fast_mode, fallback_bias=fallback_bias)
    elif model_id == "deepseek-free":
        res, mode = _call_openrouter_free(
            ["deepseek/deepseek-r1:free", "openrouter/free"], prompt,
            custom_key=_get_env_or_main("DEEPSEEK_API_KEY"),
            fast_mode=fast_mode, fallback_bias=fallback_bias,
        )
    elif model_id == "qwen-free":
        res, mode = _call_openrouter_free(
            ["qwen/qwen-2.5-72b-instruct:free", "qwen/qwen3-235b-a22b:free", "openrouter/free"], prompt,
            custom_key=_get_env_or_main("QWEN_API_KEY"),
            fast_mode=fast_mode, fallback_bias=fallback_bias,
        )
    elif model_id == "llama-free":
        res, mode = _call_openrouter_free(
            ["meta-llama/llama-3.3-70b-instruct:free", "openrouter/free"], prompt,
            custom_key=_get_env_or_main("LLAMA_API_KEY", "GROQ_API_KEY"),
            fast_mode=fast_mode, fallback_bias=fallback_bias,
        )

    # Cross-provider fallback so models don't sit idle if one provider fails
    if not isinstance(res, dict):
        if model_id not in ("gemini-2.5-flash", "gemini-2.5-pro"):
            res = _call_gemini("gemini-2.5-flash", prompt, "", "image/png", fast_mode=fast_mode, fallback_bias=fallback_bias)
            if res:
                mode = "Gemini Fallback"
        else:
            res, mode = _call_openrouter_free(["openrouter/free"], prompt, fast_mode=fast_mode, fallback_bias=fallback_bias)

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
        "chart_bias": _normalize_bias(res.get("chart_bias"), fallback_bias),
        "pattern": _clean_text(res.get("pattern", "Structure"))[:50] or "Structure",
        "vision_note": _clean_text(res.get("vision_note", fallback_note))[:180] or fallback_note,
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

    cache_key = (model_id, sym, tf_label, round(float(spot or 0), 1), h1_label, bool(image_b64), indicators_ctx[:60], bool(fast_mode))
    t0 = _t.time()
    now_t = _t.time()
    cached_res = _AI_MIX_FAST_CACHE.get(cache_key)
    if cached_res and (now_t - cached_res[0]) < 20.0:
        return cached_res[1]

    base_prompt = (
        f"Analyze {sym} ({tf_label}) {'with chart image + live stats' if has_img else 'with live stats'}: "
        f"Spot ${spot:,.2f}, H1 {h1_label} (ADX {h1_adx:.0f}, RSI {h1_rsi:.0f}), Support ${recent_low:,.2f}, Resistance ${recent_high:,.2f}. "
        + (f"Indicators: {indicators_ctx}. " if indicators_ctx else "")
        + (f"Notes: {learning_note}. " if learning_note else "")
        + "Return ONLY compact JSON with your own analysis: "
        '{"chart_bias": "BULLISH", "pattern": "Breakout Retest", "vision_note": "Price holds above support with bullish momentum."}'
    )

    if model_id not in ("consensus-4", "consensus-5", "consensus-6"):
        one = _run_one(model_id, base_prompt, image_b64, image_mime, fallback_bias, fallback_note, fast_mode=fast_mode)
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
    results = []
    ex = ThreadPoolExecutor(max_workers=6)
    fut_map = {
        ex.submit(_run_one, mid, base_prompt + " " + focus, image_b64, image_mime, fallback_bias, fallback_note, fast_mode): mid
        for mid, focus in roles
    }
    try:
        for fut in as_completed(fut_map, timeout=(10.0 if fast_mode else 16.0)):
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
        f"High-Impact USD news in 10m:\n{events_text}\n"
        f"XAUUSD Spot: ${spot:,.2f} | H1: {h1_str} | M5: {m5_str}"
        + (f" | Macro: {macro_ctx}" if macro_ctx else "")
        + "\nStronger USD = Gold SELL, weaker USD = Gold BUY. Return ONLY compact JSON: "
        '{"chart_bias": "NEUTRAL", "pattern": "Fundamental Edge", "vision_note": "Expected USD and Gold reaction."}'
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
                results.append(fut.result(timeout=11))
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