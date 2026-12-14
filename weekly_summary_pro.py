"""
Additive Weekly Signal Summary Blueprint (/api/weekly_summary) for AKAMAI AI SIGNAL.
- Aggregates ONLY real verified outcomes across ALL 12 symbols (XAUUSD, XAGUSD, USOIL,
  NASDAQ, EURUSD, GBPUSD, USDJPY, BTC, ETH, SOL, BNB, XRP) + News Signal Pro
  from track_record.json, daily_signal_journal.json, and news_signal_pro_state.json
  for the selected week (Monday-Sunday ICT UTC+7).
- Deduplicates entries so trades appearing in both files are never double-counted.
- Never invents or pads numbers; shows 0 when no trades occurred in that week.
"""
import datetime
import json
import os
import urllib.request
from flask import Blueprint, jsonify, request

ICT = datetime.timezone(datetime.timedelta(hours=7))


def _load_json(path, default):
    try:
        if os.path.exists(path):
            with open(path, "r", encoding="utf-8") as f:
                return json.load(f)
    except Exception:
        pass
    return default


def _week_bounds_ict(week_param="current"):
    now = datetime.datetime.now(ICT)
    today = now.date()
    monday = today - datetime.timedelta(days=today.weekday())
    if str(week_param or "").strip().lower() == "last":
        monday = monday - datetime.timedelta(days=7)
    sunday = monday + datetime.timedelta(days=6)
    start_dt = datetime.datetime.combine(monday, datetime.time.min, tzinfo=ICT)
    end_dt = datetime.datetime.combine(sunday, datetime.time.max, tzinfo=ICT)
    label = f"{monday.strftime('%d/%m')} – {sunday.strftime('%d/%m/%Y')}"
    return monday, sunday, start_dt.timestamp(), end_dt.timestamp(), label


def _to_ts(val):
    if val is None:
        return None
    if isinstance(val, (int, float)):
        v = float(val)
        return v / 1000.0 if v > 1e12 else v
    s = str(val).strip()
    if not s:
        return None
    try:
        v = float(s)
        return v / 1000.0 if v > 1e12 else v
    except Exception:
        pass
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%dT%H:%M:%S", "%Y-%m-%d"):
        try:
            dt = datetime.datetime.strptime(s[:19], fmt)
            return dt.replace(tzinfo=ICT).timestamp()
        except Exception:
            continue
    try:
        dt = datetime.datetime.fromisoformat(s.replace("Z", "+00:00"))
        return dt.timestamp()
    except Exception:
        return None


def _pips_from_trade(tr, sym_override=None):
    for k in ("pips", "profit_pips"):
        if tr.get(k) is not None:
            try:
                return float(tr[k])
            except Exception:
                pass
    pts = tr.get("points") if tr.get("points") is not None else tr.get("pts")
    sym = str(sym_override or tr.get("symbol") or "XAUUSD").upper()
    if pts is not None:
        try:
            v = float(pts)
            if "XAU" in sym or "GOLD" in sym or "XAG" in sym or "OIL" in sym:
                return v * 10.0
            return v
        except Exception:
            pass
    try:
        ent = float(tr.get("entry_price") if tr.get("entry_price") is not None else tr.get("entry"))
        ext = float(tr.get("close_price") if tr.get("close_price") is not None else tr.get("exit_price"))
        side = str(tr.get("side") or "").upper()
        diff = (ext - ent) if "BUY" in side else (ent - ext)
        if "USDJPY" in sym or "JPY" in sym:
            return diff * 100.0
        if any(fx in sym for fx in ("EURUSD", "GBPUSD", "AUDUSD", "NZDUSD", "USDCAD", "USDCHF")):
            return diff * 10000.0
        if "XAU" in sym or "GOLD" in sym or "XAG" in sym or "OIL" in sym:
            return diff * 10.0
        return diff
    except Exception:
        return 0.0


def _norm_sym(sym):
    s = str(sym or "XAUUSD").strip().upper()
    for base in ("XAUUSD", "XAGUSD", "USOIL", "NASDAQ", "EURUSD", "GBPUSD", "USDJPY", "BTC", "ETH", "SOL", "BNB", "XRP"):
        if base in s:
            return base
    return s or "XAUUSD"


def compute_weekly_summary(base_dir=".", week_param="current"):
    monday, sunday, start_ts, end_ts, week_label = _week_bounds_ict(week_param)

    tr_raw = _load_json(os.path.join(base_dir, "track_record.json"), {})
    if isinstance(tr_raw, dict):
        trades = tr_raw.get("trades") or tr_raw.get("history") or tr_raw.get("records") or []
    elif isinstance(tr_raw, list):
        trades = tr_raw
    else:
        trades = []

    total_signals = 0
    tp_count = 0
    be_count = 0
    sl_count = 0
    tp_pips = 0.0
    sl_pips = 0.0
    by_symbol = {}
    seen_keys = set()

    def _record_item(sym, side, entry_val, outcome_str, pips_val):
        nonlocal total_signals, tp_count, be_count, sl_count, tp_pips, sl_pips
        s_norm = _norm_sym(sym)
        total_signals += 1
        st = by_symbol.setdefault(s_norm, {"total": 0, "tp": 0, "be": 0, "sl": 0, "net_pips": 0.0})
        st["total"] += 1
        out_u = str(outcome_str or "").upper()
        if "BE" in out_u or "BREAKEVEN" in out_u:
            be_count += 1
            st["be"] += 1
        elif "SL" in out_u or "LOSS" in out_u or (pips_val < 0 and "TP" not in out_u):
            sl_count += 1
            sl_pips += abs(pips_val)
            st["sl"] += 1
            st["net_pips"] -= abs(pips_val)
        elif "TP" in out_u or "WIN" in out_u or pips_val > 0:
            tp_count += 1
            tp_pips += abs(pips_val)
            st["tp"] += 1
            st["net_pips"] += abs(pips_val)

    for tr in trades:
        if not isinstance(tr, dict):
            continue
        ts = _to_ts(tr.get("closed_at") or tr.get("close_time") or tr.get("ts") or tr.get("time") or tr.get("created_at"))
        if ts is None or ts < start_ts or ts > end_ts:
            continue
        sym = _norm_sym(tr.get("symbol"))
        side = str(tr.get("side") or "").upper()
        ent = tr.get("entry_price") if tr.get("entry_price") is not None else tr.get("entry")
        key = (sym, side, round(float(ent), 2) if ent is not None else None, int(ts // 60))
        seen_keys.add(key)
        outcome = tr.get("outcome") or tr.get("status") or tr.get("result") or ""
        pips = _pips_from_trade(tr, sym)
        _record_item(sym, side, ent, outcome, pips)

    # Also merge all 12-symbol signals from daily_signal_journal.json (list or dict, deduplicating against track_record)
    dj_raw = _load_json(os.path.join(base_dir, "daily_signal_journal.json"), [])
    dj_items = []
    if isinstance(dj_raw, list):
        dj_items = dj_raw
    elif isinstance(dj_raw, dict):
        days_map = dj_raw.get("days")
        if isinstance(days_map, dict):
            for dk, day_obj in days_map.items():
                if isinstance(day_obj, dict):
                    for sg in (day_obj.get("signals") or []):
                        if isinstance(sg, dict):
                            sg_copy = dict(sg)
                            sg_copy.setdefault("date", dk)
                            dj_items.append(sg_copy)
        else:
            dj_items = dj_raw.get("signals") or dj_raw.get("items") or []

    for sg in dj_items:
        if not isinstance(sg, dict):
            continue
        if sg.get("voided") or str(sg.get("status") or "").upper() == "VOID":
            continue
        ts = _to_ts(sg.get("created_ts") or sg.get("ts") or sg.get("date") or sg.get("time"))
        if ts is None:
            continue
        if ts < start_ts or ts > end_ts:
            continue
        sym = _norm_sym(sg.get("symbol"))
        side = str(sg.get("side") or "").upper()
        ent = sg.get("entry") if sg.get("entry") is not None else sg.get("entry_price")
        try:
            ent_key = round(float(ent), 2) if ent is not None else None
        except Exception:
            ent_key = None
        key = (sym, side, ent_key, int(ts // 60))
        if key in seen_keys:
            continue
        res = str(sg.get("result") or sg.get("status") or "").upper()
        if not res or res in ("OPEN", "PENDING", "WAIT"):
            continue
        seen_keys.add(key)

        # Compute pips from hit target or SL if close_price isn't explicitly stored
        pips = _pips_from_trade(sg, sym)
        if pips == 0.0 and ent is not None:
            try:
                ent_f = float(ent)
                exit_f = None
                if sg.get("tp3_hit") or "TP3" in res:
                    exit_f = sg.get("tp3") or sg.get("tp2") or sg.get("tp1")
                elif sg.get("tp2_hit") or "TP2" in res:
                    exit_f = sg.get("tp2") or sg.get("tp1")
                elif sg.get("tp1_hit") or "TP1" in res:
                    exit_f = sg.get("tp1")
                elif sg.get("sl_hit") or "SL" in res:
                    exit_f = sg.get("sl")
                if exit_f is not None:
                    sg_tmp = dict(sg, entry_price=ent_f, close_price=float(exit_f))
                    pips = _pips_from_trade(sg_tmp, sym)
            except Exception:
                pass
        _record_item(sym, side, ent, res, pips)

    # Real News Signal Pro history for the week
    ns_raw = _load_json(os.path.join(base_dir, "news_signal_pro_state.json"), {})
    ns_hist = ns_raw.get("history") if isinstance(ns_raw, dict) else []
    news_events = []
    news_net_pips = 0.0
    if isinstance(ns_hist, list):
        for ev in ns_hist:
            if not isinstance(ev, dict):
                continue
            ts = _to_ts(ev.get("ts") or ev.get("time") or ev.get("evaluated_at"))
            if ts is None or ts < start_ts or ts > end_ts:
                continue
            title = str(ev.get("title") or ev.get("event") or "News Event").strip()
            lean = str(ev.get("lean") or "").strip().title()
            outcome = str(ev.get("outcome") or ev.get("result") or "").strip()
            pips = float(ev.get("pips") or (float(ev.get("points") or 0.0) * 10.0))
            if pips != 0 or outcome:
                news_events.append({
                    "title": title,
                    "lean": lean,
                    "outcome": outcome,
                    "pips": round(pips, 1),
                })
                if "WIN" in outcome.upper() or pips > 0:
                    news_net_pips += abs(pips)
                elif "LOSS" in outcome.upper() or "SL" in outcome.upper():
                    news_net_pips -= abs(pips)

    tp_pips_r = round(tp_pips, 1)
    sl_pips_r = round(sl_pips, 1)
    net_pips_r = round((tp_pips - sl_pips) + news_net_pips, 1)

    tp_num = round(tp_pips_r / 10.0, 1)
    sl_num = round(sl_pips_r / 10.0, 1)
    net_num = round(abs(net_pips_r) / 10.0, 1)

    def _fmt_num(x):
        return str(int(x)) if float(x).is_integer() else f"{x:.1f}"

    lines = [
        f"🧨 Signal សប្ដាហ៍នេះ ({week_label}):",
        "",
        f"• {total_signals} Signal (All Markets) ⚡",
    ]
    for nev in news_events:
        side_str = f" {nev['lean']}" if nev.get("lean") else ""
        res_str = nev.get("outcome") or ("Win" if nev["pips"] >= 0 else "Loss")
        p_str = _fmt_num(abs(nev["pips"]))
        emoji = "📉" if "sell" in side_str.lower() else "📈"
        lines.append(f"• {nev['title']}{side_str} : {res_str} ( {p_str}pips ) {emoji}")

    lines.extend([
        f"• {tp_count} Full TP ✅",
        f"• {be_count} BE 🚫",
        f"• {sl_count} SL ❌",
    ])
    if by_symbol:
        lines.append("")
        for s_name, st in sorted(by_symbol.items(), key=lambda kv: kv[1]["total"], reverse=True):
            lines.append(f"  ◦ {s_name}: {st['total']} Sig ({st['tp']} TP / {st['sl']} SL)")

    lines.extend([
        "",
        f"• SL : {_fmt_num(sl_num)} លេខ ({_fmt_num(sl_pips_r)}pips) ❌",
        f"• TP : {_fmt_num(tp_num)} លេខ ({_fmt_num(tp_pips_r)}pips) ✅",
        "",
    ])
    if net_pips_r >= 0:
        lines.append(f"💥 សរុបសប្ដាហ៍នេះយើងចំណេញបាន Profit {_fmt_num(net_num)} លេខ ({_fmt_num(net_pips_r)}pips) ✅")
    else:
        lines.append(f"📉 សរុបសប្ដាហ៍នេះ Net -{_fmt_num(net_num)} លេខ (-{_fmt_num(abs(net_pips_r))}pips) ❌")

    return {
        "ok": True,
        "week": week_param,
        "week_label": week_label,
        "total_signals": total_signals,
        "tp_count": tp_count,
        "be_count": be_count,
        "sl_count": sl_count,
        "tp_pips": tp_pips_r,
        "sl_pips": sl_pips_r,
        "net_pips": net_pips_r,
        "tp_num": tp_num,
        "sl_num": sl_num,
        "net_num": net_num,
        "by_symbol": by_symbol,
        "news_events": news_events,
        "text": "\n".join(lines),
    }


def create_weekly_summary_blueprint(base_dir="."):
    bp = Blueprint("weekly_summary_pro", __name__)

    @bp.route("/api/weekly_summary")
    def api_weekly_summary():
        week = (request.args.get("week") or "current").strip().lower()
        return jsonify(compute_weekly_summary(base_dir=base_dir, week_param=week))

    @bp.route("/api/weekly_summary/send_telegram", methods=["POST"])
    def api_weekly_summary_send_telegram():
        data = request.get_json(silent=True) or {}
        week = (data.get("week") or "current").strip().lower()
        summary = compute_weekly_summary(base_dir=base_dir, week_param=week)
        token = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
        chat_id = os.environ.get("TELEGRAM_CHAT_ID", "").strip()
        if not token or not chat_id:
            return jsonify({"ok": False, "error": "Telegram bot token or chat ID not configured on server.", "summary": summary}), 400
        try:
            payload = json.dumps({"chat_id": chat_id, "text": summary["text"]}).encode("utf-8")
            req = urllib.request.Request(
                f"https://api.telegram.org/bot{token}/sendMessage",
                data=payload,
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            with urllib.request.urlopen(req, timeout=8) as resp:
                res = json.loads(resp.read().decode("utf-8"))
            if not res.get("ok"):
                return jsonify({"ok": False, "error": res.get("description") or "Telegram API error"}), 400
            return jsonify({"ok": True, "sent": True, "week_label": summary["week_label"]})
        except Exception as exc:
            return jsonify({"ok": False, "error": str(exc)}), 500

    return bp