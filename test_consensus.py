# test_consensus.py
import json
from dataclasses import dataclass
from typing import List, Dict, Any

# បើអ្នកបានដាក់ AgentVote និង build_consensus ក្នុង signal_engine.py រួចហើយ
# អាចលុប block ខាងក្រោម ហើយប្ដូរមកប្រើ៖
# from signal_engine import AgentVote, build_consensus

@dataclass
class AgentVote:
    role: str          # "Technical" | "Macro" | "Sentiment" | "Risk"
    stance: str        # "BUY" | "SELL" | "HOLD"
    confidence: int    # 0..100
    veto: bool = False
    reason: str = ""

def build_consensus(votes: List[AgentVote], base_setup: Dict[str, Any]) -> Dict[str, Any]:
    weights = {
        "Technical": 0.35,
        "Macro": 0.25,
        "Sentiment": 0.15,
        "Risk": 0.25,
    }

    # 1. Check Risk veto first
    risk_votes = [v for v in votes if v.role == "Risk" and v.veto]
    if risk_votes:
        return {
            "action": "HOLD",
            "consensus_score": 0,
            "conflict": False,
            "approved": False,
            "reasons": [v.reason for v in risk_votes],
            "votes": [v.__dict__ for v in votes],
        }

    # 2. Weighted directional score (-100 to +100)
    score = 0.0
    for v in votes:
        w = weights.get(v.role, 0.2)
        sign = 1 if v.stance == "BUY" else (-1 if v.stance == "SELL" else 0)
        score += sign * (v.confidence / 100.0) * w * 100.0

    # 3. Disagreement penalty
    stances = {v.stance for v in votes if v.stance in ("BUY", "SELL")}
    has_conflict = len(stances) > 1
    if has_conflict:
        score *= 0.75

    action = "HOLD"
    if score >= 35:
        action = "BUY"
    elif score <= -35:
        action = "SELL"

    return {
        "action": action,
        "consensus_score": round(score, 1),
        "conflict": has_conflict,
        "approved": action == base_setup.get("side") and abs(score) >= 45,
        "votes": [v.__dict__ for v in votes],
    }

def run_case(title: str, votes: List[AgentVote], base_setup: Dict[str, Any]):
    result = build_consensus(votes, base_setup)
    print(f"\n=== {title} ===")
    print(f"action: {result['action']} | score: {result['consensus_score']} | conflict: {result['conflict']} | approved: {result['approved']}")
    if "reasons" in result:
        print("veto reasons:", result["reasons"])
    print(json.dumps(result, indent=2, ensure_ascii=False))

if __name__ == "__main__":
    base_buy_setup = {"symbol": "XAUUSD", "side": "BUY", "grade": "A+"}

    # ករណីទី 1: Strong BUY (គ្មាន conflict, Risk OK)
    buy_votes = [
        AgentVote("Technical", "BUY", 85, reason="H1/M15 bullish sweep + SMT bonus"),
        AgentVote("Macro", "BUY", 75, reason="DXY weakening, yields cooling"),
        AgentVote("Sentiment", "BUY", 65, reason="Safe-haven bid supportive"),
        AgentVote("Risk", "BUY", 70, veto=False, reason="Spread normal, ATR controlled"),
    ]
    run_case("CASE 1: STRONG BUY", buy_votes, base_buy_setup)

    # ករណីទី 2: Conflict (Technical BUY ប៉ុន្តែ Macro & Sentiment SELL)
    conflict_votes = [
        AgentVote("Technical", "BUY", 80, reason="M15 liquidity sweep held"),
        AgentVote("Macro", "SELL", 70, reason="US yields spiking upward"),
        AgentVote("Sentiment", "SELL", 60, reason="Headlines risk-on"),
        AgentVote("Risk", "HOLD", 50, veto=False, reason="Elevated intraday volatility"),
    ]
    run_case("CASE 2: CONFLICT (TECHNICAL VS MACRO)", conflict_votes, base_buy_setup)

    # ករណីទី 3: Risk Veto (ទោះ 3 តួផ្សេង BUY ទាំងអស់ ក៏ Risk block)
    veto_votes = [
        AgentVote("Technical", "BUY", 90, reason="Clean A+ sweep + SMT"),
        AgentVote("Macro", "BUY", 80, reason="DXY dropping"),
        AgentVote("Sentiment", "BUY", 75, reason="Strong bullish bias"),
        AgentVote("Risk", "HOLD", 100, veto=True, reason="High-impact news (CPI/NFP) in 10 mins & spread widened"),
    ]
    run_case("CASE 3: RISK VETO", veto_votes, base_buy_setup)