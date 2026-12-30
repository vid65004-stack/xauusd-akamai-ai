from __future__ import annotations

import importlib
import os
from pathlib import Path
from typing import Any, Callable, Dict, Optional

from market_news_cache_helper import (
    DEFAULT_CACHE_PATH,
    DEFAULT_COOLDOWN_SEC,
    DEFAULT_TTL_SEC,
    get_calendar_with_fallback,
)


def _resolve_news_fetcher() -> Callable[[], Dict[str, Any]]:
    mod = importlib.import_module("market_news_pro")
    candidate_names = (
        "fetch_forexfactory_events",
        "fetch_economic_calendar",
        "get_high_impact_usd_events",
        "fetch_market_news",
        "load_calendar_live",
    )
    for name in candidate_names:
        fn = getattr(mod, name, None)
        if callable(fn):
            def _call() -> Dict[str, Any]:
                raw = fn()
                if isinstance(raw, dict):
                    return raw
                if isinstance(raw, list):
                    return {"events": raw, "source": "market_news_pro"}
                return {"events": [], "source": "market_news_pro"}
            return _call

    raise AttributeError(
        "No compatible fetch function found in market_news_pro.py. "
        "Pass fetch_fn explicitly to get_safe_calendar()."
    )


def get_safe_calendar(
    fetch_fn: Optional[Callable[[], Dict[str, Any]]] = None,
    force_refresh: bool = False,
    cache_path: Optional[Path] = None,
) -> Dict[str, Any]:
    resolved_fetcher = fetch_fn or _resolve_news_fetcher()
    ttl_sec = int(os.getenv("NEWS_CACHE_TTL_SEC", str(DEFAULT_TTL_SEC)))
    cooldown_sec = int(os.getenv("NEWS_429_COOLDOWN_SEC", str(DEFAULT_COOLDOWN_SEC)))
    target_cache = cache_path or Path(
        os.getenv("NEWS_CACHE_PATH", str(DEFAULT_CACHE_PATH))
    )

    payload = get_calendar_with_fallback(
        fetch_fn=resolved_fetcher,
        cache_path=target_cache,
        ttl_sec=ttl_sec,
        cooldown_sec=cooldown_sec,
        force_refresh=force_refresh,
    )

    events = payload.get("events") if isinstance(payload.get("events"), list) else []
    rate_limited = bool(payload.get("rate_limited", False))
    cache_status = str(payload.get("cache_status", "unknown"))

    payload.setdefault("source", "forexfactory_cached")
    payload["event_count"] = len(events)
    payload["is_stale_display"] = cache_status in (
        "cooldown_stale",
        "stale_fallback",
        "empty_fallback",
    )
    if rate_limited and not payload.get("ui_banner"):
        retry_min = payload.get("retry_in_min", 15)
        payload["ui_banner"] = (
            f"Showing last cached USD calendar (HTTP 429 cooldown ~{retry_min} min)."
        )
    return payload
