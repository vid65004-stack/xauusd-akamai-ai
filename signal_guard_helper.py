from dataclasses import dataclass
from typing import Dict, List, Optional


@dataclass
class SignalAuditResult:
    side: str
    spot: float
    entry_mid: float
    pullback_delta: float
    risk_usd: float
    reward_tp1_usd: float
    rr_tp1: float
    rr_tp2: float
    quality_grade: str
    atr_recommended_sl: Optional[float]
    warnings: List[str]
    clean_summary: str


def calculate_xauusd_lot_size(
    balance: float,
    risk_percent: float,
    entry_price: float,
    stop_loss: float,
    min_lot: float = 0.01,
    lot_step: float = 0.01,
) -> Dict:
    """
    Calculates XAUUSD position size based on account balance, risk %, and SL distance in USD.
    Assumes standard contract size (~$100 per $1.00 move per 1.00 lot).
    """
    sl_distance_usd = round(abs(entry_price - stop_loss), 2)
    risk_amount_usd = round(balance * (risk_percent / 100.0), 2)

    if sl_distance_usd <= 0 or risk_amount_usd <= 0:
        return {
            "balance": balance,
            "risk_percent": risk_percent,
            "risk_amount_usd": risk_amount_usd,
            "sl_distance_usd": sl_distance_usd,
            "raw_lot": 0.0,
            "recommended_lot": 0.0,
            "actual_risk_usd": 0.0,
            "within_risk_budget": False,
            "note": "Invalid SL distance or risk amount.",
        }

    raw_lot = risk_amount_usd / (sl_distance_usd * 100.0)
    steps = int(raw_lot / lot_step)
    recommended_lot = round(max(min_lot if raw_lot >= min_lot else 0.0, steps * lot_step), 2)
    actual_risk_usd = round(recommended_lot * sl_distance_usd * 100.0, 2)

    return {
        "balance": balance,
        "risk_percent": risk_percent,
        "risk_amount_usd": risk_amount_usd,
        "sl_distance_usd": sl_distance_usd,
        "raw_lot": round(raw_lot, 4),
        "recommended_lot": recommended_lot,
        "actual_risk_usd": actual_risk_usd,
        "within_risk_budget": actual_risk_usd <= risk_amount_usd,
    }


def evaluate_signal_setup(
    side: str,
    spot: float,
    entry_low: float,
    entry_high: float,
    stop_loss: float,
    tp1: float,
    tp2: Optional[float] = None,
    atr14: Optional[float] = None,
    adx: Optional[float] = None,
    volume_ratio: Optional[float] = None,
    agree_count: int = 6,
    total_ai: int = 6,
    win_rate_side: Optional[float] = None,
    min_rr: float = 1.2,
    account_balance: Optional[float] = None,
    risk_percent: float = 1.0,
) -> Dict:
    """
    Standalone non-destructive signal quality & risk-reward guard for XAUUSD setups.
    Includes optional risk-based Lot Size calculation.
    """
    side_clean = side.strip().upper()
    entry_mid = round((entry_low + entry_high) / 2.0, 2)
    warnings: List[str] = []

    if side_clean == "SELL":
        risk_usd = round(stop_loss - entry_mid, 2)
        reward_tp1_usd = round(entry_mid - tp1, 2)
        reward_tp2_usd = round(entry_mid - tp2, 2) if tp2 is not None else 0.0
        pullback_delta = round(entry_mid - spot, 2)
        if spot < entry_low:
            warnings.append(
                f"WAIT PULLBACK: Live spot (${spot:,.2f}) is ${entry_low - spot:,.2f} below SELL zone (${entry_low:,.2f}–${entry_high:,.2f}). Do not market sell."
            )
    else:
        risk_usd = round(entry_mid - stop_loss, 2)
        reward_tp1_usd = round(tp1 - entry_mid, 2)
        reward_tp2_usd = round(tp2 - entry_mid, 2) if tp2 is not None else 0.0
        pullback_delta = round(spot - entry_mid, 2)
        if spot > entry_high:
            warnings.append(
                f"WAIT PULLBACK: Live spot (${spot:,.2f}) is ${spot - entry_high:,.2f} above BUY zone (${entry_low:,.2f}–${entry_high:,.2f}). Do not market buy."
            )

    rr_tp1 = round(reward_tp1_usd / risk_usd, 2) if risk_usd > 0 else 0.0
    rr_tp2 = round(reward_tp2_usd / risk_usd, 2) if (risk_usd > 0 and tp2 is not None) else 0.0

    if risk_usd <= 0:
        warnings.append("INVALID SL: Stop Loss is on the wrong side of Entry Zone.")
    elif rr_tp1 < min_rr:
        warnings.append(
            f"LOW R:R (1:{rr_tp1:.2f} to TP1): Risk ${risk_usd:,.2f} vs Reward ${reward_tp1_usd:,.2f}. Consider partial close at TP1 and holding for TP2 (1:{rr_tp2:.2f})."
        )

    if adx is not None and volume_ratio is not None:
        if adx >= 55 and volume_ratio < 0.5:
            warnings.append(
                f"EXHAUSTION RISK: ADX is extreme ({adx:.0f}) while volume is low ({volume_ratio:.2f}x avg). High chance of Killzone fakeout."
            )

    atr_recommended_sl: Optional[float] = None
    if atr14 is not None and atr14 > 0:
        atr_sl_dist = round(atr14 * 2.0, 2)
        atr_recommended_sl = (
            round(entry_mid + atr_sl_dist, 2)
            if side_clean == "SELL"
            else round(entry_mid - atr_sl_dist, 2)
        )
        if risk_usd > atr14 * 3.5:
            warnings.append(
                f"WIDE SL: Current SL distance (${risk_usd:,.2f}) exceeds 3.5x ATR (${atr14 * 3.5:,.2f})."
            )

    if risk_usd <= 0 or rr_tp1 < 0.75:
        grade = "C (High Risk / Low R:R)"
    elif rr_tp1 < min_rr or len(warnings) >= 2:
        grade = "B (Wait Pullback / Tight R:R)"
    elif agree_count == total_ai and rr_tp1 >= min_rr:
        grade = "A+ (Institutional Sniper)"
    else:
        grade = "A (Aligned Setup)"

    lot_info: Optional[Dict] = None
    lot_text = ""
    if account_balance is not None and account_balance > 0:
        lot_info = calculate_xauusd_lot_size(
            balance=account_balance,
            risk_percent=risk_percent,
            entry_price=entry_mid,
            stop_loss=stop_loss,
        )
        lot_text = f" | Lot ({risk_percent:.1f}%): {lot_info['recommended_lot']:.2f}"

    wr_text = f" | Historical {side_clean} WR: {win_rate_side:.1f}%" if win_rate_side is not None else ""
    clean_summary = (
        f"{total_ai}-AI Consensus: {side_clean} ({agree_count}/{total_ai} Aligned){wr_text} | "
        f"Entry Mid: ${entry_mid:,.2f} | Risk: ${risk_usd:,.2f} | R:R TP1 1:{rr_tp1:.2f}{lot_text} | Grade: {grade}"
    )

    result = SignalAuditResult(
        side=side_clean,
        spot=spot,
        entry_mid=entry_mid,
        pullback_delta=pullback_delta,
        risk_usd=risk_usd,
        reward_tp1_usd=reward_tp1_usd,
        rr_tp1=rr_tp1,
        rr_tp2=rr_tp2,
        quality_grade=grade,
        atr_recommended_sl=atr_recommended_sl,
        warnings=warnings,
        clean_summary=clean_summary,
    )
    payload = result.__dict__
    payload["lot_sizing"] = lot_info
    return payload


if __name__ == "__main__":
    sample = evaluate_signal_setup(
        side="SELL",
        spot=3627.92,
        entry_low=3633.09,
        entry_high=3636.37,
        stop_loss=3651.12,
        tp1=3624.73,
        tp2=3619.73,
        atr14=4.8,
        adx=76,
        volume_ratio=0.43,
        agree_count=6,
        total_ai=6,
        win_rate_side=75.9,
        account_balance=1000.0,
        risk_percent=1.0,
    )
    print(sample["clean_summary"])
    if sample["lot_sizing"]:
        print("Lot Sizing:", sample["lot_sizing"])
    for w in sample["warnings"]:
        print("-", w)