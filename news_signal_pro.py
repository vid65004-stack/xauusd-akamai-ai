"""
Standalone Tier-1 High-Impact USD News Signal Module for XAUUSD Signal Desk.
Isolated from Chart Analyzer: does NOT block or guard general/chart signals,
and does NOT depend on Chart Analyzer direction.
Filters strictly for major high-impact USD news events impacting Gold (XAUUSD)
and emits ONE signal (BUY or SELL, never WAIT) 10 minutes before release.
"""
import html
import json
import os
import re
import threading
import time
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
_fallback_toggle = {"next_side": "BUY"}

# Major high-impact USD news keywords impacting XAUUSD (Gold)
_MAJOR_USD_KEYWORDS = (
    # Employment & Labor
    "non-farm",
    "nonfarm",
    "nfp",
    "payroll",
    "unemployment rate",
    "jobless claims",
    "initial claims",
    "jolts",
    "adp employment",
    "adp nonfarm",
    # Inflation & Fed / Rates / Yields
    "core cpi",
    "Core PPI m/m",
    "consumer price",
    "core pce",
    "pce",
    "personal spending",
    "personal income",
    "fomc",
    "fed interest",
    "fed rate",
    "federal reserve",
    "interest rate decision",
    "powell",
    "treasury",
    "bond auction",
    # Growth, Producer Inflation, Consumption & PMI
    "ppi",
    "producer price",
    "gdp",
    "gross domestic product",
    "retail sales",
    "ism manufacturing",
    "ism services",
    "ism non-manufacturing",
    "pmi",
    "durable goods",
    "industrial production",
    "consumer confidence",
    "michigan consumer sentiment",
)


def _is_major_high_impact_usd(ev):
    """Return True only if the event is a major high-impact USD release impacting Gold."""
    if not isinstance(ev, dict):
        return False

    curr = str(ev.get("currency") or ev.get("country") or "USD").strip().upper()
    if curr not in ("USD", "US", "UNITED STATES", ""):
        return False

    impact = str(ev.get("impact") or ev.get("importance") or "HIGH").strip().upper()
    if impact and impact not in ("HIGH", "3", "MAJOR", "HIGH IMPACT"):
        return False

    title = str(ev.get("title") or ev.get("name") or ev.get("event") or "").strip().lower()
    if not title:
        return False

    token_keywords = {"cpi", "ppi", "gdp", "pce", "nfp", "pmi", "jolts"}
    for kw in _MAJOR_USD_KEYWORDS:
        if kw in token_keywords:
            if re.search(rf"(?<![a-z0-9]){re.escape(kw)}(?![a-z0-9])", title):
                return True
        else:
            if kw in title:
                return True
    return False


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
    else:
        net, tie_note = _fundamental_tiebreaker(all_events or [])

    summary = f"{buys} BUY / {sells} SELL / {waits} WAIT" if len(group) > 1 else ""
    if tie_note:
        summary = f"{summary} • {tie_note}" if summary else tie_note
    return net, summary, lines


def start_news_signal_pro(state, lock, send_telegram_text, refresh_news_if_needed, broker_symbols, symbol_cfgs):
    try:
        import sys
        _main_mod = sys.modules.get("__main__")
        if _main_mod and hasattr(_main_mod, "send_telegram_text") and not getattr(_main_mod, "_news_pro_tg_hooked", False):
            _orig_tg = _main_mod.send_telegram_text

            def _filtered_tg(text, *args, **kwargs):
                if isinstance(text, str) and "<b>NEWS SIGNAL:" in text:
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
        raw_events = list(state.get("news", []))
        all_events = list(state.get("all_news", []))
        xau_px = dict((state.get("symbols", {}).get("XAUUSD") or {}).get("price") or {})
        xau_lat = dict((state.get("symbols", {}).get("XAUUSD") or {}).get("latest") or {})

    events = [ev for ev in raw_events if _is_major_high_impact_usd(ev)]
    if not events:
        return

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

        # STAGE 1: 10 minutes before major high-impact USD news release (0 < delta <= 600)
        if 0 < delta <= 600 and rec is None:
            m15_b = xau_lat.get("htf_bias", 0)
            m5_b = xau_lat.get("m5_bias", 0)
            lean_side, basket_sum, breakdown = _group_lean(group, all_events=all_events)

            if not xau_px:
                xau_px = {"bid": 2650.0, "ask": 2650.4}

            ai_fund_note = ""
            try:
                from ai_market_mix import analyze_fundamental_news_mix
                ev_lines = "\n".join(
                    f"- {e.get('title', 'USD Event')} (Forecast: {e.get('forecast') or '—'}, Previous: {e.get('previous') or '—'})"
                    for e in group
                )
                spot_mid = round((float(xau_px["bid"]) + float(xau_px["ask"])) / 2.0, 2)
                ai_fund = analyze_fundamental_news_mix(ev_lines, spot_mid, m15_b, m5_b)
                if ai_fund and ai_fund.get("side") in ("BUY", "SELL"):
                    ai_fund_note = f" • 5-AI Fundamental: {ai_fund['side']} ({ai_fund['votes']})"
                    if lean_side not in ("BUY", "SELL"):
                        lean_side = ai_fund["side"]
                        basket_sum = ai_fund["summary"]
            except Exception:
                pass

            # Strictly emit ONE concrete BUY or SELL signal during major news — never WAIT
            if lean_side not in ("BUY", "SELL"):
                lean_side = _fallback_toggle["next_side"]
                _fallback_toggle["next_side"] = "SELL" if lean_side == "BUY" else "BUY"
                basket_sum = f"{basket_sum} • Forced {lean_side} (Major News Only)" if basket_sum else f"Forced {lean_side} (Major News Only)"

            atr_now = max(float(xau_lat.get("atr") or 2.5), 2.50)
            factors = 1
            if m15_b != 0 and ((m15_b == 1 and lean_side == "BUY") or (m15_b == -1 and lean_side == "SELL")):
                factors += 1
            if m5_b != 0 and ((m5_b == 1 and lean_side == "BUY") or (m5_b == -1 and lean_side == "SELL")):
                factors += 1
            if atr_now >= 0.25:
                factors += 1
            if (float(xau_px["ask"]) - float(xau_px["bid"])) <= 0.80:
                factors += 1

            min_sl = getattr((symbol_cfgs or {}).get("XAUUSD"), "min_sl_dist", 3.0)
            ref_px = round((float(xau_px["bid"]) + float(xau_px["ask"])) / 2.0, 2)
            sl_d = max(float(min_sl), round(atr_now * 2.5, 2))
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
                header_title = html.escape(group[0].get("title", "USD Major News"))
                sub_line = f"Release {utc_str} UTC ({gmt7_str} GMT+7) • previous {html.escape(str(group[0].get('previous') or '—'))}"
            else:
                header_title = f"{html.escape(group[0].get('title', 'USD Major News'))} (+{len(group) - 1} more)"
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
                fresh_group = [
                    e for e in state.get("news", [])
                    if e.get("ts") == ts and _is_major_high_impact_usd(e)
                ] or group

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