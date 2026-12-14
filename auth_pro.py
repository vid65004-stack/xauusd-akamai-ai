"""ឲ
Additive Authentication & Dev/Founder Approval Blueprint (/api/auth/*) for AKAMAI AI SIGNAL.
- Normal users register with approved=False (locked until Dev · Founder unlocks them).
- Saves every checkout order in payment_requests.json + users.json and notifies Founder via Telegram
  with customer email, plan, amount, order ref, and exact features purchased.
- Only the Dev · Founder account can view users/orders and unlock/lock user accounts.
"""
import datetime
import hashlib
import hmac
import html
import json
import os
import secrets
import threading
import time
import secrets
import smtplib
import ssl
import urllib.parse
import urllib.request
from email.message import EmailMessage
from flask import Blueprint, jsonify, make_response, redirect, request

try:
    import user_vault_pro
except Exception:
    user_vault_pro = None


def _sync_vault(key, u, method=None, notify_new=False):
    if not user_vault_pro or not isinstance(u, dict):
        return
    try:
        user_vault_pro.sync_member(
            key,
            email="" if key.startswith("tg:") else key,
            name=u.get("name", ""),
            tg_username=u.get("tg_username", ""),
            tg_phone=u.get("tg_phone", ""),
            login_method=method or u.get("login_method") or ("google" if u.get("google_verified") else "email"),
            approved=bool(u.get("approved", False)),
            plan=u.get("plan", "free"),
            requested_plan=u.get("requested_plan", ""),
            plan_features=PLAN_FEATURES,
            notify_new=notify_new,
            bot_token=TELEGRAM_BOT_TOKEN,
            founder_chat_id=FOUNDER_TG_CHAT_ID,
        )
    except Exception:
        pass

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
DATA_DIR = (os.getenv("DATA_DIR") or BASE_DIR).strip() or BASE_DIR
try:
    os.makedirs(DATA_DIR, exist_ok=True)
except Exception:
    DATA_DIR = BASE_DIR
USERS_FILE = os.path.join(DATA_DIR, "users.json")
PAY_FILE = os.path.join(DATA_DIR, "payment_requests.json")
_SECRET_FILE = os.path.join(DATA_DIR, ".auth_secret")
TZ_KH = datetime.timezone(datetime.timedelta(hours=7))

FOUNDER_EMAIL = os.getenv("FOUNDER_EMAIL", "vid65004@gmail.com").strip().lower()
FOUNDER_PASSWORD = os.getenv("FOUNDER_PASSWORD", "Vidd@#@2005")
TELEGRAM_BOT_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN", "9014432276:AAHao7yIUpRNEF5h5LqE99DVb2cIW4Q_zO0")
FOUNDER_TG_CHAT_ID = os.getenv("FOUNDER_TELEGRAM_CHAT_ID", os.getenv("TELEGRAM_CHAT_ID", "5953851952"))

PLAN_FEATURES = {
    "pro": [
        "Analyze Charts (M15 · 4-AI Mix + Chart Vision)",
        "Chart Analyzer (M15→M1 Limit Zones)",
        "Daily Signal Log CSV Export",
        "All Free Features",
    ],
    "vip": [
        "K-SNR Auto Signal (M1–H4 A+ Sniper)",
        "3-Stage USD News Signals (Sticky + Telegram)",
        "Macro DXY/US10Y Engine",
        "AI Market Chat (Khmer)",
        "All Pro Features",
    ],
    "premium": [
        "100% Full Platform Access",
        "Gemini AI Macro Brief",
        "Unlimited AI Market Chat",
        "Priority 1-on-1 Telegram Support",
        "All VIP & Pro Features",
    ],
}



SMTP_HOST = os.getenv("SMTP_HOST", "smtp.gmail.com").strip()
SMTP_PORT = int(os.getenv("SMTP_PORT", "465") or "465")
SMTP_EMAIL = os.getenv("SMTP_EMAIL", "").strip()
SMTP_APP_PASSWORD = os.getenv("SMTP_APP_PASSWORD", "").strip()

GOOGLE_CLIENT_ID = os.getenv("GOOGLE_CLIENT_ID", "").strip()
GOOGLE_CLIENT_SECRET = os.getenv("GOOGLE_CLIENT_SECRET", "").strip()

_otp_lock = threading.Lock()
_otp_store = {}  # (email, purpose) -> {"code": "12345", "exp": ts, "tries": 0}


def _smtp_ready():
    return bool(SMTP_EMAIL and SMTP_APP_PASSWORD)


def _google_ready():
    return bool(GOOGLE_CLIENT_ID and GOOGLE_CLIENT_SECRET)


def _issue_otp(email, purpose):
    code = f"{secrets.randbelow(90000) + 10000}"
    with _otp_lock:
        _otp_store[(email, purpose)] = {
            "code": code,
            "exp": time.time() + 600,
            "tries": 0,
        }
    return code


def _verify_otp(email, purpose, code):
    code = (code or "").strip()
    if len(code) != 5 or not code.isdigit():
        return False, "Please enter the 5-digit verification code."
    with _otp_lock:
        rec = _otp_store.get((email, purpose))
        if not rec:
            return False, "No active code found. Please request a new 5-digit code."
        if time.time() > rec["exp"]:
            _otp_store.pop((email, purpose), None)
            return False, "Verification code expired. Please request a new code."
        rec["tries"] += 1
        if rec["tries"] > 5:
            _otp_store.pop((email, purpose), None)
            return False, "Too many wrong attempts. Please request a new code."
        if not hmac.compare_digest(code, rec["code"]):
            return False, "Incorrect 5-digit code. Please check your email."
        _otp_store.pop((email, purpose), None)
        return True, None


def _send_otp_email(to_email, code, purpose):
    if not _smtp_ready():
        return False, "Email verification is not configured yet (set SMTP_EMAIL & SMTP_APP_PASSWORD)."
    subj_map = {
        "register": f"AKAMAI AI SIGNAL • Your 5-Digit Verification Code: {code}",
        "login": f"AKAMAI AI SIGNAL • Your 5-Digit Login Code: {code}",
        "reset": f"AKAMAI AI SIGNAL • Password Reset Code: {code}",
    }
    action_map = {
        "register": "complete your account registration",
        "login": "sign in to your trading desk",
        "reset": "reset your password",
    }
    msg = EmailMessage()
    msg["Subject"] = subj_map.get(purpose, f"AKAMAI AI SIGNAL • Code: {code}")
    msg["From"] = f"AKAMAI AI SIGNAL <{SMTP_EMAIL}>"
    msg["To"] = to_email
    msg.set_content(
        f"Your 5-digit verification code to {action_map.get(purpose, 'verify')} is: {code}\n"
        f"This code expires in 10 minutes. Do not share it with anyone."
    )
    msg.add_alternative(
        f"""<div style="font-family:Segoe UI,Arial,sans-serif;background:#070b14;color:#e6edf7;padding:24px;border-radius:12px;max-width:460px;">
          <h2 style="margin:0 0 8px;color:#f5c451;">AKAMAI AI SIGNAL</h2>
          <p style="margin:0 0 16px;color:#cbd5e1;">Use this 5-digit code to {action_map.get(purpose, 'verify your account')}:</p>
          <div style="font-size:32px;font-weight:900;letter-spacing:10px;text-align:center;padding:16px;background:#0e1626;border:1px solid #38bdf8;border-radius:10px;color:#ffffff;">{code}</div>
          <p style="margin:14px 0 0;font-size:12px;color:#94a3b8;">This code expires in 10 minutes. If you didn't request this, you can ignore this email.</p>
        </div>""",
        subtype="html",
    )
    try:
        ctx = ssl.create_default_context()
        with smtplib.SMTP_SSL(SMTP_HOST, SMTP_PORT, context=ctx, timeout=12) as srv:
            srv.login(SMTP_EMAIL, SMTP_APP_PASSWORD)
            srv.send_message(msg)
        return True, None
    except Exception as exc:
        return False, f"Failed to send email code: {exc}"


def _now_kh_str():
    return datetime.datetime.now(TZ_KH).strftime("%Y-%m-%d %H:%M:%S ICT")


PUBLIC_BASE_URL = (
    os.getenv("RENDER_EXTERNAL_URL")
    or os.getenv("PUBLIC_BASE_URL")
    or "https://xauusd-akamai-ai.onrender.com"
).strip().rstrip("/")


def _make_tg_action_token(email, plan, ref, action="unlock", ttl=7 * 86400):
    exp_ts = int(time.time()) + ttl
    payload = f"tgact|{action}|{email}|{plan}|{ref}|{exp_ts}"
    sig = hmac.new(_SECRET, payload.encode("utf-8"), hashlib.sha256).hexdigest()
    return f"{payload}|{sig}"


def _verify_tg_action_token(token):
    if not token or "|" not in token:
        return None
    parts = token.split("|")
    if len(parts) != 7 or parts[0] != "tgact":
        return None
    _, action, email, plan, ref, exp_s, sig = parts
    try:
        if int(exp_s) < int(time.time()):
            return None
        payload = f"tgact|{action}|{email}|{plan}|{ref}|{exp_s}"
        expected = hmac.new(_SECRET, payload.encode("utf-8"), hashlib.sha256).hexdigest()
        if not hmac.compare_digest(sig, expected):
            return None
        return {"action": action, "email": email, "plan": plan, "ref": ref}
    except Exception:
        return None


def _notify_founder_payment_async(email, name, plan, billing, amount, ref, features):
    token = (TELEGRAM_BOT_TOKEN or "").strip()
    chat_id = (FOUNDER_TG_CHAT_ID or "").strip()
    if not token or not chat_id:
        return
    feat_lines = "\n".join(f"  • {html.escape(f)}" for f in (features or []))
    unlock_tok = _make_tg_action_token(email, plan, ref, action="unlock")
    unlock_url = f"{PUBLIC_BASE_URL}/api/auth/tg_quick_action?t={urllib.parse.quote(unlock_tok)}"
    msg = (
        f"💳 <b>NEW PAYMENT / PLAN ORDER</b>\n"
        f"━━━━━━━━━━━━━━━\n"
        f"• <b>User:</b> {html.escape(name)} (<code>{html.escape(email)}</code>)\n"
        f"• <b>Plan:</b> {html.escape(plan.upper())} ({html.escape(billing)})\n"
        f"• <b>Amount:</b> {html.escape(amount or '—')}\n"
        f"• <b>Order Ref:</b> <code>{html.escape(ref or '—')}</code>\n"
        f"• <b>Time:</b> {_now_kh_str()}\n"
        f"• <b>Features Bought:</b>\n{feat_lines}\n"
        f"━━━━━━━━━━━━━━━\n"
        f"<i>Tap the button below to unlock {html.escape(plan.upper())} in 1 tap (no Admin login needed).</i>"
    )

    def _worker():
        try:
            url = f"https://api.telegram.org/bot{token}/sendMessage"
            payload = json.dumps({
                "chat_id": chat_id,
                "text": msg,
                "parse_mode": "HTML",
                "disable_web_page_preview": True,
                "reply_markup": {
                    "inline_keyboard": [[
                        {"text": f"✅ Unlock {plan.upper()} Now", "url": unlock_url}
                    ]]
                },
            }).encode("utf-8")
            req = urllib.request.Request(url, data=payload, headers={"Content-Type": "application/json"}, method="POST")
            urllib.request.urlopen(req, timeout=8)
        except Exception:
            pass

    threading.Thread(target=_worker, daemon=True).start()


def _get_secret():
    env_secret = os.getenv("AUTH_SECRET", "").strip()
    if env_secret:
        return env_secret
    if os.path.exists(_SECRET_FILE):
        try:
            with open(_SECRET_FILE, "r", encoding="utf-8") as f:
                s = f.read().strip()
                if s:
                    return s
        except Exception:
            pass
    # Deterministic fallback so Render redeploys/restarts keep the same signing key
    # and never auto-logout active user sessions.
    seed = f"akamai_auth_v1:{FOUNDER_EMAIL}:{FOUNDER_PASSWORD}:{TELEGRAM_BOT_TOKEN}"
    s = hashlib.sha256(seed.encode("utf-8")).hexdigest()
    try:
        with open(_SECRET_FILE, "w", encoding="utf-8") as f:
            f.write(s)
    except Exception:
        pass
    return s


_SECRET = _get_secret().encode("utf-8")


def _load_users():
    if not os.path.exists(USERS_FILE):
        return {}
    try:
        with open(USERS_FILE, "r", encoding="utf-8") as f:
            data = json.load(f)
            return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def _save_users(users):
    try:
        with open(USERS_FILE, "w", encoding="utf-8") as f:
            json.dump(users, f, indent=2, ensure_ascii=False)
    except Exception:
        pass


def _load_pay_requests():
    if not os.path.exists(PAY_FILE):
        return []
    try:
        with open(PAY_FILE, "r", encoding="utf-8") as f:
            data = json.load(f)
            return data if isinstance(data, list) else []
    except Exception:
        return []


def _save_pay_requests(reqs):
    try:
        with open(PAY_FILE, "w", encoding="utf-8") as f:
            json.dump(reqs[-500:], f, indent=2, ensure_ascii=False)
    except Exception:
        pass


_bf_lock = threading.Lock()
_login_fails = {}  # (ip, email) -> [timestamps]
_reg_hits = {}     # ip -> [timestamps]
_BF_MAX_FAILS = 5
_BF_WINDOW_SEC = 600


def _client_ip():
    fwd = (request.headers.get("X-Forwarded-For") or "").split(",")[0].strip()
    return fwd or (request.remote_addr or "unknown")


def _is_https():
    return bool(request.is_secure or (request.headers.get("X-Forwarded-Proto") or "").split(",")[0].strip().lower() == "https")


def _set_session_cookie(resp, tok, max_age=None):
    resp.set_cookie(
        "akamai_session",
        tok,
        max_age=max_age,
        httponly=True,
        samesite="Lax",
        secure=_is_https(),
    )


def _check_login_locked(ip, email):
    now = time.time()
    key = (ip, (email or "").lower())
    with _bf_lock:
        arr = [t for t in _login_fails.get(key, []) if now - t < _BF_WINDOW_SEC]
        _login_fails[key] = arr
        if len(arr) >= _BF_MAX_FAILS:
            rem = int(max(1, _BF_WINDOW_SEC - (now - arr[0])))
            return True, rem
    return False, 0


def _record_login_fail(ip, email):
    now = time.time()
    key = (ip, (email or "").lower())
    with _bf_lock:
        arr = [t for t in _login_fails.get(key, []) if now - t < _BF_WINDOW_SEC]
        arr.append(now)
        _login_fails[key] = arr


def _clear_login_fail(ip, email):
    key = (ip, (email or "").lower())
    with _bf_lock:
        _login_fails.pop(key, None)


def _check_register_rate(ip):
    now = time.time()
    with _bf_lock:
        arr = [t for t in _reg_hits.get(ip, []) if now - t < 3600]
        if len(arr) >= 10:
            _reg_hits[ip] = arr
            return False
        arr.append(now)
        _reg_hits[ip] = arr
    return True


def _hash_pw(password, salt=None):
    salt = salt or secrets.token_hex(16)
    dk = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt.encode("utf-8"), 120000).hex()
    return f"{salt}${dk}"


def _verify_pw(password, stored):
    try:
        salt, _ = stored.split("$", 1)
        return hmac.compare_digest(_hash_pw(password, salt), stored)
    except Exception:
        return False


def _sign_token(email, name, role, exp_ts, approved=False, plan="free"):
    ap_i = "1" if approved else "0"
    pl = (plan or "free").lower()
    payload = f"{email}|{name}|{role}|{exp_ts}|{ap_i}|{pl}"
    sig = hmac.new(_SECRET, payload.encode("utf-8"), hashlib.sha256).hexdigest()
    return f"{payload}|{sig}"


def _verify_token(token):
    if not token:
        return None
    try:
        parts = token.split("|")
        if len(parts) == 5:
            email, name, role, exp_s, sig = parts
            payload = f"{email}|{name}|{role}|{exp_s}"
            approved, plan = False, "free"
        elif len(parts) == 7:
            email, name, role, exp_s, ap_i, pl, sig = parts
            payload = f"{email}|{name}|{role}|{exp_s}|{ap_i}|{pl}"
            approved = (ap_i == "1")
            plan = (pl or "free").lower()
        else:
            return None
        expected = hmac.new(_SECRET, payload.encode("utf-8"), hashlib.sha256).hexdigest()
        if not hmac.compare_digest(sig, expected):
            return None
        if int(exp_s) < int(time.time()):
            return None
        return {"email": email, "name": name, "role": role, "approved": approved, "plan": plan}
    except Exception:
        return None



def _send_custom_telegram(bot_token, chat_id, text):
    token = (bot_token or "").strip()
    cid = (chat_id or "").strip()
    if not token or ":" not in token or not cid:
        return False, "Invalid Telegram Bot Token or Chat ID."
    try:
        url = f"https://api.telegram.org/bot{token}/sendMessage"
        payload = json.dumps({
            "chat_id": cid,
            "text": text,
            "parse_mode": "HTML",
            "disable_web_page_preview": True,
        }).encode("utf-8")
        req = urllib.request.Request(url, data=payload, headers={"Content-Type": "application/json"}, method="POST")
        with urllib.request.urlopen(req, timeout=10) as resp:
            raw = resp.read().decode("utf-8", errors="ignore")
            data = json.loads(raw) if raw else {}
            if data.get("ok"):
                return True, None
            return False, data.get("description") or "Telegram API error"
    except Exception as e:
        return False, str(e)


def _current_user_state():
    tok = request.cookies.get("akamai_session") or request.headers.get("X-Auth-Token")
    sess = _verify_token(tok)
    if not sess:
        return None
    if sess["role"] == "founder" and sess["email"] == FOUNDER_EMAIL:
        return {"email": sess["email"], "name": "Dev · Founder", "role": "founder", "approved": True, "plan": "premium", "requested_plan": "premium"}
    users = _load_users()
    u = users.get(sess["email"])
    if not u:
        # Auto-restore user session & unlocked plan if Render redeploy wiped ephemeral users.json
        restored_ap = bool(sess.get("approved", False))
        restored_plan = (sess.get("plan") or "free").lower() if restored_ap else "free"
        u = {
            "name": sess.get("name") or sess["email"].split("@")[0],
            "role": sess.get("role") or "user",
            "approved": restored_ap,
            "plan": restored_plan,
            "requested_plan": restored_plan if restored_ap else "",
            "created_at": int(time.time()),
            "restored_from_session": True,
        }
        users[sess["email"]] = u
        _save_users(users)
        _sync_vault(sess["email"], u)
    if u.get("is_trial") and u.get("trial_expires_at") and time.time() > float(u.get("trial_expires_at")):
        u["approved"] = False
        u["plan"] = "free"
        u["is_trial"] = False
        users[sess["email"]] = u
        _save_users(users)
    approved = bool(u.get("approved", False))
    plan = (u.get("plan") or ("pro" if approved else "free")).lower() if approved else "free"
    return {
        "email": sess["email"],
        "name": u.get("name", sess["name"]),
        "role": u.get("role", "user"),
        "approved": approved,
        "plan": plan,
        "requested_plan": (u.get("requested_plan") or "").lower(),
        "has_custom_tg": bool(u.get("custom_tg_bot_token") and u.get("custom_tg_chat_id")),
        "custom_tg_chat_id": u.get("custom_tg_chat_id") or "",
    }


def create_auth_blueprint():
    bp = Blueprint("auth_pro", __name__)

    @bp.before_app_request
    def _guard_test_telegram():
        if request.path != "/api/test-telegram" or request.method != "POST":
            return None
        user = _current_user_state()
        if user and user.get("role") == "founder" and user.get("email") == FOUNDER_EMAIL:
            return None  # Founder uses app.py's system Telegram bot

        data = request.get_json(silent=True) or {}
        bot_token = (data.get("bot_token") or "").strip()
        chat_id = (data.get("chat_id") or "").strip()

        if (not bot_token or not chat_id) and user:
            users = _load_users()
            u = users.get(user["email"]) or {}
            bot_token = bot_token or (u.get("custom_tg_bot_token") or "").strip()
            chat_id = chat_id or (u.get("custom_tg_chat_id") or "").strip()

        if not bot_token or ":" not in bot_token or not chat_id:
            return jsonify({
                "ok": False,
                "need_custom_bot": True,
                "error": "មានតែ Founder ទេដែលប្រើ Bot របស់ប្រព័ន្ធបាន! សូមបញ្ចូល Telegram Bot Token និង Chat ID ផ្ទាល់ខ្លួនរបស់អ្នកដើម្បី Test។",
            }), 403

        ok, err = _send_custom_telegram(
            bot_token,
            chat_id,
            "✅ <b>AKAMAI AI SIGNAL</b>: Personal Telegram bot connected successfully!",
        )
        if ok and user:
            users = _load_users()
            if user["email"] in users:
                users[user["email"]]["custom_tg_bot_token"] = bot_token
                users[user["email"]]["custom_tg_chat_id"] = chat_id
                _save_users(users)
        return jsonify({"ok": ok, "custom": True, "error": err}), (200 if ok else 400)

    @bp.route("/api/auth/stats")
    def api_auth_stats():
        users = _load_users()
        items = sorted(users.items(), key=lambda kv: kv[1].get("created_at", 0), reverse=True)
        initials = []
        for em, info in items[:5]:
            raw = (info.get("name") or em or "T").strip()
            initials.append(raw[0].upper() if raw else "T")
        return jsonify({"ok": True, "count": len(users), "initials": initials})

    @bp.route("/api/auth/me")
    def api_auth_me():
        user = _current_user_state()
        return jsonify({"logged_in": bool(user), "user": user})

    @bp.route("/api/auth/register", methods=["POST"])
    def api_auth_register():
        if not _check_register_rate(_client_ip()):
            return jsonify({"ok": False, "error": "Too many registration attempts. Please try again later."}), 429
        data = request.get_json(silent=True) or {}
        email = (data.get("email") or "").strip().lower()
        password = data.get("password") or ""
        name = (data.get("name") or email.split("@")[0] or "Trader").strip()
        otp = (data.get("otp") or "").strip()

        if not email or "@" not in email or "." not in email.split("@")[-1]:
            return jsonify({"ok": False, "error": "Please enter a valid email address."}), 400
        if email == FOUNDER_EMAIL:
            return jsonify({"ok": False, "error": "Reserved Dev · Founder email."}), 400
        if len(password) < 4:
            return jsonify({"ok": False, "error": "Password must be at least 4 characters."}), 400

        users = _load_users()
        if email in users:
            return jsonify({"ok": False, "error": "Email already registered. Please sign in."}), 400

        if not otp:
            code = _issue_otp(email, "register")
            sent, err = _send_otp_email(email, code, "register")
            if not sent:
                return jsonify({"ok": False, "error": err}), 400
            return jsonify({"ok": True, "otp_required": True, "message": "5-digit verification code sent to your email."})

        ok_otp, otp_err = _verify_otp(email, "register", otp)
        if not ok_otp:
            return jsonify({"ok": False, "error": otp_err}), 400

        users[email] = {
            "name": name,
            "pw": _hash_pw(password),
            "role": "user",
            "approved": False,  # Locked until Dev · Founder unlocks
            "email_verified": True,
            "created_at": int(time.time()),
        }
        _save_users(users)
        _sync_vault(email, users[email], method="email", notify_new=True)

        exp = int(time.time()) + 30 * 86400
        tok = _sign_token(email, name, "user", exp)
        resp = make_response(jsonify({
            "ok": True,
            "user": {"email": email, "name": name, "role": "user", "approved": False},
        }))
        _set_session_cookie(resp, tok, max_age=30 * 86400)
        return resp

    @bp.route("/api/auth/login", methods=["POST"])
    def api_auth_login():
        data = request.get_json(silent=True) or {}
        email = (data.get("email") or "").strip().lower()
        password = data.get("password") or ""
        ip = _client_ip()
        locked, rem_sec = _check_login_locked(ip, email)
        if locked:
            mins = max(1, (rem_sec + 59) // 60)
            return jsonify({"ok": False, "error": f"Too many failed login attempts. Please wait {mins} minute(s)."}), 429
        otp = (data.get("otp") or "").strip()
        remember = bool(data.get("remember", True))
        ttl = (30 * 86400) if remember else 86400

        if email == FOUNDER_EMAIL and hmac.compare_digest(password, FOUNDER_PASSWORD):
            if _smtp_ready() and not otp:
                code = _issue_otp(email, "login")
                sent, err = _send_otp_email(email, code, "login")
                if not sent:
                    return jsonify({"ok": False, "error": err}), 400
                return jsonify({"ok": True, "otp_required": True, "message": "5-digit login code sent to your email."})
            if _smtp_ready() and otp:
                ok_otp, otp_err = _verify_otp(email, "login", otp)
                if not ok_otp:
                    return jsonify({"ok": False, "error": otp_err}), 400
            tok = _sign_token(FOUNDER_EMAIL, "Dev · Founder", "founder", int(time.time()) + ttl)
            resp = make_response(jsonify({
                "ok": True,
                "user": {"email": FOUNDER_EMAIL, "name": "Dev · Founder", "role": "founder", "approved": True},
            }))
            _clear_login_fail(ip, email)
            _set_session_cookie(resp, tok, max_age=ttl if remember else None)
            return resp

        users = _load_users()
        u = users.get(email)
        if not u or not _verify_pw(password, u.get("pw", "")):
            _record_login_fail(ip, email)
            return jsonify({"ok": False, "error": "Invalid email or password."}), 401

        if not otp:
            code = _issue_otp(email, "login")
            sent, err = _send_otp_email(email, code, "login")
            if not sent:
                return jsonify({"ok": False, "error": err}), 400
            return jsonify({"ok": True, "otp_required": True, "message": "5-digit login code sent to your email."})

        ok_otp, otp_err = _verify_otp(email, "login", otp)
        if not ok_otp:
            return jsonify({"ok": False, "error": otp_err}), 400

        role = u.get("role", "user")
        approved = bool(u.get("approved", False))
        plan = (u.get("plan") or ("pro" if approved else "free")).lower() if approved else "free"
        tok = _sign_token(email, u["name"], role, int(time.time()) + ttl, approved=approved, plan=plan)
        resp = make_response(jsonify({
            "ok": True,
            "user": {"email": email, "name": u["name"], "role": role, "approved": approved, "plan": plan, "requested_plan": (u.get("requested_plan") or "").lower()},
        }))
        _clear_login_fail(ip, email)
        _set_session_cookie(resp, tok, max_age=ttl if remember else None)
        return resp

    @bp.route("/api/auth/forgot_password", methods=["POST"])
    def api_auth_forgot_password():
        data = request.get_json(silent=True) or {}
        email = (data.get("email") or "").strip().lower()
        if not email or "@" not in email:
            return jsonify({"ok": False, "error": "Please enter your registered email address."}), 400
        if email == FOUNDER_EMAIL:
            return jsonify({"ok": False, "error": "Founder password is managed in server environment settings."}), 400
        users = _load_users()
        if email not in users:
            return jsonify({"ok": False, "error": "No account found with this email."}), 404
        code = _issue_otp(email, "reset")
        sent, err = _send_otp_email(email, code, "reset")
        if not sent:
            return jsonify({"ok": False, "error": err}), 400
        return jsonify({"ok": True, "message": "5-digit password reset code sent to your email."})

    @bp.route("/api/auth/reset_password", methods=["POST"])
    def api_auth_reset_password():
        data = request.get_json(silent=True) or {}
        email = (data.get("email") or "").strip().lower()
        otp = (data.get("otp") or "").strip()
        new_pw = data.get("new_password") or ""
        if not email or "@" not in email:
            return jsonify({"ok": False, "error": "Valid email required."}), 400
        if len(new_pw) < 4:
            return jsonify({"ok": False, "error": "New password must be at least 4 characters."}), 400
        users = _load_users()
        u = users.get(email)
        if not u:
            return jsonify({"ok": False, "error": "Account not found."}), 404
        ok_otp, otp_err = _verify_otp(email, "reset", otp)
        if not ok_otp:
            return jsonify({"ok": False, "error": otp_err}), 400

        u["pw"] = _hash_pw(new_pw)
        u["email_verified"] = True
        users[email] = u
        _save_users(users)

        role = u.get("role", "user")
        approved = bool(u.get("approved", False))
        plan = (u.get("plan") or ("pro" if approved else "free")).lower() if approved else "free"
        tok = _sign_token(email, u.get("name", email.split("@")[0]), role, int(time.time()) + 30 * 86400, approved=approved, plan=plan)
        resp = make_response(jsonify({
            "ok": True,
            "user": {"email": email, "name": u.get("name", email.split("@")[0]), "role": role, "approved": approved, "plan": plan},
        }))
        _set_session_cookie(resp, tok, max_age=30 * 86400)
        return resp

    @bp.route("/api/auth/google/start")
    def api_auth_google_start():
        if not _google_ready():
            if request.args.get("check") == "1":
                return jsonify({"ok": False, "error": "Google OAuth is not configured yet (set GOOGLE_CLIENT_ID & GOOGLE_CLIENT_SECRET)."}), 400
            return redirect("/?auth_err=google_not_configured")
        if request.args.get("check") == "1":
            return jsonify({"ok": True})
        redirect_uri = os.getenv("GOOGLE_REDIRECT_URI", "").strip() or (request.url_root.rstrip("/") + "/api/auth/google/callback")
        st_nonce = secrets.token_urlsafe(24)
        st_sig = hmac.new(_SECRET, st_nonce.encode("utf-8"), hashlib.sha256).hexdigest()
        state_val = f"{st_nonce}.{st_sig}"
        qs = urllib.parse.urlencode({
            "client_id": GOOGLE_CLIENT_ID,
            "redirect_uri": redirect_uri,
            "response_type": "code",
            "scope": "openid email profile",
            "state": state_val,
            "prompt": "select_account",
        })
        resp = make_response(redirect(f"https://accounts.google.com/o/oauth2/v2/auth?{qs}"))
        resp.set_cookie("akamai_g_state", state_val, max_age=600, httponly=True, samesite="Lax")
        return resp

    @bp.route("/api/auth/google/callback")
    def api_auth_google_callback():
        if not _google_ready():
            return redirect("/?auth_err=google_not_configured")
        code = request.args.get("code") or ""
        state_q = request.args.get("state") or ""
        state_c = request.cookies.get("akamai_g_state") or ""
        if not code or not state_q or not state_c or not hmac.compare_digest(state_q, state_c):
            return redirect("/?auth_err=google_state_invalid")
        redirect_uri = os.getenv("GOOGLE_REDIRECT_URI", "").strip() or (request.url_root.rstrip("/") + "/api/auth/google/callback")
        try:
            body = urllib.parse.urlencode({
                "code": code,
                "client_id": GOOGLE_CLIENT_ID,
                "client_secret": GOOGLE_CLIENT_SECRET,
                "redirect_uri": redirect_uri,
                "grant_type": "authorization_code",
            }).encode("utf-8")
            req = urllib.request.Request("https://oauth2.googleapis.com/token", data=body, headers={"Content-Type": "application/x-www-form-urlencoded"}, method="POST")
            with urllib.request.urlopen(req, timeout=10) as resp:
                tok_data = json.loads(resp.read().decode("utf-8"))
            access_tok = tok_data.get("access_token")
            if not access_tok:
                return redirect("/?auth_err=google_token_failed")
            uireq = urllib.request.Request("https://www.googleapis.com/oauth2/v3/userinfo", headers={"Authorization": f"Bearer {access_tok}"})
            with urllib.request.urlopen(uireq, timeout=10) as uresp:
                uinfo = json.loads(uresp.read().decode("utf-8"))
            email = (uinfo.get("email") or "").strip().lower()
            if not email or not uinfo.get("email_verified", True):
                return redirect("/?auth_err=google_email_unverified")
            name = (uinfo.get("name") or email.split("@")[0]).strip()
        except Exception:
            return redirect("/?auth_err=google_oauth_error")

        if email == FOUNDER_EMAIL:
            tok = _sign_token(FOUNDER_EMAIL, "Dev · Founder", "founder", int(time.time()) + 30 * 86400)
        else:
            users = _load_users()
            u = users.get(email)
            if not u:
                u = {
                    "name": name,
                    "pw": _hash_pw(secrets.token_urlsafe(24)),
                    "role": "user",
                    "approved": False,
                    "google_verified": True,
                    "email_verified": True,
                    "created_at": int(time.time()),
                }
            else:
                u["google_verified"] = True
                u["email_verified"] = True
                if not u.get("name"):
                    u["name"] = name
            users[email] = u
            _save_users(users)
            _sync_vault(email, u, method="google", notify_new=True)
            tok = _sign_token(email, u.get("name", name), u.get("role", "user"), int(time.time()) + 30 * 86400)

        resp = make_response(redirect("/"))
        resp.delete_cookie("akamai_g_state")
        _set_session_cookie(resp, tok, max_age=30 * 86400)
        return resp

    @bp.route("/api/auth/logout", methods=["POST"])
    def api_auth_logout():
        resp = make_response(jsonify({"ok": True}))
        resp.delete_cookie("akamai_session")
        return resp

    @bp.route("/api/auth/telegram_login", methods=["POST"])
    def api_auth_telegram_login():
        data = request.get_json(silent=True) or {}
        raw_user = (data.get("tg_username") or "").strip().lstrip("@")
        raw_phone = (data.get("tg_phone") or "").strip()
        remember = bool(data.get("remember", True))
        ttl = (30 * 86400) if remember else 86400

        if len(raw_user) < 3 or not all(c.isalnum() or c == "_" for c in raw_user):
            return jsonify({"ok": False, "error": "Please enter a valid Telegram username (e.g. @username)."}), 400
        phone_digits = "".join(c for c in raw_phone if c.isdigit())
        if len(phone_digits) < 8:
            return jsonify({"ok": False, "error": "Please enter a valid Telegram phone number (e.g. +855 12 345 678)."}), 400

        tg_key = f"tg:{raw_user.lower()}"
        users = _load_users()
        u = users.get(tg_key)
        if not u:
            u = {
                "name": f"@{raw_user}",
                "pw": _hash_pw(secrets.token_urlsafe(24)),
                "role": "user",
                "approved": False,
                "login_method": "telegram",
                "tg_username": f"@{raw_user}",
                "tg_phone": raw_phone,
                "tg_phone_digits": phone_digits,
                "created_at": int(time.time()),
            }
            users[tg_key] = u
            _save_users(users)
        else:
            saved_digits = u.get("tg_phone_digits") or "".join(c for c in (u.get("tg_phone") or "") if c.isdigit())
            if saved_digits and not hmac.compare_digest(phone_digits[-8:], saved_digits[-8:]):
                return jsonify({"ok": False, "error": "Telegram phone number does not match this @username."}), 401
            u["tg_username"] = f"@{raw_user}"
            u["tg_phone"] = raw_phone
            u["tg_phone_digits"] = phone_digits
            users[tg_key] = u
            _save_users(users)
        _sync_vault(tg_key, u, method="telegram", notify_new=True)

        role = u.get("role", "user")
        approved = bool(u.get("approved", False))
        plan = (u.get("plan") or ("pro" if approved else "free")).lower() if approved else "free"
        tok = _sign_token(tg_key, u["name"], role, int(time.time()) + ttl)
        resp = make_response(jsonify({
            "ok": True,
            "user": {
                "email": tg_key,
                "name": u["name"],
                "role": role,
                "approved": approved,
                "plan": plan,
                "tg_username": u["tg_username"],
                "tg_phone": u["tg_phone"],
            },
        }))
        resp.set_cookie("akamai_session", tok, max_age=ttl if remember else None, httponly=True, samesite="Lax")
        return resp

    @bp.route("/api/auth/admin/users")
    def api_auth_admin_users():
        me = _current_user_state()
        if not me or me.get("role") != "founder":
            return jsonify({"ok": False, "error": "Dev · Founder access required."}), 403
        users = _load_users()
        reqs = _load_pay_requests()
        latest_req_by_email = {}
        for r in reqs:
            em = (r.get("email") or "").lower()
            if em:
                latest_req_by_email[em] = r

        out = []
        for em, info in users.items():
            last_order = info.get("last_order") or latest_req_by_email.get(em)
            active_plan = (info.get("plan") or "free").lower()
            req_plan = (info.get("requested_plan") or "").lower()
            feat_plan = req_plan if req_plan in PLAN_FEATURES else (active_plan if active_plan in PLAN_FEATURES else "")
            out.append({
                "email": em,
                "name": info.get("name", em),
                "approved": bool(info.get("approved", False)),
                "plan": active_plan,
                "requested_plan": req_plan,
                "features": PLAN_FEATURES.get(feat_plan, []),
                "last_order": last_order,
                "created_at": info.get("created_at", 0),
            })
        out.sort(key=lambda x: ((x.get("last_order") or {}).get("created_at", 0), x["created_at"]), reverse=True)
        pending_orders = [r for r in reversed(reqs) if r.get("status") == "pending_founder_approval"]
        return jsonify({"ok": True, "users": out, "pending_orders": pending_orders[:30]})

    @bp.route("/api/auth/admin/export_members")
    def api_auth_admin_export_members():
        me = _current_user_state()
        if not me or me.get("role") != "founder":
            return jsonify({"ok": False, "error": "Dev · Founder access required."}), 403
        if not user_vault_pro:
            return jsonify({"ok": False, "error": "user_vault_pro not available."}), 500
        csv_text = user_vault_pro.export_csv_text()
        resp = make_response(csv_text)
        resp.headers["Content-Type"] = "text/csv; charset=utf-8"
        resp.headers["Content-Disposition"] = "attachment; filename=members_unlock.csv"
        return resp

    @bp.route("/api/auth/admin/toggle", methods=["POST"])
    def api_auth_admin_toggle():
        me = _current_user_state()
        if not me or me.get("role") != "founder":
            return jsonify({"ok": False, "error": "Only Dev · Founder can unlock users."}), 403
        data = request.get_json(silent=True) or {}
        email = (data.get("email") or "").strip().lower()
        approved = bool(data.get("approved", False))

        users = _load_users()
        if email not in users:
            return jsonify({"ok": False, "error": "User not found."}), 404
        plan = (data.get("plan") or users[email].get("requested_plan") or "pro").strip().lower()
        if plan not in ("pro", "vip", "premium"):
            plan = "pro"
        users[email]["approved"] = approved
        users[email]["plan"] = plan if approved else "free"
        if users[email].get("last_order"):
            users[email]["last_order"]["status"] = "approved" if approved else "locked"
        _save_users(users)
        _sync_vault(email, users[email])

        reqs = _load_pay_requests()
        changed_req = False
        for r in reqs:
            if (r.get("email") or "").lower() == email and r.get("status") == "pending_founder_approval":
                r["status"] = "approved" if approved else "locked"
                r["resolved_at"] = _now_kh_str()
                changed_req = True
        if changed_req:
            _save_pay_requests(reqs)

        return jsonify({"ok": True, "email": email, "approved": approved, "plan": users[email]["plan"]})

    @bp.route("/api/auth/payment_request", methods=["POST"])
    def api_auth_payment_request():
        data = request.get_json(silent=True) or {}
        email = (data.get("email") or "").strip().lower()
        password = data.get("password") or ""
        plan = (data.get("plan") or "pro").strip().lower()
        if plan not in ("pro", "vip", "premium"):
            plan = "pro"
        billing = str(data.get("billing") or "monthly").strip().lower()
        amount = str(data.get("amount") or "").strip()
        ref = str(data.get("ref") or "").strip()

        if not email or "@" not in email:
            return jsonify({"ok": False, "error": "Please enter a valid email address."}), 400
        if len(password) < 4:
            return jsonify({"ok": False, "error": "Please enter your account password (min 4 chars)."}), 400

        features = PLAN_FEATURES.get(plan, [])
        order_rec = {
            "ref": ref,
            "plan": plan,
            "features": features,
            "billing": billing,
            "amount": amount,
            "email": email,
            "created_at": int(time.time()),
            "time_kh": _now_kh_str(),
            "status": "pending_founder_approval",
        }

        users = _load_users()
        if email in users:
            if not _verify_pw(password, users[email].get("pw", "")):
                return jsonify({"ok": False, "error": "Incorrect password for this email."}), 401
            users[email]["requested_plan"] = plan
            users[email]["last_order"] = order_rec
            user_name = users[email].get("name", email.split("@")[0])
        else:
            user_name = email.split("@")[0] or "Trader"
            users[email] = {
                "name": user_name,
                "pw": _hash_pw(password),
                "role": "user",
                "approved": False,  # NEVER auto-unlock! Only Dev · Founder can unlock after receiving payment
                "plan": "free",
                "requested_plan": plan,
                "last_order": order_rec,
                "created_at": int(time.time()),
            }
        _save_users(users)

        reqs = _load_pay_requests()
        reqs.append(order_rec)
        _save_pay_requests(reqs)

        # Immediately notify Dev · Founder on Telegram with user & purchased features
        _notify_founder_payment_async(email, user_name, plan, billing, amount, ref, features)

        return jsonify({"ok": True, "ref": ref, "approved": False})

    @bp.route("/api/auth/tg_quick_action", methods=["GET"])
    def api_auth_tg_quick_action():
        t = request.args.get("t", "")
        info = _verify_tg_action_token(t)
        if not info:
            return (
                "<html><body style='font-family:Segoe UI,sans-serif;background:#070b14;color:#f87171;padding:32px;text-align:center;'>"
                "<h2>⚠️ Link Expired or Invalid</h2><p>Please unlock from Website → Users (Founder).</p></body></html>",
                403,
            )

        email = info["email"]
        plan = info["plan"] if info["plan"] in ("pro", "vip", "premium") else "pro"
        ref = info["ref"]
        do_unlock = (info["action"] == "unlock")

        users = _load_users()
        if email not in users:
            return (
                "<html><body style='font-family:Segoe UI,sans-serif;background:#070b14;color:#f87171;padding:32px;text-align:center;'>"
                f"<h2>User Not Found</h2><p>{html.escape(email)}</p></body></html>",
                404,
            )

        users[email]["approved"] = do_unlock
        users[email]["plan"] = plan if do_unlock else "free"
        if do_unlock:
            users[email]["requested_plan"] = plan
        if isinstance(users[email].get("last_order"), dict):
            users[email]["last_order"]["status"] = "approved" if do_unlock else "locked"
        _save_users(users)
        _sync_vault(email, users[email])

        reqs = _load_pay_requests()
        changed = False
        for r in reqs:
            if r.get("email") == email and (not ref or r.get("ref") == ref or r.get("status") == "pending_founder_approval"):
                r["status"] = "approved" if do_unlock else "locked"
                changed = True
        if changed:
            _save_pay_requests(reqs)

        opp_action = "lock" if do_unlock else "unlock"
        opp_tok = _make_tg_action_token(email, plan, ref, action=opp_action)
        opp_url = f"{PUBLIC_BASE_URL}/api/auth/tg_quick_action?t={urllib.parse.quote(opp_tok)}"
        badge_color = "#4ade80" if do_unlock else "#f87171"
        title_txt = f"✅ UNLOCKED {plan.upper()}" if do_unlock else "🔒 ACCOUNT LOCKED"
        opp_label = "🔒 Lock Account Back" if do_unlock else f"✅ Unlock {plan.upper()} Again"

        return (
            f"<!doctype html><html><head><meta name='viewport' content='width=device-width,initial-scale=1'>"
            f"<title>AKAMAI AI SIGNAL • {title_txt}</title></head>"
            f"<body style='margin:0;font-family:Segoe UI,Arial,sans-serif;background:#070b14;color:#e2e8f0;display:flex;align-items:center;justify-content:center;min-height:100vh;padding:20px;'>"
            f"<div style='max-width:420px;width:100%;background:#0f172a;border:1px solid {badge_color};border-radius:16px;padding:24px;text-align:center;box-shadow:0 20px 50px rgba(0,0,0,0.5);'>"
            f"<div style='font-size:22px;font-weight:900;color:{badge_color};margin-bottom:10px;'>{title_txt}</div>"
            f"<p style='margin:6px 0;'><strong>User:</strong> {html.escape(email)}</p>"
            f"<p style='margin:6px 0;'><strong>Plan:</strong> {html.escape(users[email]['plan'].upper())}</p>"
            f"<p style='margin:6px 0 18px;color:#94a3b8;font-size:13px;'>Ref: {html.escape(ref or '—')} • {_now_kh_str()}</p>"
            f"<a href='{opp_url}' style='display:inline-block;padding:10px 18px;border-radius:10px;background:#1e293b;color:#e2e8f0;text-decoration:none;font-weight:700;font-size:14px;border:1px solid #334155;'>{opp_label}</a>"
            f"</div></body></html>"
        )

    return bp