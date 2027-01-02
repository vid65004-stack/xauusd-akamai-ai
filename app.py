"""
XAUUSD Signal Desk: reads prices from MetaTrader 5,
runs the EA + BPR signal logic once per closed M1 bar, monitors ForexFactory
news, grades closed signals into Official Track Record, and alerts via Website + Telegram.
Signal-only: it never sends orders.
"""
from signal_engine import apply_strict_safety_filters
import html
import json
import os
import re
import threading
import time
import urllib.error
import urllib.request
from collections import deque
from datetime import datetime

import MetaTrader5 as mt5
from flask import Flask, jsonify, render_template, render_template_string, request

from signal_engine import Settings, atr, ema, evaluate, htf_bias, levels, lot_size

# Load secrets from a local .env file when python-dotenv is installed.
# On Render/Cloudflare the real environment variables are used instead.
try:
    from dotenv import load_dotenv
    load_dotenv()
except ImportError:
    pass

STALE_AFTER = 90        # seconds without a good price read before signals pause
SCAN_EVERY = 5          # seconds between checks; a signal is made once per closed bar

NEWS_FEED_URL = "https://nfs.faireconomy.media/ff_calendar_thisweek.json"
NEWS_REFRESH_SEC = 7200  # cache weekly calendar for 2 hours to avoid HTTP 429
NEWS_RETRY_SEC = 360     # wait 6 minutes after HTTP 429 (FF limit: 2 req / 5 min)
NEWS_WINDOW_SEC = 900    # +/- 15 minutes around High-Impact USD news
NEWS_LEAN_LEAD_SEC = 600 # publish Lean 10 minutes before release

# Telegram & Gemini settings (never hardcode real keys here: use .env or environment variables)
TELEGRAM_BOT_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN", "")
TELEGRAM_CHAT_ID = os.getenv("TELEGRAM_CHAT_ID", "")
GEMINI_API_KEY = os.getenv("GEMINI_API_KEY", "")  # optional: free Google AI Studio key
AI_API_KEY = os.getenv("AI_API_KEY", "")          # optional: OpenRouter / OpenAI-compatible API key
AI_BASE_URL = os.getenv("AI_BASE_URL", "https://openrouter.ai/api/v1/chat/completions")

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
NEWS_CACHE_FILE = os.path.join(BASE_DIR, "news_cache.json")
from market_news_wrapper import get_safe_calendar
from limit_plan_lock import get_locked_limit_plan


def _fetch_ff_calendar_payload() -> dict:
    req = urllib.request.Request(
        NEWS_FEED_URL,
        headers={"User-Agent": "Mozilla/5.0 (XAUUSD-Signal-Desk)"},
    )
    with urllib.request.urlopen(req, timeout=15) as resp:
        data = json.loads(resp.read().decode("utf-8"))
    if isinstance(data, list):
        return {"events": data, "source": "faireconomy"}
    if isinstance(data, dict):
        return data
    return {"events": [], "source": "faireconomy"}


def get_calendar_payload_safe(force_refresh: bool = False) -> dict:
    payload = get_safe_calendar(
        fetch_fn=_fetch_ff_calendar_payload,
        force_refresh=force_refresh,
    )
    events = payload.get("events") if isinstance(payload.get("events"), list) else []
    rate_limited = bool(payload.get("rate_limited", False))
    if events and not rate_limited:
        try:
            save_news_cache(events, events, time.time())
        except Exception:
            pass
    return payload


TRACK_RECORD_FILE = os.path.join(BASE_DIR, "track_record.json")

SYMBOL_CFGS = {
    "XAUUSD": Settings(),
}
BROKER_SYMBOLS = {}     # {"XAUUSD": "XAUUSD.m"}

app = Flask(__name__, template_folder=os.path.join(BASE_DIR, "templates"))
lock = threading.Lock()


def empty_sym_state():
    return {
        "latest": None,
        "price": None,
        "candles": [],
        "error": None,
        "last_bar": None,
        "last_m5_bar": None,
        "last_ok": None,
        "last_signal_ts": None,
        "chart_analyzer": None,
        "used_limits": deque(maxlen=10),
    }


state = {
    "symbols": {
        "XAUUSD": empty_sym_state(),
    },
    "history": deque(maxlen=60),
    "telegram_error": None,
    "news": [],
    "all_news": [],
    "news_last_ok": None,
    "news_last_attempt": None,
    "news_error": None,
    "news_history": deque(maxlen=25),
    "news_lean_sent": set(),
    "news_resolved": set(),
    "open_trades": [],
    "closed_trades": [],
}


def load_news_cache():
    if not os.path.exists(NEWS_CACHE_FILE):
        return
    try:
        with open(NEWS_CACHE_FILE, "r", encoding="utf-8") as f:
            data = json.load(f)
        events = data.get("events", [])
        all_events = data.get("all_events", events)
        fetched_at = data.get("fetched_at")
        if isinstance(events, list) and (events or all_events):
            with lock:
                state["news"] = events
                state["all_news"] = all_events
                state["news_last_ok"] = fetched_at
                state["news_error"] = None
    except Exception:
        pass


def save_news_cache(events, all_events, fetched_at):
    try:
        with open(NEWS_CACHE_FILE, "w", encoding="utf-8") as f:
            json.dump({"fetched_at": fetched_at, "events": events, "all_events": all_events}, f)
    except Exception:
        pass


def load_track_record():
    if not os.path.exists(TRACK_RECORD_FILE):
        return
    try:
        with open(TRACK_RECORD_FILE, "r", encoding="utf-8") as f:
            data = json.load(f)
        with lock:
            state["open_trades"] = data.get("open_trades", [])
            state["closed_trades"] = data.get("closed_trades", [])
    except Exception:
        pass


# --- TRACK_RECORD_ANTI_DUP_V2 ---
import time as _tr_time
_TR_LAST_SEEN = {}


def _should_save_track_record(payload: dict | None, cooldown_sec: int = 300, min_price_gap: float = 3.0) -> bool:
    if not isinstance(payload, dict):
        return True
    sig = str(payload.get("signal") or payload.get("side") or "").upper()
    if payload.get("hard_blocked") or sig in ("", "WAIT", "HOLD", "NONE"):
        return False
    sym = str(payload.get("symbol") or "UNKNOWN").upper()
    tf = str(payload.get("timeframe") or payload.get("tf") or "").upper()
    entry_raw = payload.get("entry") if payload.get("entry") is not None else payload.get("limit_price")
    try:
        entry_val = float(entry_raw) if entry_raw is not None else None
    except (TypeError, ValueError):
        entry_val = None
    now = _tr_time.time()
    key = (sym, tf, sig)
    prev = _TR_LAST_SEEN.get(key)
    if prev:
        prev_ts, prev_entry = prev
        if (now - prev_ts) < cooldown_sec:
            if entry_val is None or prev_entry is None or abs(entry_val - prev_entry) < min_price_gap:
                return False
    _TR_LAST_SEEN[key] = (now, entry_val)
    return True


def save_track_record():
    with lock:
        payload = {
            "open_trades": list(state["open_trades"]),
            "closed_trades": list(state["closed_trades"]),
        }
    try:
        with open(TRACK_RECORD_FILE, "w", encoding="utf-8") as f:
            json.dump(payload, f)
    except Exception:
        pass


def telegram_enabled():
    return bool(TELEGRAM_BOT_TOKEN.strip() and TELEGRAM_CHAT_ID.strip())


def send_telegram_text(text):
    if not telegram_enabled():
        return False, "Telegram token or chat ID is not set."
    url = f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN.strip()}/sendMessage"
    payload = json.dumps({
        "chat_id": TELEGRAM_CHAT_ID.strip(),
        "text": text,
        "parse_mode": "HTML",
        "disable_web_page_preview": True,
    }).encode("utf-8")
    req = urllib.request.Request(
        url,
        data=payload,
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            body = json.loads(resp.read().decode("utf-8"))
            if not body.get("ok"):
                return False, body.get("description", "Telegram API error")
        return True, None
    except Exception as exc:
        return False, str(exc)


def _should_notify_telegram(res: dict, cooldown_sec: int = 900) -> bool:
    if not isinstance(res, dict):
        return False
    sig = str(res.get("signal") or res.get("side") or "").upper()
    if res.get("hard_blocked") or sig in ("", "WAIT", "HOLD", "NONE"):
        return False
    sym = str(res.get("symbol") or "UNKNOWN").upper()
    tf = str(res.get("timeframe") or res.get("tf") or "").upper()
    bar_ts = res.get("bar_ts")
    try:
        entry_bucket = round(float(res.get("entry") or 0.0), 1)
    except (TypeError, ValueError):
        entry_bucket = 0.0
    key = (sym, tf, sig, bar_ts, entry_bucket)
    cache = globals().setdefault("_NOTIFY_ASYNC_LAST", {})
    now = time.time()
    last_ts = cache.get(key, 0.0)
    if (now - last_ts) < cooldown_sec:
        return False
    cache[key] = now
    return True


def notify_telegram_async(res):
    # --- NOTIFY_ASYNC_DEDUP_V5 (single guard) ---
    if not _should_notify_telegram(res):
        return False
    sym = res.get("symbol", "XAUUSD")
    icon = "🟢" if res["signal"] == "BUY" else "🔴"
    bias_map = {1: "Bullish", -1: "Bearish", 0: "Neutral"}
    news_tag_safe = html.escape(str(res['news_tag'])) if res.get("news_tag") else ""
    news_line = f"\n📰 <b>News Signal:</b> {news_tag_safe}" if news_tag_safe else ""
    reason_safe = html.escape(str(res.get('reason', '—')))
    msg = (
        f"{icon} <b>{sym} {res['signal']}</b>{news_line}\n"
        f"━━━━━━━━━━━━━━━\n"
        f"• <b>Entry:</b> {res.get('entry', '—')}\n"
        f"• <b>SL:</b> {res.get('sl', '—')}\n"
        f"• <b>TP1:</b> {res.get('tp1', '—')}\n"
        f"• <b>TP2:</b> {res.get('tp2', '—')}\n"
        f"• <b>TP3:</b> {res.get('tp3', '—')}\n"
        f"• <b>Lots:</b> {res.get('lots', '—')} ({res.get('risk_pct', '—')}% risk)\n"
        f"• <b>Score:</b> Bull {res['bull_score']} / Bear {res['bear_score']}\n"
        f"• <b>H1 Bias:</b> {bias_map.get(res.get('htf_bias', 0), 'Neutral')} | <b>ATR:</b> {res['atr']:.2f}\n"
        f"• <b>Why:</b> {reason_safe}\n"
        f"• <b>Time (UTC):</b> {res.get('generated_at', '—')}"
    )

    def _worker():
        ok, err = send_telegram_text(msg)
        with lock:
            state["telegram_error"] = None if ok else err

    threading.Thread(target=_worker, daemon=True).start()
    return True


def notify_breakeven_async(sym, side, tp1, entry):
    msg = (
        f"🛡️ <b>BREAKEVEN ALERT: {sym} {side}</b>\n"
        f"━━━━━━━━━━━━━━━\n"
        f"• <b>TP1 Reached:</b> {tp1}\n"
        f"• <b>Action:</b> Move SL to Entry ({entry}) &amp; lock partial profit."
    )

    def _worker():
        ok, err = send_telegram_text(msg)
        with lock:
            state["telegram_error"] = None if ok else err

    threading.Thread(target=_worker, daemon=True).start()


def notify_news_event_async(title, lean_side, status_text, extra=""):
    icon = "🟢" if lean_side == "BUY" else "🔴" if lean_side == "SELL" else "⚠️"
    msg = (
        f"{icon} <b>NEWS SIGNAL: {title}</b>\n"
        f"━━━━━━━━━━━━━━━\n"
        f"• <b>Lean:</b> {lean_side}\n"
        f"• <b>Status:</b> {status_text}\n"
        f"{extra}"
    )

    def _worker():
        ok, err = send_telegram_text(msg)
        with lock:
            state["telegram_error"] = None if ok else err

    threading.Thread(target=_worker, daemon=True).start()


def grade_open_trades(sym_key, bid, ask, last_bar_high, last_bar_low, now_ts):
    """Grade open signals for sym_key against real MT5 price data (TP1/TP2/TP3 vs SL)."""
    hi = max(ask, last_bar_high)
    lo = min(bid, last_bar_low)
    changed = False
    still_open = []

    with lock:
        open_list = list(state["open_trades"])

    for tr in open_list:
        if tr.get("symbol", "XAUUSD") != sym_key:
            still_open.append(tr)
            continue

        side = tr["signal"]
        sl = tr["sl"]
        tp1 = tr["tp1"]
        tp2 = tr.get("tp2")
        tp3 = tr.get("tp3")
        outcome = None
        win = False
        tp_level = 0

        if side == "BUY":
            if hi >= tp1 and not tr.get("tp1_hit"):
                tr["tp1_hit"] = True
                tr["sl"] = tr["entry"]
                sl = tr["sl"]
                changed = True
                if telegram_enabled() and not tr.get("be_notified"):
                    tr["be_notified"] = True
                    notify_breakeven_async(sym_key, side, tp1, tr["entry"])
            if tp2 is not None and hi >= tp2 and not tr.get("tp2_hit"):
                tr["tp2_hit"] = True
                changed = True
            if hi >= tp3:
                outcome, win, tp_level = "TP3 Hit", True, 3
            elif lo <= sl:
                if tr.get("tp2_hit"):
                    outcome, win, tp_level = "TP2 Hit", True, 2
                elif tr.get("tp1_hit"):
                    outcome, win, tp_level = "TP1 Hit", True, 1
                else:
                    outcome, win, tp_level = "SL Hit", False, 0
        else:
            if lo <= tp1 and not tr.get("tp1_hit"):
                tr["tp1_hit"] = True
                tr["sl"] = tr["entry"]
                sl = tr["sl"]
                changed = True
                if telegram_enabled() and not tr.get("be_notified"):
                    tr["be_notified"] = True
                    notify_breakeven_async(sym_key, side, tp1, tr["entry"])
            if tp2 is not None and lo <= tp2 and not tr.get("tp2_hit"):
                tr["tp2_hit"] = True
                changed = True
            if lo <= tp3:
                outcome, win, tp_level = "TP3 Hit", True, 3
            elif hi >= sl:
                if tr.get("tp2_hit"):
                    outcome, win, tp_level = "TP2 Hit", True, 2
                elif tr.get("tp1_hit"):
                    outcome, win, tp_level = "TP1 Hit", True, 1
                else:
                    outcome, win, tp_level = "SL Hit", False, 0

        if outcome is not None:
            changed = True
            closed_rec = {
                "symbol": sym_key,
                "signal": side,
                "tf": "1m",
                "entry": tr["entry"],
                "sl": sl,
                "tp1": tp1,
                "tp2": tp2,
                "tp3": tp3,
                "outcome": outcome,
                "win": win,
                "tp_level": tp_level,
                "closed_ts": now_ts,
                "closed_date": time.strftime("%d %b %Y", time.gmtime(now_ts)),
            }
            with lock:
                # --- DEDUP_CLOSED_TRADES_GUARD ---
                _dedup_key = (
                    str(closed_rec.get('symbol', '')).upper(),
                    str(closed_rec.get('signal', '')).upper(),
                    str(closed_rec.get('tf', '')).lower(),
                    round(float(closed_rec.get('entry') or 0.0), 1),
                    round(float(closed_rec.get('sl') or 0.0), 1),
                    closed_rec.get('outcome'),
                )
                _recent_keys = [
                    (
                        str(r.get('symbol', '')).upper(),
                        str(r.get('signal', '')).upper(),
                        str(r.get('tf', '')).lower(),
                        round(float(r.get('entry') or 0.0), 1),
                        round(float(r.get('sl') or 0.0), 1),
                        r.get('outcome'),
                    )
                    for r in state['closed_trades'][:25]
                    if isinstance(r, dict)
                ]
                _ts_now = int(closed_rec.get('closed_ts') or 0)
                _recent_ts = [int(r.get('closed_ts') or 0) for r in state['closed_trades'][:5] if isinstance(r, dict)]
                _too_soon = any(abs(_ts_now - t) < 300 for t in _recent_ts if _ts_now and t)
                if not (_dedup_key in _recent_keys and _too_soon):
                    state["closed_trades"].insert(0, closed_rec)
        else:
            still_open.append(tr)

    if changed:
        with lock:
            state["open_trades"] = still_open
        save_track_record()


def get_track_record_summary():
    with lock:
        closed = list(state["closed_trades"])
    total = len(closed)
    wins = sum(1 for c in closed if c.get("win"))
    non_wins = total - wins
    tp1_hits = sum(1 for c in closed if c.get("tp_level") == 1)
    tp2_hits = sum(1 for c in closed if c.get("tp_level") == 2)
    full_targets = sum(1 for c in closed if c.get("tp_level") == 3)
    win_rate = round((wins / total) * 100) if total > 0 else 0
    return {
        "closed_results": total,
        "win_rate": win_rate,
        "wins": wins,
        "non_wins": non_wins,
        "tp1_hits": tp1_hits,
        "tp2_hits": tp2_hits,
        "full_targets": full_targets,
        "latest_closed": closed[:5],
    }


def parse_num(val):
    if not val:
        return None
    m = re.search(r"-?\d+(?:\.\d+)?", str(val).replace(",", ""))
    return float(m.group(0)) if m else None


def is_inverse_usd_event(title):
    t = title.lower()
    return "unemployment" in t or "jobless" in t or "claims" in t


def compute_news_lean(ev, bias):
    f_val = parse_num(ev.get("forecast"))
    p_val = parse_num(ev.get("previous"))
    if f_val is not None and p_val is not None and f_val != p_val:
        usd_bullish = (f_val > p_val)
        if is_inverse_usd_event(ev["title"]):
            usd_bullish = not usd_bullish
        return ("SELL" if usd_bullish else "BUY"), "Forecast vs Previous"
    return "WAIT", "No Forecast vs Previous edge"


def refresh_news_if_needed(force=False):
    now = time.time()
    with lock:
        last_ok = state["news_last_ok"]
        last_try = state["news_last_attempt"]
        if not force:
            if last_ok is not None and now - last_ok < NEWS_REFRESH_SEC:
                return
            if last_try is not None and now - last_try < NEWS_RETRY_SEC:
                return
        state["news_last_attempt"] = now

    try:
        req = urllib.request.Request(
            NEWS_FEED_URL,
            headers={
                "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/124.0 Safari/537.36",
                "Accept": "application/json,text/plain,*/*",
            },
        )
        with urllib.request.urlopen(req, timeout=12) as resp:
            raw = json.loads(resp.read().decode("utf-8"))

        all_events = []
        high_usd = []
        for item in raw:
            dt_str = item.get("date")
            if not dt_str:
                continue
            try:
                ts = int(datetime.fromisoformat(dt_str).timestamp())
            except ValueError:
                continue
            ev = {
                "id": f"{ts}:{item.get('country', '')}:{item.get('title', '')}",
                "title": item.get("title", "Economic Event"),
                "country": item.get("country", "ALL"),
                "impact": item.get("impact", "Low"),
                "ts": ts,
                "forecast": item.get("forecast", ""),
                "previous": item.get("previous", ""),
                "actual": item.get("actual", ""),
            }
            all_events.append(ev)
            if ev["country"] == "USD" and ev["impact"] == "High":
                high_usd.append(ev)
        all_events.sort(key=lambda e: e["ts"])
        high_usd.sort(key=lambda e: e["ts"])
        with lock:
            state["news"] = high_usd
            state["all_news"] = all_events
            state["news_last_ok"] = now
            state["news_error"] = None
        save_news_cache(high_usd, all_events, now)
    except urllib.error.HTTPError as exc:
        msg = (
            "Rate-limited (HTTP 429) — auto-retrying in 6 min."
            if exc.code == 429
            else f"HTTP Error {exc.code}: {exc.reason}"
        )
        with lock:
            state["news_error"] = msg
    except Exception as exc:
        with lock:
            state["news_error"] = str(exc)


def process_news_signals(now_ts, bias, m1, tick, info, acc):
    with lock:
        all_events = list(state["news"])
        lean_sent = state["news_lean_sent"]
        resolved = state["news_resolved"]

    upcoming = [e for e in all_events if e["ts"] >= now_ts - 1800]
    next_release = None
    active_news = None

    for ev in upcoming:
        delta = ev["ts"] - now_ts
        if abs(delta) <= NEWS_WINDOW_SEC and active_news is None:
            active_news = ev
        if delta > -300 and next_release is None:
            next_release = dict(ev)

        if 0 < delta <= NEWS_LEAN_LEAD_SEC and ev["id"] not in lean_sent:
            lean_side, basis = compute_news_lean(ev, bias)
            clean_side = "BUY" if lean_side.startswith("BUY") else "SELL" if lean_side.startswith("SELL") else None
            with lock:
                state["news_lean_sent"].add(ev["id"])
                xau_px = state["symbols"]["XAUUSD"]["price"]
                xau_lat = state["symbols"]["XAUUSD"]["latest"]
            ref_txt = ""
            px_src = {"bid": tick.bid, "ask": tick.ask} if tick is not None else xau_px
            if px_src and clean_side:
                ref_px = round((px_src["bid"] + px_src["ask"]) / 2.0, 2)
                ref_a = max((xau_lat["atr"] if xau_lat else 2.5), 2.50)
                sl_d = max(SYMBOL_CFGS["XAUUSD"].min_sl_dist, round(ref_a * 2.5, 2))
                tp1_d = sl_d
                tp2_d = round(sl_d * 1.5, 2)
                sgn = 1 if clean_side == "BUY" else -1
                ref_txt = (
                    f"\n• <b>Entry Zone:</b> ${ref_px - 1.25:,.2f} – ${ref_px + 1.25:,.2f}"
                    f"\n• <b>Stop Loss:</b> ${round(ref_px - sgn * sl_d, 2):,.2f} | <b>Invalidation:</b> ${round(ref_px - sgn * (sl_d * 0.6), 2):,.2f}"
                    f"\n• <b>TP1 (1:1):</b> ${round(ref_px + sgn * tp1_d, 2):,.2f} | <b>TP2 (1:1.5):</b> ${round(ref_px + sgn * tp2_d, 2):,.2f}"
                )
            if telegram_enabled() and clean_side in ("BUY", "SELL"):
                mins = max(1, round(delta / 60))
                notify_news_event_async(
                    ev["title"],
                    lean_side,
                    f"Published {mins}m before release ({basis})",
                    f"• <b>Forecast:</b> {ev['forecast'] or '—'} | <b>Prev:</b> {ev['previous'] or '—'}{ref_txt}\n• <i>Valid 60m. Spreads widen at release; stops can slip.</i>",
                )

        if -180 <= delta <= 0 and ev["id"] not in resolved and m1 is not None and tick is not None:
            lean_side, _ = compute_news_lean(ev, bias)
            clean_side = "BUY" if lean_side.startswith("BUY") else "SELL" if lean_side.startswith("SELL") else None
            bar_move = m1["close"][-1] - m1["open"][-1]
            a = max(0.5, m1["high"][-1] - m1["low"][-1])
            confirmed_side = "BUY" if bar_move > 0.25 else "SELL" if bar_move < -0.25 else None

            if clean_side and confirmed_side:
                is_confirmed = (clean_side == confirmed_side)
                outcome = "Confirmed at release" if is_confirmed else "Cancelled (price moved opposite)"
                plan_str = ""
                if is_confirmed and info is not None and acc is not None:
                    entry = tick.ask if clean_side == "BUY" else tick.bid
                    lv = levels(clean_side, entry, a, SYMBOL_CFGS["XAUUSD"], info.digits)
                    lots, _ = lot_size(acc.equity, SYMBOL_CFGS["XAUUSD"].risk_pct, lv["entry"], lv["sl"],
                                       info.trade_contract_size, info.volume_min, info.volume_max, info.volume_step)
                    plan_str = f"Entry {lv['entry']} | SL {lv['sl']} | TP1 {lv['tp1']} | {lots} lots"
                entry_rec = {
                    "release": ev["title"],
                    "ts": ev["ts"],
                    "lean": lean_side,
                    "print": ev.get("actual") or ev.get("forecast") or "Live M1",
                    "outcome": f"{outcome}{(' • ' + plan_str) if plan_str else ''}",
                    "confirmed": is_confirmed,
                }
                with lock:
                    state["news_resolved"].add(ev["id"])
                    state["news_history"].appendleft(entry_rec)
                if telegram_enabled():
                    notify_news_event_async(
                        ev["title"],
                        clean_side,
                        outcome,
                        f"• <b>Plan:</b> {plan_str or 'No trade (cancelled)'}",
                    )

    if next_release is not None:
        delta = next_release["ts"] - now_ts
        release_pill = time.strftime("%d %b, %H:%M", time.gmtime(next_release["ts"] + 7 * 3600))
        next_release["release_pill"] = release_pill

        if delta > 3600:
            hrs, mins = int(delta // 3600), int((delta % 3600) // 60)
            phase_txt = f"ម៉ោងព័ត៌មាន {release_pill} GMT+7 • នៅសល់ {hrs}h {mins}m (Pre-News)"
            phase_code = "PRE"
        elif delta > 900:
            mins = max(1, int(delta // 60))
            phase_txt = f"ជិតដល់ម៉ោងព័ត៌មាន {release_pill} GMT+7 • នៅសល់ {mins} នាទី (ប្រយ័ត្ន Spread រីក)"
            phase_code = "APPROACH"
        elif delta >= -900:
            phase_txt = f"LIVE NEWS HOUR ({release_pill} GMT+7) • កំពុងស្ថិតក្នុងម៉ោងព័ត៌មាន (±15m)"
            phase_code = "LIVE"
        else:
            phase_txt = f"Post-News ({release_pill} GMT+7) • ផុតម៉ោងព័ត៌មាន ±15m ហើយ"
            phase_code = "POST"
        next_release["hour_phase"] = phase_txt
        next_release["hour_code"] = phase_code

        if delta <= 86400:
            lean_side, basis = compute_news_lean(next_release, bias)
            clean_side = "BUY" if lean_side.startswith("BUY") else "SELL" if lean_side.startswith("SELL") else "WAIT"
            next_release["card_open"] = True
            next_release["lean"] = lean_side if delta <= NEWS_LEAN_LEAD_SEC else f"Pending (10m before) • Early: {lean_side}"
            next_release["lean_side"] = clean_side
            next_release["lean_basis"] = basis

            with lock:
                xau_px = state["symbols"]["XAUUSD"]["price"]
                xau_lat = state["symbols"]["XAUUSD"]["latest"]
            m5_b = xau_lat.get("m5_bias", 0) if xau_lat else 0
            atr_now = xau_lat.get("atr", 0.0) if xau_lat else 0.0

            factors = 0
            bullets = []
            f_val = parse_num(next_release.get("forecast"))
            p_val = parse_num(next_release.get("previous"))
            if f_val is not None and p_val is not None and f_val != p_val:
                factors += 1
                bullets.append(
                    f"Forecast ({next_release.get('forecast')}) vs Previous ({next_release.get('previous')}) "
                    f"គាំទ្រទិសដៅ {clean_side} សម្រាប់ XAUUSD។"
                )
            else:
                bullets.append("Forecast vs Previous មិនទាន់មានទិន្នន័យខុសគ្នាខ្លាំង — ផ្អែកលើរចនាសម្ព័ន្ធ M15 ជាគោល។")

            if bias != 0:
                factors += 1
                bias_dir = "BUY" if bias == 1 else "SELL"
                if clean_side != "WAIT" and bias_dir == clean_side:
                    bullets.append(f"M15 Trend ({bias_dir}) ស្របគ្នាជាមួយទិសដៅព័ត៌មាន {clean_side}។")
                elif clean_side != "WAIT":
                    next_release["m15_conflict"] = f"Other desk read leans the other way from this {clean_side}: the desk's latest M15 read ({bias_dir})."
                    bullets.append(f"ប្រយ័ត្ន៖ M15 Trend បច្ចុប្បន្នគឺ {bias_dir} (ផ្ទុយពីទិសដៅ Forecast)។")
            else:
                bullets.append("M15 Trend កំពុង Sideway/Neutral (រង់ចាំកម្លាំងព័ត៌មានរុញទិស)។")

            if m5_b != 0:
                factors += 1
                m5_dir = "BUY" if m5_b == 1 else "SELL"
                bullets.append(f"M5 Momentum បច្ចុប្បន្នកំពុង {m5_dir} មុនម៉ោងព័ត៌មាន។")
            else:
                bullets.append("M5 Momentum នៅស្ងៀម (Neutral) មិនទាន់បង្ហាញកម្លាំងច្បាស់។")

            if atr_now >= 0.25:
                factors += 1
                vol_txt = "ខ្លាំង (News/NY)" if atr_now >= 2.0 else "មធ្យម"
                bullets.append(f"Volatility ម៉ោងនេះ (M1 ATR = {atr_now:.2f}, {vol_txt}) អាចរុញតម្លៃបានល្អពេលចេញព័ត៌មាន។")
            else:
                bullets.append("Volatility ម៉ោងនេះនៅទាប (ATR < 0.25) — រង់ចាំទៀន M1 ទី១បិទក្រោយព័ត៌មានចេញ។")

            if xau_px:
                factors += 1
                sp = round(xau_px["ask"] - xau_px["bid"], 2)
                bullets.append(f"MT5 Live Spread បច្ចុប្បន្ន ${sp:.2f} — រង់ចាំការបញ្ជាក់ពីទៀន M1 ទី១ក្រោយព័ត៌មានចេញសិនមុនចូល Order។")

            if xau_px and clean_side in ("BUY", "SELL"):
                ref_px = round((xau_px["bid"] + xau_px["ask"]) / 2.0, 2)
                ref_a = max(atr_now if atr_now else 2.5, 2.50)
                sl_d = max(SYMBOL_CFGS["XAUUSD"].min_sl_dist, round(ref_a * 2.5, 2))
                tp1_d = sl_d
                tp2_d = round(sl_d * 1.5, 2)
                sgn = 1 if clean_side == "BUY" else -1
                z_lo = round(ref_px - 1.25, 2)
                z_hi = round(ref_px + 1.25, 2)
                next_release["ref_levels"] = {
                    "ref_price": ref_px,
                    "entry_zone": f"${z_lo:,.2f} – ${z_hi:,.2f}",
                    "stop_loss": f"${round(ref_px - sgn * sl_d, 2):,.2f}",
                    "invalidation": f"${round(ref_px - sgn * (sl_d * 0.6), 2):,.2f}",
                    "tp1": f"${round(ref_px + sgn * tp1_d, 2):,.2f}",
                    "tp2": f"${round(ref_px + sgn * tp2_d, 2):,.2f}",
                    "expires": "60 min after the plan",
                }
            next_release["factors_score"] = f"{factors} of 5 factors"
            next_release["factors_missing"] = f"{5 - factors} missing" if factors < 5 else "All 5 ready"
            next_release["factors_pct"] = round(factors / 5 * 100)
            next_release["made_at"] = time.strftime("%H:%M GMT+7", time.gmtime(now_ts + 7 * 3600))
            next_release["bullets"] = bullets
        else:
            next_release["card_open"] = False
            next_release["lean"] = "Opens 24h before release"
            next_release["lean_side"] = "WAIT"
            next_release["lean_basis"] = ""

    return next_release, active_news, upcoming[:8]


def build_fundamental_summary(all_events, now_ts, next_release):
    """Additive Fundamental Analysis: Weekly US Macro Scorecard, Surprise Meter & Pre-News Guard."""
    usd_bull = 0
    usd_bear = 0
    neutral = 0
    recent_releases = []

    for ev in reversed(all_events):
        if ev.get("country") != "USD":
            continue
        act_v = parse_num(ev.get("actual"))
        fc_v = parse_num(ev.get("forecast"))
        if act_v is None or fc_v is None:
            continue
        diff = round(act_v - fc_v, 4)
        if diff == 0:
            neutral += 1
            impact_kh = "ស្មើការព្យាករណ៍ (Neutral)"
            gold_dir = "NEUTRAL"
        else:
            usd_stronger = diff > 0
            if is_inverse_usd_event(ev.get("title", "")):
                usd_stronger = not usd_stronger
            if usd_stronger:
                usd_bull += 1
                impact_kh = "USD ខ្លាំង → សម្ពាធចុះលើមាស (Bearish Gold)"
                gold_dir = "SELL"
            else:
                usd_bear += 1
                impact_kh = "USD ទន់ → គាំទ្រមាសឡើង (Bullish Gold)"
                gold_dir = "BUY"

        if len(recent_releases) < 5:
            recent_releases.append({
                "title": ev.get("title", ""),
                "impact": ev.get("impact", "Low"),
                "actual": ev.get("actual", ""),
                "forecast": ev.get("forecast", ""),
                "previous": ev.get("previous", ""),
                "gold_dir": gold_dir,
                "surprise_text": impact_kh,
                "time_kh": time.strftime("%d %b %H:%M", time.gmtime(ev["ts"] + 7 * 3600)),
            })

    if usd_bull > usd_bear:
        macro_bias = "Bearish XAUUSD (USD Strong)"
        gold_bias_side = "SELL"
    elif usd_bear > usd_bull:
        macro_bias = "Bullish XAUUSD (USD Weak)"
        gold_bias_side = "BUY"
    else:
        macro_bias = "Neutral / Mixed USD Data"
        gold_bias_side = "NEUTRAL"

    pre_news_guard = None
    if next_release is not None:
        delta = next_release["ts"] - now_ts
        if 0 < delta <= 1800:
            mins = max(1, round(delta / 60))
            pre_news_guard = f"⚠️ High-Impact {next_release['title']} ក្នុង {mins} នាទី — ប្រយ័ត្ន Spread រីក & Volatility!"

    return {
        "usd_bull": usd_bull,
        "usd_bear": usd_bear,
        "neutral": neutral,
        "macro_bias": macro_bias,
        "gold_bias_side": gold_bias_side,
        "recent_releases": recent_releases,
        "pre_news_guard": pre_news_guard,
    }


def build_chart_analyzer(sym_key, m1, m5, m15, h1, tick, s, digits, now_ts, used_limits=None, active_limit=None):
    """Top-down analysis: M15 Trend & Key Zone -> M1 Entry trigger (XAUUSD)."""
    min_a = 2.00
    sl_min = 10.00
    sl_max = 15.00
    used_tol = 1.00

    h, l, c = m15["high"], m15["low"], m15["close"]
    m15_a = max(atr(h, l, c, s.atr_period)[-1], min_a)
    e20 = ema(c, s.htf_ema_fast)[-1]
    e50 = ema(c, s.htf_ema_slow)[-1]
    h1_c = h1["close"] if h1 is not None else c
    h1_e20 = ema(h1_c, s.htf_ema_fast)[-1]
    h1_e50 = ema(h1_c, s.htf_ema_slow)[-1]
    m15_bias = 1 if (h1_e20 > h1_e50 and h1_c[-1] > h1_e50) else -1 if (h1_e20 < h1_e50 and h1_c[-1] < h1_e50) else 0
    m5_bias = htf_bias(m5, s)
    m5_str = "M5 bullish" if m5_bias == 1 else "M5 bearish" if m5_bias == -1 else "M5 neutral"
    cur_price = round((tick.bid + tick.ask) / 2.0, digits)
    used = list(used_limits or [])

    def wait_card(msg):
        return {
            "side": "WAIT", "order_type": "CHOP", "tf": "H1→M15→M5", "price": cur_price,
            "created_ts": now_ts, "valid_until_ts": now_ts + 3600,
            "zone_low": None, "zone_high": None, "sl": None, "tp1": None, "tp2": None, "tp3": None,
            "rr1": None, "rr2": None, "rr3": None, "note": msg, "macro_warning": None,
        }

    swing_hi = max(h[-24:])
    swing_lo = min(l[-24:])
    swing_rng = max(swing_hi - swing_lo, m15_a)

    def was_used(lvl):
        return any(abs(lvl - u) <= used_tol for u in used)

    def pick_clear_limit(cands, is_buy):
        near_cap = max(8.00, 2.2 * m15_a)
        scored = []
        for lvl, desc, base_w in cands:
            is_active = active_limit is not None and abs(lvl - active_limit) <= 0.50
            if was_used(lvl) or (not is_active and ((is_buy and lvl > tick.ask - 2.00) or (not is_buy and lvl < tick.bid + 2.00))):
                continue
            conf = base_w + sum(w2 for lvl2, d2, w2 in cands if d2 != desc and abs(lvl2 - lvl) <= 2.50)
            if conf >= 4:
                dist = abs(cur_price - lvl)
                is_near = 1 if dist <= near_cap else 0
                scored.append((is_near, conf, -dist, lvl, desc))
        if not scored:
            return None, None, None
        best = max(scored)
        return best[3], f"{best[4]} (Confluence Score: {best[1]})", best[:3]

    fib_b_500 = swing_hi - 0.500 * swing_rng
    fib_b_618 = swing_hi - 0.618 * swing_rng
    buy_cands = [
        (round((e20 + fib_b_500) / 2.0, digits), f"M15 Support: EMA20 (${e20:.2f}) + Fib 50.0% (${fib_b_500:.2f})", 2),
        (round((e50 + fib_b_618) / 2.0, digits), f"M15 Support: EMA50 (${e50:.2f}) + Fib 61.8% (${fib_b_618:.2f})", 3),
        (round(min(l[-12:]), digits), "M15 12-bar Swing Low", 2),
        (round(swing_lo, digits), "M15 24-bar Swing Low", 2),
    ]
    o_m15 = m15.get("open", c)
    for i in range(max(2, len(h) - 24), len(h) - 1):
        if l[i] > h[i - 2] and min(l[i + 1:]) > h[i - 2]:
            w_fvg = 4 if i >= len(h) - 6 else 3
            buy_cands.append((round((h[i - 2] + l[i]) / 2.0, digits), "M15 Unfilled Bullish FVG", w_fvg))
            if c[i - 2] < o_m15[i - 2]:
                buy_cands.append((round((l[i - 2] + o_m15[i - 2]) / 2.0, digits), "M15 SMC Bullish Order Block", 3))

    fib_s_500 = swing_lo + 0.500 * swing_rng
    fib_s_618 = swing_lo + 0.618 * swing_rng
    sell_cands = [
        (round((e20 + fib_s_500) / 2.0, digits), f"M15 Resistance: EMA20 (${e20:.2f}) + Fib 50.0% (${fib_s_500:.2f})", 2),
        (round((e50 + fib_s_618) / 2.0, digits), f"M15 Resistance: EMA50 (${e50:.2f}) + Fib 61.8% (${fib_s_618:.2f})", 3),
        (round(max(h[-12:]), digits), "M15 12-bar Swing High", 2),
        (round(swing_hi, digits), "M15 24-bar Swing High", 2),
    ]
    for i in range(max(2, len(h) - 24), len(h) - 1):
        if h[i] < l[i - 2] and max(h[i + 1:]) < l[i - 2]:
            w_fvg = 4 if i >= len(h) - 6 else 3
            sell_cands.append((round((h[i] + l[i - 2]) / 2.0, digits), "M15 Unfilled Bearish FVG", w_fvg))
            if c[i - 2] > o_m15[i - 2]:
                sell_cands.append((round((o_m15[i - 2] + h[i - 2]) / 2.0, digits), "M15 SMC Bearish Order Block", 3))

    b_px, b_why, _ = pick_clear_limit(buy_cands, True)
    s_px, s_why, _ = pick_clear_limit(sell_cands, False)

    if m15_bias == 1:
        if b_px is None:
            return wait_card(f"H1 Uptrend ({sym_key}): Waiting for a strong M15 BUY LIMIT zone ({m5_str}).")
        side, limit_px, why = "BUY", b_px, b_why
    elif m15_bias == -1:
        if s_px is None:
            return wait_card(f"H1 Downtrend ({sym_key}): Waiting for a strong M15 SELL LIMIT zone ({m5_str}).")
        side, limit_px, why = "SELL", s_px, s_why
    else:
        return wait_card(f"H1 Sideway/Chop ({sym_key}, {m5_str}): Waiting for clear H1 Uptrend or Downtrend.")

    limit_price = limit_px
    order_type = "LIMIT"
    sl_dist = min(sl_max, max(sl_min, 1.5 * m15_a))
    bias_lbl = "H1 Bullish" if m15_bias == 1 else "H1 Bearish" if m15_bias == -1 else "H1 Range"
    if side == "BUY":
        z_high, z_low = round(limit_price + 0.20 * m15_a, digits), round(limit_price - 0.30 * m15_a, digits)
        sl = round(limit_price - sl_dist, digits)
        tp1, tp2, tp3 = round(limit_price + sl_dist * 1.0, digits), round(limit_price + sl_dist * 1.56, digits), round(limit_price + sl_dist * 1.80, digits)
        note = f"{bias_lbl} → Pre-place BUY LIMIT at ${limit_price:,.2f} (Zone ${z_low:,.2f}–${z_high:,.2f}). {why}."
    else:
        z_low, z_high = round(limit_price - 0.20 * m15_a, digits), round(limit_price + 0.30 * m15_a, digits)
        sl = round(limit_price + sl_dist, digits)
        tp1, tp2, tp3 = round(limit_price - sl_dist * 1.0, digits), round(limit_price - sl_dist * 1.56, digits), round(limit_price - sl_dist * 1.80, digits)
        note = f"{bias_lbl} → Pre-place SELL LIMIT at ${limit_price:,.2f} (Zone ${z_low:,.2f}–${z_high:,.2f}). {why}."
    macro_warning = None
    if (side == "SELL" and m5_bias == 1) or (side == "BUY" and m5_bias == -1):
        macro_warning = f"Note: {m5_str} pullback against H1 {side} — wait for M5 entry confirmation."

    return apply_strict_safety_filters({
        "side": side, "order_type": order_type, "tf": "H1→M15→M5", "price": cur_price,
        "limit_price": limit_price, "created_ts": now_ts, "valid_until_ts": now_ts + 3600,
        "zone_low": z_low, "zone_high": z_high, "sl": sl, "tp1": tp1, "tp2": tp2, "tp3": tp3,
        "rr1": "1:1.0", "rr2": "1:1.56", "rr3": "1:1.80", "note": note, "macro_warning": macro_warning,
    })


def find_broker_symbols():
    """Find broker name for XAUUSD."""
    found = {}
    xau_names = [s.name for s in list(mt5.symbols_get("*XAU*") or []) + list(mt5.symbols_get("*GOLD*") or [])]
    xau_names.sort(key=lambda n: (not n.upper().startswith("XAUUSD"), len(n)))
    for name in xau_names:
        if mt5.symbol_select(name, True):
            found["XAUUSD"] = name
            break
    return found


def fetch(broker_sym, tf, count):
    rates = mt5.copy_rates_from_pos(broker_sym, tf, 0, count)
    if rates is None or len(rates) < 3:
        raise RuntimeError(f"No price data for {broker_sym}: {mt5.last_error()}")
    closed = rates[:-1]
    return {
        "time_list": [int(t) for t in closed["time"].tolist()],
        "open": closed["open"].tolist(),
        "high": closed["high"].tolist(),
        "low": closed["low"].tolist(),
        "close": closed["close"].tolist(),
        "volume": closed["tick_volume"].tolist(),
        "time": int(closed["time"][-1]),
    }


def scan_symbol(sym_key, broker_sym, sym_cfg):
    tick = mt5.symbol_info_tick(broker_sym)
    if tick is None or tick.bid <= 0 or tick.ask <= 0:
        raise RuntimeError(f"No live tick data for {broker_sym}.")

    m1 = fetch(broker_sym, mt5.TIMEFRAME_M1, 1000)
    bar = m1["time"]
    now_ts = int(time.time())

    grade_open_trades(sym_key, tick.bid, tick.ask, m1["high"][-1], m1["low"][-1], now_ts)

    recent_candles = [
        {"time": t, "open": round(o, 3), "high": round(h, 3), "low": round(l, 3), "close": round(c, 3)}
        for t, o, h, l, c in zip(m1["time_list"][-60:], m1["open"][-60:], m1["high"][-60:], m1["low"][-60:], m1["close"][-60:])
    ]

    m5 = fetch(broker_sym, mt5.TIMEFRAME_M5, 300)
    m15 = fetch(broker_sym, mt5.TIMEFRAME_M15, 300)
    h1 = fetch(broker_sym, mt5.TIMEFRAME_H1, 120)
    info = mt5.symbol_info(broker_sym)
    digits = info.digits if info is not None else 2
    tol = 0.50
    live_bar = mt5.copy_rates_from_pos(broker_sym, mt5.TIMEFRAME_M1, 0, 1)
    live_lo = float(live_bar[0]["low"]) if live_bar is not None and len(live_bar) > 0 else tick.bid
    live_hi = float(live_bar[0]["high"]) if live_bar is not None and len(live_bar) > 0 else tick.ask

    limit_hit_ca = None
    with lock:
        sst = state["symbols"][sym_key]
        prev_ca = sst["chart_analyzer"]
        prev_lp = prev_ca.get("limit_price") if prev_ca else None
        if prev_ca and prev_lp is not None and prev_lp not in sst["used_limits"]:
            lp = prev_lp
            z_hi = prev_ca.get("zone_high") or (lp + tol)
            z_lo = prev_ca.get("zone_low") or (lp - tol)
            buy_hit = prev_ca["side"] == "BUY" and (tick.ask <= max(lp + tol, z_hi) or live_lo <= lp + tol)
            sell_hit = prev_ca["side"] == "SELL" and (tick.bid >= min(lp - tol, z_lo) or live_hi >= lp - tol)
            if buy_hit or sell_hit:
                sst["used_limits"].append(lp)
                limit_hit_ca = dict(prev_ca)
                prev_lp = None

        def _compute_ca_locked():
            _ca = build_chart_analyzer(sym_key, m1, m5, m15, h1, tick, sym_cfg, digits, now_ts, sst["used_limits"], active_limit=prev_lp)
            if isinstance(_ca, dict):
                _ca.setdefault("spot", getattr(tick, "bid", None) if tick is not None else None)
            return _ca

        sst["chart_analyzer"] = get_locked_limit_plan(
            symbol=str(sym_key),
            timeframe="M15_M1",
            compute_fn=_compute_ca_locked,
            lock_ttl_sec=3600,
            min_delta_move=999999.0,
        )

    if limit_hit_ca is not None and info is not None:
        acc_now = mt5.account_info()
        eq = acc_now.equity if acc_now is not None else 1000.0
        l_side = limit_hit_ca["side"]
        l_entry = round(tick.ask if l_side == "BUY" else tick.bid, digits)
        l_sl = limit_hit_ca["sl"]
        l_lots, l_risk = lot_size(
            eq, sym_cfg.risk_pct, l_entry, l_sl,
            info.trade_contract_size, info.volume_min, info.volume_max, info.volume_step,
        )
        l_atr = atr(m1["high"], m1["low"], m1["close"], sym_cfg.atr_period)[-1]
        l_bias = htf_bias(m15, sym_cfg)
        l_m5 = htf_bias(m5, sym_cfg)
        limit_sig = {
            "symbol": sym_key,
            "timeframe": "M1",
            "signal": l_side,
            "entry": l_entry,
            "sl": l_sl,
            "tp1": limit_hit_ca["tp1"],
            "tp2": limit_hit_ca["tp2"],
            "tp3": limit_hit_ca["tp3"],
            "lots": l_lots,
            "risk_pct": l_risk,
            "atr": l_atr,
            "bull_score": 5 if l_side == "BUY" else 0,
            "bear_score": 5 if l_side == "SELL" else 0,
            "htf_bias": l_bias,
            "m5_bias": l_m5,
            "reason": f"LIMIT HIT @ ${limit_hit_ca['limit_price']:,.2f}: {limit_hit_ca['note']}",
            "bar_ts": bar,
            "bar": time.strftime("%H:%M", time.gmtime(bar)),
            "generated_ts": now_ts,
            "generated_at": time.strftime("%Y-%m-%d %H:%M:%S", time.gmtime(now_ts)),
            "news_tag": None,
        }
        allowed_limit = can_publish_signal_v3(limit_sig, min_score=LIMIT_MIN_SCORE)
        with lock:
            sst["latest"] = limit_sig
            if allowed_limit:
                sst["last_signal_ts"] = bar
                state["history"].appendleft(limit_sig)
                state["open_trades"].append({
                    "symbol": sym_key,
                    "signal": l_side,
                    "entry": l_entry,
                    "sl": l_sl,
                    "tp1": limit_hit_ca["tp1"],
                    "tp2": limit_hit_ca["tp2"],
                    "tp3": limit_hit_ca["tp3"],
                    "tp1_hit": False,
                    "tp2_hit": False,
                    "be_notified": False,
                    "opened_ts": now_ts,
                })
        if allowed_limit and _should_save_track_record(limit_sig):
            save_track_record()
        if allowed_limit and telegram_enabled():
            notify_telegram_async(limit_sig)

    m5_bar = m5["time"]
    with lock:
        sst["price"] = {"bid": tick.bid, "ask": tick.ask}
        sst["candles"] = recent_candles
        sst["last_ok"] = time.time()
        sst["error"] = None
        if bar == sst["last_bar"]:
            return
        sst["last_bar"] = bar
        m5_closed = (m5_bar != sst["last_m5_bar"])
        if m5_closed:
            sst["last_m5_bar"] = m5_bar
        last_sig_ts = sst["last_signal_ts"]

    bias = htf_bias(h1, sym_cfg)
    acc = mt5.account_info()
    active_news = None
    if sym_key == "XAUUSD":
        _, active_news, _ = process_news_signals(now_ts, bias, m1, tick, info, acc)
    is_news_mode = active_news is not None

    if not m5_closed:
        return

    res = evaluate(m5, h1, sym_cfg, last_signal_ts=last_sig_ts, news_mode=is_news_mode, m5=m15)
    res = apply_strict_safety_filters(res)
    res["symbol"] = sym_key
    res["timeframe"] = "M5"
    res["bar_ts"] = m5_bar
    res["bar"] = time.strftime("%H:%M", time.gmtime(m5_bar))
    res["generated_ts"] = now_ts
    res["generated_at"] = time.strftime("%Y-%m-%d %H:%M:%S", time.gmtime(now_ts))
    res["news_tag"] = active_news["title"] if active_news else None

    if res["signal"] != "WAIT":
        if info is None or acc is None:
            raise RuntimeError("MT5 symbol or account info unavailable.")
        entry = tick.ask if res["signal"] == "BUY" else tick.bid
        lv = levels(res["signal"], entry, res["atr"], sym_cfg, info.digits)
        lots, risk = lot_size(
            acc.equity, sym_cfg.risk_pct, lv["entry"], lv["sl"],
            info.trade_contract_size, info.volume_min, info.volume_max, info.volume_step,
        )
        res.update(lv, lots=lots, risk_pct=risk)

    allowed_res = can_publish_signal_v3(res, min_score=STRONG_MIN_SCORE)

    with lock:
        sst["latest"] = res
        if allowed_res:
            sst["last_signal_ts"] = m5_bar
            state["history"].appendleft(res)
            state["open_trades"].append({
                "symbol": sym_key,
                "signal": res["signal"],
                "entry": res["entry"],
                "sl": res["sl"],
                "tp1": res["tp1"],
                "tp2": res["tp2"],
                "tp3": res["tp3"],
                "tp1_hit": False,
                "tp2_hit": False,
                "be_notified": False,
                "opened_ts": now_ts,
            })

    if allowed_res:
        if _should_save_track_record(res):
            save_track_record()
        if telegram_enabled():
            notify_telegram_async(res)


def scan_forever():
    while True:
        refresh_news_if_needed()
        for sym_key, broker_sym in BROKER_SYMBOLS.items():
            try:
                scan_symbol(sym_key, broker_sym, SYMBOL_CFGS[sym_key])
            except Exception as exc:
                with lock:
                    state["symbols"][sym_key]["error"] = str(exc)
        time.sleep(SCAN_EVERY)


@app.route("/")
def index():
    tpl_path = os.path.join(BASE_DIR, "templates", "index.html")
    if os.path.exists(tpl_path):
        return render_template("index.html", symbol="XAUUSD")
    root_path = os.path.join(BASE_DIR, "index.html")
    if os.path.exists(root_path):
        with open(root_path, "r", encoding="utf-8") as f:
            return render_template_string(f.read(), symbol="XAUUSD")
    return "<h3>index.html not found</h3>", 404


@app.route("/api/state")
def api_state():
    sym_key = (request.args.get("symbol") or "XAUUSD").upper()
    if sym_key not in state["symbols"]:
        sym_key = "XAUUSD"
    now = time.time()
    now_ts = int(now)

    with lock:
        xau_latest = state["symbols"]["XAUUSD"]["latest"]
        xau_bias = xau_latest["htf_bias"] if xau_latest else 0

    next_release, active_news, this_week = process_news_signals(now_ts, xau_bias, None, None, None, None)
    track_rec = get_track_record_summary()

    with lock:
        sst = state["symbols"][sym_key]
        age = None if sst["last_ok"] is None else round(now - sst["last_ok"], 1)
        live = sst["error"] is None and age is not None and age < STALE_AFTER
        err_msg = sst["error"] or (f"{sym_key} not available on this MT5 broker." if sym_key not in BROKER_SYMBOLS else None)
        return jsonify({
            "symbol": sym_key,
            "available_symbols": list(BROKER_SYMBOLS.keys()),
            "live": live,
            "age": age,
            "stale_after": STALE_AFTER,
            "server_ts": now_ts,
            "latest": sst["latest"] if live else None,
            "price": sst["price"] if live else None,
            "candles": sst["candles"] if live else [],
            "history": list(state["history"]),
            "error": err_msg,
            "telegram_enabled": telegram_enabled(),
            "telegram_error": state["telegram_error"],
            "next_release": next_release,
            "active_news": active_news,
            "this_week_news": this_week,
            "news_history": list(state["news_history"]),
            "news_error": state["news_error"],
            "market_news": [e for e in state["all_news"] if e["ts"] >= now_ts - 43200][:60],
            "track_record": track_rec,
            "chart_analyzer": sst["chart_analyzer"] if live else None,
            "fundamental": build_fundamental_summary(state["all_news"], now_ts, next_release),
        })


def ask_gemini_with_context(question, ctx_summary):
    key = GEMINI_API_KEY.strip()
    if not key or not key.startswith("AIza"):
        return None, None
    prompt = (
        "You are a helpful AI assistant and XAUUSD trading desk advisor. Answer any general or trading "
        "question clearly in the same language as the user (usually Khmer). If the user asks about live "
        "prices or signals, use this live MT5 context:\n"
        f"{ctx_summary}\n\nUser question: {question}"
    )
    payload = json.dumps({"contents": [{"parts": [{"text": prompt}]}]}).encode("utf-8")
    last_err = None
    for model in ("gemini-2.5-flash", "gemini-2.0-flash"):
        url = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent?key={key}"
        req = urllib.request.Request(url, data=payload, headers={"Content-Type": "application/json"}, method="POST")
        try:
            with urllib.request.urlopen(req, timeout=15) as resp:
                body = json.loads(resp.read().decode("utf-8"))
            return body["candidates"][0]["content"]["parts"][0]["text"].strip(), None
        except urllib.error.HTTPError as exc:
            last_err = f"HTTP {exc.code}"
        except Exception as exc:
            last_err = str(exc)
    print(f"Gemini chat error: {last_err}")
    return None, last_err


def ask_openai_compatible(model_name, question, ctx_summary):
    key = AI_API_KEY.strip()
    if not key:
        return None, "AI_API_KEY is not set in app.py."
    prompt = (
        "You are a helpful AI assistant and XAUUSD trading desk advisor. Answer clearly in the same "
        "language as the user (usually Khmer). Live MT5 context:\n"
        f"{ctx_summary}"
    )
    base_url = AI_BASE_URL.strip()
    if "anthropic.com" in base_url:
        if base_url.endswith("/chat/completions"):
            base_url = "https://api.anthropic.com/v1/messages"
        payload = json.dumps({
            "model": model_name.replace("anthropic/", ""),
            "max_tokens": 1024,
            "system": prompt,
            "messages": [{"role": "user", "content": question}],
        }).encode("utf-8")
        headers = {
            "Content-Type": "application/json",
            "x-api-key": key,
            "anthropic-version": "2023-06-01",
            "User-Agent": "Mozilla/5.0",
        }
    else:
        payload = json.dumps({
            "model": model_name,
            "messages": [
                {"role": "system", "content": prompt},
                {"role": "user", "content": question},
            ],
        }).encode("utf-8")
        headers = {
            "Content-Type": "application/json",
            "Authorization": f"Bearer {key}",
            "User-Agent": "Mozilla/5.0",
            "HTTP-Referer": "http://127.0.0.1:5000",
        }
    req = urllib.request.Request(base_url, data=payload, headers=headers, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=25) as resp:
            body = json.loads(resp.read().decode("utf-8"))
        if "content" in body and isinstance(body["content"], list):
            return body["content"][0]["text"].strip(), None
        return body["choices"][0]["message"]["content"].strip(), None
    except urllib.error.HTTPError as exc:
        err_detail = ""
        try:
            err_detail = exc.read().decode("utf-8", errors="ignore")[:120]
        except Exception:
            pass
        return None, f"HTTP {exc.code} {err_detail}".strip()
    except Exception as exc:
        return None, str(exc)


@app.route("/api/chat", methods=["POST"])
def api_chat():
    data = request.get_json(silent=True) or {}
    raw_q = (data.get("message") or "").strip()
    model_choice = (data.get("model") or "gemini").strip()
    sym_key = (data.get("symbol") or "XAUUSD").upper()
    if sym_key not in state["symbols"]:
        sym_key = "XAUUSD"
    q = raw_q.lower()
    now = time.time()

    with lock:
        sst = state["symbols"][sym_key]
        age = None if sst["last_ok"] is None else round(now - sst["last_ok"], 1)
        live = sst["error"] is None and age is not None and age < STALE_AFTER
        latest = dict(sst["latest"]) if sst["latest"] else None
        price = dict(sst["price"]) if sst["price"] else None
        candles = list(sst["candles"])
        ca = dict(sst["chart_analyzer"]) if sst["chart_analyzer"] else None
        err = sst["error"]

    if live and price and latest:
        hi_60 = max((c["high"] for c in candles), default=price["ask"])
        lo_60 = min((c["low"] for c in candles), default=price["bid"])
        ctx = (
            f"Symbol={sym_key}, MT5=LIVE, Bid={price['bid']:.2f}, Ask={price['ask']:.2f}, "
            f"M1_Signal={latest['signal']}, M15_Bias={latest['htf_bias']}, M5_Bias={latest.get('m5_bias')}, "
            f"ATR={latest['atr']:.2f}, 60m_High={hi_60:.2f}, 60m_Low={lo_60:.2f}, "
            f"Reason={latest.get('reason')}, M15_M1_Analyzer={ca}"
        )
    else:
        ctx = f"Symbol={sym_key}, MT5=OFFLINE ({err or 'waiting for data'})"

    ai_warn = ""
    if model_choice.lower() in ("consensus-6", "consensus"):
        try:
            from ai_market_mix import analyze_market_mix
            px = price or {}
            lt = latest or {}
            bid_v, ask_v = px.get("bid"), px.get("ask")
            spot_val = float(bid_v if bid_v is not None else (ask_v if ask_v is not None else 0.0))
            h1_lbl = str(lt.get("h1_bias") or lt.get("signal") or "NEUTRAL")
            tf_lbl = str(data.get("timeframe") or "H1")
            adx_val = float(lt.get("adx") or 0.0)
            rsi_val = float(lt.get("rsi") or 50.0)
            low_val = float(min((c["low"] for c in candles), default=spot_val))
            high_val = float(max((c["high"] for c in candles), default=spot_val))

            mix_res = analyze_market_mix(
                model_id="consensus-6",
                image_b64="",
                image_mime="image/png",
                sym=sym_key,
                tf_label=tf_lbl,
                spot=spot_val,
                h1_label=h1_lbl,
                h1_adx=adx_val,
                h1_rsi=rsi_val,
                recent_low=low_val,
                recent_high=high_val,
                indicators_ctx=ctx,
                fast_mode=True,
            )
            if isinstance(mix_res, dict):
                reply_txt = (
                    mix_res.get("reply")
                    or mix_res.get("summary")
                    or mix_res.get("text")
                    or str(mix_res)
                )
            else:
                reply_txt = str(mix_res)
            return jsonify({"reply": reply_txt})
        except Exception as mix_err:
            return jsonify({"reply": f"⚠️ consensus-6 error: {mix_err}\n\n{ctx}"})

    if model_choice != "gemini":
        ai_reply, ai_err = ask_openai_compatible(model_choice, raw_q, ctx)
        if ai_reply:
            return jsonify({"reply": ai_reply})
        ai_warn = f"⚠️ {model_choice}: {ai_err} — ប្តូរមកប្រើ Local MT5 Advisor ជំនួសសិន:\n\n"

    elif GEMINI_API_KEY.strip():
        ai_reply, ai_err = ask_gemini_with_context(raw_q, ctx)
        if ai_reply:
            return jsonify({"reply": ai_reply})
        if ai_err:
            ai_warn = f"⚠️ Gemini: {ai_err} — ប្តូរមកប្រើ Local MT5 Advisor ជំនួសសិន:\n\n"

    if not live or not price or not latest:
        return jsonify({
            "reply": f"{ai_warn}⚠️ {sym_key} មិនទាន់មានទិន្នន័យផ្ទាល់ពី MT5 ទេ ({err or 'កំពុងរង់ចាំ'})។"
        })

    bid, ask = price["bid"], price["ask"]
    spread = round(ask - bid, 2)
    sig = latest["signal"]
    atr_val = latest["atr"]
    sym_cfg = SYMBOL_CFGS[sym_key]
    hi_60 = max((c["high"] for c in candles), default=ask)
    lo_60 = min((c["low"] for c in candles), default=bid)
    m15_kh = {1: "ឡើង (Bullish)", -1: "ចុះ (Bearish)", 0: "មិនច្បាស់ (Neutral)"}.get(latest["htf_bias"], "Neutral")
    m5_kh = {1: "ឡើង (Bullish)", -1: "ចុះ (Bearish)", 0: "មិនច្បាស់ (Neutral)"}.get(latest.get("m5_bias", latest["htf_bias"]), "Neutral")

    if any(k in q for k in ("support", "resistance", "តំបន់", "ទ្រ", "ទប់", "res")):
        ca_line = ""
        if ca and ca.get("side") in ("BUY", "SELL") and ca.get("zone_low") is not None:
            kind = "Support Zone" if ca["side"] == "BUY" else "Resistance Zone"
            ca_line = f"\n• M15 {kind}: ${ca['zone_low']:,.2f} – ${ca['zone_high']:,.2f} (SL ${ca['sl']:,.2f} | TP1 ${ca['tp1']:,.2f})"
        reply = (
            f"📊 តម្លៃ Support & Resistance ({sym_key} Live)\n"
            f"• តម្លៃបច្ចុប្បន្ន: Bid {bid:,.2f} / Ask {ask:,.2f}\n"
            f"• Resistance (60m High): ${hi_60:,.2f}\n"
            f"• Support (60m Low): ${lo_60:,.2f}"
            f"{ca_line}\n"
            f"• និន្នាការ: M5 {m5_kh} | M15 {m15_kh}"
        )
    elif any(k in q for k in ("lot", "គណនា", "risk", "ទំហំ")):
        acc = mt5.account_info()
        info = mt5.symbol_info(BROKER_SYMBOLS.get(sym_key, ""))
        sl_dist = max(atr_val * sym_cfg.sl_atr, sym_cfg.min_sl_dist)
        if acc is not None and info is not None:
            lots, risk_pct = lot_size(
                acc.equity, sym_cfg.risk_pct, ask, ask - sl_dist,
                info.trade_contract_size, info.volume_min, info.volume_max, info.volume_step,
            )
            risk_usd = round(acc.equity * (risk_pct / 100.0), 2)
            reply = (
                f"🧮 គណនា Lot ({sym_key} • Risk {risk_pct}%)\n"
                f"• Equity គណនី: ${acc.equity:,.2f}\n"
                f"• ចម្ងាយ SL បច្ចុប្បន្ន: ${sl_dist:.2f} (ATR {atr_val:.2f})\n"
                f"• Lot សមស្រប: {lots} lots (ហានិភ័យ ~${risk_usd:,.2f})"
            )
        else:
            reply = f"🧮 ចម្ងាយ SL បច្ចុប្បន្នគឺ ${sl_dist:.2f} (ATR {atr_val:.2f})។"
    elif any(k in q for k in ("limit", "ចូលផ្សារ", "ចូល", "entry", "buy", "sell", "m5", "m15")):
        if sig in ("BUY", "SELL"):
            reply = (
                f"{'🟢' if sig == 'BUY' else '🔴'} {sym_key} មាន Signal {sig}!\n"
                f"• Entry: {latest.get('entry')} | SL: {latest.get('sl')}\n"
                f"• TP1: {latest.get('tp1')} | TP2: {latest.get('tp2')} | TP3: {latest.get('tp3')}\n"
                f"• Lot: {latest.get('lots')} | {latest.get('reason')}"
            )
        elif ca and ca.get("side") in ("BUY", "SELL"):
            reply = (
                f"🎯 Chart Analyzer (M15→M1): {ca['side']} ({ca['order_type']})\n"
                f"• {ca['note']}\n"
                f"• SL: ${ca['sl']:,.2f} | TP1: ${ca['tp1']:,.2f} | TP2: ${ca['tp2']:,.2f} | TP3: ${ca['tp3']:,.2f}"
            )
        else:
            reply = (
                f"🟡 {sym_key} ឥឡូវ: {sig} (Bid {bid:,.2f} / Ask {ask:,.2f})\n"
                f"• M5: {m5_kh} | M15: {m15_kh} | ATR: {atr_val:.2f}\n"
                f"• មូលហេតុ: {latest.get('reason', 'រង់ចាំ setup ខ្លាំងសិន')}"
            )
    elif sig in ("BUY", "SELL"):
        reply = (
            f"{'🟢' if sig == 'BUY' else '🔴'} {sym_key} មាន Signal {sig}!\n"
            f"• Entry: {latest.get('entry')} | SL: {latest.get('sl')}\n"
            f"• TP1: {latest.get('tp1')} | TP2: {latest.get('tp2')} | TP3: {latest.get('tp3')}\n"
            f"• Lot: {latest.get('lots')} | {latest.get('reason')}"
        )
    else:
        reply = (
            f"🟡 {sym_key} ឥឡូវ: {sig} (Bid {bid:,.2f} / Ask {ask:,.2f}, Spread {spread})\n"
            f"• Support: ${lo_60:,.2f} | Resistance: ${hi_60:,.2f}\n"
            f"• M5: {m5_kh} | M15: {m15_kh} | ATR: {atr_val:.2f}\n"
            f"• មូលហេតុ: {latest.get('reason', 'រង់ចាំ setup ខ្លាំងសិន')}"
        )
    return jsonify({"reply": ai_warn + reply})


@app.route("/api/market-news")
def api_market_news():
    with lock:
        return jsonify({
            "source": "ForexFactory (this week)",
            "count": len(state["all_news"]),
            "error": state["news_error"],
            "events": list(state["all_news"]),
        })


@app.route("/api/test-telegram", methods=["POST"])
def api_test_telegram():
    ok, err = send_telegram_text("✅ <b>XAUUSD Signal Desk</b>: Telegram bot connected successfully!")
    with lock:
        state["telegram_error"] = None if ok else err
    return jsonify({"ok": ok, "error": err}), (200 if ok else 400)


from fundamental_engine import create_fundamental_blueprint
app.register_blueprint(create_fundamental_blueprint(state, lock, GEMINI_API_KEY))
from news_signal_pro import create_news_pro_blueprint
app.register_blueprint(create_news_pro_blueprint())
from chat_pro import create_chat_pro_blueprint
app.register_blueprint(create_chat_pro_blueprint(state, lock, BROKER_SYMBOLS, SYMBOL_CFGS, GEMINI_API_KEY, AI_API_KEY, AI_BASE_URL))
from auth_pro import create_auth_blueprint
app.register_blueprint(create_auth_blueprint())
from daily_journal_pro import create_daily_journal_blueprint
app.register_blueprint(create_daily_journal_blueprint())
from market_news_pro import create_market_news_pro_blueprint
app.register_blueprint(create_market_news_pro_blueprint(GEMINI_API_KEY))
from ksnr_pro import create_ksnr_blueprint
app.register_blueprint(create_ksnr_blueprint(state, lock, BROKER_SYMBOLS))


# --- GLOBAL_BURST_CAP_V3 ---


# --- STRONG_SIGNAL_GATE_V1 ---
def is_strong_signal_v1(entry: dict, min_score: int = 4, min_atr: float = 0.50) -> bool:
    if not isinstance(entry, dict):
        return False
    if entry.get('hard_blocked'):
        return False
    side = str(entry.get('signal') or entry.get('side') or '').upper().strip()
    if side not in ('BUY', 'SELL'):
        return False
    try:
        bull = int(entry.get('bull_score') or 0)
        bear = int(entry.get('bear_score') or 0)
    except (TypeError, ValueError):
        bull = bear = 0
    score = bull if side == 'BUY' else bear
    if score < min_score:
        return False
    sym = str(entry.get('symbol') or 'XAUUSD').upper().strip()
    try:
        atr_val = float(entry.get('atr') or 0.0)
    except (TypeError, ValueError):
        atr_val = 0.0
    if ('XAU' in sym or 'GOLD' in sym) and atr_val > 0 and atr_val < min_atr:
        return False
    htf = entry.get('htf_bias')
    has_news = bool(entry.get('news_tag'))
    if not has_news:
        if side == 'BUY' and htf == -1:
            return False
        if side == 'SELL' and htf == 1:
            return False
    return True

def allow_session_signal_log(entry: dict, cooldown_sec: int = 900, max_per_min_all: int = 3) -> bool:
    import time as _t
    if not isinstance(entry, dict):
        return False
    sym = str(entry.get("symbol") or "").upper().strip()
    side = str(entry.get("signal") or entry.get("side") or "").upper().strip()
    if side not in ("BUY", "SELL") or not sym:
        return False
    now = _t.time()
    by_sym = globals().setdefault("_SIG_LAST_BY_SYM", {})
    if (now - by_sym.get(sym, 0.0)) < cooldown_sec:
        return False
    ring = globals().setdefault("_SIG_GLOBAL_TS", [])
    ring[:] = [t for t in ring if (now - t) < 60.0]
    if len(ring) >= max_per_min_all:
        return False
    by_sym[sym] = now
    ring.append(now)
    return True


# --- SIGNAL_DEDUP_V3: one gate = strong only + no repeats ---
# Defined above the main block so it is loaded when the scanner thread starts.
STRONG_MIN_SCORE = 9            # M5 minimum score (signal_engine.evaluate already needs 6)
LIMIT_MIN_SCORE = 99            # M1 limit hits carry a fixed score of 5, so keep this at 5
SIGNAL_COOLDOWN_SEC = 1800      # same symbol + side: no repeat for 30 minutes...
SIGNAL_NEW_SETUP_GAP = 10.0     # ...unless price has moved at least this far (USD for XAUUSD)
_SIGNAL_LAST_PUB = {}           # (symbol, side) -> (unix_ts, entry) of the last published signal


def can_publish_signal_v3(entry: dict, min_score: int = STRONG_MIN_SCORE) -> bool:
    if not is_strong_signal_v1(entry, min_score=min_score, min_atr=0.50):
        return False
    sym = str(entry.get("symbol") or "XAUUSD").upper().strip()
    side = str(entry.get("signal") or entry.get("side") or "").upper().strip()
    if side not in ("BUY", "SELL"):
        return False
    raw_px = entry.get("entry") if entry.get("entry") is not None else entry.get("limit_price")
    try:
        px = float(raw_px)
    except (TypeError, ValueError):
        return False
    now = time.time()
    # $10 suits gold; other markets use 0.5% of price (about $235 on BTC at $47,000)
    gap = SIGNAL_NEW_SETUP_GAP if "XAU" in sym else px * 0.005

    # 1. A trade on the same side is still open near this price -> repeat
    with lock:
        open_same = [
            tr for tr in state.get("open_trades", [])
            if isinstance(tr, dict)
            and str(tr.get("symbol") or "").upper().strip() == sym
            and str(tr.get("signal") or "").upper().strip() == side
        ]
    for tr in open_same:
        try:
            if abs(px - float(tr.get("entry") or 0.0)) < gap:
                return False
        except (TypeError, ValueError):
            continue

    # 2. Same side was published recently and price has not moved far -> repeat
    last = _SIGNAL_LAST_PUB.get((sym, side))
    if last:
        last_ts, last_px = last
        if (now - last_ts) < SIGNAL_COOLDOWN_SEC and abs(px - last_px) < gap:
            return False

    # 3. Passed every check: record it now, so the same setup cannot pass again
    _SIGNAL_LAST_PUB[(sym, side)] = (now, px)
    return True


if __name__ == "__main__":
    if not mt5.initialize():
        raise SystemExit(f"MT5 did not start: {mt5.last_error()}. Open MetaTrader 5 and log in first.")
    BROKER_SYMBOLS = find_broker_symbols()
    if not BROKER_SYMBOLS:
        raise SystemExit("No XAUUSD symbol found on this broker. Check MT5 Market Watch (Ctrl+M).")
    load_news_cache()
    load_track_record()
    print(f"Active broker symbols: {BROKER_SYMBOLS}")
    print(f"Telegram notifications: {'ENABLED' if telegram_enabled() else 'DISABLED'}")
    from news_signal_pro import start_news_signal_pro
    start_news_signal_pro(state, lock, send_telegram_text, refresh_news_if_needed, BROKER_SYMBOLS, SYMBOL_CFGS)
    from daily_journal_pro import start_daily_journal_pro
    start_daily_journal_pro(state, lock)
    threading.Thread(target=scan_forever, daemon=True).start()
    app.run(host="127.0.0.1", port=5000, debug=False)

# --- V2_2_UPGRADE_DUPLICATE_PROTECTION ---
def _is_trade_still_open_v22(sym: str, side: str, entry_px: float, gap: float) -> bool:
    try:
        with lock:
            opens = list(state.get('open_trades', []))
    except Exception:
        return False
    for tr in opens:
        if not isinstance(tr, dict):
            continue
        if str(tr.get('symbol') or '').upper().strip() != sym:
            continue
        if str(tr.get('signal') or '').upper().strip() != side:
            continue
        try:
            tr_px = float(tr.get('entry') or 0.0)
        except (TypeError, ValueError):
            continue
        if abs(entry_px - tr_px) < gap:
            return True
    return False

def _was_recently_closed_v22(sym: str, side: str, entry_px: float, gap: float, max_age_sec: int = 3600) -> bool:
    import time as _t
    now = _t.time()
    try:
        with lock:
            closed = list(state.get('closed_trades', []))[:15]
    except Exception:
        return False
    for tr in closed:
        if not isinstance(tr, dict):
            continue
        if str(tr.get('symbol') or '').upper().strip() != sym:
            continue
        if str(tr.get('signal') or '').upper().strip() != side:
            continue
        try:
            tr_px = float(tr.get('entry') or 0.0)
            c_ts = float(tr.get('closed_ts') or 0.0)
        except (TypeError, ValueError):
            continue
        if abs(entry_px - tr_px) < gap and (now - c_ts) < max_age_sec:
            return True
    return False

def allow_history_signal_v21(entry: dict, cooldown_sec: int = 900, history_deque=None) -> bool:
    import time as _t
    if not isinstance(entry, dict):
        return False
    sym = str(entry.get('symbol') or 'XAUUSD').upper().strip()
    side = str(entry.get('signal') or entry.get('side') or '').upper().strip()
    if side not in ('BUY', 'SELL') or entry.get('hard_blocked'):
        return False
    tf = str(entry.get('timeframe') or entry.get('tf') or 'M5').upper().strip()
    raw_px = entry.get('entry') if entry.get('entry') is not None else entry.get('limit_price')
    try:
        px = float(raw_px)
    except (TypeError, ValueError):
        return False
    gap = max(3.0, abs(px) * 0.005) if ('XAU' not in sym and 'GOLD' not in sym) else 3.0
    # 1. Block duplicate while an identical trade is still OPEN
    if _is_trade_still_open_v22(sym, side, px, gap):
        return False
    # 2. If old trade was closed by TP/SL, allow a fresh setup immediately
    closed_ok = _was_recently_closed_v22(sym, side, px, gap)
    bucket = round(round(px / gap) * gap, 2) if px > 0 else 0.0
    key = (sym, side, tf, bucket)
    now = _t.time()
    store = globals().setdefault('_HISTORY_SEEN_V22', {})
    prev_ts = store.get(key, 0.0)
    if not closed_ok and (now - prev_ts) < cooldown_sec:
        return False
    if not closed_ok and history_deque is not None:
        for item in list(history_deque)[:20]:
            if not isinstance(item, dict):
                continue
            if (str(item.get('symbol') or '').upper().strip() == sym
                and str(item.get('signal') or item.get('side') or '').upper().strip() == side
                and str(item.get('timeframe') or item.get('tf') or 'M5').upper().strip() == tf):
                try:
                    prev_px = float(item.get('entry') or 0.0)
                    prev_ts_item = float(item.get('generated_ts') or 0.0)
                except (TypeError, ValueError):
                    continue
                if abs(px - prev_px) < gap and (now - prev_ts_item) < cooldown_sec:
                    return False
    store[key] = now
    return True