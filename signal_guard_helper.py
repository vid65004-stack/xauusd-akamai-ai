from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional, Tuple


ICT_TZ = timezone(timedelta(hours=7))


@dataclass
class GuardConfig:
    cooldown_seconds: int = 300          # រង់ចាំ 5 នាទី សម្រាប់ទិសដៅដដែល
    min_price_distance: float = 3.0      # តម្លៃត្រូវឃ្លាតយ៉ាងហោច $3.00
    block_same_candle: bool = True       # មិនឱ្យចេញជាន់ក្នុង candle ដដែល
    enable_htf_filter: bool = True       # ទប់ស្កាត់ SELL ពេល HTF bullish បើគ្មាន bearish CHoCH/BoS


@dataclass
class _SentSignal:
    side: str
    entry: float
    time: datetime
    candle_id: Optional[str]


class SignalGuardManager:
    def __init__(self, config: Optional[GuardConfig] = None) -> None:
        self.cfg = config or GuardConfig()
        self._signals: List[_SentSignal] = []

    @staticmethod
    def _now(dt: Optional[datetime] = None) -> datetime:
        cur = dt or datetime.now(ICT_TZ)
        return cur.astimezone(ICT_TZ) if cur.tzinfo else cur.replace(tzinfo=ICT_TZ)

    def check_signal(
        self,
        side: str,
        entry: float,
        htf: Optional[Dict[str, Any]] = None,
        candle_id: Optional[str] = None,
        dt: Optional[datetime] = None,
    ) -> Tuple[bool, str]:
        now = self._now(dt)
        side = side.strip().upper()
        entry = float(entry)

        # 1. ការពារសញ្ញាជាន់គ្នា (ទិសដៅដដែល)
        for prev in reversed(self._signals):
            if prev.side != side:
                continue
            if self.cfg.block_same_candle and candle_id and prev.candle_id == candle_id:
                return False, f"Same candle {side}"
            diff_sec = (now - prev.time).total_seconds()
            if diff_sec < self.cfg.cooldown_seconds:
                return False, f"Cooldown {int(self.cfg.cooldown_seconds - diff_sec)}s left"
            if abs(entry - prev.entry) < self.cfg.min_price_distance:
                return False, f"Price too close (< ${self.cfg.min_price_distance:.2f})"
            break

        # 2. ទប់ស្កាត់ SELL ពេល HTF កំពុងឡើងខ្លាំង (bullish)
        if self.cfg.enable_htf_filter and isinstance(htf, dict):
            trend = str(htf.get("trend", "")).lower()
            if side == "SELL" and (trend == "bullish" or htf.get("strong_bullish")):
                if not htf.get("bearish_choch_or_bos", False):
                    return False, "HTF bullish -> block SELL (no bearish CHoCH/BoS)"
            if side == "BUY" and (trend == "bearish" or htf.get("strong_bearish")):
                if not htf.get("bullish_choch_or_bos", False):
                    return False, "HTF bearish -> block BUY (no bullish CHoCH/BoS)"

        self._signals.append(_SentSignal(side, entry, now, candle_id))
        return True, "ALLOWED"


GUARD = SignalGuardManager()


def filter_signal(
    signal: Dict[str, Any],
    htf: Optional[Dict[str, Any]] = None,
    candle_id: Optional[str] = None,
) -> Dict[str, Any]:
    out = dict(signal)
    side = str(out.get("side") or out.get("direction") or "").upper()
    if side not in ("BUY", "SELL"):
        out["allowed"] = True
        return out

    entry = float(out.get("entry") if out.get("entry") is not None else out.get("price", 0.0))
    ok, reason = GUARD.check_signal(side=side, entry=entry, htf=htf, candle_id=candle_id)
    out["allowed"] = ok
    out["guard_reason"] = reason
    return out