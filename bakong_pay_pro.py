"""
Additive Bakong KHQR Payment & Auto-Unlock Blueprint (/api/pay/*) for AKAMAI AI SIGNAL.
- Generates dynamic EMVCo Bakong KHQR codes with exact USD plan amounts when BAKONG_TOKEN & BAKONG_ACCOUNT_ID are configured.
- Polls Bakong Open API (check_transaction_by_md5) and ONLY unlocks the purchased plan (pro / vip / premium)
  after Bakong confirms real payment (PAID).
- Gracefully falls back to static ACLEDA QR + Founder Telegram approval if Bakong credentials are not yet set.
"""
import html
import json
import os
import threading
import time
import urllib.request
from flask import Blueprint, jsonify, make_response, request

try:
    from bakong_khqr import KHQR
except Exception:
    KHQR = None

import auth_pro

BAKONG_TOKEN = os.getenv("BAKONG_TOKEN", "").strip()
BAKONG_ACCOUNT_ID = os.getenv("BAKONG_ACCOUNT_ID", "").strip()
BAKONG_MERCHANT_NAME = os.getenv("BAKONG_MERCHANT_NAME", "KEN DEVIT").strip() or "KEN DEVIT"
BAKONG_MERCHANT_CITY = os.getenv("BAKONG_MERCHANT_CITY", "Phnom Penh").strip() or "Phnom Penh"
BAKONG_PHONE = os.getenv("BAKONG_PHONE", "").strip()

PLAN_PRICES = {
    "pro": {"monthly": 10.0, "yearly": 100.0},
    "vip": {"monthly": 20.0, "yearly": 200.0},
    "premium": {"monthly": 50.0, "yearly": 500.0},
}

QR_TTL_SEC = 600  # 10 minutes per Bakong KHQR standard


def _bakong_ready():
    return bool(KHQR is not None and BAKONG_TOKEN and BAKONG_ACCOUNT_ID)


def _notify_founder_paid_async(email, name, plan, billing, amount_str, ref):
    token = (auth_pro.TELEGRAM_BOT_TOKEN or "").strip()
    chat_id = (auth_pro.FOUNDER_TG_CHAT_ID or "").strip()
    if not token or not chat_id:
        return
    feats = auth_pro.PLAN_FEATURES.get(plan, [])
    feat_lines = "\n".join(f"  • {html.escape(f)}" for f in feats)
    msg = (
        f"✅ <b>AUTO-UNLOCKED VIA BAKONG KHQR</b>\n"
        f"━━━━━━━━━━━━━━━\n"
        f"• <b>User:</b> {html.escape(name)} (<code>{html.escape(email)}</code>)\n"
        f"• <b>Plan:</b> {html.escape(plan.upper())} ({html.escape(billing)})\n"
        f"• <b>Paid:</b> {html.escape(amount_str)}\n"
        f"• <b>Order Ref:</b> <code>{html.escape(ref)}</code>\n"
        f"• <b>Time:</b> {auth_pro._now_kh_str()}\n"
        f"• <b>Unlocked Features:</b>\n{feat_lines}\n"
        f"━━━━━━━━━━━━━━━\n"
        f"<i>Verified 100% by Bakong Open API. Account unlocked automatically.</i>"
    )

    def _worker():
        try:
            url = f"https://api.telegram.org/bot{token}/sendMessage"
            payload = json.dumps({
                "chat_id": chat_id,
                "text": msg,
                "parse_mode": "HTML",
                "disable_web_page_preview": True,
            }).encode("utf-8")
            req = urllib.request.Request(url, data=payload, headers={"Content-Type": "application/json"}, method="POST")
            urllib.request.urlopen(req, timeout=8)
        except Exception:
            pass

    threading.Thread(target=_worker, daemon=True).start()


def _unlock_user_plan(email, plan, order_rec):
    users = auth_pro._load_users()
    u = users.get(email)
    if not isinstance(u, dict):
        return None
    u["approved"] = True
    u["plan"] = plan
    u["requested_plan"] = plan
    u["last_order"] = order_rec
    users[email] = u
    auth_pro._save_users(users)
    auth_pro._sync_vault(email, u)
    return u


def create_bakong_pay_blueprint():
    bp = Blueprint("bakong_pay_pro", __name__)

    @bp.route("/api/pay/config", methods=["GET"])
    def api_pay_config():
        return jsonify({
            "ok": True,
            "bakong_enabled": _bakong_ready(),
            "merchant_name": BAKONG_MERCHANT_NAME,
        })

    @bp.route("/api/pay/create_khqr", methods=["POST"])
    def api_pay_create_khqr():
        data = request.get_json(silent=True) or {}
        email = (data.get("email") or "").strip().lower()
        password = data.get("password") or ""
        plan = (data.get("plan") or "pro").strip().lower()
        if plan not in PLAN_PRICES:
            plan = "pro"
        billing = str(data.get("billing") or "monthly").strip().lower()
        if billing not in ("monthly", "yearly"):
            billing = "monthly"

        if not email or "@" not in email:
            return jsonify({"ok": False, "error": "Please enter a valid email address."}), 400
        if len(password) < 4:
            return jsonify({"ok": False, "error": "Please enter your account password (min 4 chars)."}), 400

        amount_val = PLAN_PRICES[plan][billing]
        amount_str = f"${amount_val:.2f}"
        ref = (str(data.get("ref") or "").strip() or f"AKM-{plan.upper()}-{int(time.time()) % 100000}")
        features = auth_pro.PLAN_FEATURES.get(plan, [])

        # Verify or create user account (still locked until payment is verified)
        users = auth_pro._load_users()
        if email in users:
            if not auth_pro._verify_pw(password, users[email].get("pw", "")):
                return jsonify({"ok": False, "error": "Incorrect password for this email."}), 401
            user_name = users[email].get("name", email.split("@")[0])
        else:
            user_name = email.split("@")[0] or "Trader"
            users[email] = {
                "name": user_name,
                "pw": auth_pro._hash_pw(password),
                "role": "user",
                "approved": False,
                "plan": "free",
                "requested_plan": plan,
                "created_at": int(time.time()),
            }

        now = int(time.time())

        # If Bakong credentials are not configured yet, fall back to static manual flow
        if not _bakong_ready():
            order_rec = {
                "ref": ref,
                "plan": plan,
                "features": features,
                "billing": billing,
                "amount": amount_str,
                "email": email,
                "created_at": now,
                "time_kh": auth_pro._now_kh_str(),
                "status": "pending_founder_approval",
            }
            users[email]["requested_plan"] = plan
            users[email]["last_order"] = order_rec
            auth_pro._save_users(users)
            reqs = auth_pro._load_pay_requests()
            reqs.append(order_rec)
            auth_pro._save_pay_requests(reqs)
            auth_pro._notify_founder_payment_async(email, user_name, plan, billing, amount_str, ref, features)
            return jsonify({"ok": True, "mode": "static_manual", "ref": ref, "approved": False})

        # Generate Dynamic Bakong KHQR
        try:
            khqr = KHQR(BAKONG_TOKEN)
            qr_kwargs = {
                "bank_account": BAKONG_ACCOUNT_ID,
                "merchant_name": BAKONG_MERCHANT_NAME[:25],
                "merchant_city": BAKONG_MERCHANT_CITY[:15],
                "amount": amount_val,
                "currency": "USD",
                "store_label": "AKAMAI AI SIGNAL",
                "bill_number": ref[:25],
                "terminal_label": "WEB",
                "static": False,
            }
            if BAKONG_PHONE:
                qr_kwargs["phone_number"] = BAKONG_PHONE
            qr_str = khqr.create_qr(**qr_kwargs)
            md5 = khqr.generate_md5(qr_str)
            qr_data_uri = khqr.qr_image(qr_str, format="base64_uri")
        except Exception as exc:
            return jsonify({"ok": False, "error": f"Could not generate Bakong KHQR: {exc}"}), 500

        order_rec = {
            "ref": ref,
            "md5": md5,
            "plan": plan,
            "features": features,
            "billing": billing,
            "amount": amount_str,
            "email": email,
            "created_at": now,
            "expires_at": now + QR_TTL_SEC,
            "time_kh": auth_pro._now_kh_str(),
            "status": "pending_bakong",
        }
        users[email]["requested_plan"] = plan
        users[email]["last_order"] = order_rec
        auth_pro._save_users(users)

        reqs = auth_pro._load_pay_requests()
        reqs.append(order_rec)
        auth_pro._save_pay_requests(reqs)

        return jsonify({
            "ok": True,
            "mode": "bakong_dynamic",
            "ref": ref,
            "md5": md5,
            "qr_data_uri": qr_data_uri,
            "amount": amount_str,
            "plan": plan,
            "expires_in": QR_TTL_SEC,
        })

    @bp.route("/api/pay/check_status", methods=["POST"])
    def api_pay_check_status():
        if not _bakong_ready():
            return jsonify({"ok": False, "error": "Bakong API is not configured."}), 400

        data = request.get_json(silent=True) or {}
        md5 = (data.get("md5") or "").strip().lower()
        ref = (data.get("ref") or "").strip()
        if not md5 and not ref:
            return jsonify({"ok": False, "error": "Missing payment md5 or ref."}), 400

        reqs = auth_pro._load_pay_requests()
        target_idx = None
        for idx in range(len(reqs) - 1, -1, -1):
            r = reqs[idx]
            if (md5 and (r.get("md5") or "").lower() == md5) or (ref and r.get("ref") == ref):
                target_idx = idx
                break

        if target_idx is None:
            return jsonify({"ok": False, "error": "Order not found."}), 404

        order = reqs[target_idx]
        email = order.get("email", "")
        plan = order.get("plan", "pro")
        md5 = order.get("md5") or md5

        if order.get("status") == "paid_verified":
            users = auth_pro._load_users()
            u = users.get(email, {})
            tok = auth_pro._sign_token(email, u.get("name", email), u.get("role", "user"), int(time.time()) + 30 * 86400, approved=True, plan=plan)
            resp = make_response(jsonify({"ok": True, "status": "PAID", "approved": True, "plan": plan, "ref": order.get("ref")}))
            resp.set_cookie("akamai_session", tok, max_age=30 * 86400, httponly=True, samesite="Lax")
            return resp

        if int(time.time()) > int(order.get("expires_at") or 0):
            order["status"] = "expired"
            reqs[target_idx] = order
            auth_pro._save_pay_requests(reqs)
            return jsonify({"ok": True, "status": "EXPIRED", "approved": False})

        try:
            khqr = KHQR(BAKONG_TOKEN)
            pay_status = khqr.check_payment(md5)
        except Exception as exc:
            return jsonify({"ok": True, "status": "UNPAID", "detail": str(exc)})

        if str(pay_status).upper() == "PAID":
            order["status"] = "paid_verified"
            order["paid_at"] = int(time.time())
            reqs[target_idx] = order
            auth_pro._save_pay_requests(reqs)

            u = _unlock_user_plan(email, plan, order)
            uname = (u or {}).get("name", email.split("@")[0])
            urole = (u or {}).get("role", "user")
            _notify_founder_paid_async(email, uname, plan, order.get("billing", "monthly"), order.get("amount", ""), order.get("ref", ""))

            tok = auth_pro._sign_token(email, uname, urole, int(time.time()) + 30 * 86400, approved=True, plan=plan)
            resp = make_response(jsonify({
                "ok": True,
                "status": "PAID",
                "approved": True,
                "plan": plan,
                "ref": order.get("ref"),
            }))
            resp.set_cookie("akamai_session", tok, max_age=30 * 86400, httponly=True, samesite="Lax")
            return resp

        return jsonify({"ok": True, "status": "UNPAID", "approved": False})

    return bp