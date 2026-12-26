"""
AKAMAI AI SIGNAL — Market-Only Split Auto-Trader (XAUUSD + BTCUSD)
====================================================================
- Executes ONLY normal Market orders (BUY / SELL via TRADE_ACTION_DEAL)
  when a verified BUY/SELL signal passes ALL strict guards.
- Auto-fallback filling modes (IOC -> FOK -> RETURN) to fix MT5 retcode 10030.
- Strict SL/TP direction guard + sanitized TP fallback + stops_level check.
- Independent 1-slot-per-symbol lock (MAX_GLOBAL_BOT_POSITIONS = 2):
  - XAUUSD: 0.05 lot (max 1 active)
  - BTCUSD: 0.01 lot (max 1 active)
- Magic Number: 20261214 (ignores manual trades)
"""
import argparse
import json
import os
import time
import urllib.request
from datetime import datetime

try:
    import MetaTrader5 as mt5
except ImportError:
    mt5 = None

# ===================== CONFIGURATION =====================
CLOUD_URL = os.getenv("AKAMAI_CLOUD_URL", "https://xauusd-akamai-ai.onrender.com").rstrip("/")
TICK_CHECK_SEC = 2
CHART_REFRESH_SEC = 20
ERROR_RETRY_SEC = 30
HEARTBEAT_SEC = 30
AUTO_REFRESH_ON_CLOSE = True
EXECUTED_TTL_SEC = int(os.getenv("EXECUTED_TTL_SEC", "1800"))

MARKET_MAX_SLIPPAGE_PTS = 50
ENFORCE_PRICE_SANITY = True
MAX_GLOBAL_BOT_POSITIONS = 2  # 1 XAUUSD + 1 BTCUSD max

# Strict Signal-Only Gate
STRICT_SIGNAL_ONLY = True
REQUIRE_FRESH_SIGNAL_ID = True

USE_WEB_SIGNAL_LEVELS = True
FOLLOW_WEB_SIGNAL_STRICT = False
WEB_ENTRY_TOLERANCE = {
    "XAUUSD": 15.0,
    "BTCUSD": 300.0,
}

MT5_LOGIN = int(os.getenv("MT5_LOGIN", "0") or 0)
MT5_PASSWORD = os.getenv("MT5_PASSWORD", "")
MT5_SERVER = os.getenv("MT5_SERVER", "")
MT5_PATH = os.getenv("MT5_PATH", "")

_dry_env = os.getenv("AKAMAI_DRY_RUN", os.getenv("DRY_RUN", "0")).strip().lower()
DRY_RUN = _dry_env in ("1", "true", "yes", "on")
ALLOWED_SYMBOLS = ["BTCUSD"]

SYMBOL_CONFIG = {
    "XAUUSD": {
        "max_active": 1,
        "lot": 0.05,
        "max_spread_pts": 65,
        "max_price_dev": 150.0,
        "dedupe_dist": 4.0,
        "order_cooldown_sec": 720,
        "sl_cooldown_sec": 900,
        "flip_cooldown_sec": 900,
        "aliases": ["XAUUSD", "XAUUSDc", "XAUUSDm", "XAUUSD.c", "XAUUSD.a", "XAUUSD.pro", "XAUUSD.i", "GOLD", "GOLDc", "GOLDm"],
        "tags": ("XAU", "GOLD"),
    },
    "BTCUSD": {
        "max_active": 1,
        "lot": 0.01,
        "max_spread_pts": 5000,
        "max_price_dev": 5000.0,
        "dedupe_dist": 250.0,
        "order_cooldown_sec": 720,
        "sl_cooldown_sec": 900,
        "flip_cooldown_sec": 900,
        "aliases": ["BTCUSD", "BTCUSDc", "BTCUSDm", "BTCUSD.c", "BTCUSD.m", "BTCUSDT", "BTC"],
        "tags": ("BTC",),
    },
}

PRIMARY_TF = "M15"
HTF_BIAS = "H1"
MIN_AI_AGREE = 4
MAGIC_NUMBER = 20261214
BASE_DIR = os.path.dirname(os.path.abspath(__file__))


def ts_now():
    return datetime.now().strftime("%H:%M:%S")


def fmt_countdown(sec):
    sec = max(0, int(sec))
    m, s = divmod(sec, 60)
    return f"{m}m {s:02d}s"


def sym_cfg(sym):
    return SYMBOL_CONFIG[sym.upper()]


def state_file_for(sym):
    return os.path.join(BASE_DIR, f"auto_trade_executed_{sym.upper()}.json")


def reset_state_files():
    removed = []
    for sym in ALLOWED_SYMBOLS:
        path = state_file_for(sym)
        if os.path.exists(path):
            try:
                os.remove(path)
                removed.append(os.path.basename(path))
            except Exception as ex:
                print(f"[{ts_now()}] [WARN] Could not remove {path}: {ex}")
    if removed:
        print(f"[{ts_now()}] [STATE] Cleared dedupe files: {', '.join(removed)}")
    else:
        print(f"[{ts_now()}] [STATE] No dedupe files to clear.")


def load_executed(sym):
    now = time.time()
    path = state_file_for(sym)
    try:
        if os.path.exists(path):
            with open(path, "r", encoding="utf-8") as f:
                data = json.load(f)
                if isinstance(data, dict):
                    return {k: float(ts) for k, ts in data.items() if (now - float(ts)) < EXECUTED_TTL_SEC}
    except Exception:
        pass
    return {}


def save_executed(sym, executed_map):
    now = time.time()
    path = state_file_for(sym)
    cleaned = {k: ts for k, ts in list(executed_map.items())[-200:] if (now - float(ts)) < EXECUTED_TTL_SEC}
    try:
        with open(path, "w", encoding="utf-8") as f:
            json.dump(cleaned, f, indent=2)
    except Exception:
        pass


def _to_float_or_none(v):
    if v is None or v == "":
        return None
    try:
        return float(v)
    except (TypeError, ValueError):
        return None


def sanitize_signal_levels(sig: dict) -> dict:
    if not isinstance(sig, dict):
        return sig

    side = str(sig.get("side") or "WAIT").upper()
    if side not in ("BUY", "SELL"):
        return sig

    entry = _to_float_or_none(sig.get("entry") or sig.get("price"))
    sl = _to_float_or_none(sig.get("sl"))
    tp1 = _to_float_or_none(sig.get("tp1"))
    tp2 = _to_float_or_none(sig.get("tp2"))
    tp3 = _to_float_or_none(sig.get("tp3"))

    if entry is None or entry <= 0:
        return sig

    base_risk = abs(entry - sl) if (sl is not None and sl > 0) else max(entry * 0.005, 1.0)
    repaired = False

    if side == "BUY":
        if sl is None or sl >= entry:
            sl = round(entry - base_risk, 5)
            repaired = True
        risk = max(entry - sl, 1e-5)
        if tp1 is None or tp1 <= entry:
            tp1 = round(entry + risk * 1.0, 5)
            repaired = True
        if tp2 is None or tp2 <= tp1:
            tp2 = round(entry + risk * 1.8, 5)
            repaired = True
        if tp3 is None or tp3 <= tp2:
            tp3 = round(entry + risk * 2.6, 5)
            repaired = True
    else:  # SELL
        if sl is None or sl <= entry:
            sl = round(entry + base_risk, 5)
            repaired = True
        risk = max(sl - entry, 1e-5)
        if tp1 is None or tp1 >= entry:
            tp1 = round(entry - risk * 1.0, 5)
            repaired = True
        if tp2 is None or tp2 >= tp1:
            tp2 = round(entry - risk * 1.8, 5)
            repaired = True
        if tp3 is None or tp3 >= tp2:
            tp3 = round(entry - risk * 2.6, 5)
            repaired = True

    sig["sl"] = sl
    sig["tp1"] = tp1
    sig["tp2"] = tp2
    sig["tp3"] = tp3

    if repaired and str(sig.get("status") or "").upper() in ("TP1", "TP2", "TP3"):
        sig["status"] = "OPEN"

    return sig


def has_valid_signal_levels(ca, side):
    side_u = str(side or "").upper()
    entry_f = _to_float_or_none(ca.get("entry") or ca.get("price") or ca.get("entry_low"))
    sl_f = _to_float_or_none(ca.get("sl"))
    tp1_f = _to_float_or_none(ca.get("tp1"))

    if sl_f is None or tp1_f is None:
        return False, "missing sl or tp1"

    if side_u == "BUY":
        if sl_f >= tp1_f:
            return False, f"BUY inverted sl/tp1 ({sl_f} >= {tp1_f})"
        if entry_f is not None and not (sl_f < entry_f < tp1_f):
            return False, f"BUY levels mismatch entry={entry_f} sl={sl_f} tp1={tp1_f}"
    elif side_u == "SELL":
        if sl_f <= tp1_f:
            return False, f"SELL inverted sl/tp1 ({sl_f} <= {tp1_f})"
        if entry_f is not None and not (tp1_f < entry_f < sl_f):
            return False, f"SELL levels mismatch entry={entry_f} sl={sl_f} tp1={tp1_f}"
    else:
        return False, f"invalid side={side_u}"

    return True, "OK"


def recent_sl_cooldown_left(now, sym):
    cfg = sym_cfg(sym)
    cd = int(cfg["sl_cooldown_sec"])
    tags = cfg["tags"]
    try:
        deals = mt5.history_deals_get(
            datetime.fromtimestamp(now - cd),
            datetime.fromtimestamp(now + 60),
        )
        if not deals:
            return 0
        latest_sl_ts = 0.0
        for d in deals:
            d_sym = str(getattr(d, "symbol", "")).upper()
            if not any(t in d_sym for t in tags):
                continue
            if getattr(d, "magic", 0) == MAGIC_NUMBER and getattr(d, "entry", -1) == getattr(mt5, "DEAL_ENTRY_OUT", 1):
                if float(getattr(d, "profit", 0.0)) < 0:
                    latest_sl_ts = max(latest_sl_ts, float(getattr(d, "time", 0)))
        if latest_sl_ts > 0 and (now - latest_sl_ts) < cd:
            return int(cd - (now - latest_sl_ts))
    except Exception:
        pass
    return 0


def symbol_exposure(positions, sym):
    tags = sym_cfg(sym)["tags"]
    open_c = 0
    reasons = []
    for p in positions:
        if getattr(p, "magic", 0) != MAGIC_NUMBER:
            continue
        psym = str(getattr(p, "symbol", "")).upper()
        if any(t in psym for t in tags):
            open_c += 1
            side = "BUY" if getattr(p, "type", 0) == 0 else "SELL"
            reasons.append(f"Open {side} {psym}")
    return open_c, ", ".join(reasons)


def global_bot_exposure(positions):
    open_c = 0
    reasons = []
    for p in positions:
        if getattr(p, "magic", 0) != MAGIC_NUMBER:
            continue
        open_c += 1
        psym = str(getattr(p, "symbol", "")).upper()
        side = "BUY" if getattr(p, "type", 0) == 0 else "SELL"
        reasons.append(f"Open {side} {psym}")
    return open_c, ", ".join(reasons)


def connect_mt5():
    if mt5 is None:
        raise RuntimeError("MetaTrader5 package not installed. Run: pip install MetaTrader5")
    kwargs = {}
    if MT5_PATH:
        kwargs["path"] = MT5_PATH
    if MT5_LOGIN and MT5_PASSWORD and MT5_SERVER:
        ok = mt5.initialize(login=MT5_LOGIN, password=MT5_PASSWORD, server=MT5_SERVER, **kwargs)
    else:
        ok = mt5.initialize(**kwargs)
    if not ok:
        raise RuntimeError(f"MT5 initialize failed: {mt5.last_error()}")
    acct = mt5.account_info()
    if acct is None:
        raise RuntimeError("MT5 connected, but no trading account is logged in.")
    print(f"[{ts_now()}] [MT5] Connected | Broker: {acct.company} | Server: {acct.server} | Login: {acct.login} | Balance: {acct.balance} {acct.currency}")
    return acct


def resolve_broker_symbol(sym):
    cfg = sym_cfg(sym)
    for cand in cfg["aliases"]:
        info = mt5.symbol_info(cand)
        if info is not None:
            if not info.visible:
                mt5.symbol_select(cand, True)
            return cand
    return None


def fetch_chart_analysis(sym):
    url = f"{CLOUD_URL}/api/analyze_charts_pro?t={int(time.time())}"
    payload = json.dumps({
        "symbol": sym,
        "timeframe": PRIMARY_TF,
        "ltf": PRIMARY_TF,
        "htf": HTF_BIAS,
        "tf": PRIMARY_TF,
        "ai_model": "consensus-6",
        "use_ai": True,
        "fast_mode": True,
        "refresh": True,
        "force_refresh": True,
    }).encode("utf-8")
    req = urllib.request.Request(
        url,
        data=payload,
        headers={
            "Content-Type": "application/json",
            "Cache-Control": "no-cache",
            "Pragma": "no-cache",
            "User-Agent": f"AKAMAI-MT5-MARKET-{sym}",
        },
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=25) as resp:
        data = json.loads(resp.read().decode("utf-8"))
    if not data.get("ok"):
        return None
    return sanitize_signal_levels(data)


def is_valid_actionable_signal(ca):
    if not isinstance(ca, dict) or not ca.get("ok"):
        return False, "API not ok"
    side = str(ca.get("side") or "WAIT").upper()
    if side not in ("BUY", "SELL"):
        return False, f"side={side}"

    status_txt = str(ca.get("status") or "").upper()
    if status_txt in ("TP1", "TP2", "TP3", "SL", "CLOSED", "DONE"):
        return False, f"already closed status={status_txt}"

    order_type_txt = str(ca.get("order_type") or "").upper()
    notes_txt = " ".join(str(x) for x in (ca.get("notes") or [])).upper()
    if any(tok in order_type_txt for tok in ("WAIT", "PULLBACK", "LIMIT", "NO SETUP")):
        return False, f"non-market order_type={order_type_txt}"
    if any(tok in notes_txt for tok in ("WAIT PULLBACK", "SET BUY LIMIT", "SET SELL LIMIT")):
        return False, "pullback-only signal note"

    if STRICT_SIGNAL_ONLY:
        agree_raw = ca.get("agree_count")
        try:
            agree = int(agree_raw)
        except (TypeError, ValueError):
            agree = 0
        if agree < MIN_AI_AGREE:
            return False, f"agree={agree}/{MIN_AI_AGREE}"

        levels_ok, levels_reason = has_valid_signal_levels(ca, side)
        if not levels_ok:
            return False, levels_reason

    return True, "OK"


def _filling_candidates(broker_sym):
    info = mt5.symbol_info(broker_sym)
    modes = []
    fill_flags = getattr(info, "filling_mode", 0) if info else 0
    if fill_flags & getattr(mt5, "SYMBOL_FILLING_IOC", 2):
        modes.append(mt5.ORDER_FILLING_IOC)
    if fill_flags & getattr(mt5, "SYMBOL_FILLING_FOK", 1):
        modes.append(mt5.ORDER_FILLING_FOK)
    for m in (mt5.ORDER_FILLING_IOC, mt5.ORDER_FILLING_FOK, mt5.ORDER_FILLING_RETURN):
        if m not in modes:
            modes.append(m)
    return modes


def pick_valid_tp(ca, side_u, ref_px, bid=0.0, ask=0.0):
    candidates = [ca.get("tp1"), ca.get("tp2"), ca.get("tp3")]
    anchor = (
        ref_px if (FOLLOW_WEB_SIGNAL_STRICT and ref_px > 0)
        else (
            ask if (side_u == "BUY" and ask > 0)
            else (bid if (side_u == "SELL" and bid > 0) else ref_px)
        )
    )
    for tp in candidates:
        if tp is None:
            continue
        try:
            tp_f = float(tp)
        except (TypeError, ValueError):
            continue
        if tp_f <= 0:
            continue
        if anchor > 0:
            if side_u == "BUY" and tp_f > anchor:
                return tp_f
            if side_u == "SELL" and tp_f < anchor:
                return tp_f
    return None


def _check_stops_level(info, side_u, px, sl_val, tp_val):
    point = float(getattr(info, "point", 0.0) or 0.0)
    stops_level = int(getattr(info, "trade_stops_level", 0) or 0)
    if point <= 0 or stops_level <= 0:
        return True, ""
    min_dist = stops_level * point
    if side_u == "BUY":
        if (px - sl_val) < min_dist or (tp_val - px) < min_dist:
            return False, f"stops_level={stops_level} ({min_dist:.5f})"
    else:
        if (sl_val - px) < min_dist or (px - tp_val) < min_dist:
            return False, f"stops_level={stops_level} ({min_dist:.5f})"
    return True, ""


def place_mt5_market_order(sym, broker_sym, side, sl, tp_val, ref_px=0.0, ca=None):
    cfg = sym_cfg(sym)
    mt5.symbol_select(broker_sym, True)
    tick = mt5.symbol_info_tick(broker_sym)
    info = mt5.symbol_info(broker_sym)
    if tick is None or info is None:
        print(f"[{ts_now()}] [{sym}] [SKIP] No live MT5 tick for {broker_sym}")
        return False

    bid = float(getattr(tick, "bid", 0.0) or 0.0)
    ask = float(getattr(tick, "ask", 0.0) or 0.0)
    if bid <= 0.0 or ask <= 0.0:
        return False

    spread_pts = getattr(info, "spread", 0)
    if spread_pts and spread_pts > cfg["max_spread_pts"]:
        print(f"[{ts_now()}] [{sym}] [GUARD] Spread too high ({spread_pts} > {cfg['max_spread_pts']})")
        return False

    lot_size = float(cfg["lot"])
    if sym == "BTCUSD":
        lot_size = min(lot_size, 0.01)

    digits = info.digits
    side_u = str(side).upper()
    if side_u == "BUY":
        order_type = mt5.ORDER_TYPE_BUY
        px = ask
    elif side_u == "SELL":
        order_type = mt5.ORDER_TYPE_SELL
        px = bid
    else:
        return False

    mid = (bid + ask) / 2.0
    max_dev = float(cfg.get("max_price_dev", 0.0) or 0.0)
    if ENFORCE_PRICE_SANITY and ref_px > 0.0 and max_dev > 0.0:
        if abs(ref_px - mid) > max_dev:
            print(f"[{ts_now()}] [{sym}] [SKIP] Price sanity mismatch: API={ref_px} vs MT5_MID={mid:.2f} (max_dev={max_dev})")
            return False

    sl_val = round(float(sl), digits) if sl is not None else 0.0
    tp_val = round(float(tp_val), digits) if tp_val is not None else 0.0

    tp_dbg = ""
    if isinstance(ca, dict):
        tp_dbg = f" | tps=({ca.get('tp1')}, {ca.get('tp2')}, {ca.get('tp3')}) api_px={ca.get('price')}"

    if side_u == "BUY" and (sl_val <= 0 or tp_val <= 0 or sl_val >= px or tp_val <= px):
        print(f"[{ts_now()}] [{sym}] [SKIP] Invalid BUY SL/TP vs px={px} (bid/ask={bid}/{ask}): SL={sl_val}, TP={tp_val}{tp_dbg}")
        return False
    if side_u == "SELL" and (sl_val <= 0 or tp_val <= 0 or sl_val <= px or tp_val >= px):
        print(f"[{ts_now()}] [{sym}] [SKIP] Invalid SELL SL/TP vs px={px} (bid/ask={bid}/{ask}): SL={sl_val}, TP={tp_val}{tp_dbg}")
        return False

    stops_ok, stops_msg = _check_stops_level(info, side_u, px, sl_val, tp_val)
    if not stops_ok:
        print(f"[{ts_now()}] [{sym}] [SKIP] SL/TP too close to market ({stops_msg})")
        return False

    if DRY_RUN:
        print(f"[{ts_now()}] [{sym}] [DRY-RUN MKT] {side_u} {lot_size} {broker_sym} @ {px} | SL={sl_val} | TP={tp_val}")
        return True

    last_res = None
    for fill_mode in _filling_candidates(broker_sym):
        req = {
            "action": mt5.TRADE_ACTION_DEAL,
            "symbol": broker_sym,
            "volume": lot_size,
            "type": order_type,
            "price": px,
            "sl": sl_val,
            "tp": tp_val,
            "deviation": MARKET_MAX_SLIPPAGE_PTS,
            "magic": MAGIC_NUMBER,
            "comment": f"AKAMAI {sym} MKT-1",
            "type_filling": fill_mode,
        }
        res = mt5.order_send(req)
        last_res = res
        if res and res.retcode == mt5.TRADE_RETCODE_DONE:
            print(f"[{ts_now()}] [{sym}] [MARKET] {side_u} {lot_size} {broker_sym} @ {px} | SL={sl_val} | TP={tp_val} | fill={fill_mode} | Ticket #{res.order}")
            return True
        if not res or res.retcode != 10030:
            break

    print(f"[{ts_now()}] [{sym}] [MARKET FAILED] retcode={getattr(last_res, 'retcode', None)} comment={getattr(last_res, 'comment', '')}")
    return False


def main():
    parser = argparse.ArgumentParser(add_help=False)
    parser.add_argument("--reset-state", action="store_true")
    args, _ = parser.parse_known_args()
    if args.reset_state:
        reset_state_files()

    connect_mt5()
    executed_map = {s: load_executed(s) for s in ALLOWED_SYMBOLS}
    recent_zones = {s: [] for s in ALLOWED_SYMBOLS}
    last_order_ts = {s: 0.0 for s in ALLOWED_SYMBOLS}
    last_order_side = {s: "" for s in ALLOWED_SYMBOLS}
    last_signal_id = {s: "" for s in ALLOWED_SYMBOLS}
    last_scan = {s: 0.0 for s in ALLOWED_SYMBOLS}
    scan_cycle = {s: 0 for s in ALLOWED_SYMBOLS}
    was_busy = False
    last_heartbeat = 0.0

    print(
        f"[{ts_now()}] [AUTO-TRADER FULL-FIX] GLOBAL_MAX={MAX_GLOBAL_BOT_POSITIONS} | "
        f"XAUUSD(0.05) || BTCUSD(0.01) | STRICT_SIGNAL={STRICT_SIGNAL_ONLY} | "
        f"FRESH_ID={REQUIRE_FRESH_SIGNAL_ID} | MAGIC={MAGIC_NUMBER} | DRY_RUN={DRY_RUN}"
    )

    while True:
        try:
            now = time.time()
            if mt5.account_info() is None:
                print(f"[{ts_now()}] [MT5] Session lost — reconnecting...")
                connect_mt5()

            positions = mt5.positions_get() or []
            total_open, total_reason = global_bot_exposure(positions)
            global_busy = total_open >= MAX_GLOBAL_BOT_POSITIONS

            if AUTO_REFRESH_ON_CLOSE and was_busy and total_open == 0:
                print(f"[{ts_now()}] [BOT] [AUTO-REFRESH] All positions closed — immediate rescan.")
                for s in ALLOWED_SYMBOLS:
                    last_scan[s] = 0.0
            was_busy = total_open > 0

            for sym in ALLOWED_SYMBOLS:
                cfg = sym_cfg(sym)
                open_c, reason = symbol_exposure(positions, sym)
                busy = open_c >= int(cfg["max_active"])

                if (now - last_scan[sym]) >= CHART_REFRESH_SEC:
                    last_scan[sym] = now
                    scan_cycle[sym] += 1
                    cyc = scan_cycle[sym]

                    if busy:
                        print(f"[{ts_now()}] [{sym}] [HOLD #{cyc}] Active ({reason}) — waiting for close.")
                        continue

                    if global_busy:
                        print(f"[{ts_now()}] [{sym}] [HOLD #{cyc}] Global cap reached ({total_open}/{MAX_GLOBAL_BOT_POSITIONS}: {total_reason}).")
                        continue

                    try:
                        ca = fetch_chart_analysis(sym)
                        ok_sig, sig_reason = is_valid_actionable_signal(ca)
                        if not ok_sig:
                            print(f"[{ts_now()}] [{sym}] [SCAN #{cyc}] WAIT ({sig_reason})")
                            continue

                        side = str(ca.get("side") or "WAIT").upper()
                        sig_id = f"{side}|{ca.get('entry') or ca.get('price')}|{ca.get('sl')}|{ca.get('tp1')}|{ca.get('generated_ts') or ca.get('scanned_at') or ''}"
                        if REQUIRE_FRESH_SIGNAL_ID and sig_id == last_signal_id[sym]:
                            print(f"[{ts_now()}] [{sym}] [SCAN #{cyc}] Duplicate signal snapshot — skipped.")
                            continue

                        sl = ca.get("sl")
                        web_entry = ca.get("entry")
                        if web_entry is None:
                            web_entry = ca.get("price") or ca.get("entry_low")
                        ref_px = float(web_entry or 0.0)

                        if FOLLOW_WEB_SIGNAL_STRICT and ref_px <= 0.0:
                            print(f"[{ts_now()}] [{sym}] [SKIP] Missing web entry/price for strict web signal mode.")
                            continue

                        key = f"{PRIMARY_TF}|MKT|{side}|{round(float(sl), 2)}|{int(now // 900)}" if sl is not None else None
                        if key and key in executed_map[sym] and (now - executed_map[sym][key]) < EXECUTED_TTL_SEC:
                            print(f"[{ts_now()}] [{sym}] [DONE #{cyc}] Signal already executed recently.")
                            continue

                        if (now - last_order_ts[sym]) < int(cfg["order_cooldown_sec"]):
                            continue
                        if recent_sl_cooldown_left(now, sym) > 0:
                            continue
                        if last_order_side[sym] and side != last_order_side[sym] and (now - last_order_ts[sym]) < int(cfg["flip_cooldown_sec"]):
                            continue
                        if ref_px > 0 and any(side == z[1] and abs(ref_px - z[2]) < float(cfg["dedupe_dist"]) for z in recent_zones[sym] if (now - z[0]) < 1800):
                            continue

                        bsym = resolve_broker_symbol(sym)
                        if not bsym:
                            print(f"[{ts_now()}] [{sym}] [WARN] Broker symbol not found.")
                            continue

                        tick_now = mt5.symbol_info_tick(bsym)
                        bid_now = float(getattr(tick_now, "bid", 0.0) or 0.0) if tick_now else 0.0
                        ask_now = float(getattr(tick_now, "ask", 0.0) or 0.0) if tick_now else 0.0

                        if USE_WEB_SIGNAL_LEVELS and ref_px > 0:
                            live_px = ask_now if side == "BUY" else bid_now
                            tol = float(WEB_ENTRY_TOLERANCE.get(sym, 0.0) or 0.0)
                            if live_px > 0 and tol > 0 and abs(live_px - ref_px) > tol:
                                print(f"[{ts_now()}] [{sym}] [SKIP] Live px={live_px} far from web entry={ref_px} (tol={tol})")
                                continue

                        if sl is not None and ref_px > 0:
                            sl_f = float(sl)
                            if side == "BUY" and sl_f >= ref_px:
                                print(f"[{ts_now()}] [{sym}] [SKIP] Web BUY SL={sl_f} >= entry={ref_px}")
                                continue
                            if side == "SELL" and sl_f <= ref_px:
                                print(f"[{ts_now()}] [{sym}] [SKIP] Web SELL SL={sl_f} <= entry={ref_px}")
                                continue

                        target_tp = pick_valid_tp(ca, side, ref_px, bid=bid_now, ask=ask_now)
                        if sl is None or target_tp is None:
                            print(f"[{ts_now()}] [{sym}] [SKIP] No valid {side} TP in tps=({ca.get('tp1')}, {ca.get('tp2')}, {ca.get('tp3')}) vs entry={ref_px} bid/ask={bid_now}/{ask_now}")
                            continue

                        if place_mt5_market_order(sym, bsym, side, float(sl), float(target_tp), ref_px=ref_px, ca=ca):
                            last_order_ts[sym] = now
                            last_order_side[sym] = side
                            last_signal_id[sym] = sig_id
                            if ref_px > 0:
                                recent_zones[sym].append((now, side, ref_px))
                            if key:
                                executed_map[sym][key] = now
                                save_executed(sym, executed_map[sym])
                            was_busy = True
                            total_open += 1
                            global_busy = total_open >= MAX_GLOBAL_BOT_POSITIONS
                    except Exception as ex:
                        last_scan[sym] = now - (CHART_REFRESH_SEC - ERROR_RETRY_SEC)
                        print(f"[{ts_now()}] [{sym}] [WARN #{cyc}] {ex}")

            if (now - last_heartbeat) >= HEARTBEAT_SEC:
                last_heartbeat = now
                bot_st = f"BUSY({total_reason})" if total_open > 0 else "IDLE"
                chunks = [f"[BOT={total_open}/{MAX_GLOBAL_BOT_POSITIONS} {bot_st}]"]
                for sym in ALLOWED_SYMBOLS:
                    open_c, reason = symbol_exposure(positions, sym)
                    bsym = resolve_broker_symbol(sym)
                    tick = mt5.symbol_info_tick(bsym) if bsym else None
                    px = f"{tick.bid}/{tick.ask}" if tick else "no-tick"
                    nxt = fmt_countdown(CHART_REFRESH_SEC - (now - last_scan[sym]))
                    st = f"BUSY({reason})" if open_c > 0 else "IDLE"
                    chunks.append(f"[{sym} slot={open_c}/1 {st} px={px} next={nxt}]")
                print(f"[{ts_now()}] [ALIVE] " + " || ".join(chunks))

        except KeyboardInterrupt:
            print(f"\n[{ts_now()}] [AUTO-TRADER] Stopped.")
            break
        except Exception as exc:
            print(f"[{ts_now()}] [WARN] Loop: {exc}")
        time.sleep(TICK_CHECK_SEC)


if __name__ == "__main__":
    main()

def validate_strict_limit_order(mt5_mod, payload: dict, symbol: str):
    plan = payload.get("unified_limit_plan") or {}
    if plan.get("limit_eligible") is not True:
        return False, "BLOCKED_LIMIT_NOT_ELIGIBLE", None

    order_type = str(plan.get("order_type") or "").upper()
    if order_type not in ("BUY_LIMIT", "SELL_LIMIT"):
        return False, f"BLOCKED_NON_LIMIT_{order_type or 'NONE'}", None

    entry = plan.get("entry_mid")
    if entry is None:
        lo, hi = plan.get("entry_low"), plan.get("entry_high")
        if isinstance(lo, (int, float)) and isinstance(hi, (int, float)):
            entry = (float(lo) + float(hi)) / 2.0
    sl = plan.get("sl")
    tp = plan.get("tp_primary")

    if not all(isinstance(v, (int, float)) for v in (entry, sl, tp)):
        return False, "MISSING_ENTRY_SL_TP", None

    entry, sl, tp = float(entry), float(sl), float(tp)

    info = mt5_mod.symbol_info(symbol)
    tick = mt5_mod.symbol_info_tick(symbol)
    if info is None or tick is None:
        return False, "SYMBOL_INFO_OR_TICK_MISSING", None

    point = float(info.point or 0.0)
    stops_level = float(getattr(info, "stops_level", 0) or 0) * point
    freeze_level = float(getattr(info, "freeze_level", 0) or 0) * point
    spread = max(0.0, float(tick.ask) - float(tick.bid))

    fallback_min = (200.0 * point) if "BTC" in symbol.upper() else (50.0 * point)
    min_dist = max(stops_level, freeze_level, spread * 1.5, fallback_min)

    if order_type == "BUY_LIMIT":
        if not (entry < float(tick.ask) and (float(tick.ask) - entry) >= min_dist):
            return False, f"BUY_LIMIT_TOO_CLOSE_TO_ASK(min={min_dist:.5f})", None
        if not ((entry - sl) >= min_dist and (tp - entry) >= min_dist):
            return False, f"BUY_LIMIT_INVALID_SL_TP_DIST(min={min_dist:.5f})", None
        mt5_type = mt5_mod.ORDER_TYPE_BUY_LIMIT
    else:
        if not (entry > float(tick.bid) and (entry - float(tick.bid)) >= min_dist):
            return False, f"SELL_LIMIT_TOO_CLOSE_TO_BID(min={min_dist:.5f})", None
        if not ((sl - entry) >= min_dist and (entry - tp) >= min_dist):
            return False, f"SELL_LIMIT_INVALID_SL_TP_DIST(min={min_dist:.5f})", None
        mt5_type = mt5_mod.ORDER_TYPE_SELL_LIMIT

    return True, "OK", {
        "mt5_type": mt5_type,
        "order_type": order_type,
        "price": round(entry, info.digits),
        "sl": round(sl, info.digits),
        "tp": round(tp, info.digits),
        "min_dist": min_dist,
    }


def execute_strict_limit_from_api(mt5_mod, payload: dict, symbol: str, lot: float = 0.01, magic: int = 20261214, dry_run: bool = True, live_real_money: bool = False):
    ok, reason, spec = validate_strict_limit_order(mt5_mod, payload, symbol)
    if not ok or not spec:
        return {"sent": False, "status": "BLOCKED", "reason": reason}

    session = str(((payload.get("signal_2x_quality") or {}).get("session") or "")).upper()
    if session == "WEEKEND":
        return {"sent": False, "status": "BLOCKED", "reason": "WEEKEND_SESSION"}

    request = {
        "action": mt5_mod.TRADE_ACTION_PENDING,
        "symbol": symbol,
        "volume": float(lot),
        "type": spec["mt5_type"],
        "price": spec["price"],
        "sl": spec["sl"],
        "tp": spec["tp"],
        "magic": int(magic),
        "comment": f"KSNR_{spec['order_type']}",
        "type_time": mt5_mod.ORDER_TIME_GTC,
        "type_filling": mt5_mod.ORDER_FILLING_RETURN,
    }

    if dry_run or not live_real_money:
        return {"sent": False, "status": "DRY_RUN_READY", "reason": "ARM_LIVE_TO_SEND", "request": request}

    res = mt5_mod.order_send(request)
    retcode = getattr(res, "retcode", None)
    return {
        "sent": retcode == mt5_mod.TRADE_RETCODE_DONE,
        "status": "SENT" if retcode == mt5_mod.TRADE_RETCODE_DONE else "REJECTED",
        "retcode": retcode,
        "request": request,
    }


def build_limit_pending_request(mt5_mod, symbol: str, lot: float, magic: int, spec: dict, ttl_minutes: int = 120):
    exp_dt = datetime.now(timezone.utc) + timedelta(minutes=max(15, int(ttl_minutes)))
    return {
        "action": mt5_mod.TRADE_ACTION_PENDING,
        "symbol": symbol,
        "volume": float(lot),
        "type": spec["mt5_type"],
        "price": spec["price"],
        "sl": spec["sl"],
        "tp": spec["tp"],
        "magic": int(magic),
        "comment": f"KSNR_{spec['order_type']}",
        "expiration": int(exp_dt.timestamp()),
        "type_time": mt5_mod.ORDER_TIME_SPECIFIED,
        "type_filling": mt5_mod.ORDER_FILLING_RETURN,
    }


import json as _json
import time as _time

GLOBAL_MAX = 2
_DEDUPE_CACHE_FILE = Path("pending_dedupe_guard.json")

def _load_dedupe_cache() -> dict:
    if not _DEDUPE_CACHE_FILE.exists():
        return {}
    try:
        data = _json.loads(_DEDUPE_CACHE_FILE.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}

def _save_dedupe_cache(cache: dict) -> None:
    try:
        _DEDUPE_CACHE_FILE.write_text(_json.dumps(cache, indent=2), encoding="utf-8")
    except Exception:
        pass

def check_pending_anti_duplicate(
    mt5_mod,
    symbol: str,
    order_type: str,
    price: float,
    sl: float,
    tp: float,
    magic: int = 20261214,
    signal_id: str = "",
    global_max: int = GLOBAL_MAX,
    cooldown_sec: int = 900,
    zone_tol: float | None = None,
):
    sym_u = (symbol or "").upper()
    ord_u = (order_type or "").upper()
    now = _time.time()

    # 1) Count open positions + pending orders for this magic
    positions = mt5_mod.positions_get() or ()
    orders = mt5_mod.orders_get() or ()

    magic_pos = [x for x in positions if getattr(x, "magic", None) == int(magic)]
    magic_ord = [x for x in orders if getattr(x, "magic", None) == int(magic)]
    total_magic_exposure = len(magic_pos) + len(magic_ord)

    if total_magic_exposure >= int(global_max):
        return False, f"BLOCKED_GLOBAL_MAX({total_magic_exposure}/{global_max})"

    # 2) Same-symbol & near-price pending overlap guard
    if zone_tol is None:
        zone_tol = 120.0 if "BTC" in sym_u else 3.5

    for o in magic_ord:
        if str(getattr(o, "symbol", "")).upper() == sym_u:
            o_price = float(getattr(o, "price_open", 0.0) or 0.0)
            if abs(o_price - float(price)) <= float(zone_tol):
                return False, f"BLOCKED_NEAR_PENDING_ORDER(ticket={getattr(o, 'ticket', None)},px={o_price})"

    # 3) Persistent signal fingerprint + cooldown
    fp = f"{sym_u}|{ord_u}|{round(float(price), 2)}|{round(float(sl), 2)}|{round(float(tp), 2)}|{signal_id or 'NO_ID'}"
    cache = _load_dedupe_cache()
    # prune expired entries
    cache = {k: v for k, v in cache.items() if (now - float(v)) < max(cooldown_sec * 4, 3600)}

    last_ts = cache.get(fp)
    if last_ts is not None and (now - float(last_ts)) < float(cooldown_sec):
        rem = int(float(cooldown_sec) - (now - float(last_ts)))
        return False, f"BLOCKED_DUPLICATE_SIGNAL_COOLDOWN({rem}s_left)"

    return True, "OK"

def mark_pending_fingerprint(
    symbol: str,
    order_type: str,
    price: float,
    sl: float,
    tp: float,
    signal_id: str = "",
) -> None:
    sym_u = (symbol or "").upper()
    ord_u = (order_type or "").upper()
    fp = f"{sym_u}|{ord_u}|{round(float(price), 2)}|{round(float(sl), 2)}|{round(float(tp), 2)}|{signal_id or 'NO_ID'}"
    cache = _load_dedupe_cache()
    cache[fp] = _time.time()
    _save_dedupe_cache(cache)


def execute_normal_signal_from_api(
    mt5_mod,
    payload: dict,
    symbol: str,
    lot: float,
    magic: int = 20261214,
    allow_market_fallback: bool = True,
    max_drift_pts: float | None = None,
    dry_run: bool = False,
):
    if not is_btc_only_symbol(symbol):
        return {"sent": False, "status": "BLOCKED", "reason": "BTC_ONLY_MODE"}
    side = str(payload.get("side") or "").upper()
    if side not in ("BUY", "SELL"):
        return {"sent": False, "status": "BLOCKED", "reason": f"SIDE_{side or 'WAIT'}"}

    ok_dup, dup_reason = check_pending_anti_duplicate(
        mt5_mod=mt5_mod,
        symbol=symbol,
        order_type=side,
        price=float(payload.get("entry") or payload.get("entry_mid") or 0.0),
        sl=float(payload.get("sl") or 0.0),
        tp=float(payload.get("tp2") or payload.get("tp3") or payload.get("tp1") or 0.0),
        magic=magic,
        signal_id=str(payload.get("signal_id") or payload.get("id") or ""),
    )
    if not ok_dup:
        return {"sent": False, "status": "BLOCKED", "reason": dup_reason}

    info = mt5_mod.symbol_info(symbol)
    tick = mt5_mod.symbol_info_tick(symbol)
    if info is None or tick is None:
        return {"sent": False, "status": "BLOCKED", "reason": "SYMBOL_INFO_OR_TICK_MISSING"}

    point = float(info.point or 0.0)
    fill_price = float(tick.ask) if side == "BUY" else float(tick.bid)
    mt5_type = mt5_mod.ORDER_TYPE_BUY if side == "BUY" else mt5_mod.ORDER_TYPE_SELL

    entry_ref = payload.get("entry_mid")
    if entry_ref is None:
        entry_ref = payload.get("entry")
    if isinstance(entry_ref, (int, float)) and float(entry_ref) > 0 and point > 0:
        drift = abs(fill_price - float(entry_ref)) / point
        cap = max_drift_pts if max_drift_pts is not None else (8000.0 if "BTC" in symbol.upper() else 1200.0)
        if drift > cap and not allow_market_fallback:
            return {"sent": False, "status": "BLOCKED", "reason": f"DRIFT_TOO_HIGH({drift:.0f}>{cap:.0f})"}

    sl = payload.get("sl")
    tp_candidates = [payload.get("tp2"), payload.get("tp3"), payload.get("tp1")]
    tp = None
    for cand in tp_candidates:
        if isinstance(cand, (int, float)) and float(cand) > 0:
            c = float(cand)
            if side == "BUY" and c > fill_price:
                tp = c
                break
            if side == "SELL" and c < fill_price:
                tp = c
                break

    sl_val = float(sl) if isinstance(sl, (int, float)) and float(sl) > 0 else 0.0
    if side == "BUY" and sl_val >= fill_price:
        sl_val = 0.0
    if side == "SELL" and sl_val > 0 and sl_val <= fill_price:
        sl_val = 0.0

    request = {
        "action": mt5_mod.TRADE_ACTION_DEAL,
        "symbol": symbol,
        "volume": float(lot),
        "type": mt5_type,
        "price": round(fill_price, info.digits),
        "sl": round(sl_val, info.digits) if sl_val > 0 else 0.0,
        "tp": round(tp, info.digits) if tp is not None else 0.0,
        "magic": int(magic),
        "comment": f"KSNR_MKT_{side}",
        "type_time": mt5_mod.ORDER_TIME_GTC,
        "type_filling": mt5_mod.ORDER_FILLING_IOC,
    }

    if dry_run:
        return {"sent": False, "status": "DRY_RUN_READY", "request": request}

    res = mt5_mod.order_send(request)
    retcode = getattr(res, "retcode", None)
    sent = retcode == mt5_mod.TRADE_RETCODE_DONE
    if sent:
        mark_pending_fingerprint(
            symbol=symbol,
            order_type=side,
            price=request["price"],
            sl=request["sl"],
            tp=request["tp"],
            signal_id=str(payload.get("signal_id") or payload.get("id") or ""),
        )
    return {
        "sent": sent,
        "status": "SENT" if sent else "REJECTED",
        "retcode": retcode,
        "request": request,
    }


def validate_symbol_price_sanity(mt5_mod, symbol: str, payload: dict) -> tuple[bool, str]:
    sym = (symbol or "").upper()
    tick = mt5_mod.symbol_info_tick(symbol)
    if tick is None:
        return False, "TICK_MISSING"
    ref_px = float(getattr(tick, "ask", 0.0) or getattr(tick, "bid", 0.0) or 0.0)
    if ref_px <= 0:
        return False, "REF_PRICE_INVALID"

    plan = payload.get("unified_limit_plan") if isinstance(payload.get("unified_limit_plan"), dict) else {}
    for k in ("entry_mid", "entry", "sl", "tp_primary", "tp1", "tp2", "tp3"):
        val = plan.get(k, payload.get(k))
        if isinstance(val, (int, float)) and float(val) > 0:
            ratio = float(val) / ref_px
            if ratio < 0.5 or ratio > 1.5:
                return False, f"SYMBOL_PRICE_MISMATCH({sym}:{k}={val},ref={ref_px})"
    return True, "OK"
