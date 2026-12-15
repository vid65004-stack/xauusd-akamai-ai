"""
Standalone Add-On Filter Module for Chart Analyzer / General Signals ONLY.
Completely isolated from news_signal_pro.py (high-impact news signals).
Evaluates 4 quality layers:
  1. Consensus (multi-model / multi-timeframe vote agreement)
  2. Pullback Limit (prevents chasing overextended price away from entry zone)
  3. Range Retest (verifies retest of broken range high/low in trade direction)
  4. R:R Filter (enforces minimum Risk-to-Reward ratio)
"""


def evaluate_chart_setup(
    side: str,
    entry: float,
    sl: float,
    tp: float,
    current_price: float,
    range_low: float,
    range_high: float,
    votes_for_side: int,
    total_votes: int = 6,
    min_rr: float = 1.5,
    pullback_tolerance: float = 1.5,
    min_score: int = 3,
) -> dict:
    """
    Evaluate a Chart Analyzer setup using Consensus + Pullback Limit + Range Retest + R:R Filter.
    Requires R:R Filter to pass PLUS at least `min_score` out of 4 checks so signals stay high quality
    without becoming overly rare.
    """
    side_u = (side or "").strip().upper()
    if side_u not in ("BUY", "SELL"):
        return {
            "passed": False,
            "score": 0,
            "max_score": 4,
            "rr_ratio": 0.0,
            "checks": {
                "consensus": False,
                "pullback_limit": False,
                "range_retest": False,
                "rr_filter": False,
            },
            "reasons": ["Invalid or WAIT side"],
        }

    reasons = []

    # 1. Consensus check (majority vote agreement)
    required_votes = max(1, (total_votes // 2) + 1)
    consensus_ok = votes_for_side >= required_votes
    if not consensus_ok:
        reasons.append(f"Consensus low ({votes_for_side}/{total_votes})")

    # 2. Risk-to-Reward (R:R) filter (mandatory)
    risk = abs(float(entry) - float(sl))
    reward = abs(float(tp) - float(entry))
    rr_ratio = (reward / risk) if risk > 0 else 0.0
    rr_ok = rr_ratio >= min_rr
    if not rr_ok:
        reasons.append(f"R:R too low ({rr_ratio:.2f} < {min_rr:.2f})")

    # 3. Pullback limit check (price pulled back near entry zone, not overextended)
    dist_to_entry = abs(float(current_price) - float(entry))
    pullback_ok = dist_to_entry <= pullback_tolerance
    if not pullback_ok:
        reasons.append(f"Pullback limit exceeded (dist {dist_to_entry:.2f} > {pullback_tolerance:.2f})")

    # 4. Range retest check (price retesting broken range boundary in trade direction)
    retest_ok = False
    if range_low is not None and range_high is not None and range_high > range_low:
        if side_u == "BUY":
            retest_ok = (
                abs(float(current_price) - float(range_high)) <= pullback_tolerance
                and float(current_price) >= (float(range_high) - pullback_tolerance)
            )
        elif side_u == "SELL":
            retest_ok = (
                abs(float(current_price) - float(range_low)) <= pullback_tolerance
                and float(current_price) <= (float(range_low) + pullback_tolerance)
            )
    if not retest_ok:
        reasons.append("No valid range retest")

    checks = {
        "consensus": consensus_ok,
        "pullback_limit": pullback_ok,
        "range_retest": retest_ok,
        "rr_filter": rr_ok,
    }
    score = sum(1 for v in checks.values() if v)
    passed = rr_ok and (score >= min_score)

    return {
        "passed": passed,
        "score": score,
        "max_score": 4,
        "rr_ratio": round(rr_ratio, 2),
        "checks": checks,
        "reasons": reasons,
    }