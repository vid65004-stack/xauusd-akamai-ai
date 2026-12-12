"""
Additive Daily Signal Journal (TP1 / TP2 / TP3 / SL per Day) for AKAMAI AI SIGNAL.
- Automatically records every live BUY/SELL signal into daily_signal_journal.json grouped by day (UTC+7).
- Reads from state["symbols"][sym]["latest"], state["history"], state["open_trades"], state["closed_trades"],
  and news_signal_pro_state.json so no signal sent to Telegram is missed.
- Accurately maps closed_trades (tp_level / win / outcome) without re-grading old closed trades as SL.
- Tracks real-time hits for TP1, TP2, TP3, and SL using live MT5 bid/ask prices.
- Exposes /api/daily_journal and /api/daily_journal/csv.
"""
import csv
import datetime
import io
import json
import os
import threading
import time
from flask import Blueprint, Response, jsonify, request

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
JOURNAL_FILE = os.path.join(BASE_DIR, "daily_signal_journal.json")
NEWS_PRO_STATE_FILE = os.path.join(BASE_DIR, "news_signal_pro_state.json")
TZ_KH = datetime.timezone(datetime.timedelta(hours=7))
_jlock = threading.Lock()


def _today_kh():
    return datetime.datetime.now(TZ_KH).strftime("%Y-%m-%d")


def _now_time_kh():
    return datetime.datetime.now(TZ_KH).strftime("%H:%M:%S")


def _ts_to_kh(ts):
    try:
        t = float(ts)
        if t > 0:
            dt = datetime.datetime.fromtimestamp(t, TZ_KH)
            return dt.strftime("%Y-%m-%d"), dt.strftime("%H:%M:%S")
    except Exception:
        pass
    return _today_kh(), _now_time_kh()


def _load_journal():
    if not os.path.exists(JOURNAL_FILE):
        return []
    try:
        with open(JOURNAL_FILE, "r", encoding="utf-8") as f:
            data = json.load(f)
            return data if isinstance(data, list) else []
    except Exception:
        return []


def _save_journal(items):
    try:
        with open(JOURNAL_FILE, "w", encoding="utf-8") as f:
            json.dump(items[-2000:], f, indent=2, ensure_ascii=False)
    except Exception:
        pass


def _safe_float(v):
    try:
        return float(v)
    except (TypeError, ValueError):
        return None


def _compute_day_summary(entries):
    total = len(entries)
    void_c = sum(1 for e in entries if e.get("status") == "VOID" or e.get("voided"))
    active_entries = [e for e in entries if e.get("status") != "VOID" and not e.get("voided")]
    tp1_c = sum(1 for e in active_entries if e.get("tp1_hit"))
    tp2_c = sum(1 for e in active_entries if e.get("tp2_hit"))
    tp3_c = sum(1 for e in active_entries if e.get("tp3_hit"))
    sl_c = sum(1 for e in active_entries if e.get("sl_hit") and not e.get("tp1_hit"))
    open_c = sum(1 for e in active_entries if e.get("status") == "OPEN")
    closed = (tp1_c + sl_c)
    win_rate = round((tp1_c / closed) * 100.0, 1) if closed > 0 else 0.0
    return {
        "total": total,
        "tp1_count": tp1_c,
        "tp2_count": tp2_c,
        "tp3_count": tp3_c,
        "sl_count": sl_c,
        "open_count": open_c,
        "void_count": void_c,
        "win_rate": win_rate,
    }


def _session_name_kh(time_str):
    try:
        hr = int(str(time_str or "00").split(":")[0])
    except Exception:
        return "Other"
    if 7 <= hr < 14:
        return "Asia"
    if 14 <= hr < 19:
        return "London"
    if hr >= 19 or hr < 2:
        return "NY"
    return "Late"


def _entry_epoch(it):
    ct = _safe_float(it.get("created_ts"))
    if ct and ct > 0:
        return ct
    try:
        dt_s = f"{it.get('date', '')} {it.get('time', '00:00:00')}".strip()
        dt = datetime.datetime.strptime(dt_s, "%Y-%m-%d %H:%M:%S").replace(tzinfo=TZ_KH)
        return dt.timestamp()
    except Exception:
        return None


def get_learning_insights(limit=30):
    """LLM Self-Correction & Strategy Learning summary from recent closed non-VOID signals."""
    with _jlock:
        items = _load_journal()
    closed = [
        it for it in items
        if isinstance(it, dict)
        and it.get("status") != "VOID"
        and not it.get("voided")
        and (it.get("tp1_hit") or it.get("sl_hit"))
    ]
    recent = closed[-int(limit):]
    if not recent:
        return {
            "sample": 0,
            "win_rate": 0.0,
            "loss_streak": 0,
            "learning_context": "",
            "sessions": {},
        }

    wins = sum(1 for e in recent if e.get("tp1_hit"))
    total = len(recent)
    wr = round((wins / total) * 100.0, 1)

    buys = [e for e in recent if (e.get("side") or "").upper() == "BUY"]
    sells = [e for e in recent if (e.get("side") or "").upper() == "SELL"]
    buy_wr = round((sum(1 for e in buys if e.get("tp1_hit")) / len(buys)) * 100.0, 1) if buys else None
    sell_wr = round((sum(1 for e in sells if e.get("tp1_hit")) / len(sells)) * 100.0, 1) if sells else None

    loss_streak = 0
    for e in reversed(recent):
        if e.get("sl_hit") and not e.get("tp1_hit"):
            loss_streak += 1
        else:
            break

    sess_stats = {}
    for e in recent:
        sname = _session_name_kh(e.get("time"))
        st = sess_stats.setdefault(sname, {"wins": 0, "total": 0})
        st["total"] += 1
        if e.get("tp1_hit"):
            st["wins"] += 1
    for sname, st in sess_stats.items():
        st["win_rate"] = round((st["wins"] / st["total"]) * 100.0, 1) if st["total"] else 0.0

    parts = [f"Self-Correction ({total} closed): {wr}% WR"]
    if buy_wr is not None and sell_wr is not None:
        parts.append(f"BUY {buy_wr}% / SELL {sell_wr}%")
    weak_sess = [f"{k} ({v['win_rate']}%)" for k, v in sess_stats.items() if v["total"] >= 3 and v["win_rate"] < 45.0]
    if weak_sess:
        parts.append("Caution weak session: " + ", ".join(weak_sess))
    if loss_streak >= 2:
        parts.append(f"ALERT: {loss_streak} consecutive SL — demand stricter A+ confluence")

    return {
        "sample": total,
        "wins": wins,
        "losses": total - wins,
        "win_rate": wr,
        "buy_win_rate": buy_wr,
        "sell_win_rate": sell_wr,
        "loss_streak": loss_streak,
        "sessions": sess_stats,
        "learning_context": " | ".join(parts),
    }


def _dedupe_and_repair_items(items):
    """Repair corrupted entries (e.g. closed_trades breakeven SL==Entry miscounted as SL) and remove duplicates."""
    seen = {}
    cleaned = []
    changed = False

    for it in items:
        if not isinstance(it, dict):
            changed = True
            continue
        entry = _safe_float(it.get("entry"))
        sl = _safe_float(it.get("sl"))
        tp1 = _safe_float(it.get("tp1"))
        sym = it.get("symbol") or "XAUUSD"
        side = (it.get("side") or "").upper()
        dt = it.get("date") or ""
        if entry is None or tp1 is None or side not in ("BUY", "SELL"):
            changed = True
            continue

        # If SL == Entry (moved to breakeven by app.py after TP1 hit), it was a TP1+BE win, never a pure SL!
        if sl is not None and abs(sl - entry) < 0.02 and it.get("sl_hit") and not it.get("tp1_hit"):
            it["tp1_hit"] = True
            it["sl_hit"] = False
            it["status"] = "TP1+BE"
            changed = True

        dedupe_key = f"{dt}|{sym}|{side}|{round(entry, 2)}|{round(tp1, 2)}"
        if dedupe_key in seen:
            # Merge hit flags into the existing entry
            prev = seen[dedupe_key]
            for flag in ("tp1_hit", "tp2_hit", "tp3_hit"):
                if it.get(flag) and not prev.get(flag):
                    prev[flag] = True
            if prev.get("tp3_hit"):
                prev["status"] = "TP3"
            elif prev.get("tp2_hit"):
                prev["status"] = "TP2"
            elif prev.get("tp1_hit"):
                prev["status"] = "TP1+BE" if prev.get("sl_hit") else "TP1"
            changed = True
            continue

        seen[dedupe_key] = it
        cleaned.append(it)

    return cleaned, changed


def _collect_candidate_signals(state, state_lock):
    candidates = []
    prices_by_sym = {}

    with state_lock:
        symbols_map = state.get("symbols") or {}
        for sym_key, sst in symbols_map.items():
            if not isinstance(sst, dict):
                continue
            px = sst.get("price") or {}
            if isinstance(px, dict) and px.get("bid") is not None and px.get("ask") is not None:
                prices_by_sym[sym_key] = dict(px)
            latest = sst.get("latest")
            if isinstance(latest, dict):
                c = dict(latest)
                c.setdefault("symbol", sym_key)
                candidates.append(c)

        # Full history deque (newest first -> reverse so oldest added first)
        for h in reversed(list(state.get("history") or [])):
            if isinstance(h, dict):
                candidates.append(dict(h))

        # Open trades from track_record
        for tr in list(state.get("open_trades") or []):
            if isinstance(tr, dict):
                tp1_hit = bool(tr.get("tp1_hit", False))
                tp2_hit = bool(tr.get("tp2_hit", False))
                candidates.append({
                    "symbol": tr.get("symbol") or "XAUUSD",
                    "signal": tr.get("signal"),
                    "entry": tr.get("entry"),
                    "sl": tr.get("sl"),
                    "tp1": tr.get("tp1"),
                    "tp2": tr.get("tp2"),
                    "tp3": tr.get("tp3"),
                    "generated_ts": tr.get("opened_ts"),
                    "reason": tr.get("reason") or "AI Signal",
                    "_preset_tp1": tp1_hit,
                    "_preset_tp2": tp2_hit,
                    "_preset_tp3": False,
                    "_preset_sl": False,
                })

        # Closed trades from track_record (uses tp_level, win, outcome)
        for tr in list(state.get("closed_trades") or []):
            if isinstance(tr, dict):
                tp_lvl = int(tr.get("tp_level") or 0)
                outcome = str(tr.get("outcome") or "")
                win = bool(tr.get("win", False))
                tp3_hit = tp_lvl >= 3 or ("TP3" in outcome)
                tp2_hit = tp3_hit or tp_lvl == 2 or ("TP2" in outcome)
                tp1_hit = tp2_hit or tp_lvl == 1 or ("TP1" in outcome) or win
                sl_hit = (not tp1_hit) and ("SL" in outcome or not win)
                candidates.append({
                    "symbol": tr.get("symbol") or "XAUUSD",
                    "signal": tr.get("signal"),
                    "entry": tr.get("entry"),
                    "sl": tr.get("sl"),
                    "tp1": tr.get("tp1"),
                    "tp2": tr.get("tp2"),
                    "tp3": tr.get("tp3"),
                    "generated_ts": tr.get("opened_ts") or tr.get("closed_ts"),
                    "reason": tr.get("reason") or "AI Signal",
                    "_is_closed": True,
                    "_preset_tp1": tp1_hit,
                    "_preset_tp2": tp2_hit,
                    "_preset_tp3": tp3_hit,
                    "_preset_sl": sl_hit,
                })

    # Also check news_signal_pro_state.json for confirmed/active news signals
    if os.path.exists(NEWS_PRO_STATE_FILE):
        try:
            with open(NEWS_PRO_STATE_FILE, "r", encoding="utf-8") as f:
                ndata = json.load(f)
            if isinstance(ndata, dict):
                for _, rec in ndata.items():
                    if not isinstance(rec, dict):
                        continue
                    lean = (rec.get("lean") or "").upper()
                    if lean in ("BUY", "SELL") and rec.get("sl") is not None and rec.get("tp1") is not None:
                        entry_px = rec.get("entry") or rec.get("zone_hi") or rec.get("zone_lo")
                        if entry_px is not None:
                            candidates.append({
                                "symbol": "XAUUSD",
                                "signal": lean,
                                "entry": entry_px,
                                "sl": rec.get("sl"),
                                "tp1": rec.get("tp1"),
                                "tp2": rec.get("tp2"),
                                "tp3": rec.get("tp3"),
                                "generated_ts": rec.get("ts"),
                                "news_tag": rec.get("title") or "News Signal",
                                "reason": rec.get("summary") or rec.get("title") or "USD News Signal",
                            })
        except Exception:
            pass

    return candidates, prices_by_sym


def start_daily_journal_pro(state, state_lock):
    def _watcher():
        while True:
            try:
                candidates, prices_by_sym = _collect_candidate_signals(state, state_lock)

                with _jlock:
                    items = _load_journal()
                    items, repaired = _dedupe_and_repair_items(items)
                    changed = repaired

                    # Index by both sig_key and (symbol, side, entry, tp1) to prevent duplicates across history/open_trades/closed_trades
                    by_sig_key = {it.get("sig_key"): it for it in items if it.get("sig_key")}
                    by_trade_sig = {}
                    for it in items:
                        e_v = _safe_float(it.get("entry"))
                        t1_v = _safe_float(it.get("tp1"))
                        if e_v is not None and t1_v is not None:
                            tsig = f"{it.get('symbol')}|{it.get('side')}|{round(e_v, 2)}|{round(t1_v, 2)}"
                            by_trade_sig[tsig] = it

                    for sig in candidates:
                        side = (sig.get("signal") or "").upper()
                        entry = _safe_float(sig.get("entry"))
                        sl = _safe_float(sig.get("sl"))
                        tp1 = _safe_float(sig.get("tp1"))
                        tp2 = _safe_float(sig.get("tp2"))
                        tp3 = _safe_float(sig.get("tp3"))
                        if side not in ("BUY", "SELL") or entry is None or sl is None or tp1 is None:
                            continue

                        sym = sig.get("symbol") or "XAUUSD"
                        gen_ts = sig.get("generated_ts")
                        gen_at = str(sig.get("generated_at") or gen_ts or "")
                        sig_key = f"{sym}|{gen_at}|{side}|{round(entry, 2)}"
                        trade_sig = f"{sym}|{side}|{round(entry, 2)}|{round(tp1, 2)}"

                        tp1_hit = bool(sig.get("_preset_tp1", False))
                        tp2_hit = bool(sig.get("_preset_tp2", False))
                        tp3_hit = bool(sig.get("_preset_tp3", False))
                        sl_hit = bool(sig.get("_preset_sl", False))

                        existing = by_sig_key.get(sig_key) or by_trade_sig.get(trade_sig)
                        if existing is not None:
                            # Update preset status from closed_trades / open_trades if it progressed
                            upd = False
                            if tp1_hit and not existing.get("tp1_hit"):
                                existing["tp1_hit"] = True
                                upd = True
                            if tp2_hit and not existing.get("tp2_hit"):
                                existing["tp2_hit"] = True
                                upd = True
                            if tp3_hit and not existing.get("tp3_hit"):
                                existing["tp3_hit"] = True
                                upd = True
                            if sl_hit and not existing.get("sl_hit") and not existing.get("tp1_hit"):
                                existing["sl_hit"] = True
                                upd = True
                            if upd:
                                if existing.get("tp3_hit"):
                                    existing["status"] = "TP3"
                                elif existing.get("tp2_hit"):
                                    existing["status"] = "TP2"
                                elif existing.get("tp1_hit"):
                                    existing["status"] = "TP1+BE" if existing.get("sl_hit") else "TP1"
                                elif existing.get("sl_hit"):
                                    existing["status"] = "SL"
                                changed = True
                            continue

                        dt_str, tm_str = _ts_to_kh(gen_ts)
                        status = "OPEN"
                        if tp3_hit:
                            status = "TP3"
                        elif tp2_hit:
                            status = "TP2"
                        elif sl_hit:
                            status = "TP1+BE" if tp1_hit else "SL"
                        elif tp1_hit:
                            status = "TP1"

                        rec = {
                            "sig_key": sig_key,
                            "created_ts": float(gen_ts) if gen_ts else time.time(),
                            "date": dt_str,
                            "time": tm_str,
                            "symbol": sym,
                            "source": "News Signal" if sig.get("news_tag") else "AI Signal",
                            "side": side,
                            "entry": round(entry, 2),
                            "sl": round(sl, 2),
                            "tp1": round(tp1, 2),
                            "tp2": round(tp2, 2) if tp2 is not None else None,
                            "tp3": round(tp3, 2) if tp3 is not None else None,
                            "tp1_hit": tp1_hit,
                            "tp2_hit": tp2_hit,
                            "tp3_hit": tp3_hit,
                            "sl_hit": sl_hit,
                            "status": status,
                            "reason": str(sig.get("reason") or "")[:180],
                        }
                        items.append(rec)
                        by_sig_key[sig_key] = rec
                        by_trade_sig[trade_sig] = rec
                        changed = True

                    # 2. Update live TP1 / TP2 / TP3 / SL hits for OPEN or partial-TP entries
                    if prices_by_sym:
                        default_px = prices_by_sym.get("XAUUSD") or next(iter(prices_by_sym.values()), {})
                        now_ep = time.time()
                        for it in items:
                            if it.get("status") in ("TP3", "SL", "TP1+BE", "VOID") or it.get("voided"):
                                continue
                            if it.get("status") == "OPEN" and not it.get("tp1_hit") and not it.get("sl_hit"):
                                ep = _entry_epoch(it)
                                if ep and (now_ep - ep) > 21600:
                                    it["status"] = "VOID"
                                    it["voided"] = True
                                    it["void_reason"] = "Expired (>6h)"
                                    changed = True
                                    continue
                            px = prices_by_sym.get(it.get("symbol") or "XAUUSD") or default_px
                            bid = _safe_float(px.get("bid"))
                            ask = _safe_float(px.get("ask"))
                            if bid is None or ask is None:
                                continue
                            s = it.get("side")
                            i_sl = _safe_float(it.get("sl"))
                            i_tp1 = _safe_float(it.get("tp1"))
                            i_tp2 = _safe_float(it.get("tp2"))
                            i_tp3 = _safe_float(it.get("tp3"))
                            if s == "BUY":
                                if i_tp1 is not None and bid >= i_tp1 and not it.get("tp1_hit"):
                                    it["tp1_hit"] = True
                                    it["status"] = "TP1"
                                    changed = True
                                if i_tp2 is not None and bid >= i_tp2 and not it.get("tp2_hit"):
                                    it["tp1_hit"] = True
                                    it["tp2_hit"] = True
                                    it["status"] = "TP2"
                                    changed = True
                                if i_tp3 is not None and bid >= i_tp3 and not it.get("tp3_hit"):
                                    it["tp1_hit"] = True
                                    it["tp2_hit"] = True
                                    it["tp3_hit"] = True
                                    it["status"] = "TP3"
                                    changed = True
                                if i_sl is not None and bid <= i_sl and not it.get("tp3_hit"):
                                    it["sl_hit"] = True
                                    it["status"] = "TP1+BE" if it.get("tp1_hit") else "SL"
                                    changed = True
                            elif s == "SELL":
                                if i_tp1 is not None and ask <= i_tp1 and not it.get("tp1_hit"):
                                    it["tp1_hit"] = True
                                    it["status"] = "TP1"
                                    changed = True
                                if i_tp2 is not None and ask <= i_tp2 and not it.get("tp2_hit"):
                                    it["tp1_hit"] = True
                                    it["tp2_hit"] = True
                                    it["status"] = "TP2"
                                    changed = True
                                if i_tp3 is not None and ask <= i_tp3 and not it.get("tp3_hit"):
                                    it["tp1_hit"] = True
                                    it["tp2_hit"] = True
                                    it["tp3_hit"] = True
                                    it["status"] = "TP3"
                                    changed = True
                                if i_sl is not None and ask >= i_sl and not it.get("tp3_hit"):
                                    it["sl_hit"] = True
                                    it["status"] = "TP1+BE" if it.get("tp1_hit") else "SL"
                                    changed = True

                    if changed:
                        _save_journal(items)
            except Exception:
                pass
            time.sleep(2.0)

    threading.Thread(target=_watcher, daemon=True).start()


def create_daily_journal_blueprint():
    bp = Blueprint("daily_journal_pro", __name__)

    @bp.route("/api/daily_journal")
    def api_daily_journal():
        req_date = (request.args.get("date") or "").strip() or _today_kh()
        with _jlock:
            items = _load_journal()
            items, repaired = _dedupe_and_repair_items(items)
            if repaired:
                _save_journal(items)

        dates = sorted({it.get("date") for it in items if it.get("date")} | {_today_kh()}, reverse=True)
        daily_summaries = []
        for dt in dates:
            dt_entries = [it for it in items if it.get("date") == dt]
            s = _compute_day_summary(dt_entries)
            s["date"] = dt
            daily_summaries.append(s)

        day_entries = [it for it in items if it.get("date") == req_date]
        day_entries.reverse()  # newest first
        return jsonify({
            "ok": True,
            "selected_date": req_date,
            "dates": dates,
            "daily_summaries": daily_summaries,
            "summary": _compute_day_summary(day_entries),
            "entries": day_entries,
        })

    @bp.route("/api/daily_journal/csv")
    def api_daily_journal_csv():
        req_date = (request.args.get("date") or "").strip() or _today_kh()
        with _jlock:
            items = _load_journal()
        day_entries = [it for it in items if it.get("date") == req_date]

        buf = io.StringIO()
        w = csv.writer(buf)
        w.writerow(["Date", "Time (UTC+7)", "Symbol", "Source", "Side", "Entry", "SL", "TP1", "TP2", "TP3", "TP1 Hit", "TP2 Hit", "TP3 Hit", "SL Hit", "Status"])
        for it in day_entries:
            w.writerow([
                it.get("date", ""),
                it.get("time", ""),
                it.get("symbol", ""),
                it.get("source", ""),
                it.get("side", ""),
                it.get("entry", ""),
                it.get("sl", ""),
                it.get("tp1", ""),
                it.get("tp2", ""),
                it.get("tp3", ""),
                "YES" if it.get("tp1_hit") else "NO",
                "YES" if it.get("tp2_hit") else "NO",
                "YES" if it.get("tp3_hit") else "NO",
                "YES" if it.get("sl_hit") else "NO",
                it.get("status", ""),
            ])

        s = _compute_day_summary(day_entries)
        w.writerow([])
        w.writerow(["DAILY SUMMARY", req_date, f"Signals: {s['total']}", f"TP1: {s['tp1_count']}", f"TP2: {s['tp2_count']}", f"TP3: {s['tp3_count']}", f"SL: {s['sl_count']}", f"Win Rate: {s['win_rate']}%"])
        return Response(
            buf.getvalue(),
            mimetype="text/csv",
            headers={"Content-Disposition": f"attachment; filename=akamai_signals_{req_date}.csv"},
        )

    @bp.route("/api/strategy_learning")
    def api_strategy_learning():
        ins = get_learning_insights(30)
        return jsonify({"ok": True, **ins})

    return bp