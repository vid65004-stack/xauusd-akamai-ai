import datetime
from typing import Any, Dict, List, Optional


def _to_float(val: Any, default: Optional[float] = None) -> Optional[float]:
    if val is None or isinstance(val, bool):
        return default
    try:
        return float(val)
    except (TypeError, ValueError):
        return default


def _calc_atr_simple(candles: List[Dict[str, Any]], period: int = 14) -> float:
    if not candles or len(candles) < 2:
        return 0.0
    trs: List[float] = []
    for i in range(1, len(candles)):
        h = _to_float(candles[i].get("high"), 0.0) or 0.0
        l = _to_float(candles[i].get("low"), 0.0) or 0.0
        prev_c = _to_float(candles[i - 1].get("close"), l) or l
        tr = max(h - l, abs(h - prev_c), abs(l - prev_c))
        trs.append(tr)
    window = trs[-period:] if len(trs) >= period else trs
    return sum(window) / max(len(window), 1)


def get_ict_killzone_status(now_utc: Optional[datetime.datetime] = None) -> Dict[str, Any]:
    tz_ict = datetime.timezone(datetime.timedelta(hours=7))
    now_ict = (
        now_utc.astimezone(tz_ict)
        if now_utc is not None
        else datetime.datetime.now(tz_ict)
    )
    mins = now_ict.hour * 60 + now_ict.minute
    is_weekend = now_ict.weekday() >= 5
    is_dead_rollover = (4 * 60) <= mins < (6 * 60)
    is_london_kz = (14 * 60) <= mins < (17 * 60)
    is_ny_kz = (19 * 60 + 30) <= mins < (23 * 60)
    in_killzone = (not is_weekend) and (not is_dead_rollover) and (is_london_kz or is_ny_kz)

    session = "WEEKEND" if is_weekend else (
        "DEAD_ROLLOVER" if is_dead_rollover else (
            "LONDON_KZ" if is_london_kz else (
                "NY_KZ" if is_ny_kz else "OFF_KZ"
            )
        )
    )
    return {
        "session": session,
        "in_killzone": in_killzone,
        "is_weekend": is_weekend,
        "is_dead_rollover": is_dead_rollover,
        "now_ict": now_ict.strftime("%Y-%m-%d %H:%M:%S ICT"),
    }


def detect_rbs_sbr_pattern(
    candles: Optional[List[Dict[str, Any]]],
    side_hint: str = "",
    digits: int = 2,
) -> Dict[str, Any]:
    out: Dict[str, Any] = {
        "detected": False,
        "type": "NONE",
        "bias": "NEUTRAL",
        "flip_level": None,
        "retested": False,
        "aligned_with_side": None,
    }
    if not candles or len(candles) < 20:
        return out

    bars = candles[-24:]
    highs = [_to_float(c.get("high"), 0.0) or 0.0 for c in bars]
    lows = [_to_float(c.get("low"), 0.0) or 0.0 for c in bars]
    closes = [_to_float(c.get("close"), 0.0) or 0.0 for c in bars]

    atr = max(_calc_atr_simple(bars, 14), 1e-6)
    tol = max(atr * 0.35, (10 ** (-digits)) * 15)

    prior_sup = min(lows[:-8])
    broke_down = any(closes[i] < prior_sup for i in range(len(bars) - 8, len(bars) - 1))
    if broke_down and abs(highs[-1] - prior_sup) <= tol and closes[-1] < prior_sup:
        out.update({
            "detected": True,
            "type": "SBR_RESISTANCE_FLIP",
            "bias": "BEARISH",
            "flip_level": round(prior_sup, digits),
            "retested": True,
        })

    if not out["detected"]:
        prior_res = max(highs[:-8])
        broke_up = any(closes[i] > prior_res for i in range(len(bars) - 8, len(bars) - 1))
        if broke_up and abs(lows[-1] - prior_res) <= tol and closes[-1] > prior_res:
            out.update({
                "detected": True,
                "type": "RBS_SUPPORT_FLIP",
                "bias": "BULLISH",
                "flip_level": round(prior_res, digits),
                "retested": True,
            })

    side_u = str(side_hint or "").upper()
    if out["detected"] and ("BUY" in side_u or "SELL" in side_u):
        want = "BULLISH" if "BUY" in side_u else "BEARISH"
        out["aligned_with_side"] = (out["bias"] == want)
    return out


def _extract_vol_ratio(payload: Dict[str, Any]) -> Optional[float]:
    for key in ("vol_ratio", "volume_ratio"):
        v = _to_float(payload.get(key))
        if v is not None:
            return v
    notes_txt = " ".join(str(x) for x in (payload.get("notes") or []))
    why_txt = " ".join(str(x) for x in (payload.get("why_lines") or []))
    blob = f"{payload.get('why') or ''} {payload.get('note') or ''} {notes_txt} {why_txt}"
    for tok in blob.replace("|", " ").replace("(", " ").replace(")", " ").split():
        if tok.lower().endswith("x"):
            val = _to_float(tok[:-1])
            if val is not None and 0.0 < val < 50.0:
                return val
    return None


def _has_valid_sl_tp(side_u: str, payload: Dict[str, Any]) -> bool:
    entry = _to_float(payload.get("entry")) or _to_float(payload.get("spot"))
    sl = _to_float(payload.get("sl"))
    tp = _to_float(payload.get("tp1")) or _to_float(payload.get("tp"))
    if entry is None or sl is None or tp is None:
        return False
    if "BUY" in side_u:
        return sl < entry < tp
    if "SELL" in side_u:
        return tp < entry < sl
    return False


def build_signal_2x_quality(
    payload: Dict[str, Any],
    candles: Optional[List[Dict[str, Any]]] = None,
    min_vol_ratio: float = 0.50,
) -> Dict[str, Any]:
    if not isinstance(payload, dict):
        return {
            "score_2x": 0, "max_score_2x": 10, "tier_2x": "WAIT",
            "passed_2x": False, "reasons": [], "blockers": ["INVALID_PAYLOAD"],
        }

    side_u = str(payload.get("side") or payload.get("signal") or "WAIT").upper()
    if "BUY" not in side_u and "SELL" not in side_u:
        return {
            "score_2x": 0, "max_score_2x": 10, "tier_2x": "WAIT",
            "passed_2x": False, "reasons": [], "blockers": ["WAIT_SIDE"],
        }

    isc = payload.get("isc_1_0_summary") if isinstance(payload.get("isc_1_0_summary"), dict) else {}
    mtf = payload.get("mtf_context") if isinstance(payload.get("mtf_context"), dict) else {}
    smc = payload.get("smc_ict") if isinstance(payload.get("smc_ict"), dict) else {}
    poi = payload.get("poi_msnr_context") if isinstance(payload.get("poi_msnr_context"), dict) else {}
    rbs = payload.get("rbs_sbr_context") if isinstance(payload.get("rbs_sbr_context"), dict) else {}
    if not rbs and candles:
        digits = int(_to_float(payload.get("decimals"), 2) or 2)
        rbs = detect_rbs_sbr_pattern(candles, side_hint=side_u, digits=digits)

    kz = get_ict_killzone_status()
    vol_ratio = _extract_vol_ratio(payload)
    notes_txt = " ".join(str(x) for x in (payload.get("notes") or []))

    score = 0
    reasons: List[str] = []
    blockers: List[str] = []

    passed_isc = int(_to_float(isc.get("passed_count"), 0) or 0)
    if passed_isc >= 4:
        score += 2
        reasons.append(f"ISC {passed_isc}/5")
    else:
        blockers.append(f"ISC_{passed_isc}/5")

    aligned = mtf.get("aligned_with_side")
    if aligned is True:
        score += 2
        reasons.append("MTF Aligned")
    elif aligned is False:
        blockers.append("MTF_MISALIGNED")

    smc_score = int(_to_float(smc.get("score"), 0) or 0)
    if smc_score >= 3:
        score += 1
        reasons.append(f"SMC {smc_score}/5")

    if smc.get("liquidity_sweep") is True:
        score += 1
        reasons.append("Sweep")

    if poi.get("aligned_with_side") is True or rbs.get("aligned_with_side") is True:
        score += 1
        reasons.append("MSNR Aligned")

    if vol_ratio is not None and vol_ratio >= min_vol_ratio:
        score += 1
        reasons.append(f"Vol {vol_ratio:.2f}x")
    elif vol_ratio is not None:
        blockers.append(f"LOW_VOL_{vol_ratio:.2f}x")

    if kz["in_killzone"]:
        score += 1
        reasons.append(kz["session"])
    else:
        blockers.append(kz["session"])

    guard_status = str(payload.get("soft_guard_status") or "").upper()
    has_conflict = "Order Flow Conflict" in notes_txt
    if guard_status == "OK" and not has_conflict and _has_valid_sl_tp(side_u, payload):
        score += 1
        reasons.append("Guard+RR OK")
    else:
        if has_conflict:
            blockers.append("ORDER_FLOW_CONFLICT")
        if not _has_valid_sl_tp(side_u, payload):
            blockers.append("SL_TP_DIRECTION")

    if score >= 7 and "MTF_MISALIGNED" not in blockers and "SL_TP_DIRECTION" not in blockers:
        tier = "2X_A_PLUS"
    elif score >= 5:
        tier = "2X_SOLID"
    else:
        tier = "2X_WEAK"

    return {
        "score_2x": score,
        "max_score_2x": 10,
        "tier_2x": tier,
        "passed_2x": tier == "2X_A_PLUS",
        "session": kz["session"],
        "vol_ratio": vol_ratio,
        "reasons": reasons,
        "blockers": blockers,
    }


def apply_signal_2x_quality(
    payload: Dict[str, Any],
    candles: Optional[List[Dict[str, Any]]] = None,
    min_vol_ratio: float = 0.50,
) -> Dict[str, Any]:
    if not isinstance(payload, dict) or not payload.get("ok"):
        return payload
    out = dict(payload)
    side_u = str(out.get("side") or out.get("signal") or "").upper()
    if candles and not out.get("rbs_sbr_context"):
        digits = int(_to_float(out.get("decimals"), 2) or 2)
        out["rbs_sbr_context"] = detect_rbs_sbr_pattern(candles, side_hint=side_u, digits=digits)

    q = build_signal_2x_quality(out, candles=candles, min_vol_ratio=min_vol_ratio)
    out["signal_2x_quality"] = q

    notes = out.get("notes")
    if isinstance(notes, list):
        tag = f"⚡ 2X Quality: {q['score_2x']}/{q['max_score_2x']} ({q['tier_2x']})"
        if tag not in notes:
            out["notes"] = list(notes) + [tag]
    return out

def evaluate_limit_quality(payload: dict) -> dict:
    if not isinstance(payload, dict):
        return {"ok": False, "grade": "SKIP", "reasons": ["INVALID_PAYLOAD"]}

    order_type = str(payload.get("order_type") or "").upper()
    is_limit = "LIMIT" in order_type
    q2x = payload.get("signal_2x_quality") if isinstance(payload.get("signal_2x_quality"), dict) else {}
    mtf = payload.get("mtf_context") if isinstance(payload.get("mtf_context"), dict) else {}
    isc = payload.get("isc_1_0_summary") if isinstance(payload.get("isc_1_0_summary"), dict) else {}
    notes_txt = " ".join(str(x) for x in (payload.get("notes") or []))

    score = int(q2x.get("score_2x") or 0)
    aligned = mtf.get("aligned_with_side") is True
    passed_isc = int(isc.get("passed_count") or 0)
    has_conflict = "Order Flow Conflict" in notes_txt or "LOW_VOL_" in " ".join(q2x.get("blockers") or [])

    if aligned and passed_isc >= 4 and not has_conflict and score >= 7:
        grade = "A_PLUS_LIMIT"
    elif aligned and passed_isc >= 3 and not has_conflict:
        grade = "WATCH_LIMIT"
    else:
        grade = "SKIP_LIMIT"

    return {
        "is_limit": is_limit,
        "grade": grade,
        "aligned_with_side": aligned,
        "isc_passed": passed_isc,
        "score_2x": score,
        "has_conflict": has_conflict,
    }

def get_symbol_limit_policy(symbol: str) -> dict:
    sym = str(symbol or "").upper()
    if "XAU" in sym or "GOLD" in sym:
        return {
            "symbol_group": "GOLD",
            "min_isc_passed": 4,
            "min_score_2x": 7,
            "min_vol_ratio": 0.60,
            "require_mtf_aligned": True,
        }
    if "BTC" in sym:
        return {
            "symbol_group": "CRYPTO",
            "min_isc_passed": 4,
            "min_score_2x": 7,
            "min_vol_ratio": 0.50,
            "require_mtf_aligned": True,
        }
    return {
        "symbol_group": "DEFAULT",
        "min_isc_passed": 4,
        "min_score_2x": 7,
        "min_vol_ratio": 0.50,
        "require_mtf_aligned": True,
    }


def apply_symbol_limit_policy(payload: dict) -> dict:
    if not isinstance(payload, dict) or not payload.get("ok"):
        return payload

    out = dict(payload)
    sym = out.get("symbol") or out.get("pair") or ""
    policy = get_symbol_limit_policy(sym)
    lq = dict(out.get("limit_quality") or {})
    q2x = dict(out.get("signal_2x_quality") or {})
    isc = dict(out.get("isc_1_0_summary") or {})
    mtf = dict(out.get("mtf_context") or {})

    vol_ratio = q2x.get("vol_ratio")
    vol_ok = (vol_ratio is None) or (float(vol_ratio) >= policy["min_vol_ratio"])
    isc_ok = int(isc.get("passed_count") or 0) >= policy["min_isc_passed"]
    score_ok = int(q2x.get("score_2x") or 0) >= policy["min_score_2x"]
    mtf_ok = (not policy["require_mtf_aligned"]) or (mtf.get("aligned_with_side") is True)
    no_conflict = not bool(lq.get("has_conflict"))
    is_limit = bool(lq.get("is_limit")) or ("LIMIT" in str(out.get("order_type") or "").upper())

    eligible = bool(is_limit and vol_ok and isc_ok and score_ok and mtf_ok and no_conflict)
    lq["policy"] = policy
    lq["limit_eligible"] = eligible
    if not eligible:
        reasons = list(lq.get("rejected_reasons") or [])
        for flag, cond in [
            ("GOLD_OR_PAIR_VOL", not vol_ok),
            ("ISC_BELOW_POLICY", not isc_ok),
            ("SCORE_2X_BELOW_POLICY", not score_ok),
            ("MTF_NOT_ALIGNED", not mtf_ok),
        ]:
            if cond and flag not in reasons:
                reasons.append(flag)
        lq["rejected_reasons"] = reasons
        if str(out.get("side") or "").upper() != "WAIT":
            lq["candidate_side"] = out.get("side") or out.get("signal")
            out["side"] = "WAIT"
            out["signal"] = "WAIT"
    out["limit_quality"] = lq
    return out

def filter_good_limit_setup_only(payload: dict) -> dict:
    if not isinstance(payload, dict) or not payload.get("ok"):
        return payload

    out = dict(payload)
    lq = dict(out.get("limit_quality") or {})
    q2x = dict(out.get("signal_2x_quality") or {})
    mtf = dict(out.get("mtf_context") or {})
    isc = dict(out.get("isc_1_0_summary") or {})
    notes_txt = " ".join(str(x) for x in (out.get("notes") or []))

    order_type = str(out.get("order_type") or "").upper()
    is_limit = bool(lq.get("is_limit")) or ("LIMIT" in order_type)
    side = str(out.get("side") or out.get("signal") or lq.get("candidate_side") or "").upper()

    spot = out.get("price") or out.get("spot")
    tp1 = out.get("tp1") or out.get("tp")
    rr_ok = True
    try:
        if spot is not None and tp1 is not None:
            s_val, t_val = float(spot), float(tp1)
            if "BUY" in side and t_val <= s_val:
                rr_ok = False
            if "SELL" in side and t_val >= s_val:
                rr_ok = False
    except (TypeError, ValueError):
        pass

    mtf_ok = mtf.get("aligned_with_side") is True
    isc_ok = int(isc.get("passed_count") or 0) >= 4
    score_ok = int(q2x.get("score_2x") or 0) >= 7
    no_premium_trap = "PREMIUM" not in notes_txt.upper() or "SELL" in side
    no_conflict = ("Order Flow Conflict" not in notes_txt) and (not bool(lq.get("has_conflict")))

    good_limit = bool(is_limit and mtf_ok and isc_ok and score_ok and no_conflict and no_premium_trap and rr_ok)

    reasons = list(lq.get("rejected_reasons") or [])
    for flag, cond in [
        ("NOT_LIMIT_ORDER", not is_limit),
        ("MTF_NOT_ALIGNED", not mtf_ok),
        ("ISC_UNDER_4", not isc_ok),
        ("SCORE_2X_UNDER_7", not score_ok),
        ("CONFLICT_OR_LOW_VOL", not no_conflict),
        ("PREMIUM_BUY_TRAP", not no_premium_trap),
        ("BAD_TP1_VS_SPOT", not rr_ok),
    ]:
        if cond and flag not in reasons:
            reasons.append(flag)

    lq["good_limit_only"] = True
    lq["good_limit_ready"] = good_limit
    lq["limit_eligible"] = good_limit
    lq["rejected_reasons"] = reasons
    out["limit_quality"] = lq

    if not good_limit:
        if str(out.get("side") or "").upper() != "WAIT":
            lq["candidate_side"] = out.get("side") or out.get("signal")
        out["side"] = "WAIT"
        out["signal"] = "WAIT"
        out["setup_status"] = "NO_GOOD_LIMIT"

    return out

MSNR_LIMIT_PATTERNS = ("CLASSIC_A", "CLASSIC_V", "RBS_SBR", "QM", "OCL")


def detect_msnr_limit_patterns(payload: dict, candles=None) -> dict:
    if not isinstance(payload, dict):
        return {"matched": [], "count": 0, "bonus_score": 0, "has_pattern": False}

    blob = " ".join([
        str(payload.get("poi_msnr") or ""),
        str(payload.get("msnr") or ""),
        str(payload.get("pattern") or ""),
        str(payload.get("setup_type") or ""),
        " ".join(str(x) for x in (payload.get("notes") or [])),
        " ".join(str(x) for x in (payload.get("why_lines") or [])),
    ]).upper()

    matched = []
    if "CLASSIC_A" in blob or "CLASSIC A" in blob:
        matched.append("CLASSIC_A")
    if "CLASSIC_V" in blob or "CLASSIC V" in blob:
        matched.append("CLASSIC_V")
    if any(k in blob for k in ("RBS X SBR", "RBS/SBR", "RBS_SBR", "RBS", "SBR")):
        matched.append("RBS_SBR")
    if any(k in blob for k in ("QUASIMODO", "[QM]", " QM", "QM_")):
        matched.append("QM")
    if "OCL" in blob:
        matched.append("OCL")

    # Lightweight structural fallback from OHLC candles if available
    if isinstance(candles, list) and len(candles) >= 8:
        try:
            highs = [float(c.get("high", c.get("h"))) for c in candles[-12:]]
            lows = [float(c.get("low", c.get("l"))) for c in candles[-12:]]
            closes = [float(c.get("close", c.get("c"))) for c in candles[-12:]]
            opens = [float(c.get("open", c.get("o"))) for c in candles[-12:]]

            # Quasimodo (QM) approximation: higher high/lower low sweep then break back
            if max(highs[-4:]) > max(highs[:-4]) and closes[-1] < min(lows[-5:-1]) and "QM" not in matched:
                matched.append("QM")
            if min(lows[-4:]) < min(lows[:-4]) and closes[-1] > max(highs[-5:-1]) and "QM" not in matched:
                matched.append("QM")

            # OCL approximation: last impulse candle body dominates prior range
            last_body = abs(closes[-1] - opens[-1])
            prev_range = max(highs[-4:-1]) - min(lows[-4:-1])
            if prev_range > 0 and last_body >= 0.85 * prev_range and "OCL" not in matched:
                matched.append("OCL")
        except (TypeError, ValueError, KeyError):
            pass

    matched = list(dict.fromkeys(matched))
    count = len(matched)
    bonus = min(3, count * 1)
    return {
        "matched": matched,
        "count": count,
        "bonus_score": bonus,
        "has_pattern": count > 0,
        "allowed_patterns": list(MSNR_LIMIT_PATTERNS),
    }


def apply_msnr_limit_confluence(payload: dict, candles=None) -> dict:
    if not isinstance(payload, dict) or not payload.get("ok"):
        return payload

    out = dict(payload)
    det = detect_msnr_limit_patterns(out, candles=candles)
    out["msnr_limit_confluence"] = det

    q2x = dict(out.get("signal_2x_quality") or {})
    base_score = int(q2x.get("score_2x") or 0)
    q2x["msnr_patterns"] = det["matched"]
    q2x["score_2x_with_msnr"] = base_score + int(det["bonus_score"])
    out["signal_2x_quality"] = q2x

    lq = dict(out.get("limit_quality") or {})
    lq["msnr_matched"] = det["matched"]
    lq["msnr_count"] = det["count"]
    if det["count"] >= 2 and lq.get("grade") == "WATCH_LIMIT" and not lq.get("has_conflict"):
        lq["grade"] = "A_PLUS_LIMIT"
    out["limit_quality"] = lq
    return out
