"""
Cloud Entrypoint for Koyeb / Render / Linux Web Hosting ($0 Free Tier),
and Windows MT5-Off Mode (auto-fallback or FORCE_CLOUD_FEED=1).
Injects mt5_cloud_adapter when Windows MetaTrader5 is absent, closed,
or FORCE_CLOUD_FEED=1 is set, boots background scanners once, and exposes `app`.
"""
import os
import sys
import socket
import threading

socket.setdefaulttimeout(6.0)

# Auto-load local .env file if present (never pushed to GitHub via .gitignore)
_env_path = os.path.join(os.path.dirname(os.path.abspath(__file__)), ".env")
if os.path.isfile(_env_path):
    try:
        with open(_env_path, "r", encoding="utf-8") as _ef:
            for _line in _ef:
                _s = _line.strip()
                if not _s or _s.startswith("#") or "=" not in _s:
                    continue
                _k, _v = _s.split("=", 1)
                _k = _k.strip()
                _v = _v.strip().strip('"').strip("'")
                if _k and _k not in os.environ:
                    os.environ[_k] = _v
    except Exception:
        pass


# Restore persisted state from Private GitHub Gist before importing app/journals
try:
    from cloud_state_sync_pro import restore_state_from_cloud
    restore_state_from_cloud()
except Exception as _csre:
    print(f"[Cloud Entry] cloud_state_sync_pro restore skipped: {_csre}")

_force_cloud = (
    os.environ.get("FORCE_CLOUD_FEED", "").strip().lower() in ("1", "true", "yes")
    or "--cloud" in sys.argv
)

if _force_cloud:
    import mt5_cloud_adapter
    sys.modules["MetaTrader5"] = mt5_cloud_adapter
    print("[Cloud Entry] FORCE_CLOUD_FEED active -> using Binance + Yahoo Finance (MT5 off).")
else:
    try:
        import MetaTrader5 as _mt5  # noqa: F401
        if hasattr(_mt5, "initialize") and not _mt5.initialize():
            import mt5_cloud_adapter
            sys.modules["MetaTrader5"] = mt5_cloud_adapter
            print("[Cloud Entry] MT5 terminal closed -> auto-switched to Binance + Yahoo Finance.")
    except Exception:
        import mt5_cloud_adapter
        sys.modules["MetaTrader5"] = mt5_cloud_adapter
        print("[Cloud Entry] MetaTrader5 absent -> using Binance + Yahoo Finance.")

# Bridge OPENROUTER_API_KEY -> AI_API_KEY before importing app so chat_pro & ask_ai_with_context work
if not os.environ.get("AI_API_KEY") and os.environ.get("OPENROUTER_API_KEY"):
    os.environ["AI_API_KEY"] = os.environ["OPENROUTER_API_KEY"].strip()

import app as _app_mod

# Ensure news_signal_pro's legacy suppression hook can find send_telegram_text
if "__main__" not in sys.modules or not hasattr(sys.modules["__main__"], "send_telegram_text"):
    sys.modules["__main__"] = _app_mod

_started_pid = None
_start_lock = threading.Lock()
_diag_info = {"boot_pid": None, "scan_started": False, "warmer_started": False, "scan_stage": "init", "warmer_rounds": 0, "scan_rounds": 0, "scan_errors": []}


def _register_all_12_symbols():
    from signal_engine import Settings
    import MetaTrader5 as _mt5_now
    all_cfgs = {
        "XAUUSD": Settings(),
        "XAGUSD": Settings(min_sl_dist=0.35, min_atr=0.01, max_atr=2.0, news_max_atr=4.0),
        "USOIL": Settings(min_sl_dist=0.50, min_atr=0.02, max_atr=3.0, news_max_atr=6.0),
        "NASDAQ": Settings(min_sl_dist=35.0, min_atr=1.0, max_atr=180.0, news_max_atr=350.0),
        "EURUSD": Settings(min_sl_dist=0.0020, min_atr=0.00005, max_atr=0.01, news_max_atr=0.02),
        "GBPUSD": Settings(min_sl_dist=0.0020, min_atr=0.00005, max_atr=0.01, news_max_atr=0.02),
        "USDJPY": Settings(min_sl_dist=0.25, min_atr=0.005, max_atr=1.5, news_max_atr=3.0),
        "BTC": Settings(min_sl_dist=250.0, min_atr=5.0, max_atr=1500.0, news_max_atr=3000.0),
        "ETH": Settings(min_sl_dist=15.0, min_atr=0.4, max_atr=120.0, news_max_atr=240.0),
        "SOL": Settings(min_sl_dist=1.20, min_atr=0.03, max_atr=12.0, news_max_atr=24.0),
        "BNB": Settings(min_sl_dist=3.50, min_atr=0.10, max_atr=30.0, news_max_atr=60.0),
        "XRP": Settings(min_sl_dist=0.015, min_atr=0.0003, max_atr=0.15, news_max_atr=0.30),
    }
    aliases = {
        "XAGUSD": ["*XAG*", "*SILVER*"],
        "USOIL": ["*USOIL*", "*WTI*", "*CL*"],
        "NASDAQ": ["*NAS100*", "*USTEC*", "*NQ*", "*NASDAQ*"],
        "EURUSD": ["*EURUSD*"],
        "GBPUSD": ["*GBPUSD*"],
        "USDJPY": ["*USDJPY*"],
        "BTC": ["*BTCUSD*", "*BTC*"],
        "ETH": ["*ETHUSD*", "*ETH*"],
        "SOL": ["*SOLUSD*", "*SOL*"],
        "BNB": ["*BNBUSD*", "*BNB*"],
        "XRP": ["*XRPUSD*", "*XRP*"],
    }
    is_cloud = getattr(_mt5_now, "__name__", "") == "mt5_cloud_adapter"
    for skey, cfg in all_cfgs.items():
        if skey not in _app_mod.SYMBOL_CFGS:
            _app_mod.SYMBOL_CFGS[skey] = cfg
        with _app_mod.lock:
            if skey not in _app_mod.state["symbols"]:
                _app_mod.state["symbols"][skey] = _app_mod.empty_sym_state()
        if skey in _app_mod.BROKER_SYMBOLS:
            continue
        if is_cloud:
            _app_mod.BROKER_SYMBOLS[skey] = skey
        else:
            for pat in aliases.get(skey, [f"*{skey}*"]):
                try:
                    cands = [s.name for s in (_mt5_now.symbols_get(pat) or [])]
                    cands.sort(key=len)
                    picked = None
                    for cname in cands:
                        if _mt5_now.symbol_select(cname, True):
                            picked = cname
                            break
                    if picked:
                        _app_mod.BROKER_SYMBOLS[skey] = picked
                        break
                except Exception:
                    pass


def _boot_background():
    global _started_pid
    cur_pid = os.getpid()
    with _start_lock:
        if _started_pid == cur_pid:
            return
        _started_pid = cur_pid
        _diag_info["boot_pid"] = cur_pid
        try:
            _app_mod.load_news_cache()
        except Exception:
            pass
        try:
            _app_mod.load_track_record()
        except Exception:
            pass
        try:
            if not _app_mod.BROKER_SYMBOLS:
                _found = _app_mod.find_broker_symbols()
                if _found:
                    _app_mod.BROKER_SYMBOLS.update(_found)
        except Exception as _e:
            print(f"[Cloud Entry] find_broker_symbols warning: {_e}")
        if "XAUUSD" not in _app_mod.BROKER_SYMBOLS:
            _app_mod.BROKER_SYMBOLS["XAUUSD"] = "XAUUSD"
        try:
            _register_all_12_symbols()
        except Exception as _re:
            print(f"[Cloud Entry] multi-symbol warning: {_re}")
        print(f"[Cloud Entry] Active symbols ({len(_app_mod.BROKER_SYMBOLS)}): {_app_mod.BROKER_SYMBOLS}")
        try:
            from news_signal_pro import start_news_signal_pro
            start_news_signal_pro(
                _app_mod.state,
                _app_mod.lock,
                _app_mod.send_telegram_text,
                _app_mod.refresh_news_if_needed,
                _app_mod.BROKER_SYMBOLS,
                _app_mod.SYMBOL_CFGS,
            )
        except Exception:
            pass
        try:
            from daily_journal_pro import start_daily_journal_pro
            start_daily_journal_pro(_app_mod.state, _app_mod.lock)
        except Exception:
            pass
        def _news_bg():
            import time as _t
            _t.sleep(5)
            while True:
                try:
                    _app_mod.refresh_news_if_needed()
                except Exception as _ne:
                    _diag_info["scan_errors"].append(f"news:{_ne}")
                _t.sleep(120)

        threading.Thread(target=_news_bg, daemon=True).start()

        # Background M15 Chart Analyzer warmer so Telegram Sync Guard always has fresh consensus
        def _ca_m15_warmer_bg():
            import time as _t
            import json as _json
            import urllib.request as _ureq
            _t.sleep(15)
            while True:
                try:
                    port = os.environ.get("PORT", "5000")
                    url = f"http://127.0.0.1:{port}/api/analyze_charts_pro"
                    payload = _json.dumps({
                        "symbol": "XAUUSD",
                        "timeframe": "M15",
                        "ltf": "M15",
                        "htf": "H1",
                        "tf": "M15",
                        "ai_model": "consensus-6",
                        "use_ai": True,
                        "fast_mode": True,
                    }).encode("utf-8")
                    req = _ureq.Request(
                        url,
                        data=payload,
                        headers={"Content-Type": "application/json", "User-Agent": "AKAMAI-CA-Warmer/1.0"},
                        method="POST",
                    )
                    with _ureq.urlopen(req, timeout=20) as resp:
                        data = _json.loads(resp.read().decode("utf-8"))
                    if isinstance(data, dict) and data.get("ok"):
                        snap = dict(data)
                        snap["_ts"] = _t.time()
                        _app_mod.state["chart_analysis_m15"] = snap
                        _diag_info["warmer_started"] = True
                        _diag_info["warmer_rounds"] += 1
                except Exception:
                    pass
                _t.sleep(120)

        threading.Thread(target=_ca_m15_warmer_bg, daemon=True).start()

        def _safe_scan_forever():
            import time as _t
            _diag_info["scan_started"] = True
            _crypto_first = ("BTC", "ETH", "SOL", "BNB", "XRP")
            while True:
                items = list(_app_mod.BROKER_SYMBOLS.items())
                items.sort(key=lambda kv: (0 if kv[0] in _crypto_first else 1))
                for sk, bsym in items:
                    _diag_info["scan_stage"] = f"scan:{sk}"
                    try:
                        _app_mod.scan_symbol(sk, bsym, _app_mod.SYMBOL_CFGS[sk])
                        _diag_info["scan_rounds"] += 1
                    except Exception as _exc:
                        with _app_mod.lock:
                            _app_mod.state["symbols"][sk]["error"] = str(_exc)
                    _diag_info["scan_stage"] = f"done:{sk}"
                    _t.sleep(0.3)
                _diag_info["scan_stage"] = "sleep"
                _t.sleep(8)

        threading.Thread(target=_safe_scan_forever, daemon=True).start()

_boot_background()
app = _app_mod.app

# Ensure ONLY 1 News Signal is sent to Telegram even when 2+ news events share the same time
def _install_single_news_signal_guard():
    import time as _t
    _nlock = threading.Lock()
    _sent_windows = {}  # stage -> last_sent_ts

    def _stage_of(txt: str) -> str:
        low = (txt or "").lower()
        if "confirmed" in low or "cancelled" in low or "result" in low:
            return "release"
        return "pre"

    def _allow_news_stage(stage: str) -> bool:
        now = _t.time()
        with _nlock:
            last = _sent_windows.get(stage, 0.0)
            if now - last < 300.0:
                return False
            _sent_windows[stage] = now
            return True

    _orig_notify = getattr(_app_mod, "notify_news_event_async", None)
    if callable(_orig_notify) and not getattr(_orig_notify, "_single_news_guarded", False):
        def _guarded_notify(title, lean_side, status_text, extra=""):
            st = _stage_of(f"{status_text} {extra}")
            if not _allow_news_stage(st):
                return
            return _orig_notify(title, lean_side, status_text, extra)
        _guarded_notify._single_news_guarded = True
        _app_mod.notify_news_event_async = _guarded_notify

    _orig_tg = getattr(_app_mod, "send_telegram_text", None)
    if callable(_orig_tg) and not getattr(_orig_tg, "_single_news_guarded", False):
        def _guarded_tg(text, *args, **kwargs):
            if "NEWS SIGNAL" in (text or "").upper():
                st = _stage_of(text)
                if not _allow_news_stage(st):
                    return True, None
            return _orig_tg(text, *args, **kwargs)
        _guarded_tg._single_news_guarded = True
        _app_mod.send_telegram_text = _guarded_tg

try:
    _install_single_news_signal_guard()
except Exception as _snge:
    print(f"[Cloud Entry] single news signal guard skipped: {_snge}")

# Pause normal 12-chart BUY/SELL signals during High-Impact News (±15m) so News Signal takes priority
def _install_news_window_normal_pause(pre_sec: int = 900, post_sec: int = 900):
    import time as _t
    _orig_eval = getattr(_app_mod, "evaluate", None)
    if not callable(_orig_eval) or getattr(_orig_eval, "_news_pause_wrapped", False):
        return

    def _active_news_title(now_ts: float):
        try:
            with _app_mod.lock:
                events = list(_app_mod.state.get("news") or [])
            for ev in events:
                ev_ts = float(ev.get("ts") or 0)
                if ev_ts:
                    delta = ev_ts - now_ts  # >0 before news, <0 after news
                    if -post_sec <= delta <= pre_sec:
                        return ev.get("title") or "High-Impact USD News"
        except Exception:
            pass
        return None

    def _guarded_evaluate(*args, **kwargs):
        res = _orig_eval(*args, **kwargs)
        if isinstance(res, dict) and res.get("signal") in ("BUY", "SELL"):
            ev_title = _active_news_title(_t.time())
            if ev_title:
                res["signal"] = "WAIT"
                res["reason"] = f"Paused during News window ({ev_title} ±15m)"
        return res

    _guarded_evaluate._news_pause_wrapped = True
    _app_mod.evaluate = _guarded_evaluate

try:
    _install_news_window_normal_pause()
except Exception as _npwe:
    print(f"[Cloud Entry] news window normal pause skipped: {_npwe}")

# Anti-SL-Streak & Rapid-Fire Signal Guard (12m cooldown between signals, 15m after SL, $4 zone dedupe)
def _install_anti_sl_streak_guard(cooldown_sec: int = 720, sl_cooldown_sec: int = 900, zone_dedupe_pts: float = 4.0):
    import time as _t
    if getattr(_app_mod, "_anti_sl_streak_installed", False):
        return

    def _check_anti_streak(sym_key: str, side: str, entry_px=None, now_ts: float = None):
        now_v = float(now_ts if now_ts is not None else _t.time())
        try:
            # Never block on _app_mod.lock (non-reentrant threading.Lock): build_chart_analyzer is called inside `with lock:` in app.py!
            got_lock = _app_mod.lock.acquire(blocking=False)
            try:
                hist = list(_app_mod.state.get("history") or [])[:40]
                closed = list(_app_mod.state.get("closed_trades") or [])[-30:]
            finally:
                if got_lock:
                    _app_mod.lock.release()
        except Exception:
            return True, None

        for h in hist:
            if not isinstance(h, dict) or (h.get("symbol") or "XAUUSD") != sym_key:
                continue
            h_ts = float(h.get("generated_ts") or h.get("opened_ts") or 0)
            if h_ts > 0 and 0 <= (now_v - h_ts) < cooldown_sec:
                rem_m = max(1, int((cooldown_sec - (now_v - h_ts) + 59) // 60))
                return False, f"Anti-SL-Streak Cooldown ({rem_m}m left before next signal)"
            if entry_px is not None and h.get("signal") == side and h_ts > 0 and 0 <= (now_v - h_ts) < 1800:
                h_ent = h.get("entry")
                if h_ent is not None and sym_key == "XAUUSD" and abs(float(entry_px) - float(h_ent)) < zone_dedupe_pts:
                    return False, f"Zone Dedupe: {side} within ${zone_dedupe_pts:.0f} of recent signal"

        for tr in reversed(closed):
            if not isinstance(tr, dict) or (tr.get("symbol") or "XAUUSD") != sym_key:
                continue
            tr_side = str(tr.get("signal") or tr.get("side") or "").upper()
            if tr_side != side:
                continue
            outcome = str(tr.get("outcome") or "").upper()
            is_sl = ("SL" in outcome) or (tr.get("win") is False and "TP" not in outcome)
            if not is_sl:
                continue
            c_ts = float(tr.get("closed_ts") or tr.get("opened_ts") or 0)
            if c_ts > 0 and 0 <= (now_v - c_ts) < sl_cooldown_sec:
                rem_m = max(1, int((sl_cooldown_sec - (now_v - c_ts) + 59) // 60))
                return False, f"Post-SL Guard: paused {rem_m}m after recent {side} SL"
        return True, None

    _prev_eval = getattr(_app_mod, "evaluate", None)
    if callable(_prev_eval) and not getattr(_prev_eval, "_anti_streak_wrapped", False):
        def _streak_guarded_eval(*args, **kwargs):
            res = _prev_eval(*args, **kwargs)
            if isinstance(res, dict) and res.get("signal") in ("BUY", "SELL"):
                m1_arg = args[0] if len(args) > 0 else kwargs.get("m1")
                s_arg = args[2] if len(args) > 2 else kwargs.get("s")
                sym_k = "BTCUSD" if (s_arg is not None and getattr(s_arg, "min_sl_dist", 12) >= 30) else "XAUUSD"
                ent_px = None
                try:
                    if isinstance(m1_arg, dict) and m1_arg.get("close"):
                        ent_px = float(m1_arg["close"][-1])
                except Exception:
                    ent_px = None
                ok, reason = _check_anti_streak(sym_k, res["signal"], ent_px)
                if not ok:
                    res["signal"] = "WAIT"
                    res["reason"] = reason
            return res
        _streak_guarded_eval._anti_streak_wrapped = True
        _app_mod.evaluate = _streak_guarded_eval

    _prev_ca = getattr(_app_mod, "build_chart_analyzer", None)
    if callable(_prev_ca) and not getattr(_prev_ca, "_anti_streak_wrapped", False):
        def _streak_guarded_ca(sym_key, *args, **kwargs):
            ca = _prev_ca(sym_key, *args, **kwargs)
            if isinstance(ca, dict) and ca.get("side") in ("BUY", "SELL"):
                lp = ca.get("limit_price") or ca.get("price")
                now_arg = args[7] if len(args) > 7 else kwargs.get("now_ts")
                ok, reason = _check_anti_streak(sym_key, ca["side"], lp, now_ts=now_arg)
                if not ok:
                    ca = dict(ca)
                    ca["side"] = "WAIT"
                    ca["order_type"] = "COOLDOWN"
                    ca["limit_price"] = None
                    ca["zone_low"] = None
                    ca["zone_high"] = None
                    ca["sl"] = None
                    ca["tp1"] = None
                    ca["tp2"] = None
                    ca["tp3"] = None
                    ca["note"] = reason
            # Cache latest XAUUSD Chart Analyzer result in shared state for Telegram Sync Guard
            if isinstance(ca, dict) and sym_key == "XAUUSD":
                try:
                    snap = dict(ca)
                    snap["_ts"] = _t.time()
                    _app_mod.state["chart_analysis_m15"] = snap
                except Exception:
                    pass
            return ca
        _streak_guarded_ca._anti_streak_wrapped = True
        _app_mod.build_chart_analyzer = _streak_guarded_ca

    _app_mod._anti_sl_streak_installed = True

try:
    _install_anti_sl_streak_guard()
except Exception as _asge:
    print(f"[Cloud Entry] anti-SL-streak guard skipped: {_asge}")




try:
    from ai_pool_pro import install_ai_pool
    install_ai_pool()
except Exception as _ape:
    print(f"[Cloud Entry] ai_pool_pro skipped: {_ape}")

try:
    from ai_security_middleware import init_flask_security
    init_flask_security(app)
except Exception as _sece:
    print(f"[Cloud Entry] ai_security_middleware skipped: {_sece}")
try:
    from cloud_state_sync_pro import start_cloud_state_sync
    start_cloud_state_sync(app)
except Exception as _csse:
    print(f"[Cloud Entry] cloud_state_sync_pro start skipped: {_csse}")



_rate_lock = threading.Lock()
_rate_hits = {}
_HEAVY_AI_PATHS = (
    "/api/consensus-6",
    "/api/chat_pro",
    "/api/chart_analyzer_pro",
    "/api/analyze_charts_pro",
    "/api/chat",
)


def _client_ip():
    from flask import request as _req
    fwd = (_req.headers.get("X-Forwarded-For") or "").split(",")[0].strip()
    return fwd or (_req.remote_addr or "unknown")


@app.before_request
def _ensure_worker_booted():
    import time as _t
    from flask import jsonify as _jsonify, request as _req
    if _started_pid != os.getpid():
        _boot_background()

    path = _req.path or "/"
    if not path.startswith("/api/"):
        return None
    ip = _client_ip()
    if ip in ("127.0.0.1", "::1", "localhost"):
        return None

    is_heavy = path in _HEAVY_AI_PATHS
    limit = 15 if is_heavy else 90
    bucket = (ip, "ai" if is_heavy else "api")
    now = _t.time()
    cutoff = now - 60.0

    with _rate_lock:
        if len(_rate_hits) > 2000:
            stale = [k for k, ts_list in _rate_hits.items() if not ts_list or ts_list[-1] < cutoff]
            for k in stale:
                _rate_hits.pop(k, None)
        hits = [ts for ts in _rate_hits.get(bucket, ()) if ts >= cutoff]
        if len(hits) >= limit:
            _rate_hits[bucket] = hits
            resp = _jsonify({"error": "Too many requests. Please wait a moment."})
            resp.status_code = 429
            return resp
        hits.append(now)
        _rate_hits[bucket] = hits
    return None




@app.after_request
def _gzip_response(response):
    import gzip as _gz
    from flask import request as _req
    try:
        response.headers.setdefault("X-Content-Type-Options", "nosniff")
        response.headers.setdefault("X-Permitted-Cross-Domain-Policies", "none")
        if _req.is_secure or (_req.headers.get("X-Forwarded-Proto") or "").split(",")[0].strip().lower() == "https":
            response.headers.setdefault("Strict-Transport-Security", "max-age=31536000; includeSubDomains")
        response.headers.setdefault("Referrer-Policy", "strict-origin-when-cross-origin")
        response.headers.setdefault("Permissions-Policy", "geolocation=(), microphone=(), camera=()")
        response.headers.setdefault(
            "Content-Security-Policy",
            "frame-ancestors 'self' https://web.telegram.org https://*.telegram.org",
        )
        if (
            response.status_code < 200
            or response.status_code >= 300
            or response.direct_passthrough
            or "gzip" not in (_req.headers.get("Accept-Encoding") or "").lower()
            or "Content-Encoding" in response.headers
        ):
            return response
        mt = (response.mimetype or "").lower()
        if not (mt.startswith("text/") or "json" in mt or "javascript" in mt or "xml" in mt):
            return response
        data = response.get_data()
        if len(data) < 1024:
            return response
        gz_data = _gz.compress(data, compresslevel=5)
        if len(gz_data) < len(data):
            response.set_data(gz_data)
            response.headers["Content-Encoding"] = "gzip"
            response.headers["Content-Length"] = str(len(gz_data))
            response.headers["Vary"] = "Accept-Encoding"
    except Exception:
        pass
    return response


@app.route("/api/cloud_diag")
def _api_cloud_diag():
    from flask import jsonify
    import time as _t
    now = _t.time()
    syms = {}
    with _app_mod.lock:
        for k, v in _app_mod.state.get("symbols", {}).items():
            syms[k] = {
                "last_ok_age": None if v.get("last_ok") is None else round(now - v["last_ok"], 1),
                "error": v.get("error"),
                "price": v.get("price"),
            }
    return jsonify({
        "cur_pid": os.getpid(),
        "diag": _diag_info,
        "broker_symbols": dict(_app_mod.BROKER_SYMBOLS),
        "symbols": syms,
    })



@app.route("/api/test_btc")
def _api_test_btc():
    from flask import jsonify
    import time as _t
    import mt5_cloud_adapter as _m
    t0 = _t.time()
    out = {}
    for name, fn in (
        ("kraken", lambda: _m._fetch_kraken("BTC", "M1", 5)),
        ("coinbase", lambda: _m._fetch_coinbase("BTC", "M1", 5)),
        ("binance", lambda: _m._fetch_binance("BTC", "M1", 5)),
        ("yahoo", lambda: _m._fetch_yahoo("BTC", "M1", 5)),
    ):
        ts = _t.time()
        try:
            r = fn()
            out[name] = {"ok": bool(r), "n": len(r) if r else 0, "c": r[-1]["close"] if r else None, "s": round(_t.time() - ts, 2)}
        except Exception as e:
            out[name] = {"ok": False, "err": repr(e), "s": round(_t.time() - ts, 2)}
    out["total_s"] = round(_t.time() - t0, 2)
    return jsonify(out)




_FAVICON_B64 = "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"


try:
    from voice_alerts_pro import create_voice_blueprint
    app.register_blueprint(create_voice_blueprint(_app_mod.state, _app_mod.lock))
except Exception as _ve:
    print(f"[Cloud Entry] voice_alerts_pro skipped: {_ve}")

try:
    from weekly_summary_pro import create_weekly_summary_blueprint
    app.register_blueprint(create_weekly_summary_blueprint(os.path.dirname(os.path.abspath(__file__))))
except Exception as _wse:
    print(f"[Cloud Entry] weekly_summary_pro skipped: {_wse}")

try:
    from bakong_pay_pro import create_bakong_pay_blueprint
    app.register_blueprint(create_bakong_pay_blueprint())
except Exception as _bpe:
    print(f"[Cloud Entry] bakong_pay_pro skipped: {_bpe}")

try:
    from pro_suite_pro import create_pro_suite_blueprint
    app.register_blueprint(create_pro_suite_blueprint())
except Exception as _pse:
    print(f"[Cloud Entry] pro_suite_pro skipped: {_pse}")

try:
    from mtf_forecast_pro import create_mtf_forecast_blueprint
    app.register_blueprint(create_mtf_forecast_blueprint())
except Exception as _mfe:
    print(f"[Cloud Entry] mtf_forecast_pro skipped: {_mfe}")

try:
    from pattern_scanner_pro import create_pattern_scanner_blueprint
    app.register_blueprint(create_pattern_scanner_blueprint())
except Exception as _psce:
    print(f"[Cloud Entry] pattern_scanner_pro skipped: {_psce}")

try:
    from cloud_crypto_trader_pro import create_cloud_crypto_trader_blueprint
    app.register_blueprint(create_cloud_crypto_trader_blueprint(app))
except Exception as _ccte:
    print(f"[Cloud Entry] cloud_crypto_trader_pro skipped: {_ccte}")

try:
    from order_flow_pro import create_order_flow_blueprint
    app.register_blueprint(create_order_flow_blueprint(app))
except Exception as _ofe:
    print(f"[Cloud Entry] order_flow_pro skipped: {_ofe}")


@app.route("/favicon.png")
@app.route("/favicon.ico")
def _serve_favicon():
    import base64
    from flask import Response
    raw = base64.b64decode(_FAVICON_B64)
    return Response(raw, mimetype="image/png", headers={"Cache-Control": "public, max-age=86400"})


@app.route("/robots.txt")
def _robots_txt():
    from flask import Response, request
    base = request.url_root.rstrip("/")
    body = f"User-agent: *\nAllow: /\nSitemap: {base}/sitemap.xml\n"
    return Response(body, mimetype="text/plain")


@app.route("/sitemap.xml")
def _sitemap_xml():
    from flask import Response, request
    base = request.url_root.rstrip("/")
    xml = (
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        '<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">\n'
        f'  <url><loc>{base}/</loc><changefreq>hourly</changefreq><priority>1.0</priority></url>\n'
        '</urlset>\n'
    )
    return Response(xml, mimetype="application/xml")


if __name__ == "__main__":
    port = int(os.environ.get("PORT", "5000"))
    app.run(host="0.0.0.0", port=port, debug=False, threaded=True)