import json
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional


DEFAULT_STORE_PATH = Path(__file__).resolve().parent / "user_access_data.json"
ALLOWED_ACTOR_ROLES = {"FOUNDER", "DEV", "ADMIN"}

PRODUCT_KEYS: List[str] = [
    "all_products",
    "ai_signals",
    "ksnr_auto",
    "news_signals",
    "market_news",
    "track_record",
    "certificates",
    "market_analysis",
    "macro_radar",
    "backtest",
    "smc_ai_learn",
    "iq_exam",
    "six_ai_forecast",
    "patterns",
    "learn",
    "pricing",
]

PRODUCT_LABELS: Dict[str, str] = {
    "all_products": "All Products",
    "ai_signals": "AI Signals",
    "ksnr_auto": "K-SNR Auto",
    "news_signals": "News Signals",
    "market_news": "Market News",
    "track_record": "Track Record",
    "certificates": "Certificates",
    "market_analysis": "Market Analysis",
    "macro_radar": "Macro Radar",
    "backtest": "Backtest",
    "smc_ai_learn": "SMC & AI Learn",
    "iq_exam": "IQ Exam",
    "six_ai_forecast": "6-AI Forecast",
    "patterns": "Patterns",
    "learn": "Learn",
    "pricing": "Pricing",
}


def _now_utc() -> datetime:
    return datetime.now(timezone.utc)


def _now_iso() -> str:
    return _now_utc().isoformat()


def _parse_iso(ts: Optional[str]) -> Optional[datetime]:
    if not ts or not isinstance(ts, str):
        return None
    try:
        dt = datetime.fromisoformat(ts.strip())
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt
    except Exception:
        return None


def _is_expired(expires_at: Optional[str], now_dt: Optional[datetime] = None) -> bool:
    exp_dt = _parse_iso(expires_at)
    if exp_dt is None:
        return False
    ref = now_dt or _now_utc()
    return ref >= exp_dt


def _normalize_id(user_id: str) -> str:
    return str(user_id).strip()


def _normalize_product(product: str) -> str:
    cleaned = str(product).strip().lower().replace("&", "").replace("-", "_").replace(" ", "_")
    while "__" in cleaned:
        cleaned = cleaned.replace("__", "_")
    if cleaned == "6_ai_forecast":
        return "six_ai_forecast"
    return cleaned


def _default_products_map(default_unlocked: bool = False) -> Dict[str, bool]:
    return {prod: bool(default_unlocked) for prod in PRODUCT_KEYS}


def _default_expiries_map() -> Dict[str, Optional[str]]:
    return {prod: None for prod in PRODUCT_KEYS}


def _load_raw(store_path: Path = DEFAULT_STORE_PATH) -> Dict[str, Dict[str, Any]]:
    if not store_path.exists():
        return {}
    try:
        data = json.loads(store_path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def _save_raw(data: Dict[str, Dict[str, Any]], store_path: Path = DEFAULT_STORE_PATH) -> None:
    store_path.write_text(
        json.dumps(data, indent=2, ensure_ascii=False),
        encoding="utf-8",
    )


def _has_control_permission(actor_role: str) -> bool:
    return str(actor_role).strip().upper() in ALLOWED_ACTOR_ROLES


def upsert_user(
    user_id: str,
    username: str = "",
    role: str = "USER",
    locked: bool = True,
    reason: str = "Pending unlock",
    products: Optional[Dict[str, bool]] = None,
    product_expiries: Optional[Dict[str, Optional[str]]] = None,
    actor_role: str = "FOUNDER",
    actor_name: str = "founder",
    store_path: Path = DEFAULT_STORE_PATH,
) -> Dict[str, Any]:
    if not _has_control_permission(actor_role):
        return {
            "ok": False,
            "error": "Only Dev / Founder can create or update user access records.",
        }

    uid = _normalize_id(user_id)
    if not uid:
        return {"ok": False, "error": "user_id is required."}

    store = _load_raw(store_path)
    existing = store.get(uid, {})
    now_ts = _now_iso()

    merged_products = _default_products_map(default_unlocked=False)
    if isinstance(existing.get("products"), dict):
        for k, v in existing["products"].items():
            nk = _normalize_product(k)
            if nk in merged_products:
                merged_products[nk] = bool(v)
    if isinstance(products, dict):
        for k, v in products.items():
            nk = _normalize_product(k)
            merged_products[nk] = bool(v)

    merged_expiries = _default_expiries_map()
    if isinstance(existing.get("product_expiries"), dict):
        for k, v in existing["product_expiries"].items():
            nk = _normalize_product(k)
            if nk in merged_expiries:
                merged_expiries[nk] = v
    if isinstance(product_expiries, dict):
        for k, v in product_expiries.items():
            nk = _normalize_product(k)
            merged_expiries[nk] = v

    record: Dict[str, Any] = {
        "user_id": uid,
        "username": username.strip() or existing.get("username") or uid,
        "role": str(role).strip().upper() or existing.get("role") or "USER",
        "locked": bool(locked),
        "reason": reason.strip(),
        "products": merged_products,
        "product_expiries": merged_expiries,
        "updated_by": actor_name.strip() or "founder",
        "updated_by_role": str(actor_role).strip().upper(),
        "created_at": existing.get("created_at") or now_ts,
        "updated_at": now_ts,
    }
    store[uid] = record
    _save_raw(store, store_path)
    return {"ok": True, "user": record}


def lock_user(
    user_id: str,
    reason: str = "Locked by Dev / Founder",
    product: Optional[str] = None,
    actor_role: str = "FOUNDER",
    actor_name: str = "founder",
    store_path: Path = DEFAULT_STORE_PATH,
) -> Dict[str, Any]:
    if not _has_control_permission(actor_role):
        return {"ok": False, "error": "Only Dev / Founder can lock user accounts."}

    uid = _normalize_id(user_id)
    store = _load_raw(store_path)
    if uid not in store:
        return {"ok": False, "error": f"User '{uid}' not found."}

    user_rec = store[uid]
    prods = user_rec.setdefault("products", _default_products_map(default_unlocked=False))
    exps = user_rec.setdefault("product_expiries", _default_expiries_map())

    if product:
        p_key = _normalize_product(product)
        prods[p_key] = False
        exps[p_key] = None
        if p_key == "all_products":
            for k in prods:
                prods[k] = False
                exps[k] = None
            user_rec["locked"] = True
    else:
        user_rec["locked"] = True

    user_rec["reason"] = reason.strip()
    user_rec["updated_by"] = actor_name.strip() or "founder"
    user_rec["updated_by_role"] = str(actor_role).strip().upper()
    user_rec["updated_at"] = _now_iso()
    _save_raw(store, store_path)
    return {"ok": True, "user": user_rec}


def unlock_user(
    user_id: str,
    reason: str = "Unlocked by Dev / Founder",
    product: Optional[str] = None,
    days: Optional[int] = None,
    actor_role: str = "FOUNDER",
    actor_name: str = "founder",
    store_path: Path = DEFAULT_STORE_PATH,
) -> Dict[str, Any]:
    if not _has_control_permission(actor_role):
        return {"ok": False, "error": "Only Dev / Founder can unlock user accounts."}

    uid = _normalize_id(user_id)
    store = _load_raw(store_path)
    if uid not in store:
        return {"ok": False, "error": f"User '{uid}' not found."}

    user_rec = store[uid]
    prods = user_rec.setdefault("products", _default_products_map(default_unlocked=False))
    exps = user_rec.setdefault("product_expiries", _default_expiries_map())

    expiry_iso: Optional[str] = None
    if days is not None and days > 0:
        expiry_iso = (_now_utc() + timedelta(days=int(days))).isoformat()

    user_rec["locked"] = False
    if product:
        p_key = _normalize_product(product)
        prods[p_key] = True
        exps[p_key] = expiry_iso
        if p_key == "all_products":
            for k in prods:
                prods[k] = True
                exps[k] = expiry_iso
    elif expiry_iso is not None:
        exps["all_products"] = expiry_iso

    user_rec["reason"] = reason.strip()
    user_rec["updated_by"] = actor_name.strip() or "founder"
    user_rec["updated_by_role"] = str(actor_role).strip().upper()
    user_rec["updated_at"] = _now_iso()
    _save_raw(store, store_path)
    return {"ok": True, "user": user_rec}


def _check_product_active(user: Dict[str, Any], product: str, now_dt: datetime) -> Dict[str, Any]:
    if bool(user.get("locked", True)):
        return {"allowed": False, "expired": False, "expires_at": None, "reason": "account_locked"}

    role_upper = str(user.get("role", "")).strip().upper()
    if role_upper in ALLOWED_ACTOR_ROLES:
        return {"allowed": True, "expired": False, "expires_at": None, "reason": "founder_role"}

    prods = user.get("products", {})
    exps = user.get("product_expiries", {})
    if not isinstance(prods, dict):
        prods = {}
    if not isinstance(exps, dict):
        exps = {}

    p_key = _normalize_product(product)
    all_exp = exps.get("all_products")
    if bool(prods.get("all_products", False)):
        if _is_expired(all_exp, now_dt):
            return {"allowed": False, "expired": True, "expires_at": all_exp, "reason": "all_products_expired"}
        return {"allowed": True, "expired": False, "expires_at": all_exp, "reason": "all_products_active"}

    if not bool(prods.get(p_key, False)):
        return {"allowed": False, "expired": False, "expires_at": exps.get(p_key), "reason": "not_unlocked"}

    p_exp = exps.get(p_key)
    if _is_expired(p_exp, now_dt):
        return {"allowed": False, "expired": True, "expires_at": p_exp, "reason": "product_expired"}

    return {"allowed": True, "expired": False, "expires_at": p_exp, "reason": "active"}


def has_product_access(
    user_id: str,
    product: str,
    store_path: Path = DEFAULT_STORE_PATH,
) -> bool:
    uid = _normalize_id(user_id)
    store = _load_raw(store_path)
    user = store.get(uid)
    if not user:
        return False
    return bool(_check_product_active(user, product, _now_utc()).get("allowed", False))


def get_user_status(
    user_id: str,
    product: Optional[str] = None,
    store_path: Path = DEFAULT_STORE_PATH,
) -> Dict[str, Any]:
    uid = _normalize_id(user_id)
    store = _load_raw(store_path)
    user = store.get(uid)
    if not user:
        payload: Dict[str, Any] = {
            "found": False,
            "user_id": uid,
            "unlocked": False,
            "locked": True,
        }
        if product:
            payload["product"] = _normalize_product(product)
            payload["product_unlocked"] = False
            payload["expired"] = False
            payload["expires_at"] = None
        return payload

    unlocked_account = not bool(user.get("locked", True))
    payload = {
        "found": True,
        "user_id": uid,
        "unlocked": unlocked_account,
        "locked": not unlocked_account,
        "user": user,
    }
    if product:
        p_key = _normalize_product(product)
        check = _check_product_active(user, p_key, _now_utc())
        payload["product"] = p_key
        payload["product_unlocked"] = bool(check.get("allowed", False))
        payload["expired"] = bool(check.get("expired", False))
        payload["expires_at"] = check.get("expires_at")
        payload["access_reason"] = check.get("reason")
    return payload


def list_users(store_path: Path = DEFAULT_STORE_PATH) -> List[Dict[str, Any]]:
    store = _load_raw(store_path)
    return list(store.values())


def register_flask_access_routes(app: Any, store_path: Path = DEFAULT_STORE_PATH) -> None:
    """Optional non-destructive Flask route registration for user product access control."""
    try:
        from flask import jsonify, request
    except Exception:
        return

    @app.get("/api/access/users")
    def _api_list_users():
        actor_role = request.headers.get("X-Actor-Role", "USER")
        if not _has_control_permission(actor_role):
            return jsonify({"ok": False, "error": "Only Dev / Founder can view users."}), 403
        return jsonify({"ok": True, "users": list_users(store_path)})

    @app.post("/api/access/unlock")
    def _api_unlock_user():
        data = request.get_json(silent=True) or {}
        actor_role = data.get("actor_role") or request.headers.get("X-Actor-Role", "USER")
        actor_name = data.get("actor_name") or request.headers.get("X-Actor-Name", "actor")
        res = unlock_user(
            user_id=str(data.get("user_id", "")),
            reason=str(data.get("reason", "Unlocked via API")),
            product=data.get("product"),
            days=data.get("days"),
            actor_role=str(actor_role),
            actor_name=str(actor_name),
            store_path=store_path,
        )
        status_code = 200 if res.get("ok") else 403
        return jsonify(res), status_code

    @app.post("/api/access/lock")
    def _api_lock_user():
        data = request.get_json(silent=True) or {}
        actor_role = data.get("actor_role") or request.headers.get("X-Actor-Role", "USER")
        actor_name = data.get("actor_name") or request.headers.get("X-Actor-Name", "actor")
        res = lock_user(
            user_id=str(data.get("user_id", "")),
            reason=str(data.get("reason", "Locked via API")),
            product=data.get("product"),
            actor_role=str(actor_role),
            actor_name=str(actor_name),
            store_path=store_path,
        )
        status_code = 200 if res.get("ok") else 403
        return jsonify(res), status_code

    @app.get("/api/access/check")
    def _api_check_access():
        user_id = str(request.args.get("user_id", ""))
        product = request.args.get("product")
        return jsonify(get_user_status(user_id=user_id, product=product, store_path=store_path))


if __name__ == "__main__":
    test_path = DEFAULT_STORE_PATH
    print(
        "1. Add locked user:",
        upsert_user(
            "1001",
            username="member_a",
            locked=True,
            reason="Awaiting approval",
            store_path=test_path,
        ),
    )
    print(
        "2. Unlock AI Signals for 30 days:",
        unlock_user(
            "1001",
            reason="VIP 30 days approved",
            product="ai_signals",
            days=30,
            actor_role="FOUNDER",
            actor_name="KEN DAVIDD",
            store_path=test_path,
        ),
    )
    print("3. Status (ai_signals):", get_user_status("1001", product="ai_signals", store_path=test_path))
    print("4. Status (6-AI Forecast - no expiry/locked):", get_user_status("1001", product="6-AI Forecast", store_path=test_path))