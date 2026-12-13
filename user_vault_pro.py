"""
Additive User Directory & Feature-Unlock Vault (user_vault_pro.py) for AKAMAI AI SIGNAL.
- Stores clean, structured member records in `members_unlock.json` and `members_unlock.csv`
  (email, name, tg_username, tg_phone, login_method, approved, plan, requested_plan, unlocked_features).
- Keeps passwords hashed in `users.json` (never plain-text passwords) for account security.
- Provides Founder-only export (/api/auth/admin/export_members) and optional Telegram alert on new signup.
"""
import csv
import datetime
import html
import json
import os
import threading
import urllib.request

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
DATA_DIR = (os.getenv("DATA_DIR") or BASE_DIR).strip() or BASE_DIR
try:
    os.makedirs(DATA_DIR, exist_ok=True)
except Exception:
    DATA_DIR = BASE_DIR
VAULT_JSON = os.path.join(DATA_DIR, "members_unlock.json")
VAULT_CSV = os.path.join(DATA_DIR, "members_unlock.csv")
VAULT_TXT = os.path.join(DATA_DIR, "members_unlock.txt")
TZ_KH = datetime.timezone(datetime.timedelta(hours=7))
_vault_lock = threading.Lock()

CSV_FIELDS = [
    "account_key",
    "email",
    "name",
    "tg_username",
    "tg_phone",
    "login_method",
    "approved",
    "plan",
    "requested_plan",
    "unlocked_features",
    "created_at",
    "updated_at",
]


def _now_kh():
    return datetime.datetime.now(TZ_KH).strftime("%Y-%m-%d %H:%M:%S ICT")


def _load_vault():
    if not os.path.exists(VAULT_JSON):
        return {}
    try:
        with open(VAULT_JSON, "r", encoding="utf-8") as f:
            data = json.load(f)
            return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def _save_vault(vault):
    try:
        with open(VAULT_JSON, "w", encoding="utf-8") as f:
            json.dump(vault, f, indent=2, ensure_ascii=False)
    except Exception:
        pass
    try:
        with open(VAULT_CSV, "w", encoding="utf-8-sig", newline="") as f:
            writer = csv.DictWriter(f, fieldnames=CSV_FIELDS)
            writer.writeheader()
            for row in vault.values():
                out = dict(row)
                feats = out.get("unlocked_features") or []
                if isinstance(feats, list):
                    out["unlocked_features"] = " | ".join(feats)
                writer.writerow({k: out.get(k, "") for k in CSV_FIELDS})
    except Exception:
        pass
    try:
        blocks = []
        for idx, row in enumerate(vault.values(), 1):
            status_s = "UNLOCKED" if row.get("approved") else "LOCKED (Pending)"
            feats = row.get("unlocked_features") or []
            feat_s = ", ".join(feats) if isinstance(feats, list) and feats else "None"
            blocks.append(
                f"👤 USER #{idx} — {status_s}\n"
                f"━━━━━━━━━━━━━━━\n"
                f"• Method:   {str(row.get('login_method', 'email')).upper()}\n"
                f"• Name:     {row.get('name') or '—'}\n"
                f"• Email:    {row.get('email') or '—'}\n"
                f"• Telegram: {row.get('tg_username') or '—'}\n"
                f"• Phone:    {row.get('tg_phone') or '—'}\n"
                f"• Plan:     {str(row.get('plan') or 'free').upper()}\n"
                f"• Features: {feat_s}\n"
                f"• Time:     {row.get('created_at') or '—'}\n"
                f"━━━━━━━━━━━━━━━"
            )
        with open(VAULT_TXT, "w", encoding="utf-8") as f:
            f.write("\n\n".join(blocks) + ("\n" if blocks else ""))
    except Exception:
        pass


def sync_member(
    account_key,
    *,
    email="",
    name="",
    tg_username="",
    tg_phone="",
    login_method="",
    approved=False,
    plan="free",
    requested_plan="",
    plan_features=None,
    notify_new=False,
    bot_token="",
    founder_chat_id="",
):
    key = (account_key or "").strip().lower()
    if not key:
        return None
    with _vault_lock:
        vault = _load_vault()
        is_new = key not in vault
        prev = vault.get(key) or {}
        now_s = _now_kh()

        active_plan = (plan or prev.get("plan") or "free").strip().lower()
        is_approved = bool(approved)
        feats = []
        if is_approved and isinstance(plan_features, dict):
            feats = list(plan_features.get(active_plan, []))

        rec = {
            "account_key": key,
            "email": (email or prev.get("email") or ("" if key.startswith("tg:") else key)).strip(),
            "name": (name or prev.get("name") or key).strip(),
            "tg_username": (tg_username or prev.get("tg_username") or "").strip(),
            "tg_phone": (tg_phone or prev.get("tg_phone") or "").strip(),
            "login_method": (login_method or prev.get("login_method") or "email").strip(),
            "approved": is_approved,
            "plan": active_plan if is_approved else "free",
            "requested_plan": (requested_plan if requested_plan != "" else prev.get("requested_plan", "")).strip().lower(),
            "unlocked_features": feats,
            "created_at": prev.get("created_at") or now_s,
            "updated_at": now_s,
        }
        vault[key] = rec
        _save_vault(vault)

    if is_new and notify_new and os.getenv("NOTIFY_NEW_USER_TG", "0") == "1" and bot_token and founder_chat_id:
        _notify_new_member_async(rec, bot_token, founder_chat_id)
    return rec


def _notify_new_member_async(rec, bot_token, founder_chat_id):
    msg = (
        f"👤 <b>NEW USER REGISTERED</b>\n"
        f"━━━━━━━━━━━━━━━\n"
        f"• <b>Method:</b> {html.escape(rec.get('login_method', 'email').upper())}\n"
        f"• <b>Name:</b> {html.escape(rec.get('name', '—'))}\n"
        f"• <b>Email:</b> <code>{html.escape(rec.get('email') or '—')}</code>\n"
        f"• <b>Telegram:</b> {html.escape(rec.get('tg_username') or '—')}\n"
        f"• <b>Phone:</b> <code>{html.escape(rec.get('tg_phone') or '—')}</code>\n"
        f"• <b>Time:</b> {html.escape(rec.get('created_at', ''))}\n"
        f"━━━━━━━━━━━━━━━\n"
        f"<i>Saved to members_unlock.json &amp; members_unlock.csv</i>"
    )

    def _worker():
        try:
            url = f"https://api.telegram.org/bot{bot_token.strip()}/sendMessage"
            payload = json.dumps({
                "chat_id": str(founder_chat_id).strip(),
                "text": msg,
                "parse_mode": "HTML",
                "disable_web_page_preview": True,
            }).encode("utf-8")
            req = urllib.request.Request(url, data=payload, headers={"Content-Type": "application/json"}, method="POST")
            urllib.request.urlopen(req, timeout=8)
        except Exception:
            pass

    threading.Thread(target=_worker, daemon=True).start()


def get_all_members():
    with _vault_lock:
        vault = _load_vault()
    items = list(vault.values())
    items.sort(key=lambda x: x.get("updated_at", ""), reverse=True)
    return items


def export_csv_text():
    with _vault_lock:
        vault = _load_vault()
        if not os.path.exists(VAULT_CSV):
            _save_vault(vault)
    try:
        with open(VAULT_CSV, "r", encoding="utf-8-sig") as f:
            return f.read()
    except Exception:
        return ""