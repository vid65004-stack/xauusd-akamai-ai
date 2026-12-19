import json
from datetime import datetime, timezone
from pathlib import Path

LOG_PATH = Path(__file__).resolve().parent / "logs" / "aplus_signal_log.jsonl"


def log_aplus_signal(signal_payload: dict, smt_eval: dict, pattern_eval: dict | None = None) -> dict | None:
    grade = smt_eval.get("grade")
    if grade != "A+":
        return None
    LOG_PATH.parent.mkdir(parents=True, exist_ok=True)
    record = {
        "ts_utc": datetime.now(timezone.utc).isoformat(),
        "symbol": signal_payload.get("symbol", "XAUUSD"),
        "timeframe": signal_payload.get("timeframe", "M15"),
        "side": signal_payload.get("side"),
        "grade": grade,
        "score": (pattern_eval or smt_eval).get("score"),
        "sweep_hit": smt_eval.get("sweep_hit"),
        "smt_aligned": smt_eval.get("smt_aligned"),
        "pattern": (pattern_eval or {}).get("pattern"),
        "outcome": "PENDING",
    }
    with LOG_PATH.open("a", encoding="utf-8") as f:
        f.write(json.dumps(record, ensure_ascii=False) + "\n")
    return record


def aplus_win_rate_summary() -> dict:
    if not LOG_PATH.exists():
        return {"total_aplus": 0, "closed": 0, "wins": 0, "losses": 0, "win_rate_pct": 0.0}
    rows = [json.loads(line) for line in LOG_PATH.read_text(encoding="utf-8").splitlines() if line.strip()]
    closed = [r for r in rows if r.get("outcome") in ("WIN", "LOSS")]
    wins = sum(1 for r in closed if r.get("outcome") == "WIN")
    losses = sum(1 for r in closed if r.get("outcome") == "LOSS")
    rate = (wins / len(closed) * 100.0) if closed else 0.0
    return {
        "total_aplus": len(rows),
        "closed": len(closed),
        "wins": wins,
        "losses": losses,
        "win_rate_pct": round(rate, 2),
    }
