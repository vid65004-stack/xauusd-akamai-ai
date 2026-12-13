"""
Additive Pro Suite Blueprint (/api/pro/*) for AKAMAI AI SIGNAL:
- /api/pro/macro_radar : Live Market Sessions (ICT UTC+7) + Killzone status + Macro/Crypto pulse.
- /api/pro/backtest    : Real historical OHLCV candle backtester across all 12 symbols.
- /api/pro/claim_trial : 1-time 24h Pro/VIP trial claim for signed-in users.
"""
import datetime
import time
from flask import Blueprint, jsonify, request

import auth_pro
import mt5_cloud_adapter

TZ_KH = datetime.timezone(datetime.timedelta(hours=7))

ALL_12_SYMBOLS = [
    "XAUUSD", "XAGUSD", "USOIL", "NASDAQ",
    "EURUSD", "GBPUSD", "USDJPY",
    "BTC", "ETH", "SOL", "BNB", "XRP",
]


def _market_sessions_kh():
    now = datetime.datetime.now(TZ_KH)
    h = now.hour + now.minute / 60.0
    # Sessions in ICT (UTC+7):
    # Sydney: 04:00-13:00, Tokyo: 07:00-16:00, London: 14:00-23:00 (DST: 14-23/15-00), NY: 19:00-04:00
    sydney = 4 <= h < 13
    tokyo = 7 <= h < 16
    london = 14 <= h < 23
    ny = (h >= 19) or (h < 4)
    overlap = london and ny  # 19:00 - 23:00 ICT (Peak Gold/FX liquidity)
    killzone = (
        "London Killzone (14:00–17:00 ICT)" if 14 <= h < 17
        else "NY Killzone / Overlap (19:00–22:30 ICT)" if 19 <= h < 22.5
        else "Asia Range (07:00–11:00 ICT)" if 7 <= h < 11
        else "Off-Peak / Crypto 24/7"
    )
    return {
        "time_kh": now.strftime("%H:%M ICT"),
        "weekday": now.strftime("%A"),
        "sessions": [
            {"name": "Tokyo / Asia", "open": tokyo, "hours": "07:00 – 16:00 ICT"},
            {"name": "London", "open": london, "hours": "14:00 – 23:00 ICT"},
            {"name": "New York", "open": ny, "hours": "19:00 – 04:00 ICT"},
            {"name": "Crypto 24/7", "open": True, "hours": "Always Open (Binance Vision)"},
        ],
        "overlap_active": overlap,
        "killzone": killzone,
    }


def _pip_mult(sym):
    s = (sym or "XAUUSD").upper()
    if s in ("XAUUSD", "XAGUSD"):
        return 10.0  # $1.00 = 10 pips
    if "JPY" in s:
        return 100.0
    if s in ("BTC", "ETH", "SOL", "BNB", "XRP", "USOIL", "NASDAQ"):
        return 1.0
    return 10000.0


def _ema(vals, period):
    if not vals:
        return []
    k = 2.0 / (period + 1)
    out = [vals[0]]
    for v in vals[1:]:
        out.append(v * k + out[-1] * (1.0 - k))
    return out


def _run_real_backtest(symbol="XAUUSD", tf="H1", rr=2.0, lookback=240):
    candles = mt5_cloud_adapter.fetch_candles_cloud(symbol, tf, count=lookback)
    if not candles or len(candles) < 50:
        return None, "Not enough historical candles available right now."

    closes = [float(c["close"]) for c in candles]
    highs = [float(c["high"]) for c in candles]
    lows = [float(c["low"]) for c in candles]
    ema_fast = _ema(closes, 9)
    ema_slow = _ema(closes, 21)
    mult = _pip_mult(symbol)

    trades = []
    i = 25
    while i < len(candles) - 5:
        prev_diff = ema_fast[i - 1] - ema_slow[i - 1]
        curr_diff = ema_fast[i] - ema_slow[i]
        side = None
        if prev_diff <= 0 < curr_diff:
            side = "BUY"
        elif prev_diff >= 0 > curr_diff:
            side = "SELL"

        if not side:
            i += 1
            continue

        entry = closes[i]
        # Swing SL over last 6 candles
        if side == "BUY":
            sl = min(lows[max(0, i - 6):i + 1])
            risk = entry - sl
            if risk <= 0:
                i += 1
                continue
            tp = entry + risk * rr
        else:
            sl = max(highs[max(0, i - 6):i + 1])
            risk = sl - entry
            if risk <= 0:
                i += 1
                continue
            tp = entry - risk * rr

        outcome = "OPEN"
        exit_price = closes[-1]
        exit_idx = len(candles) - 1
        for j in range(i + 1, min(len(candles), i + 48)):
            hi, lo = highs[j], lows[j]
            if side == "BUY":
                if lo <= sl:
                    outcome, exit_price, exit_idx = "SL", sl, j
                    break
                if hi >= tp:
                    outcome, exit_price, exit_idx = "TP", tp, j
                    break
            else:
                if hi >= sl:
                    outcome, exit_price, exit_idx = "SL", sl, j
                    break
                if lo <= tp:
                    outcome, exit_price, exit_idx = "TP", tp, j
                    break

        if outcome in ("TP", "SL"):
            pips = ((exit_price - entry) if side == "BUY" else (entry - exit_price)) * mult
            trades.append({
                "time": candles[i].get("time") or candles[i].get("t") or f"Bar #{i}",
                "side": side,
                "entry": round(entry, 4),
                "sl": round(sl, 4),
                "tp": round(tp, 4),
                "outcome": outcome,
                "pips": round(pips, 1),
            })
            i = exit_idx + 1
        else:
            i += 1

    wins = sum(1 for t in trades if t["outcome"] == "TP")
    losses = sum(1 for t in trades if t["outcome"] == "SL")
    total = wins + losses
    win_rate = round((wins / total) * 100.0, 1) if total else 0.0
    gross_win = sum(t["pips"] for t in trades if t["pips"] > 0)
    gross_loss = abs(sum(t["pips"] for t in trades if t["pips"] < 0))
    net_pips = round(sum(t["pips"] for t in trades), 1)
    profit_factor = round(gross_win / gross_loss, 2) if gross_loss > 0 else (round(gross_win, 2) if gross_win > 0 else 0.0)

    # Max drawdown in pips
    eq = 0.0
    peak = 0.0
    max_dd = 0.0
    for t in trades:
        eq += t["pips"]
        if eq > peak:
            peak = eq
        dd = peak - eq
        if dd > max_dd:
            max_dd = dd

    return {
        "symbol": symbol,
        "tf": tf,
        "rr": rr,
        "candles_scanned": len(candles),
        "total_trades": total,
        "wins": wins,
        "losses": losses,
        "win_rate": win_rate,
        "net_pips": net_pips,
        "profit_factor": profit_factor,
        "max_dd_pips": round(max_dd, 1),
        "trades": list(reversed(trades[-12:])),
    }, None


def create_pro_suite_blueprint():
    bp = Blueprint("pro_suite_pro", __name__)

    @bp.route("/api/pro/macro_radar", methods=["GET"])
    def api_pro_macro_radar():
        sess_info = _market_sessions_kh()
        pulse = []
        for sym in ("XAUUSD", "BTC", "EURUSD", "NASDAQ"):
            try:
                q = mt5_cloud_adapter.fetch_quote_cloud(sym)
                if q and q.get("price"):
                    pulse.append({
                        "symbol": sym,
                        "price": q.get("price"),
                        "source": q.get("source", "Cloud"),
                    })
            except Exception:
                pass
        return jsonify({"ok": True, **sess_info, "pulse": pulse})

    @bp.route("/api/pro/backtest", methods=["POST"])
    def api_pro_backtest():
        data = request.get_json(silent=True) or {}
        symbol = (data.get("symbol") or "XAUUSD").strip().upper()
        if symbol not in ALL_12_SYMBOLS:
            symbol = "XAUUSD"
        tf = (data.get("tf") or "H1").strip().upper()
        if tf not in ("M15", "H1", "H4"):
            tf = "H1"
        try:
            rr = float(data.get("rr") or 2.0)
            rr = max(1.0, min(5.0, rr))
        except Exception:
            rr = 2.0

        res, err = _run_real_backtest(symbol=symbol, tf=tf, rr=rr, lookback=240)
        if err:
            return jsonify({"ok": False, "error": err}), 400
        return jsonify({"ok": True, **res})

    @bp.route("/api/pro/claim_trial", methods=["POST"])
    def api_pro_claim_trial():
        user = auth_pro._current_user_state()
        if not user:
            return jsonify({"ok": False, "error": "Please sign in first to claim your 24h Free VIP Trial."}), 401
        email = user["email"]
        users = auth_pro._load_users()
        u = users.get(email) or {"name": user["name"], "role": user["role"], "approved": False, "plan": "free"}
        if u.get("approved") and u.get("plan") in ("pro", "vip", "premium") and not u.get("is_trial"):
            return jsonify({"ok": True, "already_paid": True, "plan": u["plan"], "message": f"Your {u['plan'].upper()} plan is already active!"})
        if u.get("trial_claimed"):
            return jsonify({"ok": False, "error": "24h Free Trial has already been claimed on this account."}), 400

        u["approved"] = True
        u["plan"] = "vip"
        u["is_trial"] = True
        u["trial_claimed"] = True
        u["trial_expires_at"] = int(time.time()) + 86400
        users[email] = u
        auth_pro._save_users(users)
        auth_pro._sync_vault(email, u)
        return jsonify({"ok": True, "plan": "vip", "hours": 24, "message": "🎉 24-Hour VIP Trial Activated!"})

    return bp