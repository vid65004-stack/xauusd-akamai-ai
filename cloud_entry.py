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