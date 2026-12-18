"""
AKAMAI AI SIGNAL — Per-Symbol Hybrid Limit + Signal Auto-Trader (XAUUSD & BTCUSD)
================================================================================
Runs on Windows PC / Windows VPS alongside MetaTrader 5 Desktop.
Allows configuring Immediate Signal vs Limit Zone rules separately per symbol:
  - "LIMIT"  : Always waits for live Bid/Ask to touch Entry Zone [entry_low .. entry_high]
  - "SIGNAL" : Enters immediately on valid AI signal without waiting for limit zone
  - "HYBRID" : Enters immediately if order_type is MARKET/INSTANT/NOW & conf >= min_confidence;
               otherwise watches Entry Zone for Limit pullback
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
CHART_REFRESH_SEC = 90          # Refresh Chart Analysis every 90 seconds

# Optional: leave blank to use whichever account is already logged into MT5 Desktop
MT5_LOGIN = int(os.getenv("MT5_LOGIN", "0") or 0)
MT5_PASSWORD = os.getenv("MT5_PASSWORD", "")
MT5_SERVER = os.getenv("MT5_SERVER", "")        # e.g. "CXMDirect-Live"
MT5_PATH = os.getenv("MT5_PATH", "")

# Safety & Risk Settings
DRY_RUN = False                 # Live mode enabled; set True to test without real orders
MAX_OPEN_TRADES = 1             # Max 1 simultaneous open trade across allowed symbols
ALLOWED_SYMBOLS = ["XAUUSD", "BTCUSD"]

# Per-Symbol Entry Mode Configuration:
# - mode: "LIMIT" | "SIGNAL" | "HYBRID"
# - min_confidence: minimum AI confidence (%) required for immediate signal entry
SYMBOL_ENTRY_CONFIG = {
    "XAUUSD": {
        "mode": "HYBRID",
        "min_confidence": 65.0,
    },
    "BTCUSD": {
        "mode": "LIMIT",
        "min_confidence": 70.0,
    },
}
DEFAULT_ENTRY_CONFIG = {
    "mode": "HYBRID",
    "min_confidence": 65.0,
}

# Separate Lot Size, Max Spread & Zone Dedupe Distance per Symbol
SYMBOL_LOT_SIZE = {
    "XAUUSD": 0.05,
    "BTCUSD": 0.02,
}
DEFAULT_LOT_SIZE = 0.01

SYMBOL_MAX_SPREAD_POINTS = {
    "XAUUSD": 65,
    "BTCUSD": 500,
}
DEFAULT_MAX_SPREAD_POINTS = 100

SYMBOL_ZONE_DEDUPE_DIST = {
    "XAUUSD": 4.0,
    "BTCUSD": 150.0,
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
    "BTCUSD": ["BTCUSD", "BTCUSDm", "BTCUSDc", "BTCUSD.c", "BTCUSD.m", "BTCUSD.pro", "#BTCUSD", "BITCOIN"],
}


def get_entry_config(base_sym):
    cfg = SYMBOL_ENTRY_CONFIG.get(base_sym.upper(), DEFAULT_ENTRY_CONFIG)
    mode = str(cfg.get("mode", "HYBRID")).upper()
    if mode not in ("LIMIT", "SIGNAL", "HYBRID"):
        mode = "HYBRID"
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
    """One-Direction & Single-Exposure Guard: check any open position or pending order on XAU or BTC."""
    for p in positions:
        sym = str(getattr(p, "symbol", "")).upper()
        if any(tag in sym for tag in ("XAU", "GOLD", "BTC")):
            side = "BUY" if getattr(p, "type", 0) == 0 else "SELL"
            return True, f"Open Position ({side} {sym})"
    for o in orders:
        sym = str(getattr(o, "symbol", "")).upper()
        if any(tag in sym for tag in ("XAU", "GOLD", "BTC")):
            return True, f"Pending Order ({sym})"
    return False, ""


def can_pass_entry_guards(now, sym, broker_sym, side, mid_px, last_order_ts, last_order_side, recent_zones):
    """Shared guard checks for both immediate signal entries and limit-triggered entries."""
    if (now - last_order_ts) < ORDER_COOLDOWN_SEC:
        rem_m = max(1, int((ORDER_COOLDOWN_SEC - (now - last_order_ts) + 59) // 60))
        print(f"[GUARD] Order Cooldown active ({rem_m}m left) — skipping {side} {broker_sym}")
        return False

    sl_rem = recent_sl_cooldown_left(now)
    if sl_rem > 0:
        rem_m = max(1, (sl_rem + 59) // 60)
        print(f"[GUARD] Post-SL Cooldown active ({rem_m}m left) — skipping {side} {broker_sym}")
        return False

    if last_order_side and side != last_order_side and (now - last_order_ts) < FLIP_COOLDOWN_SEC:
        rem_m = max(1, int((FLIP_COOLDOWN_SEC - (now - last_order_ts) + 59) // 60))
        print(f"[GUARD] Direction Flip ({last_order_side}->{side}) blocked for {rem_m}m")
        return False

    dedupe_dist = get_zone_dedupe_dist(sym)
    active_zones = [z for z in recent_zones if (now - z[0]) < 1800]
    if any(z[1] == sym and z[2] == side and abs(mid_px - z[3]) < dedupe_dist for z in active_zones):
        print(f"[GUARD] Zone Dedupe (<{dedupe_dist} on {sym}) — skipping repeat {side} @ {mid_px}")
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
    print(f"[MT5] Connected | Broker: {acct.company} | Server: {acct.server} | Login: {acct.login} | Balance: {acct.balance} {acct.currency}")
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
        if base == "BTCUSD" and ("BTCUSD" in nm or "BTC" in nm):
            mt5.symbol_select(s.name, True)
            return s.name
    return None


def fetch_chart_analysis(sym):
    """Fetch live 6-AI Fast Deep Chart Analysis synced with Web Dashboard (M15 + H1)."""
    url = f"{CLOUD_URL}/api/analyze_charts_pro"
    payload = json.dumps({
        "symbol": sym,
        "timeframe": PRIMARY_TF,
        "ltf": PRIMARY_TF,
        "htf": HTF_BIAS,
        "tf": PRIMARY_TF,
        "ai_model": "consensus-6",
        "use_ai": True,
        "fast_mode": True,
    }).encode("utf-8")
    req = urllib.request.Request(
        url,
        data=payload,
        headers={"Content-Type": "application/json", "User-Agent": "AKAMAI-MT5-ChartAuto/2.2"},
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=25) as resp:
        data = json.loads(resp.read().decode("utf-8"))
    if not data.get("ok"):
        return None
    return data


def is_immediate_signal(base_sym, order_type, conf):
    """Per-symbol decision for immediate signal entry vs. waiting for limit zone."""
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
    Check if real MT5 live price has reached the Chart Analysis Limit / Entry zone.
    - For BUY: Ask is inside [low, high] (with slight tolerance below low for LIMIT).
    - For SELL: Bid is inside [low, high] (with slight tolerance above high for LIMIT).
    """
    lo = min(float(low), float(high))
    hi = max(float(low), float(high))
    zone_pad = max(0.30, (hi - lo) * 0.35)
    ot = str(order_type or "").upper()
    if side == "BUY":
        if "LIMIT" in ot:
            return (lo - zone_pad) <= ask <= hi
        return lo <= ask <= hi
    if side == "SELL":
        if "LIMIT" in ot:
            return lo <= bid <= (hi + zone_pad)
        return lo <= bid <= hi
    return False


def place_mt5_order(base_sym, broker_sym, side, sl, tp_val, entry_mode="LIMIT"):
    tick = mt5.symbol_info_tick(broker_sym)
    info = mt5.symbol_info(broker_sym)
    if tick is None or info is None:
        print(f"[SKIP] No live MT5 tick for {broker_sym}")
        return False

    lot_size = get_lot_size(base_sym)
    max_spread_pts = get_max_spread_points(base_sym)

    spread_pts = getattr(info, "spread", 0)
    if spread_pts and spread_pts > max_spread_pts:
        print(f"[GUARD] Spread too high for {base_sym} ({spread_pts} pts > {max_spread_pts}) — skipping {side} {broker_sym}")
        return False

    order_type = mt5.ORDER_TYPE_BUY if side == "BUY" else mt5.ORDER_TYPE_SELL
    price = tick.ask if side == "BUY" else tick.bid
    digits = info.digits
    sl_val = round(float(sl), digits) if sl else 0.0
    tp_val = round(float(tp_val), digits) if tp_val else 0.0

    if side == "BUY" and ((sl_val and sl_val >= price) or (tp_val and tp_val <= price)):
        print(f"[GUARD] Invalid BUY levels vs Ask={price}: SL={sl_val}, TP={tp_val}")
        return False
    if side == "SELL" and ((sl_val and sl_val <= price) or (tp_val and tp_val >= price)):
        print(f"[GUARD] Invalid SELL levels vs Bid={price}: SL={sl_val}, TP={tp_val}")
        return False

    if DRY_RUN:
        print(f"[DRY-RUN {entry_mode}] {side} {lot_size} lot {broker_sym} @ {price:.{digits}f} | SL={sl_val} | TP={tp_val}")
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
        print(f"[LIVE {entry_mode}] {side} {lot_size} {broker_sym} @ {res.price} | SL={sl_val} | TP={tp_val} | Ticket #{res.order}")
        return True
    print(f"[ORDER FAILED] retcode={getattr(res, 'retcode', None)} comment={getattr(res, 'comment', '')}")
    return False


def main():
    connect_mt5()
    executed = load_executed()
    pending_limits = {}
    recent_zones = []      # [(ts, base_sym, side, mid_price), ...]
    last_order_ts = 0.0
    last_order_side = ""
    last_scan = 0.0

    mode_summary = ", ".join(f"{s}={get_entry_config(s)[0]}(>={get_entry_config(s)[1]}%)" for s in ALLOWED_SYMBOLS)
    lot_summary = ", ".join(f"{s}={get_lot_size(s)}" for s in ALLOWED_SYMBOLS)
    spread_summary = ", ".join(f"{s}<={get_max_spread_points(s)}pts" for s in ALLOWED_SYMBOLS)
    print(
        f"[PER-SYM-AUTO] Running | TF={PRIMARY_TF}/{HTF_BIAS} | Symbols={ALLOWED_SYMBOLS} | "
        f"DRY_RUN={DRY_RUN} | Modes=({mode_summary}) | Lots=({lot_summary}) | Spreads=({spread_summary})"
    )

    while True:
        try:
            now = time.time()

            positions = mt5.positions_get() or []
            pending_orders = mt5.orders_get() or []
            active_busy, busy_reason = has_active_exposure(positions, pending_orders)
            open_count = len(positions)

            if (now - last_scan) >= CHART_REFRESH_SEC:
                last_scan = now
                if active_busy or open_count >= MAX_OPEN_TRADES:
                    pending_limits.clear()
                    print(f"[HOLD] Active trade on MT5 ({busy_reason}) — pausing new signals until closed.")
                else:
                    for sym in ALLOWED_SYMBOLS:
                        try:
                            ca = fetch_chart_analysis(sym)
                            if not ca:
                                continue
                            side = str(ca.get("side") or "WAIT").upper()
                            if side not in ("BUY", "SELL"):
                                pending_limits.pop(sym, None)
                                print(f"[SCAN {PRIMARY_TF}] {sym}: WAIT (no aligned entry)")
                                continue

                            agree = int(ca.get("agree_count") or 0)
                            conf = float(ca.get("confidence") or 0)
                            if agree > 0 and agree < MIN_AI_AGREE:
                                pending_limits.pop(sym, None)
                                print(f"[SCAN {PRIMARY_TF}] {sym} {side}: Weak AI consensus ({agree}/6 < {MIN_AI_AGREE}/6) — skipped")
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

                            if tp3 is not None and (conf >= 80 or agree >= 5):
                                target_tp = float(tp3)
                                tp_label = "TP3"
                            elif tp2 is not None:
                                target_tp = float(tp2)
                                tp_label = "TP2"
                            else:
                                target_tp = float(tp1)
                                tp_label = "TP1"

                            key = f"{sym}|{PRIMARY_TF}|{side}|{round(float(e_lo), 2)}|{round(float(e_hi), 2)}|{round(float(sl), 2)}"
                            if key in executed:
                                print(f"[DONE] {sym} {side} zone {e_lo}-{e_hi} already executed earlier.")
                                continue

                            bsym = resolve_broker_symbol(sym)
                            if not bsym:
                                print(f"[WARN] MT5 symbol NOT FOUND for {sym}")
                                continue

                            mid_px = (float(e_lo) + float(e_hi)) / 2.0
                            sym_mode, sym_min_conf = get_entry_config(sym)

                            if is_immediate_signal(sym, ot, conf):
                                if can_pass_entry_guards(now, sym, bsym, side, mid_px, last_order_ts, last_order_side, recent_zones):
                                    print(f"[SIGNAL NOW {sym_mode}] {bsym} {side} ({ot}, {agree}/6 AI, conf={conf}%) -> {tp_label}={target_tp}")
                                    if place_mt5_order(sym, bsym, side, float(sl), target_tp, entry_mode="SIGNAL"):
                                        last_order_ts = now
                                        last_order_side = side
                                        recent_zones.append((now, sym, side, mid_px))
                                        executed.add(key)
                                        save_executed(executed)
                                        pending_limits.clear()
                                        active_busy = True
                                        break
                                continue

                            if sym_mode == "SIGNAL":
                                pending_limits.pop(sym, None)
                                print(f"[SKIP SIGNAL] {sym} {side}: conf={conf}% < {sym_min_conf}% required for SIGNAL mode")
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
                                f"[WATCH LIMIT {sym_mode}/{PRIMARY_TF}] {sym} {side} ({ot}, {agree}/6 AI, Lot={get_lot_size(sym)}) "
                                f"Zone: {e_lo}–{e_hi} | SL={sl} | {tp_label}={target_tp} | {px_info}"
                            )
                        except Exception as ex:
                            print(f"[WARN] Chart Analysis error ({sym}): {ex}")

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
                        print(f"[HIT LIMIT] {broker_sym} Bid={tick.bid} Ask={tick.ask} reached {plan['low']}–{plan['high']}")
                        if place_mt5_order(sym, broker_sym, plan["side"], plan["sl"], plan["tp1"], entry_mode="LIMIT"):
                            last_order_ts = now
                            last_order_side = plan["side"]
                            recent_zones.append((now, sym, plan["side"], mid_px))
                            executed.add(plan["key"])
                            save_executed(executed)
                            pending_limits.clear()
                            break
        except KeyboardInterrupt:
            print("\n[PER-SYM-AUTO] Stopped by user.")
            break
        except Exception as exc:
            print(f"[WARN] Loop error: {exc}")
        time.sleep(TICK_CHECK_SEC)


if __name__ == "__main__":
    main()