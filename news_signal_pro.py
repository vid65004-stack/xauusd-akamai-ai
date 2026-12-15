"""
Additive 3-Stage News Signal Module for XAUUSD Signal Desk.
Groups all High-Impact USD events at the same release timestamp into ONE signal:
  1) 10m before release: Net Lean (ties broken by Fundamental Analysis: DXY/US10Y + Weighted USD)
     + 5-factor count + Entry Zone / SL / TP1 / TP2
  2) At release: Force-refresh Actual prints + confirmation
  3) 15-16m after release: Fill & Result check (not filled 0R / TP / SL)

Includes Unified Chart Analyzer (M15/H1) Sync Guard so Telegram alerts NEVER
contradict the web Chart Analyzer or MT5 Auto-Trader.
"""
import html
import json
import os
import re
import threading
import time
import urllib.request
import MetaTrader5 as mt5
from flask import Blueprint, jsonify

try:
    from fundamental_engine import get_macro_drivers, score_weighted_usd_events
except Exception:
    get_macro_drivers = None
    score_weighted_usd_events = None

_BASE_DIR = os.path.dirname(os.path.abspath(__file__))
_STATE_FILE = os.path.join(_BASE_DIR, "news_signal_pro_state.json")
_news_pro_lock = threading.Lock()


def _load_tracked():
    if not os.path.exists(_STATE_FILE):
        return {}
    try:
        with open(_STATE_FILE, "r", encoding="utf-8") as f:
            d = json.load(f)
            return d if isinstance(d, dict) else {}
    except Exception:
        return {}


def _save_tracked(data):
    try:
        # Keep most recent 20 news signals
        items = sorted(data.items(), key=lambda kv: kv[1].get("ts", 0), reverse=True)[:20]
        with open(_STATE_FILE, "w", encoding="utf-8") as f:
            json.dump(dict(items), f, indent=2, ensure_ascii=False)
    except Exception:
        pass


_tracked_news = _load_tracked()   # str(ts) -> dict


def _parse_num(val):
    if not val:
        return None
    m = re.search(r"-?\d+(?:\.\d+)?", str(val).replace(",", ""))
    return float(m.group(0)) if m else None


def _is_inverse_usd(title):
    t = (title or "").lower()
    return "unemployment" in t or "jobless" in t or "claims" in t


def _event_lean(ev):
    f_val = _parse_num(ev.get("forecast"))
    p_val = _parse_num(ev.get("previous"))
    if f_val is not None and p_val is not None and f_val != p_val:
        usd_bull = f_val > p_val
        if _is_inverse_usd(ev.get("title", "")):
            usd_bull = not usd_bull
        return "SELL" if usd_bull else "BUY"
    return "WAIT"


def _event_actual_dir(ev):
    a_val = _parse_num(ev.get("actual"))
    p_val = _parse_num(ev.get("forecast")) or _parse_num(ev.get("previous"))
    if a_val is not None and p_val is not None and a_val != p_val:
        usd_bull = a_val > p_val
        if _is_inverse_usd(ev.get("title", "")):
            usd_bull = not usd_bull
        return "SELL" if usd_bull else "BUY"
    return None


def _fundamental_tiebreaker(all_events):
    """Break tied news votes using DXY/US10Y macro drivers + Tier-weighted weekly USD surprises."""
    if get_macro_drivers is None or score_weighted_usd_events is None:
        return "WAIT", "Fundamental engine unavailable"
    try:
        macro = get_macro_drivers()
        weighted = score_weighted_usd_events(all_events)
        net_fund = (weighted["gold_bull_pts"] - weighted["gold_bear_pts"]) + macro["pressure_score"]
        if net_fund > 0:
            return "BUY", f"Tie-breaker: Fundamental BUY (DXY/US10Y + Weekly USD +{weighted['gold_bull_pts']}/-{weighted['gold_bear_pts']})"
        if net_fund < 0:
            return "SELL", f"Tie-breaker: Fundamental SELL (DXY/US10Y + Weekly USD +{weighted['gold_bull_pts']}/-{weighted['gold_bear_pts']})"
        return "WAIT", "Tie-breaker: Fundamental Neutral"
    except Exception:
        return "WAIT", "Fundamental check skipped"


def _group_lean(group, all_events=None):
    buys = sells = waits = 0
    lines = []
    for ev in group:
        side = _event_lean(ev)
        if side == "BUY":
            buys += 1
        elif side == "SELL":
            sells += 1
        else:
            waits += 1
        t = html.escape(ev.get("title", "USD"))
        fc = html.escape(str(ev.get("forecast") or "—"))
        pv = html.escape(str(ev.get("previous") or "—"))
        lines.append(f"• {t}: Fc {fc} / Prev {pv} → <b>{side}</b>")

    tie_note = ""
    if buys > sells:
        net = "BUY"
    elif sells > buys:
        net = "SELL"
    elif buys > 0 and buys == sells:
        net, tie_note = _fundamental_tiebreaker(all_events or [])
    else:
        net = "WAIT"

    summary = f"{buys} BUY / {sells} SELL / {waits} WAIT" if len(group) > 1 else ""
    if tie_note:
        summary = f"{summary} • {tie_note}" if summary else tie_note
    return net, summary, lines


def _get_synced_chart_analyzer_direction(state):
    """
    Check the unified M15 + H1 Chart Analyzer consensus so Telegram alerts
    stay 100% aligned with the web Chart Analyzer and MT5 Auto-Trader.
    Returns ('BUY' | 'SELL' | 'WAIT', reason_str).
    """
    # 1. Check cached Chart Analyzer result in shared state first (fast, zero latency)
    try:
        for k in ("chart_analysis_m15", "last_chart_analysis", "chart_analyzer_xauusd"):
            cached = (state or {}).get(k)
            if isinstance(cached, dict) and (time.time() - float(cached.get("_ts", 0))) < 180:
                s = str(cached.get("side") or "WAIT").upper()
                agree = int(cached.get("agree_count") or 0)
                if s in ("BUY", "SELL") and (agree == 0 or agree >= 4):
                    return s, f"Cached Chart Analyzer M15={s} ({agree}/6 AI)"
                return "WAIT", f"Cached Chart Analyzer M15={s}"
    except Exception:
        pass

    # 2. Query local /api/analyze_charts_pro endpoint (M15 + H1 6-AI Fast Deep)
    try:
        port = os.getenv("PORT", "5000")
        url = f"http://127.0.0.1:{port}/api/analyze_charts_pro"
        payload = json.dumps({
            "symbol": "XAUUSD",
            "timeframe": "M15",
            "ltf": "M15",
            "htf": "H1",
            "tf": "M15",
            "ai_model": "consensus-6",
            "use_ai": True,
            "fast_mode": True,
        }).encode("utf-8")
        req = urllib.request.Request(
            url,
            data=payload,
            headers={"Content-Type": "application/json", "User-Agent": "AKAMAI-TG-SyncGuard/1.0"},
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=12) as resp:
            data = json.loads(resp.read().decode("utf-8"))
        if isinstance(data, dict) and data.get("ok"):
            side = str(data.get("side") or "WAIT").upper()
            agree = int(data.get("agree_count") or 0)
            if isinstance(state, dict):
                data["_ts"] = time.time()
                state["chart_analysis_m15"] = data
            if side in ("BUY", "SELL") and (agree == 0 or agree >= 4):
                return side, f"Chart Analyzer M15={side} ({agree}/6 AI)"
            return "WAIT", f"Chart Analyzer M15={side} ({agree}/6 AI)"
    except Exception:
        pass

    # 3. Fallback: strict H1 + M15 EMA alignment check
    try:
        from ksnr_pro import _get_chart_candles, _ema_series
        h1_c, _, _ = _get_chart_candles("XAUUSD", "XAUUSD", "H1")
        m15_c, _, _ = _get_chart_candles("XAUUSD", "XAUUSD", "M15")
        if h1_c and len(h1_c) >= 50 and m15_c and len(m15_c) >= 22:
            h1_closes = [c["close"] for c in h1_c]
            h1_e21 = _ema_series(h1_closes, 21)[-1]
            h1_e50 = _ema_series(h1_closes, 50)[-1]
            m15_closes = [c["close"] for c in m15_c]
            m15_e9 = _ema_series(m15_closes, 9)[-1]
            m15_e21 = _ema_series(m15_closes, 21)[-1]
            if h1_closes[-1] > h1_e21 > h1_e50 and m15_e9 > m15_e21:
                return "BUY", "H1+M15 EMA Bullish"
            if h1_closes[-1] < h1_e21 < h1_e50 and m15_e9 < m15_e21:
                return "SELL", "H1+M15 EMA Bearish"
            return "WAIT", "H1/M15 Trend Mixed"
    except Exception:
        pass

    return "WAIT", "No confirmed M15/H1 consensus"


def start_news_signal_pro(state, lock, send_telegram_text, refresh_news_if_needed, broker_symbols, symbol_cfgs):
    # Suppress legacy per-indicator "NEWS SIGNAL:" and unaligned scanner alerts without modifying app.py
    try:
        import sys
        _main_mod = sys.modules.get("__main__")
        if _main_mod and hasattr(_main_mod, "send_telegram_text") and not getattr(_main_mod, "_news_pro_tg_hooked", False):
            _orig_tg = _main_mod.send_telegram_text
            _tg_guard_state = {
                "last_sent": {"BUY": 0.0, "SELL": 0.0},
                "last_any_dir": "",
                "last_any_ts": 0.0,
                "sl_streak": {"BUY": 0, "SELL": 0},
                "locked_until": {"BUY": 0.0, "SELL": 0.0},
            }

            def _trend_guard_reason(txt):
                if not isinstance(txt, str):
                    return ""
                up = txt.upper()
                first_line = up.splitlines()[0] if up.splitlines() else up
                is_outcome = any(k in up for k in ("TP1 HIT", "TP2 HIT", "TP3 HIT", "SL HIT", "STOP LOSS HIT", "BREAKEVEN", "CLOSED"))
                if is_outcome:
                    out_dir = "SELL" if "SELL" in first_line else ("BUY" if "BUY" in first_line else "")
                    if any(k in up for k in ("SL HIT", "STOP LOSS HIT")) and out_dir:
                        _tg_guard_state["sl_streak"][out_dir] = _tg_guard_state["sl_streak"].get(out_dir, 0) + 1
                        if _tg_guard_state["sl_streak"][out_dir] >= 2:
                            _tg_guard_state["locked_until"][out_dir] = time.time() + 2700  # 45m cooldown
                    elif any(k in up for k in ("TP1 HIT", "TP2 HIT", "TP3 HIT")) and out_dir:
                        _tg_guard_state["sl_streak"][out_dir] = 0
                        _tg_guard_state["locked_until"][out_dir] = 0.0
                    return ""

                is_entry = ("ENTRY:" in up) and ("SL:" in up)
                if not is_entry and "LIMIT HIT" not in up:
                    return ""
                sig_dir = "SELL" if ("SELL" in first_line or "XAUUSD SELL" in up) else ("BUY" if ("BUY" in first_line or "XAUUSD BUY" in up) else "")
                if not sig_dir:
                    return ""

                # Only enforce XAUUSD Chart Analyzer sync on Gold signals (leave BTC/others untouched)
                is_gold = ("XAUUSD" in up or "GOLD" in up or ("BTC" not in up and "ETH" not in up))
                now_ts = time.time()

                # 1) Consecutive SL Circuit Breaker (2+ SLs -> 45m pause on that side)
                if now_ts < _tg_guard_state["locked_until"].get(sig_dir, 0.0):
                    return f"{sig_dir} paused (consecutive SLs · 45m cooldown)"

                # 2) Same-direction anti-spam cooldown (45m) to stop chain entries
                last_ts = _tg_guard_state["last_sent"].get(sig_dir, 0.0)
                if last_ts > 0 and (now_ts - last_ts) < 2700:
                    return f"{sig_dir} cooldown (<45m since last {sig_dir})"

                # 3) Opposite-direction flip guard (block BUY <-> SELL flip within 45m)
                last_dir = _tg_guard_state.get("last_any_dir", "")
                last_any = _tg_guard_state.get("last_any_ts", 0.0)
                if is_gold and last_dir and last_dir != sig_dir and (now_ts - last_any) < 2700:
                    return f"Direction flip ({last_dir} -> {sig_dir}) blocked for 45m"

                # 4) Block if H1 Bias is directly opposite
                if sig_dir == "SELL" and "H1 BIAS: BULLISH" in up:
                    return "H1 Bias is Bullish (opposite to SELL)"
                if sig_dir == "BUY" and "H1 BIAS: BEARISH" in up:
                    return "H1 Bias is Bearish (opposite to BUY)"

                # 5) 100% Sync with Web Chart Analyzer (M15 + H1 6-AI Consensus) for XAUUSD
                if is_gold:
                    ca_dir, ca_why = _get_synced_chart_analyzer_direction(state)
                    if ca_dir != sig_dir:
                        return f"Out of sync with Chart Analyzer ({ca_why}; blocked {sig_dir})"

                _tg_guard_state["last_sent"][sig_dir] = now_ts
                if is_gold:
                    _tg_guard_state["last_any_dir"] = sig_dir
                    _tg_guard_state["last_any_ts"] = now_ts
                return ""

            def _filtered_tg(text, *args, **kwargs):
                if isinstance(text, str) and "<b>NEWS SIGNAL:" in text:
                    return True, None
                block_why = _trend_guard_reason(text)
                if block_why:
                    print(f"[Chart-Sync Guard] Blocked Telegram alert: {block_why}")
                    return True, None
                return _orig_tg(text, *args, **kwargs)
            _main_mod.send_telegram_text = _filtered_tg
            _main_mod._news_pro_tg_hooked = True
    except Exception:
        pass

    def _worker():
        while True:
            try:
                _tick(state, lock, send_telegram_text, refresh_news_if_needed, broker_symbols, symbol_cfgs)
            except Exception:
                pass
            time.sleep(5)

    threading.Thread(target=_worker, daemon=True).start()


def _tick(state, lock, send_telegram_text, refresh_news_if_needed, broker_symbols, symbol_cfgs):
    now_ts = int(time.time())
    with lock:
        events = list(state.get("news", []))
        all_events = list(state.get("all_news", []))
        xau_px = dict(state["symbols"]["XAUUSD"]["price"] or {})
        xau_lat = dict(state["symbols"]["XAUUSD"]["latest"] or {})

    if not events:
        return

    # Group High-Impact USD events by exact release timestamp
    groups = {}
    for ev in events:
        ts = ev.get("ts")
        if not ts:
            continue
        delta = ts - now_ts
        if delta > 600 or delta < -1500:
            continue
        groups.setdefault(ts, []).append(ev)

    for ts, group in sorted(groups.items()):
        key = str(ts)
        delta = ts - now_ts
        with _news_pro_lock:
            rec = _tracked_news.get(key)

        # STAGE 1: 10 minutes before release (0 < delta <= 600)
        if 0 < delta <= 600 and rec is None:
            m15_b = xau_lat.get("htf_bias", 0)
            m5_b = xau_lat.get("m5_bias", 0)
            lean_side, basket_sum, breakdown = _group_lean(group, all_events=all_events)

            if not xau_px:
                continue

            # 5-AI Fundamental Ensemble Analysis (runs ONLY at news time!)
            ai_fund_note = ""
            try:
                from ai_market_mix import analyze_fundamental_news_mix
                ev_lines = "\n".join(
                    f"- {e.get('title', 'USD Event')} (Forecast: {e.get('forecast') or '—'}, Previous: {e.get('previous') or '—'})"
                    for e in group
                )
                spot_mid = round((xau_px["bid"] + xau_px["ask"]) / 2.0, 2)
                ai_fund = analyze_fundamental_news_mix(ev_lines, spot_mid, m15_b, m5_b)
                if ai_fund and ai_fund.get("side") in ("BUY", "SELL"):
                    ai_fund_note = f" • 5-AI Fundamental: {ai_fund['side']} ({ai_fund['votes']})"
                    if lean_side not in ("BUY", "SELL"):
                        lean_side = ai_fund["side"]
                        basket_sum = ai_fund["summary"]
            except Exception:
                pass

            if lean_side not in ("BUY", "SELL"):
                continue

            atr_now = max(float(xau_lat.get("atr") or 2.5), 2.50)
            factors = 1  # Forecast vs Previous / Fundamental edge
            if m15_b != 0 and ((m15_b == 1 and lean_side == "BUY") or (m15_b == -1 and lean_side == "SELL")):
                factors += 1
            if m5_b != 0 and ((m5_b == 1 and lean_side == "BUY") or (m5_b == -1 and lean_side == "SELL")):
                factors += 1
            if atr_now >= 0.25:
                factors += 1
            if (xau_px["ask"] - xau_px["bid"]) <= 0.80:
                factors += 1

            ref_px = round((xau_px["bid"] + xau_px["ask"]) / 2.0, 2)
            sl_d = max(symbol_cfgs["XAUUSD"].min_sl_dist, round(atr_now * 2.5, 2))
            tp1_d = sl_d
            tp2_d = round(sl_d * 1.5, 2)
            sgn = 1 if lean_side == "BUY" else -1

            z_lo = round(ref_px - 1.25, 2)
            z_hi = round(ref_px + 1.25, 2)
            sl_px = round(ref_px - sgn * sl_d, 2)
            tp1_px = round(ref_px + sgn * tp1_d, 2)
            tp2_px = round(ref_px + sgn * tp2_d, 2)

            utc_str = time.strftime("%H:%M", time.gmtime(ts))
            gmt7_str = time.strftime("%H:%M", time.gmtime(ts + 7 * 3600))
            if len(group) == 1:
                header_title = html.escape(group[0].get("title", "USD News"))
                sub_line = f"Release {utc_str} UTC ({gmt7_str} GMT+7) • previous {html.escape(str(group[0].get('previous') or '—'))}"
            else:
                header_title = f"{html.escape(group[0].get('title', 'USD News'))} (+{len(group) - 1} more)"
                sub_line = f"Release {utc_str} UTC ({gmt7_str} GMT+7) • Basket: {basket_sum}\n" + "\n".join(breakdown)

            msg = (
                f"📰 <b>News Signal (Beta) • {header_title}</b>\n"
                f"Lean: <b>{lean_side}</b> • {factors} of 5 factors{html.escape(ai_fund_note)}\n"
                f"{sub_line}\n"
                f"Reference levels before the release: zone {z_lo:,.2f}–{z_hi:,.2f} • "
                f"SL {sl_px:,.2f} • TP1 {tp1_px:,.2f} • TP2 {tp2_px:,.2f}\n"
                f"<i>Enter only after the release confirms: the plan is set from the first 1-minute "
                f"candle after the print and sent when the entry fills. Spreads widen at the release; stops can slip.</i>"
            )
            send_telegram_text(msg)
            with _news_pro_lock:
                _tracked_news[key] = {
                    "stage": 1,
                    "ts": ts,
                    "title": header_title,
                    "ids": [e.get("id") for e in group],
                    "lean": lean_side,
                    "factors": factors,
                    "result_txt": "",
                    "z_lo": z_lo,
                    "z_hi": z_hi,
                    "sl": sl_px,
                    "tp1": tp1_px,
                    "tp2": tp2_px,
                    "actual_summary": ai_fund_note.lstrip(" • "),
                }
                _save_tracked(_tracked_news)

        # STAGE 2: At release (15s to 180s after release)
        elif -180 <= delta <= -15 and rec is not None and rec["stage"] == 1:
            refresh_news_if_needed(force=True)
            with lock:
                fresh_group = [e for e in state.get("news", []) if e.get("ts") == ts] or group

            act_buys = act_sells = 0
            act_parts = []
            for ev in fresh_group:
                d = _event_actual_dir(ev)
                if d == "BUY":
                    act_buys += 1
                elif d == "SELL":
                    act_sells += 1
                if ev.get("actual"):
                    act_parts.append(f"{html.escape(ev.get('title', 'USD'))}: {html.escape(str(ev['actual']))}")

            actual_dir = "BUY" if act_buys > act_sells else ("SELL" if act_sells > act_buys else None)
            confirmed = (actual_dir == rec["lean"]) if actual_dir else True
            act_summary = " | ".join(act_parts) if act_parts else "Live M1"

            if confirmed:
                msg = (
                    f"✅ <b>News Signal (Beta) • Lean confirmed: {rec['lean']}</b>\n"
                    f"{rec['title']}: {act_summary}\n"
                    f"Plan only after the first 1-minute candle closes and the spread is back to normal.\n"
                    f"<i>Spreads widen at the release; stops can slip.</i>"
                )
            else:
                msg = (
                    f"❌ <b>News Signal (Beta) • Lean cancelled</b>\n"
                    f"{rec['title']}: {act_summary} (opposite to {rec['lean']} lean).\n"
                    f"<i>No trade.</i>"
                )
            # Single-signal mode: update website state silently without duplicate Stage 2 Telegram message
            with _news_pro_lock:
                _tracked_news[key]["stage"] = 2 if confirmed else 3
                _tracked_news[key]["actual_summary"] = act_summary
                _save_tracked(_tracked_news)

        # STAGE 3: 15-16 minutes after release (delta <= -900)
        elif delta <= -900 and rec is not None and rec["stage"] == 2:
            broker_sym = broker_symbols.get("XAUUSD")
            result_txt = "not filled (0R)"
            if broker_sym:
                rates = mt5.copy_rates_from_pos(broker_sym, mt5.TIMEFRAME_M1, 0, 20)
                if rates is not None and len(rates) > 0:
                    post_bars = [r for r in rates if int(r["time"]) >= rec["ts"]]
                    filled = any(float(r["low"]) <= rec["z_hi"] and float(r["high"]) >= rec["z_lo"] for r in post_bars)
                    if filled:
                        hi_after = max(float(r["high"]) for r in post_bars)
                        lo_after = min(float(r["low"]) for r in post_bars)
                        if rec["lean"] == "BUY":
                            if hi_after >= rec["tp2"]:
                                result_txt = "TP2 Hit (+1.5R)"
                            elif hi_after >= rec["tp1"]:
                                result_txt = "TP1 Hit (+1R)"
                            elif lo_after <= rec["sl"]:
                                result_txt = "SL Hit (-1R)"
                            else:
                                result_txt = "Filled (In Progress)"
                        else:
                            if lo_after <= rec["tp2"]:
                                result_txt = "TP2 Hit (+1.5R)"
                            elif lo_after <= rec["tp1"]:
                                result_txt = "TP1 Hit (+1R)"
                            elif hi_after >= rec["sl"]:
                                result_txt = "SL Hit (-1R)"
                            else:
                                result_txt = "Filled (In Progress)"

            act_summary = rec.get("actual_summary") or "Live M1"
            msg = (
                f"📊 <b>News Signal (Beta) • Result</b>\n"
                f"{rec['title']}: Lean {rec['lean']} • {act_summary} • <b>{result_txt}</b>\n"
                f"<i>Spreads widen at the release; stops can slip.</i>"
            )
            # Single-signal mode: update website state silently without duplicate Stage 3 Telegram message
            with _news_pro_lock:
                _tracked_news[key]["stage"] = 3
                _tracked_news[key]["result_txt"] = result_txt
                _save_tracked(_tracked_news)


def create_news_pro_blueprint():
    bp = Blueprint("news_signal_pro_api", __name__)

    @bp.route("/api/news_signal_pro")
    def api_news_signal_pro():
        with _news_pro_lock:
            items = [dict(v) for v in _tracked_news.values() if v.get("lean") in ("BUY", "SELL")]
        items.sort(key=lambda x: x.get("ts", 0), reverse=True)
        return jsonify({"active": items[0] if items else None})

    return bp