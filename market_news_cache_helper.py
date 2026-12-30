import json
import os
import time
from pathlib import Path
from typing import Any, Callable, Dict

DEFAULT_CACHE_PATH = Path("market_news_pro_cache.json")
DEFAULT_TTL_SEC = int(os.getenv("NEWS_CACHE_TTL_SEC", "1800"))
DEFAULT_COOLDOWN_SEC = int(os.getenv("NEWS_429_COOLDOWN_SEC", "900"))


def _read_json(path: Path) -> Dict[str, Any]:
    if not path.exists():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def _write_json_atomic(path: Path, data: Dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = path.with_suffix(path.suffix + ".tmp")
    tmp_path.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp_path, path)


def get_calendar_with_fallback(
    fetch_fn: Callable[[], Dict[str, Any]],
    cache_path: Path = DEFAULT_CACHE_PATH,
    ttl_sec: int = DEFAULT_TTL_SEC,
    cooldown_sec: int = DEFAULT_COOLDOWN_SEC,
    force_refresh: bool = False,
) -> Dict[str, Any]:
    now = time.time()
    store = _read_json(cache_path)

    last_good = store.get("last_good_payload")
    last_good_ts = float(store.get("last_good_ts", 0.0) or 0.0)
    cooldown_until = float(store.get("cooldown_until", 0.0) or 0.0)

    if not force_refresh and last_good and (now - last_good_ts) < ttl_sec:
        return {
            **last_good,
            "cache_status": "fresh",
            "age_sec": int(now - last_good_ts),
            "rate_limited": False,
        }

    if not force_refresh and now < cooldown_until:
        retry_in_sec = max(1, int(cooldown_until - now))
        base = dict(last_good) if isinstance(last_good, dict) else {}
        base.update({
            "cache_status": "cooldown_stale",
            "rate_limited": True,
            "retry_in_sec": retry_in_sec,
            "retry_in_min": round(retry_in_sec / 60, 1),
            "age_sec": int(now - last_good_ts) if last_good_ts else None,
            "notice": f"Rate-limited (HTTP 429) — serving cached data; retry in {max(1, retry_in_sec // 60)} min.",
        })
        return base

    try:
        fresh_payload = fetch_fn()
        events = fresh_payload.get("events") if isinstance(fresh_payload, dict) else None
        has_events = isinstance(events, list) and len(events) > 0

        if has_events:
            store["last_good_payload"] = fresh_payload
            store["last_good_ts"] = now
            store["cooldown_until"] = 0.0
            store["consecutive_429"] = 0
            _write_json_atomic(cache_path, store)
            return {
                **fresh_payload,
                "cache_status": "live",
                "age_sec": 0,
                "rate_limited": False,
            }

        if isinstance(last_good, dict) and last_good:
            return {
                **last_good,
                "cache_status": "empty_fallback",
                "rate_limited": False,
                "age_sec": int(now - last_good_ts) if last_good_ts else None,
            }
        return fresh_payload if isinstance(fresh_payload, dict) else {"events": []}

    except Exception as exc:
        msg = str(exc)
        is_429 = "429" in msg or "rate" in msg.lower() or "too many requests" in msg.lower()

        consecutive_429 = int(store.get("consecutive_429", 0) or 0)
        if is_429:
            consecutive_429 += 1
            backoff = min(cooldown_sec * (2 ** min(consecutive_429 - 1, 3)), 7200)
            store["cooldown_until"] = now + backoff
            store["consecutive_429"] = consecutive_429
            _write_json_atomic(cache_path, store)
            retry_in_sec = int(backoff)
        else:
            retry_in_sec = min(cooldown_sec, 300)

        base = dict(last_good) if isinstance(last_good, dict) and last_good else {"events": []}
        base.update({
            "cache_status": "stale_fallback" if last_good else "error",
            "rate_limited": is_429,
            "retry_in_sec": retry_in_sec,
            "retry_in_min": round(retry_in_sec / 60, 1),
            "age_sec": int(now - last_good_ts) if last_good_ts else None,
            "error": msg,
            "notice": (
                f"Rate-limited (HTTP 429) — auto-retrying in {max(1, retry_in_sec // 60)} min."
                if is_429
                else f"Feed error ({msg}) — using last saved cache."
            ),
        })
        return base
