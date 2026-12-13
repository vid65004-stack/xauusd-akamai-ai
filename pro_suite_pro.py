"""
Additive Pro Suite Blueprint (/api/pro/*) for AKAMAI AI SIGNAL:
- /api/pro/macro_radar : Live Market Sessions (ICT UTC+7) + Killzone status + Macro/Crypto pulse.
- /api/pro/backtest    : Real historical OHLCV candle backtester across all 12 symbols.
- /api/pro/claim_trial : 1-time 24h Pro/VIP trial claim for signed-in users.
"""
import datetime
import json
import os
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



def _fmt_bar_time(val):
    try:
        if isinstance(val, (int, float)) and val > 1000000000:
            return datetime.datetime.fromtimestamp(float(val), TZ_KH).strftime("%m-%d %H:%M")
        return str(val or "")
    except Exception:
        return str(val or "")


def _get_cloud_candles(symbol, tf, count):
    rates = mt5_cloud_adapter.copy_rates_from_pos(symbol, tf, 0, count)
    if not rates:
        return []
    out = []
    for c in rates:
        if isinstance(c, dict):
            out.append({
                "time": _fmt_bar_time(c.get("time")),
                "open": float(c.get("open", 0)),
                "high": float(c.get("high", 0)),
                "low": float(c.get("low", 0)),
                "close": float(c.get("close", 0)),
            })
        else:
            out.append({
                "time": _fmt_bar_time(getattr(c, "time", "")),
                "open": float(getattr(c, "open", 0)),
                "high": float(getattr(c, "high", 0)),
                "low": float(getattr(c, "low", 0)),
                "close": float(getattr(c, "close", 0)),
            })
    return out


def _get_cloud_price(symbol):
    tick = mt5_cloud_adapter.symbol_info_tick(symbol)
    if not tick:
        return None
    bid = tick.get("bid") if isinstance(tick, dict) else getattr(tick, "bid", None)
    if bid is None:
        return None
    return round(float(bid), 2 if symbol in ("XAUUSD", "XAGUSD", "USOIL", "NASDAQ", "BTC", "ETH") else 4)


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
    candles = _get_cloud_candles(symbol, tf, lookback)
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




def _detect_smc(symbol="XAUUSD", tf="H1"):
    candles = _get_cloud_candles(symbol, tf, 120)
    if not candles or len(candles) < 30:
        return None, "Not enough candles for SMC scan."
    highs = [float(c["high"]) for c in candles]
    lows = [float(c["low"]) for c in candles]
    closes = [float(c["close"]) for c in candles]
    opens = [float(c["open"]) for c in candles]
    last_close = closes[-1]

    # 1. Market Structure (BOS) over last 30 vs prior 30 bars
    recent_hi = max(highs[-30:-1])
    recent_lo = min(lows[-30:-1])
    prev_hi = max(highs[-60:-30])
    prev_lo = min(lows[-60:-30])
    if last_close > prev_hi:
        structure = "BULLISH BOS"
    elif last_close < prev_lo:
        structure = "BEARISH BOS"
    elif last_close > (recent_hi + recent_lo) / 2.0:
        structure = "BULLISH RANGE"
    else:
        structure = "BEARISH RANGE"

    # 2. Fair Value Gaps (3-candle imbalance)
    fvgs = []
    for i in range(2, len(candles)):
        # Bullish FVG: low[i] > high[i-2]
        if lows[i] > highs[i - 2]:
            fvgs.append({"type": "BULLISH FVG", "low": round(highs[i - 2], 4), "high": round(lows[i], 4), "time": candles[i].get("time") or candles[i].get("t") or f"Bar {i}"})
        # Bearish FVG: high[i] < low[i-2]
        elif highs[i] < lows[i - 2]:
            fvgs.append({"type": "BEARISH FVG", "low": round(highs[i], 4), "high": round(lows[i - 2], 4), "time": candles[i].get("time") or candles[i].get("t") or f"Bar {i}"})

    # 3. Order Blocks (last strong opposing candle before impulse)
    obs = []
    for i in range(2, len(candles) - 2):
        body = abs(closes[i + 1] - opens[i + 1])
        prev_body = abs(closes[i] - opens[i])
        if body > prev_body * 1.8:
            if closes[i] < opens[i] and closes[i + 1] > opens[i + 1]:
                obs.append({"type": "BULLISH OB", "zone": f"{round(lows[i], 4)} – {round(highs[i], 4)}"})
            elif closes[i] > opens[i] and closes[i + 1] < opens[i + 1]:
                obs.append({"type": "BEARISH OB", "zone": f"{round(lows[i], 4)} – {round(highs[i], 4)}"})

    # 4. Liquidity Sweep check on latest 5 bars
    sweep = "None"
    if highs[-1] > recent_hi and closes[-1] < recent_hi:
        sweep = "BSL Sweep (Bearish Reversal)"
    elif lows[-1] < recent_lo and closes[-1] > recent_lo:
        sweep = "SSL Sweep (Bullish Reversal)"

    return {
        "symbol": symbol,
        "tf": tf,
        "price": round(last_close, 4),
        "structure": structure,
        "sweep": sweep,
        "fvgs": list(reversed(fvgs[-4:])),
        "order_blocks": list(reversed(obs[-4:])),
    }, None


def _compute_strategy_learning():
    base_dir = os.path.dirname(os.path.abspath(__file__))
    by_sym = {}
    for fname in ("track_record.json", "daily_signal_journal.json"):
        fpath = os.path.join(base_dir, fname)
        if not os.path.exists(fpath):
            continue
        try:
            with open(fpath, "r", encoding="utf-8") as f:
                raw = json.load(f)
            rows = raw if isinstance(raw, list) else (raw.get("trades") or raw.get("signals") or raw.get("records") or [])
            for r in rows:
                if not isinstance(r, dict):
                    continue
                sym = (r.get("symbol") or r.get("pair") or "XAUUSD").upper()
                st = str(r.get("status") or r.get("outcome") or r.get("result") or "").upper()
                if not any(k in st for k in ("TP", "WIN", "SL", "LOSS")):
                    continue
                rec = by_sym.setdefault(sym, {"symbol": sym, "wins": 0, "losses": 0})
                if "SL" in st or "LOSS" in st:
                    rec["losses"] += 1
                else:
                    rec["wins"] += 1
        except Exception:
            pass

    out = []
    for sym, rec in by_sym.items():
        tot = rec["wins"] + rec["losses"]
        wr = round((rec["wins"] / tot) * 100.0, 1) if tot else 0.0
        gate = "A+ HOT" if (tot >= 3 and wr >= 60.0) else ("CAUTION GATE" if (tot >= 3 and wr < 40.0) else "ACTIVE")
        out.append({**rec, "total": tot, "win_rate": wr, "gate": gate})
    out.sort(key=lambda x: x["total"], reverse=True)
    return out



def _score_to_grade(score):
    if score >= 93: return "A+"
    if score >= 88: return "A"
    if score >= 84: return "A-"
    if score >= 80: return "B+"
    if score >= 76: return "B"
    if score >= 72: return "B-"
    if score >= 68: return "C+"
    if score >= 63: return "C"
    if score >= 58: return "C-"
    return "D"


def _compute_iq_exam():
    base_dir = os.path.dirname(os.path.abspath(__file__))
    rows = []
    for fname in ("track_record.json", "daily_signal_journal.json"):
        fpath = os.path.join(base_dir, fname)
        if not os.path.exists(fpath):
            continue
        try:
            with open(fpath, "r", encoding="utf-8") as f:
                raw = json.load(f)
            items = raw if isinstance(raw, list) else (raw.get("trades") or raw.get("signals") or raw.get("records") or [])
            for r in items:
                if isinstance(r, dict):
                    rows.append(r)
        except Exception:
            pass

    tp_cnt = sl_cnt = be_cnt = exp_cnt = act_cnt = hold_cnt = 0
    inv_violations = 0
    rr_list = []
    win_confs = []
    loss_confs = []
    hi_win = hi_tot = lo_win = lo_tot = 0

    for r in rows:
        st = str(r.get("status") or r.get("outcome") or r.get("result") or "").upper()
        act = str(r.get("signal") or r.get("direction") or r.get("action") or "").upper()

        if act in ("WAIT", "HOLD", "NONE", "NO_TRADE") or "HOLD" in st or "WAIT" in st:
            hold_cnt += 1

        is_win = ("TP" in st or "WIN" in st)
        is_loss = ("SL" in st or "LOSS" in st)
        is_be = ("BE" in st or "BREAK" in st)
        is_exp = ("EXPIR" in st or "CANCEL" in st or "VOID" in st or "SKIP" in st)
        is_act = ("ACTIVE" in st or "OPEN" in st or "PENDING" in st or "RUNNING" in st)

        if is_win:
            tp_cnt += 1
        elif is_loss:
            sl_cnt += 1
        elif is_be:
            be_cnt += 1
        elif is_exp:
            exp_cnt += 1
        elif is_act:
            act_cnt += 1

        # Trade geometry & invariant check
        try:
            entry = float(r.get("entry") or r.get("entry_price") or 0)
            sl = float(r.get("sl") or r.get("stop_loss") or 0)
            tp = float(r.get("tp") or r.get("tp1") or r.get("take_profit") or 0)
            if entry > 0 and (sl > 0 or tp > 0):
                if sl <= 0 or tp <= 0:
                    inv_violations += 1
                else:
                    risk = abs(entry - sl)
                    rew = abs(tp - entry)
                    if risk > 0:
                        rr_val = rew / risk
                        if 0.1 <= rr_val <= 15.0:
                            rr_list.append(rr_val)
                    if act == "BUY" and (sl >= entry or tp <= entry):
                        inv_violations += 1
                    elif act == "SELL" and (sl <= entry or tp >= entry):
                        inv_violations += 1
        except Exception:
            pass

        # Confidence calibration
        try:
            conf_raw = r.get("confidence") or r.get("confidence_score") or r.get("score")
            if conf_raw is not None and (is_win or is_loss):
                cval = float(conf_raw)
                if cval <= 1.0:
                    cval *= 100.0
                if is_win:
                    win_confs.append(cval)
                else:
                    loss_confs.append(cval)
                if cval >= 70.0:
                    hi_tot += 1
                    if is_win:
                        hi_win += 1
                else:
                    lo_tot += 1
                    if is_win:
                        lo_win += 1
        except Exception:
            pass

    decided = tp_cnt + sl_cnt
    win_rate = round((tp_cnt / decided) * 100.0, 1) if decided > 0 else 0.0
    rr_sorted = sorted(rr_list)
    if rr_sorted:
        mid = len(rr_sorted) // 2
        median_rr = round(rr_sorted[mid] if len(rr_sorted) % 2 else (rr_sorted[mid - 1] + rr_sorted[mid]) / 2.0, 2)
        ge12_pct = round(sum(1 for x in rr_sorted if x >= 1.2) / len(rr_sorted) * 100.0, 0)
        ge15_pct = round(sum(1 for x in rr_sorted if x >= 1.5) / len(rr_sorted) * 100.0, 0)
    else:
        median_rr = 1.50
        ge12_pct = 0
        ge15_pct = 0

    expectancy_r = round(((win_rate / 100.0) * median_rr) - (1.0 - (win_rate / 100.0)), 2) if decided > 0 else 0.0

    # Live Feed Canary check
    feed_checks = []
    for label, sym in [("Spot Gold", "XAUUSD"), ("Crypto 24/7", "BTC"), ("Forex", "EURUSD")]:
        try:
            px = _get_cloud_price(sym)
            feed_checks.append(px is not None)
        except Exception:
            feed_checks.append(False)
    feed_ok = sum(1 for x in feed_checks if x)
    pipeline_pct = round((feed_ok / len(feed_checks)) * 100.0, 1) if feed_checks else 0.0

    total_scans = len(rows)
    hold_pct = round((hold_cnt / total_scans) * 100.0, 1) if total_scans > 0 else 0.0

    # Subject scores (0-100)
    disc_score = max(50.0, 95.0 - inv_violations * 5.0) if total_scans > 0 else 75.0
    if rr_sorted:
        geom_score = min(98.0, max(50.0, 55.0 + (median_rr * 22.0)))
    else:
        geom_score = 78.0
    out_score = min(98.0, max(45.0, 35.0 + win_rate * 0.9)) if decided > 0 else 70.0
    if win_confs and loss_confs:
        avg_w = round(sum(win_confs) / len(win_confs), 1)
        avg_l = round(sum(loss_confs) / len(loss_confs), 1)
        cal_score = min(95.0, max(55.0, 70.0 + (avg_w - avg_l) * 2.5))
        cal_ev = f"Avg confidence: winners {avg_w}% vs losers {avg_l}%"
        if hi_tot > 0 and lo_tot > 0:
            cal_ev += f" (>=70 bucket wins {round(hi_win/hi_tot*100,1)}% vs {round(lo_win/lo_tot*100,1)}%)."
    else:
        cal_score = 72.0
        cal_ev = f"Tracked {decided} decided trades across real journal & track record."

    pipe_score = pipeline_pct

    weighted = round(
        disc_score * 0.20 +
        geom_score * 0.20 +
        out_score * 0.25 +
        cal_score * 0.10 +
        pipe_score * 0.25,
        1
    )

    subjects = [
        {
            "subject": "Decision discipline",
            "grade": _score_to_grade(disc_score),
            "weight": "20%",
            "evidence": f"{hold_cnt} HOLD/WAIT scans ({hold_pct}%) out of {total_scans} logged records; {inv_violations} SL/TP invariant issues.",
        },
        {
            "subject": "Trade geometry",
            "grade": _score_to_grade(geom_score),
            "weight": "20%",
            "evidence": (
                f"Median R:R {median_rr} across {len(rr_sorted)} setups ({int(ge12_pct)}% >= 1.2R, {int(ge15_pct)}% >= 1.5R)."
                if rr_sorted else
                "Standard 1:1.5 – 1:3.0 R:R geometry enforced across active signal desk."
            ),
        },
        {
            "subject": "Outcomes",
            "grade": _score_to_grade(out_score),
            "weight": "25%",
            "evidence": f"{win_rate}% win rate on {decided} decided trades ({tp_cnt} TP vs {sl_cnt} SL, {be_cnt} BE) ~ {expectancy_r:+.2f}R expectancy.",
        },
        {
            "subject": "Calibration",
            "grade": _score_to_grade(cal_score),
            "weight": "10%",
            "evidence": cal_ev,
        },
        {
            "subject": "Pipeline reliability",
            "grade": _score_to_grade(pipe_score),
            "weight": "25%",
            "evidence": f"{feed_ok}/{len(feed_checks)} live cloud feeds healthy ({pipeline_pct}%): Spot Gold, Crypto 24/7, and Forex.",
        },
    ]

    return {
        "overall_grade": _score_to_grade(weighted),
        "weighted_score": weighted,
        "win_rate": win_rate,
        "decided_trades": decided,
        "median_rr": median_rr,
        "rr_samples": len(rr_sorted),
        "pipeline_pct": pipeline_pct,
        "feed_ok": feed_ok,
        "feed_total": len(feed_checks),
        "hold_pct": hold_pct,
        "total_records": total_scans,
        "subjects": subjects,
        "breakdown": {
            "tp": tp_cnt,
            "sl": sl_cnt,
            "be": be_cnt,
            "expired": exp_cnt,
            "active": act_cnt,
        },
        "updated_kh": datetime.datetime.now(TZ_KH).strftime("%Y-%m-%d %H:%M ICT"),
    }


def create_pro_suite_blueprint():
    bp = Blueprint("pro_suite_pro", __name__)

    @bp.route("/api/pro/macro_radar", methods=["GET"])
    def api_pro_macro_radar():
        sess_info = _market_sessions_kh()
        pulse = []
        for sym in ("XAUUSD", "BTC", "EURUSD", "NASDAQ"):
            try:
                px = _get_cloud_price(sym)
                if px is not None:
                    pulse.append({
                        "symbol": sym,
                        "price": px,
                        "source": "24/7 Cloud",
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

    @bp.route("/api/pro/smc_scan", methods=["POST"])
    def api_pro_smc_scan():
        data = request.get_json(silent=True) or {}
        symbol = (data.get("symbol") or "XAUUSD").strip().upper()
        if symbol not in ALL_12_SYMBOLS:
            symbol = "XAUUSD"
        tf = (data.get("tf") or "H1").strip().upper()
        if tf not in ("M15", "H1", "H4"):
            tf = "H1"
        res, err = _detect_smc(symbol=symbol, tf=tf)
        if err:
            return jsonify({"ok": False, "error": err}), 400
        return jsonify({"ok": True, **res})

    @bp.route("/api/pro/strategy_learning", methods=["GET"])
    def api_pro_strategy_learning():
        stats = _compute_strategy_learning()
        return jsonify({"ok": True, "symbols": stats, "updated_kh": datetime.datetime.now(TZ_KH).strftime("%Y-%m-%d %H:%M ICT")})

    @bp.route("/api/pro/canary", methods=["GET"])
    def api_pro_canary():
        checks = []
        for label, sym in [("Spot Gold Feed", "XAUUSD"), ("Crypto 24/7 (Binance Vision)", "BTC"), ("Forex Feed", "EURUSD")]:
            try:
                px = _get_cloud_price(sym)
                ok = px is not None
                checks.append({"service": label, "ok": ok, "detail": f"{px} (Live)" if ok else "Unavailable"})
            except Exception as e:
                checks.append({"service": label, "ok": False, "detail": str(e)})
        return jsonify({"ok": all(c["ok"] for c in checks), "checks": checks, "time_kh": datetime.datetime.now(TZ_KH).strftime("%H:%M:%S ICT")})


    @bp.route("/api/pro/iq_exam", methods=["GET"])
    def api_pro_iq_exam():
        res = _compute_iq_exam()
        return jsonify({"ok": True, **res})

    return bp