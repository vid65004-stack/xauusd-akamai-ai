import json
import os
import time
from pathlib import Path
from typing import Any, Callable, Dict, Optional

DEFAULT_LOCK_PATH = Path("limit_plan_lock_state.json")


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
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp, path)


def get_locked_limit_plan(
    symbol: str,
    timeframe: str,
    compute_fn: Callable[[], Dict[str, Any]],
    lock_ttl_sec: int = 3600,
    min_delta_move: float = 6.0,
    lock_path: Path = DEFAULT_LOCK_PATH,
    force_new: bool = False,
) -> Dict[str, Any]:
    """
    Keeps an active limit plan locked until lock_ttl_sec expires,
    unless force_new=True or spot moves far past min_delta_move.
    """
    now = time.time()
    key = f"{symbol.upper()}_{timeframe.upper()}"
    store = _read_json(lock_path)
    entry = store.get(key) if isinstance(store.get(key), dict) else {}

    locked_plan = entry.get("plan")
    expires_at = float(entry.get("expires_at", 0.0) or 0.0)

    fresh = compute_fn() if callable(compute_fn) else {}
    spot = fresh.get("spot")
    limit_price = None
    if isinstance(locked_plan, dict):
        limit_price = locked_plan.get("entry") or locked_plan.get("limit_price")

    far_invalidated = False
    if isinstance(spot, (int, float)) and isinstance(limit_price, (int, float)):
        if abs(float(spot) - float(limit_price)) >= float(min_delta_move):
            far_invalidated = True

    if (
        not force_new
        and isinstance(locked_plan, dict)
        and locked_plan
        and now < expires_at
        and not far_invalidated
    ):
        return {
            **locked_plan,
            "locked": True,
            "lock_remaining_sec": int(expires_at - now),
            "spot": spot,
        }

    if isinstance(fresh, dict) and fresh:
        ttl = int(fresh.get("lock_ttl_sec") or lock_ttl_sec)
        store[key] = {
            "plan": fresh,
            "locked_at": now,
            "expires_at": now + max(60, ttl),
        }
        _write_json_atomic(lock_path, store)
        return {
            **fresh,
            "locked": True,
            "lock_remaining_sec": max(60, ttl),
        }

    return locked_plan if isinstance(locked_plan, dict) else {}
