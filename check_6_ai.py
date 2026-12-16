import importlib
import inspect
import os
import time
from pathlib import Path
from typing import Any, Dict


KEY_NAMES = [
    "OPENROUTER_API_KEY",
    "DEEPSEEK_API_KEY",
    "GROQ_API_KEY",
    "GEMINI_API_KEY",
    "GOOGLE_API_KEY",
    "OPENAI_API_KEY",
]


def load_dotenv_if_present() -> None:
    """Loads key=value pairs from a local .env file if present without overwriting existing env vars."""
    env_path = Path(__file__).resolve().parent / ".env"
    if not env_path.exists():
        return
    try:
        for raw_line in env_path.read_text(encoding="utf-8", errors="ignore").splitlines():
            line = raw_line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            k, v = line.split("=", 1)
            key = k.strip()
            val = v.strip().strip('"').strip("'")
            if key and key not in os.environ and val:
                os.environ[key] = val
    except Exception:
        pass


def check_env_keys() -> Dict[str, bool]:
    return {k: bool(os.getenv(k, "").strip()) for k in KEY_NAMES}


def _build_sample_kwargs(func: Any, model_id: str = "consensus-6") -> Dict[str, Any]:
    sig = inspect.signature(func)
    defaults_map: Dict[str, Any] = {
        "model_id": model_id,
        "image_b64": None,
        "image_mime": "image/png",
        "sym": "XAUUSD",
        "symbol": "XAUUSD",
        "tf_label": "M15",
        "timeframe": "M15",
        "spot": 3627.92,
        "h1_label": "Bearish",
        "htf_bias": "BEARISH",
        "h1_adx": 76.0,
        "h1_rsi": 20.0,
        "recent_low": 3614.31,
        "recent_high": 3654.41,
        "indicators_ctx": "M15 RSI 37, Low Vol 0.43x avg, NY Killzone, DXY 106.36",
        "fast_mode": True,
    }

    kwargs: Dict[str, Any] = {}
    for name, param in sig.parameters.items():
        if param.kind in (param.VAR_POSITIONAL, param.VAR_KEYWORD):
            continue
        if name in defaults_map:
            kwargs[name] = defaults_map[name]
        elif param.default is not inspect.Parameter.empty:
            kwargs[name] = param.default
        else:
            low = name.lower()
            if any(w in low for w in ("spot", "price", "adx", "rsi", "low", "high")):
                kwargs[name] = 3627.92
            elif any(w in low for w in ("prompt", "query", "text", "ctx")):
                kwargs[name] = "Analyze XAUUSD H1/M15 structure."
            else:
                kwargs[name] = ""
    return kwargs


def _extract_model_note(item: Dict[str, Any]) -> str:
    for field in (
        "note",
        "reason",
        "reasoning",
        "vision_note",
        "analysis",
        "comment",
        "summary",
        "message",
        "content",
    ):
        val = item.get(field)
        if isinstance(val, str) and val.strip():
            return " ".join(val.strip().split())
    return ""


def _print_models_breakdown(result: Any) -> None:
    if not isinstance(result, dict):
        return
    models_list = result.get("models")
    if not isinstance(models_list, list) or not models_list:
        return

    print(f"\n=== 3. INDIVIDUAL AI MODELS BREAKDOWN ({len(models_list)} items) ===")
    for idx, item in enumerate(models_list, start=1):
        if isinstance(item, dict):
            label = (
                item.get("model_label")
                or item.get("name")
                or item.get("model")
                or item.get("id")
                or f"Model #{idx}"
            )
            bias = (
                item.get("bias")
                or item.get("chart_bias")
                or item.get("vote")
                or item.get("direction")
                or item.get("verdict")
                or ""
            )
            status = item.get("status") or ("ERROR" if item.get("error") else "OK")
            latency = item.get("latency_ms")

            extra = []
            if bias:
                extra.append(f"bias={bias}")
            if latency is not None:
                extra.append(f"{latency}ms")
            if item.get("error"):
                extra.append(f"err={item.get('error')}")

            note = _extract_model_note(item)
            meta_str = f" ({', '.join(extra)})" if extra else ""
            note_str = f"\n       Reason/Note: {note[:220]}{'...' if len(note) > 220 else ''}" if note else ""
            print(f"  {idx}. [{status}] {label}{meta_str}{note_str}")
        else:
            print(f"  {idx}. {str(item)[:200]}")


def run_6_ai_health_check() -> None:
    load_dotenv_if_present()

    print("=== 1. API KEYS CHECK ===")
    keys_status = check_env_keys()
    for k, present in keys_status.items():
        status = "SET" if present else "MISSING"
        print(f"  - {k}: {status}")

    print("\n=== 2. MODULE & 6-AI ENGINE CHECK ===")
    try:
        mod = importlib.import_module("ai_market_mix")
    except Exception as exc:
        print(f"  [FAIL] Cannot import ai_market_mix: {exc}")
        return

    if not hasattr(mod, "analyze_market_mix") or not callable(getattr(mod, "analyze_market_mix")):
        print("  [FAIL] ai_market_mix.analyze_market_mix not found.")
        return

    target_func = getattr(mod, "analyze_market_mix")
    print(f"  [OK] Found ai_market_mix.analyze_market_mix{inspect.signature(target_func)}")

    kwargs = _build_sample_kwargs(target_func, model_id="consensus-6")
    start = time.perf_counter()
    try:
        result = target_func(**kwargs)
        elapsed = round(time.perf_counter() - start, 2)
        print(f"  [OK] Executed in {elapsed}s")

        if isinstance(result, dict):
            for key in (
                "model_label",
                "consensus",
                "chart_bias",
                "pattern",
                "summary",
                "learning_note",
                "latency_ms",
                "errors",
            ):
                if key in result and result[key]:
                    print(f"    - {key}: {result[key]}")
            _print_models_breakdown(result)
        else:
            preview = str(result)
            print(f"    - output ({type(result).__name__}): {preview[:600]}{'...' if len(preview) > 600 else ''}")
    except Exception as exc:
        elapsed = round(time.perf_counter() - start, 2)
        print(f"  [FAIL] Execution error after {elapsed}s: {type(exc).__name__}: {exc}")


if __name__ == "__main__":
    run_6_ai_health_check()