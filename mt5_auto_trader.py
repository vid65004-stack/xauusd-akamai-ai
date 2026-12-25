"""
AKAMAI AI SIGNAL - Market-Only Auto-Trader (XAUUSD + BTCUSD)
  python auto_trader.py --dump   show the raw signal JSON, no trading
  python auto_trader.py          DRY-RUN (no orders)
  set AKAMAI_LIVE=1              real orders
"""
import json
import math
import os
import re
import sys
import time
import urllib.request
from datetime import datetime

try:
    import MetaTrader5 as mt5
except ImportError:
    mt5 = None

CLOUD_URL = os.getenv("AKAMAI_CLOUD_URL", "https://xauusd-akamai-ai.onrender.com").rstrip("/")
DRY_RUN = os.getenv("AKAMAI_LIVE", "0") != "1"
MAGIC = 20261214
SCAN_SEC = 20
LOOP_SEC = 2
MIN_AI_AGREE = 4
RISK_PCT = 1.0          # max loss per trade, % of equity
DAILY_LOSS_PCT = 3.0    # stop new trades for the day
MIN_RR = 1.0            # reward (final TP) / risk
ORDER_COOLDOWN = 720
FLIP_COOLDOWN = 900
SL_COOLDOWN = 900
SLIPPAGE_PTS = 50

# max_spread and entry_tol are in PRICE units (USD), independent of broker digits
SYMBOLS = {
    "XAUUSD": {"max_lot": 0.05, "max_spread": 0.65, "entry_tol": 1.0,
               "aliases": ["XAUUSD", "XAUUSDc", "XAUUSDm", "XAUUSD.c", "XAUUSD.a", "XAUUSD.pro", "XAUUSD.i", "GOLD", "GOLDc", "GOLDm"]},
    "BTCUSD": {"max_lot": 0.01, "max_spread": 50.0, "entry_tol": 50.0,
               "aliases": ["BTCUSD", "BTCUSDc", "BTCUSDm", "BTCUSD.c", "BTCUSD.m", "BTCUSDT", "BTC"]},
}

STATE_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "auto_trade_state.json")
_last_msg = {}


def log(msg):
    print(f"[{datetime.now():%H:%M:%S}] {msg}", flush=True)


def log_once(key, msg):
    if _last_msg.get(key) != msg:
        _last_msg[key] = msg
        log(msg)


def load_state():
    try:
        with open(STATE_FILE, encoding="utf-8") as f:
            return json.load(f)
    except FileNotFoundError:
        return {"last": {}, "plans": {}}


def save_state(state):
    tmp = STATE_FILE + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(state, f, indent=2)
    os.replace(tmp, STATE_FILE)


def fetch_signal(sym):
    body = json.dumps({"symbol": sym, "timeframe": "M15", "ltf": "M15", "tf": "M15", "htf": "H1",
                       "ai_model": "consensus-6", "use_ai": True, "fast_mode": True,
                       "refresh": True, "force_refresh": True}).encode()
    req = urllib.request.Request(f"{CLOUD_URL}/api/analyze_charts_pro?t={int(time.time())}", data=body,
                                 headers={"Content-Type": "application/json", "User-Agent": f"AKAMAI-MT5-{sym}"})
    with urllib.request.urlopen(req, timeout=60) as r:
        return json.loads(r.read().decode())


def num(v):
    try:
        x = float(v)
        return x if math.isfinite(x) and x > 0 else None
    except (TypeError, ValueError):
        return None


def parse_signal(sym, data):
    """Return a signal dict only when the website gives a complete, strong BUY/SELL."""
    if not data.get("ok"):
        return log_once(sym, f"[{sym}] API not ok")
    side = str(data.get("side") or "WAIT").upper().strip()
    if side not in ("BUY", "SELL"):
        return log_once(sym, f"[{sym}] {side} - no market entry")
    # the API reports agreement only as text, e.g. "6/6 Agree BULLISH"
    word = "BULLISH" if side == "BUY" else "BEARISH"
    found = re.findall(rf"(\d)/6 Agree {word}", json.dumps(data, ensure_ascii=False))
    agree = min(map(int, found)) if found else 0
    if agree < MIN_AI_AGREE:
        return log_once(sym, f"[{sym}] {side} weak ({agree}/6)")
    sl, tp1, tp2 = num(data.get("sl")), num(data.get("tp1")), num(data.get("tp2"))
    entries = [x for x in (num(data.get("entry_low")), num(data.get("entry_high"))) if x]
    if not entries:
        entries = [x for x in (num(data.get("entry")),) if x]
    if not (sl and tp1 and entries):
        return log_once(sym, f"[{sym}] {side} missing entry/SL/TP1 (run --dump)")
    return {"side": side, "sl": sl, "tp1": tp1, "tp": tp2 or tp1,
            "low": min(entries), "high": max(entries)}


def broker_symbol(sym):
    for name in SYMBOLS[sym]["aliases"]:
        if mt5.symbol_info(name) is not None and mt5.symbol_select(name, True):
            return name
    return None


def server_time(names):
    """Broker server epoch (deal history uses it, not UTC). BTC ticks cover weekends."""
    ticks = [mt5.symbol_info_tick(n) for n in names]
    newest = max((t.time for t in ticks if t), default=time.time())
    return int(time.time() + round((newest - time.time()) / 3600) * 3600)


def history_guard(names):
    """Return (ok, reason) from daily loss limit and SL cooldown."""
    now = server_time(names)
    deals = mt5.history_deals_get(now - 7 * 86400, now + 86400)
    acct = mt5.account_info()
    if deals is None or acct is None:
        return False, "cannot read history"
    mine = {d.position_id for d in deals if d.magic == MAGIC}
    closes = [d for d in deals if d.position_id in mine]
    day_start = now - now % 86400
    today = sum(d.profit + d.commission + d.swap + getattr(d, "fee", 0.0)
                for d in closes if d.time >= day_start)
    if today <= -acct.balance * DAILY_LOSS_PCT / 100:
        return False, f"daily loss limit hit ({today:.2f})"
    for d in closes:
        if d.entry == mt5.DEAL_ENTRY_OUT and d.profit < 0 and now - d.time < SL_COOLDOWN:
            return False, "cooldown after loss"
    return True, ""


def floor_step(vol, step):
    return round(math.floor(vol / step + 1e-9) * step, 8)


def send(req, name):
    flags = mt5.symbol_info(name).filling_mode
    modes = ([mt5.ORDER_FILLING_IOC] if flags & 2 else []) + ([mt5.ORDER_FILLING_FOK] if flags & 1 else [])
    modes += [m for m in (mt5.ORDER_FILLING_IOC, mt5.ORDER_FILLING_FOK, mt5.ORDER_FILLING_RETURN) if m not in modes]
    res = None
    for mode in modes:
        res = mt5.order_send(dict(req, type_filling=mode))
        if not res or res.retcode != 10030:
            break
    if res and res.retcode == mt5.TRADE_RETCODE_DONE:
        return res
    log(f"[ORDER FAILED] {getattr(res, 'retcode', None)} {getattr(res, 'comment', mt5.last_error())}")
    return None


def open_trade(sym, name, sig):
    cfg, info, tick = SYMBOLS[sym], mt5.symbol_info(name), mt5.symbol_info_tick(name)
    acct = mt5.account_info()
    if not (info and tick and acct and tick.bid > 0 and tick.ask > 0):
        return False
    buy = sig["side"] == "BUY"
    px = tick.ask if buy else tick.bid
    sl, tp1, tp = sig["sl"], sig["tp1"], sig["tp"]
    if tick.ask - tick.bid > cfg["max_spread"]:
        log_once(sym, f"[{sym}] spread too high")
        return False
    if not sig["low"] - cfg["entry_tol"] <= px <= sig["high"] + cfg["entry_tol"]:
        log_once(sym, f"[{sym}] waiting: price {px} outside entry {sig['low']}-{sig['high']}")
        return False
    if not (sl < px < tp1 <= tp if buy else sl > px > tp1 >= tp):
        log_once(sym, f"[{sym}] invalid SL/TP for {sig['side']} at {px}")
        return False
    if abs(tp - px) / abs(px - sl) < MIN_RR:
        log_once(sym, f"[{sym}] reward/risk too low")
        return False
    order_type = mt5.ORDER_TYPE_BUY if buy else mt5.ORDER_TYPE_SELL
    loss_1lot = mt5.order_calc_profit(order_type, name, 1.0, px, sl)
    if loss_1lot is None or loss_1lot >= 0:
        return False
    lot = floor_step(min(cfg["max_lot"], acct.equity * RISK_PCT / 100 / abs(loss_1lot)), info.volume_step)
    if lot < info.volume_min:
        log_once(sym, f"[{sym}] SL too wide for {RISK_PCT}% risk - skipped")
        return False
    text = f"{sig['side']} {lot} {name} @ {px} SL={sl} TP1={tp1} TP={tp} risk={lot * -loss_1lot:.2f} {acct.currency}"
    if DRY_RUN:
        log(f"[DRY-RUN] {text}")
        return True
    res = send({"action": mt5.TRADE_ACTION_DEAL, "symbol": name, "volume": lot, "type": order_type,
                "price": px, "sl": round(sl, info.digits), "tp": round(tp, info.digits),
                "deviation": SLIPPAGE_PTS, "magic": MAGIC, "comment": f"AKAMAI {sym}"}, name)
    if res:
        log(f"[OPENED] {text} #{res.order}")
    return bool(res)


def manage(positions, state):
    """Website rule: at TP1 take half and move stop to entry."""
    for p in positions:
        plan = state["plans"].get(str(p.identifier))
        tick, info = mt5.symbol_info_tick(p.symbol), mt5.symbol_info(p.symbol)
        if not plan or plan.get("done") or not tick or not info:
            continue
        buy = p.type == mt5.ORDER_TYPE_BUY
        px = tick.bid if buy else tick.ask
        if (px < plan["tp1"]) if buy else (px > plan["tp1"]):
            continue
        half = floor_step(p.volume / 2, info.volume_step)
        if not plan.get("halved") and half >= info.volume_min:
            if not send({"action": mt5.TRADE_ACTION_DEAL, "position": p.ticket, "symbol": p.symbol,
                         "volume": half, "type": mt5.ORDER_TYPE_SELL if buy else mt5.ORDER_TYPE_BUY,
                         "price": px, "deviation": SLIPPAGE_PTS, "magic": MAGIC}, p.symbol):
                continue
            plan["halved"] = True
            save_state(state)
        res = mt5.order_send({"action": mt5.TRADE_ACTION_SLTP, "position": p.ticket, "symbol": p.symbol,
                              "sl": p.price_open, "tp": p.tp})
        if res and res.retcode == mt5.TRADE_RETCODE_DONE:
            plan["done"] = True
            save_state(state)
            log(f"[TP1] {p.symbol}: stop moved to entry")


def main():
    if "--dump" in sys.argv:
        for sym in SYMBOLS:
            print(sym, json.dumps(fetch_signal(sym), indent=2, ensure_ascii=False))
        return
    if mt5 is None or not mt5.initialize(**({"path": os.getenv("MT5_PATH")} if os.getenv("MT5_PATH") else {})):
        raise SystemExit("MT5 not available. Install MetaTrader5 and open a logged-in terminal.")
    acct = mt5.account_info()
    if acct is None:
        raise SystemExit("No MT5 account logged in.")
    names = {s: broker_symbol(s) for s in SYMBOLS}
    names = {s: n for s, n in names.items() if n}
    state = load_state()
    last_scan = 0.0
    log(f"Started | {'DRY-RUN' if DRY_RUN else 'LIVE - REAL ORDERS'} | {acct.server} #{acct.login} "
        f"balance={acct.balance} {acct.currency} | {names}")

    while True:
        try:
            positions = mt5.positions_get()
            if positions is None:
                log_once("mt5", f"[WARN] cannot read positions: {mt5.last_error()}")
                mt5.initialize()
                time.sleep(LOOP_SEC)
                continue
            mine = [p for p in positions if p.magic == MAGIC]
            if not DRY_RUN:
                manage(mine, state)
            if time.time() - last_scan >= SCAN_SEC:
                last_scan = time.time()
                for sym, name in names.items():
                    if any(p.symbol == name for p in mine):
                        continue  # one open order per symbol
                    try:
                        sig = parse_signal(sym, fetch_signal(sym))
                        if not sig:
                            continue
                        ok, why = history_guard(names.values())
                        if not ok:
                            log_once("guard", f"[GUARD] {why}")
                            break
                        last = state["last"].get(sym, {})
                        age = time.time() - last.get("ts", 0)
                        key = f"{sig['side']}|{round(sig['sl'], 1)}"
                        if age < ORDER_COOLDOWN or (last and last["side"] != sig["side"] and age < FLIP_COOLDOWN):
                            continue
                        if last.get("key") == key and age < 1800:
                            continue
                        if open_trade(sym, name, sig):
                            state["last"][sym] = {"ts": time.time(), "side": sig["side"], "key": key}
                            opened = [p for p in (mt5.positions_get(symbol=name) or []) if p.magic == MAGIC]
                            for p in opened:
                                state["plans"][str(p.identifier)] = {"tp1": sig["tp1"]}
                            save_state(state)
                    except Exception as ex:
                        log_once(sym, f"[{sym}] {ex}")
        except KeyboardInterrupt:
            log("Stopped.")
            break
        except Exception as ex:
            log(f"[WARN] {ex}")
        time.sleep(LOOP_SEC)


if __name__ == "__main__":
    main()