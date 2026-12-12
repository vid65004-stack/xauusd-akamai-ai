"""
Cloud Entrypoint for Koyeb / Render / Linux Web Hosting ($0 Free Tier),
and Windows MT5-Off Mode (auto-fallback or FORCE_CLOUD_FEED=1).
Injects mt5_cloud_adapter when Windows MetaTrader5 is absent, closed,
or FORCE_CLOUD_FEED=1 is set, boots background scanners once, and exposes `app`.
"""
import os
import sys
import threading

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

_started = False
_start_lock = threading.Lock()


def _boot_background():
    global _started
    with _start_lock:
        if _started:
            return
        _started = True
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
        print(f"[Cloud Entry] Active symbols: {_app_mod.BROKER_SYMBOLS}")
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
        threading.Thread(target=_app_mod.scan_forever, daemon=True).start()


_boot_background()
app = _app_mod.app

if __name__ == "__main__":
    port = int(os.environ.get("PORT", "5000"))
    app.run(host="0.0.0.0", port=port, debug=False, threaded=True)