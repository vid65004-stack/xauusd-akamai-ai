"""
AKAMAI AI SIGNAL — Strict Limit-Only Auto-Trader (XAUUSD Only)
==============================================================
Runs on Windows PC / Windows VPS alongside MetaTrader 5 Desktop.
Syncs with /api/analyze_charts_pro and ONLY enters when live MT5 Bid/Ask
strictly touches inside the exact Limit Entry Zone [entry_low .. entry_high].
"""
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
TICK_CHECK_SEC = 2              # Check real MT5 price every 2 seconds
CHART_REFRESH_SEC = 300       # Auto-refresh Chart Analysis every 15 minutes (900s)
HEARTBEAT_SEC = 30              # Print live countdown + MT5 price every 30 seconds
AUTO_REFRESH_ON_CLOSE = True    # Immediately refresh once an open MT5 trade closes

# Optional: leave blank to use whichever account is already logged into MT5 Desktop
MT5_LOGIN = int(os.getenv("MT5_LOGIN", "0") or 0)
MT5_PASSWORD = os.getenv("MT5_PASSWORD", "")
MT5_SERVER = os.getenv("MT5_SERVER", "")        # e.g. "CXMDirect-Live"
MT5_PATH = os.getenv("MT5_PATH", "")

# Safety & Risk Settings
DRY_RUN = False                 # Live mode enabled; set True to test without real orders
MAX_OPEN_TRADES = 1             # Max 1 simultaneous open trade on XAUUSD
ALLOWED_SYMBOLS = ["XAUUSD"]

# Strict LIMIT-only mode for XAUUSD
SYMBOL_ENTRY_CONFIG = {
    "XAUUSD": {
        "mode": "LIMIT",
        "min_confidence": 65.0,
    },
}
DEFAULT_ENTRY_CONFIG = {
    "mode": "LIMIT",
    "min_confidence": 65.0,
}

# Lot Size, Max Spread & Zone Dedupe Distance
SYMBOL_LOT_SIZE = {
    "XAUUSD": 0.05,
}
DEFAULT_LOT_SIZE = 0.01

SYMBOL_MAX_SPREAD_POINTS = {
    "XAUUSD": 65,
}
DEFAULT_MAX_SPREAD_POINTS = 100

SYMBOL_ZONE_DEDUPE_DIST = {
    "XAUUSD": 4.0,
}
DEFAULT_ZONE_DEDUPE_DIST = 4.0

PRIMARY_TF = "M15"
HTF_BIAS = "H1"
MIN_AI_AGREE = 4
LIMIT_EXPIRY_SEC = 3600         # Cancel pending limit watch after 60 minutes if not touched
ORDER_COOLDOWN_SEC = 720        # 12 minutes cooldown between live orders
POST_SL_COOLDOWN_SEC = 900      # 15 minutes pause after an SL hit
FLIP_COOLDOWN_SEC = 900         # Block opposite side for 15 minutes
MAGIC_NUMBER = 20261214
STATE_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "auto_trade_executed.json")

SYMBOL_ALIASES = {
    "XAUUSD": ["XAUUSD", "XAUUSDc", "XAUUSDm", "XAUUSD.c", "XAUUSD.a", "XAUUSD.pro", "XAUUSD.i", "GOLD", "GOLDc", "GOLDm"],
}


def ts_now():
    return datetime.now().strftime("%H:%M:%S")


def fmt_countdown(sec):
    sec = max(0, int(sec))
    m, s = divmod(sec, 60)
    return f"{m}m {s:02d}s"


def get_entry_config(base_sym):
    cfg = SYMBOL_ENTRY_CONFIG.get(base_sym.upper(), DEFAULT_ENTRY_CONFIG)
    mode = str(cfg.get("mode", "LIMIT")).upper()
    if mode not in ("LIMIT", "SIGNAL", "HYBRID"):
        mode = "LIMIT"
    min_conf = float(cfg.get("min_confidence", 65.0))
    return mode, min_conf


def get_lot_size(base_sym):
    return float(SYMBOL_LOT_SIZE.get(base_sym.upper(), DEFAULT_LOT_SIZE))


def get_max_spread_points(base_sym):
    return int(SYMBOL_MAX_SPREAD_POINTS.get(base_sym.upper(), DEFAULT_MAX_SPREAD_POINTS))


def get_zone_dedupe_dist(base_sym):
    return float(SYMBOL_ZONE_DEDUPE_DIST.get(base_sym.upper(), DEFAULT_ZONE_DEDUPE_DIST))


def load_executed():
    try:
        if os.path.exists(STATE_FILE):
            with open(STATE_FILE, "r", encoding="utf-8") as f:
                data = json.load(f)
                if isinstance(data, list):
                    return set(data[-200:])
    except Exception:
        pass
    return set()


def save_executed(keys):
    try:
        with open(STATE_FILE, "w", encoding="utf-8") as f:
            json.dump(list(keys)[-200:], f, indent=2)
    except Exception:
        pass


def recent_sl_cooldown_left(now):
    """Check MT5 closed deals in the last 15m; if an SL (profit < 0) happened, return remaining seconds."""
    try:
        deals = mt5.history_deals_get(
            datetime.fromtimestamp(now - POST_SL_COOLDOWN_SEC),
            datetime.fromtimestamp(now + 60),
        )
        if not deals:
            return 0
        latest_sl_ts = 0.0
        for d in deals:
            if getattr(d, "magic", 0) == MAGIC_NUMBER and getattr(d, "entry", -1) == getattr(mt5, "DEAL_ENTRY_OUT", 1):
                if float(getattr(d, "profit", 0.0)) < 0:
                    latest_sl_ts = max(latest_sl_ts, float(getattr(d, "time", 0)))
        if latest_sl_ts > 0 and (now - latest_sl_ts) < POST_SL_COOLDOWN_SEC:
            return int(POST_SL_COOLDOWN_SEC - (now - latest_sl_ts))
    except Exception:
        pass
    return 0


def has_active_exposure(positions, orders):
    """One-Direction & Single-Exposure Guard: check any open position or pending order on XAU only."""
    for p in positions:
        sym = str(getattr(p, "symbol", "")).upper()
        if any(tag in sym for tag in ("XAU", "GOLD")):
            side = "BUY" if getattr(p, "type", 0) == 0 else "SELL"
            return True, f"Open Position ({side} {sym})"
    for o in orders:
        sym = str(getattr(o, "symbol", "")).upper()
        if any(tag in sym for tag in ("XAU", "GOLD")):
            return True, f"Pending Order ({sym})"
    return False, ""


def can_pass_entry_guards(now, sym, broker_sym, side, mid_px, last_order_ts, last_order_side, recent_zones):
    """Shared guard checks for limit-triggered entries."""
    if (now - last_order_ts) < ORDER_COOLDOWN_SEC:
        rem_m = max(1, int((ORDER_COOLDOWN_SEC - (now - last_order_ts) + 59) // 60))
        print(f"[{ts_now()}] [GUARD] Order Cooldown active ({rem_m}m left) — skipping {side} {broker_sym}")
        return False

    sl_rem = recent_sl_cooldown_left(now)
    if sl_rem > 0:
        rem_m = max(1, (sl_rem + 59) // 60)
        print(f"[{ts_now()}] [GUARD] Post-SL Cooldown active ({rem_m}m left) — skipping {side} {broker_sym}")
        return False

    if last_order_side and side != last_order_side and (now - last_order_ts) < FLIP_COOLDOWN_SEC:
        rem_m = max(1, int((FLIP_COOLDOWN_SEC - (now - last_order_ts) + 59) // 60))
        print(f"[{ts_now()}] [GUARD] Direction Flip ({last_order_side}->{side}) blocked for {rem_m}m")
        return False

    dedupe_dist = get_zone_dedupe_dist(sym)
    active_zones = [z for z in recent_zones if (now - z[0]) < 1800]
    if any(z[1] == sym and z[2] == side and abs(mid_px - z[3]) < dedupe_dist for z in active_zones):
        print(f"[{ts_now()}] [GUARD] Zone Dedupe (<{dedupe_dist} on {sym}) — skipping repeat {side} @ {mid_px}")
        return False

    return True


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


def resolve_broker_symbol(base_sym):
    base = base_sym.upper()
    candidates = SYMBOL_ALIASES.get(base, [base, f"{base}c", f"{base}m"])
    for cand in candidates:
        info = mt5.symbol_info(cand)
        if info is not None:
            if not info.visible:
                mt5.symbol_select(cand, True)
            return cand
    all_syms = mt5.symbols_get() or []
    for s in all_syms:
        nm = s.name.upper()
        if base == "XAUUSD" and ("XAUUSD" in nm or "GOLD" in nm):
            mt5.symbol_select(s.name, True)
            return s.name
    return None


def fetch_chart_analysis(sym):
    """Fetch fresh live 6-AI Fast Deep Chart Analysis synced with Web Dashboard (M15 + H1)."""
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
            "User-Agent": "AKAMAI-MT5-ChartAuto/2.4",
        },
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=25) as resp:
        data = json.loads(resp.read().decode("utf-8"))
    if not data.get("ok"):
        return None
    return data


def is_immediate_signal(base_sym, order_type, conf):
    """Strict LIMIT-only check: returns False whenever mode is LIMIT."""
    mode, min_conf = get_entry_config(base_sym)
    if mode == "LIMIT":
        return False
    if mode == "SIGNAL":
        return conf >= min_conf
    ot = str(order_type or "").upper()
    if any(tag in ot for tag in ("MARKET", "INSTANT", "NOW")):
        return conf >= min_conf
    return False


def price_reached_limit(side, bid, ask, low, high, order_type):
    """
    Strictly check if real MT5 live price is INSIDE the exact Limit Zone [entry_low .. entry_high].
    - BUY LIMIT : Ask is inside [lo, hi]
    - SELL LIMIT: Bid is inside [lo, hi]
    """
    lo = min(float(low), float(high))
    hi = max(float(low), float(high))
    if side == "BUY":
        return lo <= ask <= hi
    if side == "SELL":
        return lo <= bid <= hi
    return False


def place_mt5_order(base_sym, broker_sym, side, sl, tp_val, entry_mode="LIMIT"):
    tick = mt5.symbol_info_tick(broker_sym)
    info = mt5.symbol_info(broker_sym)
    if tick is None or info is None:
        print(f"[{ts_now()}] [SKIP] No live MT5 tick for {broker_sym}")
        return False

    lot_size = get_lot_size(base_sym)
    max_spread_pts = get_max_spread_points(base_sym)

    spread_pts = getattr(info, "spread", 0)
    if spread_pts and spread_pts > max_spread_pts:
        print(f"[{ts_now()}] [GUARD] Spread too high for {base_sym} ({spread_pts} pts > {max_spread_pts}) — skipping {side} {broker_sym}")
        return False

    order_type = mt5.ORDER_TYPE_BUY if side == "BUY" else mt5.ORDER_TYPE_SELL
    price = tick.ask if side == "BUY" else tick.bid
    digits = info.digits
    sl_val = round(float(sl), digits) if sl else 0.0
    tp_val = round(float(tp_val), digits) if tp_val else 0.0

    if side == "BUY" and ((sl_val and sl_val >= price) or (tp_val and tp_val <= price)):
        print(f"[{ts_now()}] [GUARD] Invalid BUY levels vs Ask={price}: SL={sl_val}, TP={tp_val}")
        return False
    if side == "SELL" and ((sl_val and sl_val <= price) or (tp_val and tp_val >= price)):
        print(f"[{ts_now()}] [GUARD] Invalid SELL levels vs Bid={price}: SL={sl_val}, TP={tp_val}")
        return False

    if DRY_RUN:
        print(f"[{ts_now()}] [DRY-RUN {entry_mode}] {side} {lot_size} lot {broker_sym} @ {price:.{digits}f} | SL={sl_val} | TP={tp_val}")
        return True

    req = {
        "action": mt5.TRADE_ACTION_DEAL,
        "symbol": broker_sym,
        "volume": lot_size,
        "type": order_type,
        "price": price,
        "sl": sl_val,
        "tp": tp_val,
        "deviation": 30,
        "magic": MAGIC_NUMBER,
        "comment": f"AKAMAI {base_sym} {entry_mode[:6]}",
        "type_time": mt5.ORDER_TIME_GTC,
        "type_filling": mt5.ORDER_FILLING_IOC,
    }
    res = mt5.order_send(req)
    if res is None or res.retcode != mt5.TRADE_RETCODE_DONE:
        req["type_filling"] = mt5.ORDER_FILLING_FOK
        res = mt5.order_send(req)
    if res and res.retcode == mt5.TRADE_RETCODE_DONE:
        print(f"[{ts_now()}] [LIVE {entry_mode}] {side} {lot_size} {broker_sym} @ {res.price} | SL={sl_val} | TP={tp_val} | Ticket #{res.order}")
        return True
    print(f"[{ts_now()}] [ORDER FAILED] retcode={getattr(res, 'retcode', None)} comment={getattr(res, 'comment', '')}")
    return False


def main():
    connect_mt5()
    executed = load_executed()
    pending_limits = {}
    recent_zones = []      # [(ts, base_sym, side, mid_price), ...]
    last_order_ts = 0.0
    last_order_side = ""
    last_scan = 0.0
    last_heartbeat = 0.0
    was_busy = False

    mode_summary = ", ".join(f"{s}={get_entry_config(s)[0]}(>={get_entry_config(s)[1]}%)" for s in ALLOWED_SYMBOLS)
    lot_summary = ", ".join(f"{s}={get_lot_size(s)}" for s in ALLOWED_SYMBOLS)
    spread_summary = ", ".join(f"{s}<={get_max_spread_points(s)}pts" for s in ALLOWED_SYMBOLS)
    print(
        f"[{ts_now()}] [XAU-LIMIT-AUTO] Running | TF={PRIMARY_TF}/{HTF_BIAS} | Symbols={ALLOWED_SYMBOLS} | "
        f"AutoRefresh={CHART_REFRESH_SEC}s ({CHART_REFRESH_SEC // 60}m) | DRY_RUN={DRY_RUN} | "
        f"Modes=({mode_summary}) | Lots=({lot_summary}) | Spreads=({spread_summary})"
    )

    while True:
        try:
            now = time.time()

            positions = mt5.positions_get() or []
            pending_orders = mt5.orders_get() or []
            active_busy, busy_reason = has_active_exposure(positions, pending_orders)
            open_count = len(positions)

            # Immediately trigger a fresh auto-refresh once an active trade closes
            if AUTO_REFRESH_ON_CLOSE and was_busy and not active_busy and open_count == 0:
                print(f"[{ts_now()}] [AUTO-REFRESH] Previous MT5 trade closed — triggering immediate fresh scan.")
                last_scan = 0.0
            was_busy = active_busy

            if (now - last_scan) >= CHART_REFRESH_SEC:
                last_scan = now
                print(f"[{ts_now()}] [AUTO-REFRESH] Fetching fresh {PRIMARY_TF}/{HTF_BIAS} chart analysis (next in {fmt_countdown(CHART_REFRESH_SEC)})...")
                if active_busy or open_count >= MAX_OPEN_TRADES:
                    pending_limits.clear()
                    print(f"[{ts_now()}] [HOLD] Active trade on MT5 ({busy_reason}) — pausing new signals until closed.")
                else:
                    for sym in ALLOWED_SYMBOLS:
                        try:
                            ca = fetch_chart_analysis(sym)
                            if not ca:
                                print(f"[{ts_now()}] [AUTO-REFRESH] Empty or non-ok response for {sym}")
                                continue
                            side = str(ca.get("side") or "WAIT").upper()
                            if side not in ("BUY", "SELL"):
                                pending_limits.pop(sym, None)
                                print(f"[{ts_now()}] [SCAN {PRIMARY_TF}] {sym}: WAIT (no aligned entry)")
                                continue

                            agree = int(ca.get("agree_count") or 0)
                            conf = float(ca.get("confidence") or 0)
                            if agree > 0 and agree < MIN_AI_AGREE:
                                pending_limits.pop(sym, None)
                                print(f"[{ts_now()}] [SCAN {PRIMARY_TF}] {sym} {side}: Weak AI consensus ({agree}/6 < {MIN_AI_AGREE}/6) — skipped")
                                continue

                            e_lo = ca.get("entry_low")
                            e_hi = ca.get("entry_high")
                            sl = ca.get("sl")
                            tp1 = ca.get("tp1")
                            tp2 = ca.get("tp2")
                            tp3 = ca.get("tp3")
                            ot = str(ca.get("order_type") or "LIMIT")
                            if e_lo is None or e_hi is None or sl is None or (tp1 is None and tp2 is None):
                                continue

                            # Take Profit strictly at TP1 (+$10) for fast scalping & sync with Auto-Unlock
                            if tp1 is not None:
                                target_tp = float(tp1)
                                tp_label = "TP1"
                            elif tp2 is not None:
                                target_tp = float(tp2)
                                tp_label = "TP2"
                            else:
                                target_tp = float(tp3)
                                tp_label = "TP3"

                            key = f"{sym}|{PRIMARY_TF}|{side}|{round(float(e_lo), 2)}|{round(float(e_hi), 2)}|{round(float(sl), 2)}"
                            if key in executed:
                                print(f"[{ts_now()}] [DONE] {sym} {side} zone {e_lo}-{e_hi} already executed earlier.")
                                continue

                            bsym = resolve_broker_symbol(sym)
                            if not bsym:
                                print(f"[{ts_now()}] [WARN] MT5 symbol NOT FOUND for {sym}")
                                continue

                            mid_px = (float(e_lo) + float(e_hi)) / 2.0
                            sym_mode, sym_min_conf = get_entry_config(sym)

                            if is_immediate_signal(sym, ot, conf):
                                if can_pass_entry_guards(now, sym, bsym, side, mid_px, last_order_ts, last_order_side, recent_zones):
                                    print(f"[{ts_now()}] [SIGNAL NOW {sym_mode}] {bsym} {side} ({ot}, {agree}/6 AI, conf={conf}%) -> {tp_label}={target_tp}")
                                    if place_mt5_order(sym, bsym, side, float(sl), target_tp, entry_mode="SIGNAL"):
                                        last_order_ts = now
                                        last_order_side = side
                                        recent_zones.append((now, sym, side, mid_px))
                                        executed.add(key)
                                        save_executed(executed)
                                        pending_limits.clear()
                                        active_busy = True
                                        was_busy = True
                                        break
                                continue

                            pending_limits[sym] = {
                                "side": side,
                                "low": float(e_lo),
                                "high": float(e_hi),
                                "sl": float(sl),
                                "tp1": target_tp,
                                "tp_label": tp_label,
                                "order_type": ot,
                                "key": key,
                                "ts": now,
                            }
                            btick = mt5.symbol_info_tick(bsym)
                            px_info = f"MT5 {bsym}: Bid={btick.bid} Ask={btick.ask}" if btick else f"MT5 tick unavailable for {bsym}"
                            print(
                                f"[{ts_now()}] [WATCH LIMIT {sym_mode}/{PRIMARY_TF}] {sym} {side} ({ot}, {agree}/6 AI, Lot={get_lot_size(sym)}) "
                                f"Zone: {e_lo}–{e_hi} | SL={sl} | {tp_label}={target_tp} | {px_info}"
                            )
                        except Exception as ex:
                            print(f"[{ts_now()}] [WARN] Chart Analysis error ({sym}): {ex}")

            # Live heartbeat log showing MT5 price & auto-refresh countdown
            if (now - last_heartbeat) >= HEARTBEAT_SEC:
                last_heartbeat = now
                next_in = fmt_countdown(CHART_REFRESH_SEC - (now - last_scan))
                if active_busy:
                    print(f"[{ts_now()}] [ALIVE] {busy_reason} | Next auto-refresh in {next_in}")
                elif pending_limits:
                    for sym, plan in pending_limits.items():
                        bsym = resolve_broker_symbol(sym)
                        tick = mt5.symbol_info_tick(bsym) if bsym else None
                        px = f"Bid={tick.bid} Ask={tick.ask}" if tick else "no tick"
                        print(f"[{ts_now()}] [ALIVE] Watching {sym} {plan['side']} {plan['low']}–{plan['high']} | {px} | Next auto-refresh in {next_in}")
                else:
                    print(f"[{ts_now()}] [ALIVE] No active limit zone | Next auto-refresh in {next_in}")

            if not active_busy and open_count < MAX_OPEN_TRADES:
                for sym in list(pending_limits.keys()):
                    plan = pending_limits[sym]
                    if (now - plan["ts"]) > LIMIT_EXPIRY_SEC:
                        pending_limits.pop(sym, None)
                        continue
                    broker_sym = resolve_broker_symbol(sym)
                    if not broker_sym:
                        continue
                    tick = mt5.symbol_info_tick(broker_sym)
                    if not tick:
                        continue
                    if price_reached_limit(plan["side"], tick.bid, tick.ask, plan["low"], plan["high"], plan["order_type"]):
                        mid_px = (plan["low"] + plan["high"]) / 2.0
                        if not can_pass_entry_guards(now, sym, broker_sym, plan["side"], mid_px, last_order_ts, last_order_side, recent_zones):
                            pending_limits.pop(sym, None)
                            continue
                        print(f"[{ts_now()}] [HIT LIMIT] {broker_sym} Bid={tick.bid} Ask={tick.ask} strictly inside {plan['low']}–{plan['high']}")
                        if place_mt5_order(sym, broker_sym, plan["side"], plan["sl"], plan["tp1"], entry_mode="LIMIT"):
                            last_order_ts = now
                            last_order_side = plan["side"]
                            recent_zones.append((now, sym, plan["side"], mid_px))
                            executed.add(plan["key"])
                            save_executed(executed)
                            pending_limits.clear()
                            was_busy = True
                            break
        except KeyboardInterrupt:
            print(f"\n[{ts_now()}] [XAU-LIMIT-AUTO] Stopped by user.")
            break
        except Exception as exc:
            print(f"[{ts_now()}] [WARN] Loop error: {exc}")
        time.sleep(TICK_CHECK_SEC)


if __name__ == "__main__":
    main()