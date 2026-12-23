"""
Signal engine: Python port of VIDD_XAUUSD_M1_MultiConcept_Scalper_V2_11.mq5.
Signal-only: this module never places orders.

Input lists are CLOSED bars, oldest first, so [-1] is the EA's shift 1
and [-2] is the EA's shift 2.
"""
import math
from dataclasses import dataclass


@dataclass
class Settings:
    # Exits (XAUUSD fixed distances: SL $12 | TP1 $10 | TP2 $15 | TP3 $20)
    sl_atr: float = 2.5
    min_sl_dist: float = 12.00   # SL = 12.00 points on XAUUSD
    tp_atr: float = 2.083333     # TP1 = 10.00 points
    tp2_atr: float = 3.125       # TP2 = 15.00 points
    tp3_atr: float = 4.166667    # TP3 = 20.00 points
    atr_period: int = 14
    min_atr: float = 0.15        # allow all 24h sessions (Asian/London/NY), block dead market
    max_atr: float = 15.00       # M5 normal session ATR cap
    news_max_atr: float = 30.00  # widened M5 ATR cap during High-Impact news releases
    # Quality, Anti-Chase & Volume Filters
    min_body_ratio: float = 0.40      # require >=40% strong candle body (filters Doji/wicks)
    max_candle_atr: float = 2.0       # block giant overextended spike candles (> 2.0x ATR)
    max_ema_dist_atr: float = 1.2     # anti-chase: entry must be within 1.2x ATR of EMA(9)
    volume_period: int = 20           # compare current tick_volume vs prior 20 bars
    min_volume_ratio: float = 1.1     # require tick_volume >= 1.1x 20-bar average
    # Multi-concept engine
    w_pullback: int = 2
    w_breakout: int = 2
    breakout_bars: int = 10
    w_sar: int = 2
    w_rsi: int = 1
    w_htf: int = 1
    w_macd: int = 2
    w_bpr: int = 3               # BPR (Balanced Price Range) scalping weight
    w_ob: int = 3                # SMC Order Block retest weight
    w_sweep: int = 3             # SMC Liquidity Sweep (Stop Hunt) weight
    w_fvg: int = 2               # SMC Fair Value Gap (FVG) retest weight
    bpr_lookback: int = 30       # scan last 30 bars for FVG / BPR / OB
    min_score: int = 6           # strong confluence for clear BUY or SELL spots
    min_concepts: int = 2        # require >=2 independent triggers
    score_edge: int = 3          # clear lead over opposite side
    require_htf_align: bool = True   # trend-following: Uptrend -> BUY only, Downtrend -> SELL only
    cooldown_bars: int = 10      # wait 10 M1 bars (10 minutes) between signals
    rsi_oversold: float = 35.0
    rsi_overbought: float = 65.0
    # Indicators
    ema_fast: int = 9
    ema_slow: int = 21
    rsi_period: int = 14
    sar_step: float = 0.02
    sar_max: float = 0.20
    htf_ema_fast: int = 20
    htf_ema_slow: int = 50
    macd_fast: int = 12
    macd_slow: int = 26
    macd_signal: int = 9
    # M1 Pro Upgrades (Spread-to-ATR Guard, Displacement FVG, Micro-Structure BOS/CHoCH, Multi-Candle Delta)
    max_spread_atr_ratio: float = 0.25   # block M1 entry if spread > 25% of ATR(14)
    displacement_body_ratio: float = 0.60  # strong displacement candle body >= 60%
    w_displacement: int = 2
    w_micro_bos: int = 2
    w_delta_mom: int = 2
    # Money management (position sizing only)
    risk_pct: float = 1.0


# ---------------- indicators ----------------

def ema(v, n):
    k = 2.0 / (n + 1)
    out = [v[0]]
    for x in v[1:]:
        out.append(x * k + out[-1] * (1 - k))
    return out


def rsi(c, n):
    out = [50.0] * len(c)
    ag = al = 0.0
    for i in range(1, len(c)):
        d = c[i] - c[i - 1]
        g, lo = max(d, 0.0), max(-d, 0.0)
        if i <= n:
            ag += g / n
            al += lo / n
            if i < n:
                continue
        else:
            ag = (ag * (n - 1) + g) / n
            al = (al * (n - 1) + lo) / n
        out[i] = 100.0 if al == 0 else 100.0 - 100.0 / (1.0 + ag / al)
    return out


def atr(h, l, c, n):
    tr = [h[0] - l[0]]
    for i in range(1, len(c)):
        tr.append(max(h[i] - l[i], abs(h[i] - c[i - 1]), abs(l[i] - c[i - 1])))
    out = [0.0] * len(tr)
    out[n - 1] = sum(tr[:n]) / n
    for i in range(n, len(tr)):
        out[i] = (out[i - 1] * (n - 1) + tr[i]) / n
    return out


def parabolic_sar(h, l, step, mx):
    sar = [l[0]] * len(h)
    up, af, ep = True, step, h[0]
    for i in range(1, len(h)):
        p2 = max(i - 2, 0)
        if up:
            sar[i] = min(sar[i - 1] + af * (ep - sar[i - 1]), l[i - 1], l[p2])
            if l[i] < sar[i]:
                up, sar[i], ep, af = False, ep, l[i], step
            elif h[i] > ep:
                ep, af = h[i], min(af + step, mx)
        else:
            sar[i] = max(sar[i - 1] + af * (ep - sar[i - 1]), h[i - 1], h[p2])
            if h[i] > sar[i]:
                up, sar[i], ep, af = True, ep, h[i], step
            elif l[i] < ep:
                ep, af = l[i], min(af + step, mx)
    return sar


def macd(c, fast, slow, sig):
    line = [a - b for a, b in zip(ema(c, fast), ema(c, slow))]
    return line, ema(line, sig)


def htf_bias(htf, s):
    """+1 bullish, -1 bearish, 0 neutral (EA concept C5)."""
    c = htf["close"]
    f, sl = ema(c, s.htf_ema_fast)[-1], ema(c, s.htf_ema_slow)[-1]
    if f > sl and c[-1] > f:
        return 1
    if f < sl and c[-1] < f:
        return -1
    return 0


def detect_bpr(h, l, lookback=30):
    """Find newest Bullish BPR (Bearish FVG overlapped by later Bullish FVG) and Bearish BPR."""
    n = len(h)
    start = max(2, n - lookback)
    bull_fvgs = []
    bear_fvgs = []
    for i in range(start, n - 1):
        if l[i] > h[i - 2]:
            bull_fvgs.append((i, h[i - 2], l[i]))
        if h[i] < l[i - 2]:
            bear_fvgs.append((i, h[i], l[i - 2]))

    bull_bpr = None
    for j, b_lo, b_hi in reversed(bull_fvgs):
        for i, r_lo, r_hi in reversed(bear_fvgs):
            if i < j:
                ov_lo, ov_hi = max(b_lo, r_lo), min(b_hi, r_hi)
                if ov_lo < ov_hi:
                    bull_bpr = (ov_lo, ov_hi)
                    break
        if bull_bpr:
            break

    bear_bpr = None
    for j, r_lo, r_hi in reversed(bear_fvgs):
        for i, b_lo, b_hi in reversed(bull_fvgs):
            if i < j:
                ov_lo, ov_hi = max(b_lo, r_lo), min(b_hi, r_hi)
                if ov_lo < ov_hi:
                    bear_bpr = (ov_lo, ov_hi)
                    break
        if bear_bpr:
            break

    return bull_bpr, bear_bpr



def detect_smc(o, h, l, c, lookback=30):
    """Detect SMC Order Blocks, Unfilled FVGs, and Liquidity Sweeps."""
    n = len(c)
    start = max(2, n - lookback)
    bull_ob = bear_ob = None
    bull_fvg = bear_fvg = None

    # Unfilled FVG & Order Block (last opposite candle before impulsive FVG move)
    for i in range(n - 2, start - 1, -1):
        if bull_fvg is None and l[i] > h[i - 2]:
            if i + 1 >= n - 1 or min(l[i + 1:-1] or [l[i]]) > h[i - 2]:
                bull_fvg = (h[i - 2], l[i])
                if o is not None and c[i - 2] < o[i - 2]:
                    bull_ob = (l[i - 2], o[i - 2])
        if bear_fvg is None and h[i] < l[i - 2]:
            if i + 1 >= n - 1 or max(h[i + 1:-1] or [h[i]]) < l[i - 2]:
                bear_fvg = (h[i], l[i - 2])
                if o is not None and c[i - 2] > o[i - 2]:
                    bear_ob = (o[i - 2], h[i - 2])
        if bull_fvg and bear_fvg:
            break

    # Liquidity Sweep (Stop Hunt): wick sweeps 10-bar high/low and closes back inside
    sw_n = min(10, n - 2)
    bull_sweep = bear_sweep = False
    if sw_n >= 3:
        prev_lo = min(l[-(sw_n + 1):-1])
        prev_hi = max(h[-(sw_n + 1):-1])
        bull_sweep = (l[-1] < prev_lo) and (c[-1] > prev_lo)
        bear_sweep = (h[-1] > prev_hi) and (c[-1] < prev_hi)

    return bull_ob, bear_ob, bull_fvg, bear_fvg, bull_sweep, bear_sweep




def detect_ict_choch_combo(o, h, l, c, lookback=30):
    """
    Additive ICT/SMC Combo: Liquidity Sweep -> CHoCH -> FVG/OB Retest.
    Returns (bull_combo, bear_combo, bull_note, bear_note).
    """
    n = len(c)
    if n < 15:
        return False, False, "", ""

    start = max(6, n - lookback)
    bull_combo = bear_combo = False
    bull_note = bear_note = ""

    # --- Bullish: Sweep Low -> Break above recent Swing High (CHoCH) -> Retest FVG/OB ---
    sweep_idx = None
    choch_lvl = None
    for i in range(n - 3, start, -1):
        prior_lo = min(l[max(0, i - 6):i])
        if l[i] < prior_lo and c[i] > prior_lo:
            # Find the local swing high just before/around the sweep to act as CHoCH level
            choch_lvl = max(h[max(0, i - 5):i + 1])
            sweep_idx = i
            break

    if sweep_idx is not None and choch_lvl is not None:
        choch_idx = None
        for j in range(sweep_idx + 1, n - 1):
            if c[j] > choch_lvl:
                choch_idx = j
                break
        if choch_idx is not None:
            # Look for unfilled Bullish FVG or Bullish OB formed between sweep_idx and n-2
            zones = []
            for k in range(max(2, sweep_idx), n - 1):
                if l[k] > h[k - 2]:
                    # Unfilled up to bar n-2
                    if k + 1 >= n - 1 or min(l[k + 1:-1] or [l[k]]) > h[k - 2]:
                        zones.append(("FVG", h[k - 2], l[k]))
                        if o is not None and c[k - 2] < o[k - 2]:
                            zones.append(("OB", l[k - 2], o[k - 2]))
            for z_type, z_lo, z_hi in reversed(zones):
                if l[-1] <= z_hi and c[-1] >= z_lo:
                    bull_combo = True
                    bull_note = f"ICT Sweep+CHoCH+{z_type} (${z_lo:.2f}-${z_hi:.2f})"
                    break

    # --- Bearish: Sweep High -> Break below recent Swing Low (CHoCH) -> Retest FVG/OB ---
    sweep_idx_b = None
    choch_lvl_b = None
    for i in range(n - 3, start, -1):
        prior_hi = max(h[max(0, i - 6):i])
        if h[i] > prior_hi and c[i] < prior_hi:
            choch_lvl_b = min(l[max(0, i - 5):i + 1])
            sweep_idx_b = i
            break

    if sweep_idx_b is not None and choch_lvl_b is not None:
        choch_idx_b = None
        for j in range(sweep_idx_b + 1, n - 1):
            if c[j] < choch_lvl_b:
                choch_idx_b = j
                break
        if choch_idx_b is not None:
            zones_b = []
            for k in range(max(2, sweep_idx_b), n - 1):
                if h[k] < l[k - 2]:
                    if k + 1 >= n - 1 or max(h[k + 1:-1] or [h[k]]) < l[k - 2]:
                        zones_b.append(("FVG", h[k], l[k - 2]))
                        if o is not None and c[k - 2] > o[k - 2]:
                            zones_b.append(("OB", o[k - 2], h[k - 2]))
            for z_type, z_lo, z_hi in reversed(zones_b):
                if h[-1] >= z_lo and c[-1] <= z_hi:
                    bear_combo = True
                    bear_note = f"ICT Sweep+CHoCH+{z_type} (${z_lo:.2f}-${z_hi:.2f})"
                    break

    return bull_combo, bear_combo, bull_note, bear_note

# ---------------- signal ----------------

def evaluate(m1, htf, s, last_signal_ts=None, news_mode=False, m5=None, spread=None):
    h, l, c = m1["high"], m1["low"], m1["close"]
    o = m1.get("open")
    bar_ts = m1.get("time")
    a = atr(h, l, c, s.atr_period)[-1]
    max_a = s.news_max_atr if news_mode else s.max_atr
    bias = htf_bias(htf, s)
    m5_bias = htf_bias(m5, s) if m5 is not None else bias

    # 2. ATR volatility filter
    if not (s.min_atr <= a <= max_a):
        return {
            "signal": "WAIT",
            "atr": a,
            "bull_score": 0,
            "bear_score": 0,
            "bull_triggers": 0,
            "bear_triggers": 0,
            "htf_bias": bias,
            "reason": f"ATR {a:.2f} is outside {s.min_atr:.2f} to {max_a:.2f}.",
        }

    # 2b. Spread-to-ATR Guard (critical for M1 scalping)
    if spread is not None and a > 0:
        try:
            sp_val = float(spread)
            if sp_val > a * s.max_spread_atr_ratio:
                return {
                    "signal": "WAIT",
                    "atr": a,
                    "bull_score": 0,
                    "bear_score": 0,
                    "bull_triggers": 0,
                    "bear_triggers": 0,
                    "htf_bias": bias,
                    "reason": f"Spread too wide for M1 ({sp_val:.2f} > {s.max_spread_atr_ratio:.0%} of ATR {a:.2f}).",
                }
        except (TypeError, ValueError):
            pass

    # 3. Cooldown filter
    if not news_mode and last_signal_ts is not None and bar_ts is not None and s.cooldown_bars > 0:
        elapsed_bars = (bar_ts - last_signal_ts) // 60
        if 0 <= elapsed_bars < s.cooldown_bars:
            rem = s.cooldown_bars - elapsed_bars
            return {
                "signal": "WAIT",
                "atr": a,
                "bull_score": 0,
                "bear_score": 0,
                "bull_triggers": 0,
                "bear_triggers": 0,
                "htf_bias": bias,
                "reason": f"Cooldown active ({rem} M1 bar(s) left before next signal).",
            }

    # 4. Candle body momentum filter (skip Doji / long-wick indecision bars)
    if o is not None and len(o) == len(c):
        rng = h[-1] - l[-1]
        body = abs(c[-1] - o[-1])
        if rng > 0 and (body / rng) < s.min_body_ratio:
            return {
                "signal": "WAIT",
                "atr": a,
                "bull_score": 0,
                "bear_score": 0,
                "bull_triggers": 0,
                "bear_triggers": 0,
                "htf_bias": bias,
                "reason": f"Weak candle body ({body / rng:.0%} < {s.min_body_ratio:.0%}) — Doji/wick filter.",
            }

    # 5. Tick Volume confirmation (require real market participation)
    v = m1.get("volume")
    if v is not None and len(v) > s.volume_period:
        avg_vol = sum(v[-(s.volume_period + 1):-1]) / s.volume_period
        if avg_vol > 0 and v[-1] < avg_vol * s.min_volume_ratio:
            return {
                "signal": "WAIT",
                "atr": a,
                "bull_score": 0,
                "bear_score": 0,
                "bull_triggers": 0,
                "bear_triggers": 0,
                "htf_bias": bias,
                "reason": f"Low tick volume ({v[-1]:.0f} < 20-bar avg {avg_vol:.0f}).",
            }

    sc = {"bull": 0, "bear": 0}
    tg = {"bull": 0, "bear": 0}
    reasons = {"bull": [], "bear": []}
    if bias:                                  # C5 adds its weight directly, as in the EA
        side_k = "bull" if bias == 1 else "bear"
        sc[side_k] += s.w_htf
        reasons[side_k].append("H1+M15 Trend Aligned")

    def vote(side, w, trigger, label=""):
        if bias == (-1 if side == "bull" else 1):   # counter-trend: half weight, no trigger
            w, trigger = w // 2, False
        sc[side] += w
        tg[side] += int(trigger)
        if w > 0 and label:
            reasons[side].append(label)

    ef, es = ema(c, s.ema_fast), ema(c, s.ema_slow)
    rs = rsi(c, s.rsi_period)
    sar = parabolic_sar(h, l, s.sar_step, s.sar_max)

    # C1: EMA trend pullback
    zone = 0.25 * a
    if ef[-1] > es[-1] and l[-1] <= ef[-1] + zone and c[-1] > ef[-1]:
        vote("bull", s.w_pullback, True, "EMA(9/21) Pullback")
    if ef[-1] < es[-1] and h[-1] >= ef[-1] - zone and c[-1] < ef[-1]:
        vote("bear", s.w_pullback, True, "EMA(9/21) Pullback")

    # C2: confirmed 2-bar breakout (anti-fakeout / stop-hunt filter)
    n = s.breakout_bars
    prev_hi = max(h[-(n + 2):-2])
    prev_lo = min(l[-(n + 2):-2])
    rng_last = max(h[-1] - l[-1], 1e-9)
    if c[-2] > prev_hi and c[-1] > prev_hi and (h[-1] - c[-1]) <= 0.35 * rng_last:
        vote("bull", s.w_breakout, True, "Confirmed 10-bar Breakout")
    if c[-2] < prev_lo and c[-1] < prev_lo and (c[-1] - l[-1]) <= 0.35 * rng_last:
        vote("bear", s.w_breakout, True, "Confirmed 10-bar Breakdown")

    # C3: Parabolic SAR flip is a trigger, continuation gives half weight
    bull_now, bull_prev = sar[-1] < c[-1], sar[-2] < c[-2]
    bear_now, bear_prev = sar[-1] > c[-1], sar[-2] > c[-2]
    if bull_now and not bull_prev:
        vote("bull", s.w_sar, True, "Parabolic SAR Flip Up")
    elif bull_now and bull_prev:
        vote("bull", s.w_sar // 2, False, "SAR Uptrend")
    if bear_now and not bear_prev:
        vote("bear", s.w_sar, True, "Parabolic SAR Flip Down")
    elif bear_now and bear_prev:
        vote("bear", s.w_sar // 2, False, "SAR Downtrend")

    # C4: RSI cross back out of oversold / overbought
    if rs[-2] <= s.rsi_oversold and rs[-1] > s.rsi_oversold:
        vote("bull", s.w_rsi, True, "RSI Oversold Cross")
    if rs[-2] >= s.rsi_overbought and rs[-1] < s.rsi_overbought:
        vote("bear", s.w_rsi, True, "RSI Overbought Cross")

    # C6: MACD signal-line crossover
    ml, sg = macd(c, s.macd_fast, s.macd_slow, s.macd_signal)
    if ml[-2] <= sg[-2] and ml[-1] > sg[-1]:
        vote("bull", s.w_macd, True, "MACD Bullish Cross")
    if ml[-2] >= sg[-2] and ml[-1] < sg[-1]:
        vote("bear", s.w_macd, True, "MACD Bearish Cross")

    # C7: BPR (Balanced Price Range) Scalping — overlapping opposite FVGs retest
    bull_bpr, bear_bpr = detect_bpr(h, l, s.bpr_lookback)
    if bull_bpr is not None:
        ov_lo, ov_hi = bull_bpr
        if l[-1] <= ov_hi and c[-1] >= ov_lo:
            vote("bull", s.w_bpr, True, f"BPR Bullish Zone (${ov_lo:.2f}-${ov_hi:.2f})")
    if bear_bpr is not None:
        ov_lo, ov_hi = bear_bpr
        if h[-1] >= ov_lo and c[-1] <= ov_hi:
            vote("bear", s.w_bpr, True, f"BPR Bearish Zone (${ov_lo:.2f}-${ov_hi:.2f})")

    # C8-C10: Smart Money Concepts (Order Block, Liquidity Sweep, FVG Retest)
    bull_ob, bear_ob, bull_fvg, bear_fvg, bull_sweep, bear_sweep = detect_smc(o, h, l, c, s.bpr_lookback)
    if bull_ob is not None and l[-1] <= bull_ob[1] and c[-1] >= bull_ob[0]:
        vote("bull", s.w_ob, True, f"SMC Bullish OB (${bull_ob[0]:.2f}-${bull_ob[1]:.2f})")
    if bear_ob is not None and h[-1] >= bear_ob[0] and c[-1] <= bear_ob[1]:
        vote("bear", s.w_ob, True, f"SMC Bearish OB (${bear_ob[0]:.2f}-${bear_ob[1]:.2f})")
    if bull_sweep:
        vote("bull", s.w_sweep, True, "SMC Liquidity Sweep (Low)")
    if bear_sweep:
        vote("bear", s.w_sweep, True, "SMC Liquidity Sweep (High)")
    if bull_fvg is not None and l[-1] <= bull_fvg[1] and c[-1] >= bull_fvg[0]:
        vote("bull", s.w_fvg, True, f"SMC Bullish FVG (${bull_fvg[0]:.2f}-${bull_fvg[1]:.2f})")
    if bear_fvg is not None and h[-1] >= bear_fvg[0] and c[-1] <= bear_fvg[1]:
        vote("bear", s.w_fvg, True, f"SMC Bearish FVG (${bear_fvg[0]:.2f}-${bear_fvg[1]:.2f})")

    # C11: ICT Combo (Liquidity Sweep -> CHoCH -> FVG/OB Retest)
    ict_bull, ict_bear, ict_bull_note, ict_bear_note = detect_ict_choch_combo(o, h, l, c, s.bpr_lookback)
    if ict_bull:
        vote("bull", 4, True, ict_bull_note)
    if ict_bear:
        vote("bear", 4, True, ict_bear_note)

    # C12: Displacement Candle + FVG Confirmation
    if o is not None and len(c) >= 4:
        rng_d = max(h[-1] - l[-1], 1e-9)
        body_d = abs(c[-1] - o[-1])
        is_disp = (body_d / rng_d) >= s.displacement_body_ratio
        if is_disp and c[-1] > o[-1] and l[-1] > h[-3]:
            vote("bull", s.w_displacement, True, "Displacement + Bull FVG")
        elif is_disp and c[-1] < o[-1] and h[-1] < l[-3]:
            vote("bear", s.w_displacement, True, "Displacement + Bear FVG")

    # C13: M1 Micro-Structure Shift (BOS / CHoCH break of recent 6-bar swing)
    if len(c) >= 8:
        micro_hi = max(h[-7:-1])
        micro_lo = min(l[-7:-1])
        if c[-1] > micro_hi and c[-2] <= micro_hi:
            vote("bull", s.w_micro_bos, True, "M1 Micro BOS Up")
        elif c[-1] < micro_lo and c[-2] >= micro_lo:
            vote("bear", s.w_micro_bos, True, "M1 Micro BOS Down")

    # C14: Multi-Candle Momentum (3 consecutive directional closes)
    if o is not None and len(c) >= 4:
        last3_bull = all(c[-i] > o[-i] for i in (1, 2, 3))
        last3_bear = all(c[-i] < o[-i] for i in (1, 2, 3))
        if last3_bull and c[-1] > c[-3]:
            vote("bull", s.w_delta_mom, True, "3-Bar Bullish Momentum")
        elif last3_bear and c[-1] < c[-3]:
            vote("bear", s.w_delta_mom, True, "3-Bar Bearish Momentum")

    # Decision: strong confluence, candle direction match, and M5 + M15 alignment
    b, r = sc["bull"], sc["bear"]
    htf_buy_ok = (not s.require_htf_align) or (bias == 1 and m5_bias == 1)
    htf_sell_ok = (not s.require_htf_align) or (bias == -1 and m5_bias == -1)
    bull_candle = (o is None) or (c[-1] >= o[-1])
    bear_candle = (o is None) or (c[-1] <= o[-1])
    not_spike = (h[-1] - l[-1]) <= s.max_candle_atr * a
    buy_near_ema = (c[-1] - ef[-1]) <= s.max_ema_dist_atr * a
    sell_near_ema = (ef[-1] - c[-1]) <= s.max_ema_dist_atr * a

    buy = bull_candle and not_spike and buy_near_ema and htf_buy_ok and b >= s.min_score and tg["bull"] >= s.min_concepts and b - r >= s.score_edge
    sell = bear_candle and not_spike and sell_near_ema and htf_sell_ok and r >= s.min_score and tg["bear"] >= s.min_concepts and r - b >= s.score_edge
    signal = "BUY" if buy and not sell else "SELL" if sell and not buy else "WAIT"

    if signal == "BUY":
        why_list = reasons["bull"] + ["Strong Candle Body", "Tick Volume >= Avg"]
        reason_str = f"Why BUY here: {' + '.join(why_list)} (Score {b} vs {r})."
    elif signal == "SELL":
        why_list = reasons["bear"] + ["Strong Candle Body", "Tick Volume >= Avg"]
        reason_str = f"Why SELL here: {' + '.join(why_list)} (Score {r} vs {b})."
    else:
        reason_str = (
            f"Bull {b} ({tg['bull']} triggers), Bear {r} ({tg['bear']} triggers). "
            f"{'NEWS MODE' if news_mode else f'Needs {s.min_score}+ pts, {s.min_concepts}+ triggers & H1+M15 trend'}."
        )

    return {
        "signal": signal,
        "atr": a,
        "bull_score": b,
        "bear_score": r,
        "bull_triggers": tg["bull"],
        "bear_triggers": tg["bear"],
        "htf_bias": bias,
        "m5_bias": m5_bias,
        "reason": reason_str,
    }


# ---------------- levels and sizing ----------------

def levels(side, entry, a, s, digits):
    sign = 1 if side == "BUY" else -1
    if abs(s.min_sl_dist - 12.0) < 1e-6:
        sl_dist, tp1_dist, tp2_dist, tp3_dist = 12.0, 10.0, 15.0, 20.0
    else:
        sl_dist = max(a * s.sl_atr, s.min_sl_dist)
        tp1_dist = max(a * s.tp_atr, sl_dist * (s.tp_atr / s.sl_atr))
        tp2_dist = max(a * s.tp2_atr, sl_dist * (s.tp2_atr / s.sl_atr))
        tp3_dist = max(a * s.tp3_atr, sl_dist * (s.tp3_atr / s.sl_atr))
    return {
        "entry": round(entry, digits),
        "sl": round(entry - sign * sl_dist, digits),
        "tp1": round(entry + sign * tp1_dist, digits),
        "tp2": round(entry + sign * tp2_dist, digits),
        "tp3": round(entry + sign * tp3_dist, digits),
    }


def lot_size(equity, risk_pct, entry, sl, contract_size, vmin, vmax, vstep):
    """Lots that risk about risk_pct of equity. Returns (lots, actual_risk_pct)."""
    loss_per_lot = abs(entry - sl) * contract_size
    if loss_per_lot <= 0 or equity <= 0:
        return 0.0, 0.0
    raw = equity * risk_pct / 100.0 / loss_per_lot
    lots = math.floor(raw / vstep + 1e-9) * vstep
    lots = min(vmax, max(vmin, lots))
    actual = lots * loss_per_lot / equity * 100.0
    return round(lots, 2), round(actual, 2)

def btc_settings():
    """Settings tuned for BTCUSD M1 scalping (higher ATR and $50 minimum SL floor)."""
    return Settings(
        min_atr=5.0,
        max_atr=500.0,
        news_max_atr=1000.0,
        min_sl_dist=50.0,
    )
# === APPEND ONLY: Chart Analyzer Quality Filter for signal_engine.py ===
try:
    from chart_filters_addon import evaluate_chart_setup
except Exception:
    evaluate_chart_setup = None


def _pick_first_present(data: dict, keys: tuple, fallback=None):
    for k in keys:
        if k in data and data[k] is not None:
            return data[k]
    return fallback


def apply_chart_filter_to_signal(signal_data: dict, current_price: float, range_low: float = None, range_high: float = None, votes_for_side: int = 4, total_votes: int = 6, atr: float = 1.5, min_rr: float = 1.5, min_score: int = 3) -> tuple[bool, dict]:
    """
    Append-only helper for signal_engine.py ONLY.
    Does not touch news_signal_pro.py or existing signal generation logic.
    """
    if not isinstance(signal_data, dict):
        return True, {"reason": "non_dict_signal"}
    if evaluate_chart_setup is None:
        return True, {"reason": "addon_not_loaded"}

    raw_side = _pick_first_present(signal_data, ("side", "direction"), "")
    side = str(raw_side).strip().upper()
    if side not in ("BUY", "SELL"):
        return True, {"reason": "non_directional_side"}

    try:
        raw_entry = _pick_first_present(signal_data, ("entry", "entry_price"), current_price)
        raw_sl = _pick_first_present(signal_data, ("sl", "stop_loss"), 0.0)
        raw_tp = _pick_first_present(signal_data, ("tp1", "tp", "take_profit"), 0.0)
        entry = float(raw_entry if raw_entry is not None else 0.0)
        sl = float(raw_sl if raw_sl is not None else 0.0)
        tp = float(raw_tp if raw_tp is not None else 0.0)
    except Exception:
        return True, {"reason": "invalid_price_fields"}

    if entry <= 0 or sl <= 0 or tp <= 0:
        return True, {"reason": "missing_entry_sl_tp"}

    r_low = range_low if range_low is not None else min(entry, sl, tp)
    r_high = range_high if range_high is not None else max(entry, sl, tp)
    atr_safe = float(atr) if atr is not None else 1.5
    pullback_tol = max(1.5, atr_safe * 0.6)
    cur_px = float(current_price) if current_price is not None else entry

    res = evaluate_chart_setup(
        side=side,
        entry=entry,
        sl=sl,
        tp=tp,
        current_price=cur_px,
        range_low=r_low,
        range_high=r_high,
        votes_for_side=votes_for_side,
        total_votes=total_votes,
        min_rr=min_rr,
        pullback_tolerance=pullback_tol,
        min_score=min_score,
    )
    return bool(res.get("passed", False)), res
# === APPEND ONLY: Chart Analyzer Style Add-on for signal_engine.py ===
from datetime import datetime, timezone


def calc_adx(h, l, c, n=14):
    """Wilder's ADX(14) for trend strength (returns latest float)."""
    if len(c) < n * 2 + 1:
        return 0.0
    plus_dm, minus_dm, tr = [0.0], [0.0], [h[0] - l[0]]
    for i in range(1, len(c)):
        up = h[i] - h[i - 1]
        dn = l[i - 1] - l[i]
        plus_dm.append(up if (up > dn and up > 0) else 0.0)
        minus_dm.append(dn if (dn > up and dn > 0) else 0.0)
        tr.append(max(h[i] - l[i], abs(h[i] - c[i - 1]), abs(l[i] - c[i - 1])))

    def _wilder(arr):
        out = [0.0] * len(arr)
        out[n] = sum(arr[1:n + 1])
        for i in range(n + 1, len(arr)):
            out[i] = out[i - 1] - (out[i - 1] / n) + arr[i]
        return out

    tr_s, p_s, m_s = _wilder(tr), _wilder(plus_dm), _wilder(minus_dm)
    dx = []
    for i in range(len(c)):
        if i < n or tr_s[i] == 0:
            dx.append(0.0)
            continue
        pdi = 100.0 * p_s[i] / tr_s[i]
        mdi = 100.0 * m_s[i] / tr_s[i]
        denom = pdi + mdi
        dx.append(100.0 * abs(pdi - mdi) / denom if denom else 0.0)

    adx_val = sum(dx[n + 1:n * 2 + 1]) / n
    for i in range(n * 2 + 1, len(c)):
        adx_val = (adx_val * (n - 1) + dx[i]) / n
    return round(adx_val, 1)


def detect_market_session(ts=None):
    """Detect trading session from UTC timestamp."""
    dt = datetime.fromtimestamp(ts, tz=timezone.utc) if ts else datetime.now(timezone.utc)
    hr = dt.hour
    if 0 <= hr < 7:
        return "Asia Session"
    if 7 <= hr < 12:
        return "London Session"
    if 12 <= hr < 16:
        return "London/NY Overlap (Killzone)"
    if 16 <= hr < 21:
        return "New York Session"
    return "Off-Session"


def analyze_chart_style(
    m1,
    htf,
    s=None,
    m5=None,
    symbol="XAUUSD",
    digits=2,
    dxy_note=None,
    min_adx=20.0,
    min_rr=0.8,
):
    """
    Wrapper around existing evaluate() + levels() to produce a full
    Chart-Analyzer-style plan (Entry Zone, Wait Pullback, HTF ADX/RSI, RR, Session).
    """
    s = s or Settings()
    res = evaluate(m1, htf, s, m5=m5)
    c = m1["close"]
    spot = round(c[-1], digits)
    a = res["atr"]

    # HTF macro metrics (RSI & ADX)
    htf_rsi = round(rsi(htf["close"], s.rsi_period)[-1], 1)
    htf_adx = calc_adx(htf["high"], htf["low"], htf["close"], 14)
    bias_txt = "Bullish" if res["htf_bias"] == 1 else ("Bearish" if res["htf_bias"] == -1 else "Neutral")

    # M1/LTF RSI & simple support/resistance
    ltf_rsi = round(rsi(c, s.rsi_period)[-1], 1)
    support = round(min(m1["low"][-20:]), digits)
    resistance = round(max(m1["high"][-20:]), digits)
    session = detect_market_session(m1.get("time"))

    side = res["signal"]
    if side == "WAIT":
        return {
            "status": "WAIT",
            "symbol": symbol,
            "spot": spot,
            "htf_bias": bias_txt,
            "htf_rsi": htf_rsi,
            "htf_adx": htf_adx,
            "ltf_rsi": ltf_rsi,
            "session": session,
            "support": support,
            "resistance": resistance,
            "reason": res["reason"],
            "dxy_note": dxy_note,
        }

    # Build levels & find best Sniper Zone (BPR -> OB -> FVG -> EMA9 pullback)
    lvl = levels(side, spot, a, s, digits)
    bull_bpr, bear_bpr = detect_bpr(m1["high"], m1["low"], s.bpr_lookback)
    bull_ob, bear_ob, bull_fvg, bear_fvg, _, _ = detect_smc(
        m1.get("open"), m1["high"], m1["low"], c, s.bpr_lookback
    )

    if side == "BUY":
        raw_zone = bull_bpr or bull_ob or bull_fvg
        zone_name = "BPR" if bull_bpr else ("OB" if bull_ob else ("FVG" if bull_fvg else "EMA Pullback"))
    else:
        raw_zone = bear_bpr or bear_ob or bear_fvg
        zone_name = "BPR" if bear_bpr else ("OB" if bear_ob else ("FVG" if bear_fvg else "EMA Pullback"))

    if raw_zone:
        z_lo, z_hi = round(min(raw_zone), digits), round(max(raw_zone), digits)
    else:
        ef_last = ema(c, s.ema_fast)[-1]
        z_lo = round(ef_last - 0.3 * a, digits)
        z_hi = round(ef_last + 0.3 * a, digits)

    # Pullback / Wait-Zone logic
    tol = max(0.5, 0.25 * a)
    in_zone = (z_lo - tol) <= spot <= (z_hi + tol)
    if in_zone:
        mode = "READY"
        order_type = f"{side} NOW (In {zone_name} Zone)"
    else:
        mode = "WAIT_PULLBACK"
        order_type = f"{side} LIMIT · WAIT PULLBACK ({zone_name})"

    sl_dist = abs(lvl["entry"] - lvl["sl"])
    tp1_dist = abs(lvl["tp1"] - lvl["entry"])
    rr_tp1 = round(tp1_dist / sl_dist, 2) if sl_dist > 0 else 0.0

    # Extra quality flags (non-destructive)
    warnings = []
    if htf_adx < min_adx:
        warnings.append(f"Low HTF ADX ({htf_adx} < {min_adx})")
    if rr_tp1 < min_rr:
        warnings.append(f"Weak RR ({rr_tp1} < {min_rr})")

    return {
        "status": "PASS" if not warnings else "CAUTION",
        "symbol": symbol,
        "side": side,
        "mode": mode,
        "order_type": order_type,
        "spot": spot,
        "entry_zone": (z_lo, z_hi),
        "zone_name": zone_name,
        "sl": lvl["sl"],
        "tp1": lvl["tp1"],
        "tp2": lvl["tp2"],
        "tp3": lvl["tp3"],
        "rr_tp1": rr_tp1,
        "htf_bias": bias_txt,
        "htf_rsi": htf_rsi,
        "htf_adx": htf_adx,
        "ltf_rsi": ltf_rsi,
        "bull_score": res["bull_score"],
        "bear_score": res["bear_score"],
        "session": session,
        "support": support,
        "resistance": resistance,
        "dxy_note": dxy_note,
        "warnings": warnings,
        "reason": res["reason"],
    }


def format_analyzer_card(plan):
    """Format plan dict as clean text card (for Telegram / console / UI)."""
    if plan["status"] == "WAIT":
        return (
            f"WAIT | {plan['symbol']} @ ${plan['spot']:.2f}\n"
            f"HTF Bias: {plan['htf_bias']} (RSI {plan['htf_rsi']} | ADX {plan['htf_adx']})\n"
            f"LTF RSI: {plan['ltf_rsi']} | {plan['session']}\n"
            f"Reason: {plan['reason']}"
        )

    z_lo, z_hi = plan["entry_zone"]
    lines = [
        f"{plan['side']} | {plan['symbol']} @ ${plan['spot']:.2f} [{plan['status']}]",
        f"MACRO BIAS (HTF): {plan['htf_bias']} (RSI {plan['htf_rsi']} | ADX {plan['htf_adx']})",
        f"ENTRY: ${z_lo:.2f} – ${z_hi:.2f} ({plan['order_type']})",
        f"SL: ${plan['sl']:.2f} (RR 1:{plan['rr_tp1']} to TP1)",
        f"TP1: ${plan['tp1']:.2f} | TP2: ${plan['tp2']:.2f} | TP3: ${plan['tp3']:.2f}",
        f"Support: ${plan['support']:.2f} / Resistance: ${plan['resistance']:.2f}",
        f"Session: {plan['session']} | Score: Bull {plan['bull_score']} vs Bear {plan['bear_score']}",
    ]
    if plan.get("dxy_note"):
        lines.append(f"DXY: {plan['dxy_note']}")
    if plan.get("warnings"):
        lines.append(f"Warnings: {', '.join(plan['warnings'])}")
    lines.append(f"WHY: {plan['reason']}")
    return "\n".join(lines)
def evaluate_sweep_smt_strategy(
    side: str,
    sweep_side: str | None = None,      # "BULLISH_SWEEP" | "BEARISH_SWEEP" | None
    smt_pair: str | None = None,        # "XAGUSD" | "DXY" | None
    smt_aligned: bool = False,
    base_score: int = 70,
) -> dict:
    """Strategy ថ្មី: Liquidity Sweep + SMT (ប្រើជា Bonus Score មិនបិទ signal ចាស់)."""
    side_u = (side or "").upper()
    expected_sweep = "BULLISH_SWEEP" if side_u == "BUY" else "BEARISH_SWEEP"

    sweep_hit = (sweep_side == expected_sweep)
    score = base_score + (15 if sweep_hit else 0) + (15 if smt_aligned else 0)
    score = min(score, 100)

    grade = "A+" if score >= 85 else ("A" if score >= 70 else "WATCH")
    line = (
        f"Strategy [Sweep+SMT]: {grade} ({score}/100) | "
        f"Sweep={'YES' if sweep_hit else 'NO'} | "
        f"SMT={'YES (' + (smt_pair or 'SYNC') + ')' if smt_aligned else 'NO'}"
    )

    return {
        "strategy": "liquidity_sweep_smt",
        "sweep_hit": sweep_hit,
        "smt_aligned": smt_aligned,
        "smt_pair": smt_pair,
        "bonus_score": score,
        "grade": grade,
        "card_line": line,
    }
def evaluate_sweep_smt_strategy(
    side: str,
    sweep_side: str | None = None,      # "BULLISH_SWEEP" | "BEARISH_SWEEP" | None
    smt_pair: str | None = None,        # "XAGUSD" | "DXY" | None
    smt_aligned: bool = False,
    base_score: int = 70,
) -> dict:
    """Strategy ថ្មី: Liquidity Sweep + SMT (ប្រើជា Bonus Score មិនបិទ signal ចាស់)."""
    side_u = (side or "").upper()
    expected_sweep = "BULLISH_SWEEP" if side_u == "BUY" else "BEARISH_SWEEP"

    sweep_hit = sweep_side == expected_sweep
    score = base_score + (15 if sweep_hit else 0) + (15 if smt_aligned else 0)
    score = min(score, 100)

    grade = "A+" if score >= 85 else ("A" if score >= 70 else "WATCH")
    sweep_txt = "YES" if sweep_hit else "NO"
    smt_txt = f"YES ({smt_pair or 'SYNC'})" if smt_aligned else "NO"
    line = (
        f"Strategy [Sweep+SMT]: {grade} ({score}/100) | "
        f"Sweep={sweep_txt} | SMT={smt_txt}"
    )

    return {
        "strategy": "liquidity_sweep_smt",
        "sweep_hit": sweep_hit,
        "smt_aligned": smt_aligned,
        "smt_pair": smt_pair,
        "bonus_score": score,
        "grade": grade,
        "card_line": line,
    }
def evaluate_retest_pattern_bonus(
    side: str,
    pattern_name: str | None = None,
    retest_confirmed: bool = False,
    base_score: int = 0,
) -> dict:
    """Bonus strategy ថែមពីលើ Sweep+SMT: Retest Chart Patterns (មិនបិទ signal ចាស់)."""
    side_u = (side or "").upper()
    pat = (pattern_name or "").strip().lower()

    bull_patterns = {"ascending_triangle", "falling_wedge", "symmetrical_triangle_bull"}
    bear_patterns = {"rising_wedge", "bearish_flag", "symmetrical_triangle_bear"}

    pattern_ok = (side_u == "BUY" and pat in bull_patterns) or (
        side_u == "SELL" and pat in bear_patterns
    )
    bonus = 10 if (pattern_ok and retest_confirmed) else (5 if pattern_ok else 0)
    total = min(max(base_score + bonus, 0), 100)

    return {
        "strategy": "retest_chart_patterns",
        "pattern": pattern_name,
        "pattern_aligned": pattern_ok,
        "retest_confirmed": retest_confirmed,
        "bonus_added": bonus,
        "score": total,
        "card_line": (
            f"Pattern [{pattern_name or 'NONE'}]: "
            f"{'CONFIRMED' if (pattern_ok and retest_confirmed) else ('PARTIAL' if pattern_ok else 'NO')} (+{bonus})"
        ),
    }


# === APLUS_LIMIT_RADAR_ADDON ===
def evaluate_aplus_limit_radar(
    bias: str,
    spot: float,
    zone_low: float,
    zone_high: float,
    sl: float,
    tp1: float,
    has_sweep: bool = False,
    has_smt: bool = False,
    has_retest: bool = False,
    order_flow_neutral: bool = False,
    htf_aligned: bool = True,
) -> dict:
    """
    Radar-only filter for strong Limit zones (does NOT modify MT5 execution guards).
    """
    side = (bias or "").strip().upper()
    if side not in ("BUY", "SELL"):
        return {"radar_status": "NO_SETUP", "score": 0, "reasons": ["no_bias"]}

    low, high = (min(zone_low, zone_high), max(zone_low, zone_high))
    midpoint = round((low + high) / 2.0, 2)
    risk = abs(midpoint - sl)
    reward = abs(tp1 - midpoint)
    rr = round(reward / risk, 2) if risk > 0 else 0.0

    score = 0
    reasons = []
    if htf_aligned:
        score += 2
        reasons.append("htf_aligned")
    if has_sweep:
        score += 2
        reasons.append("liquidity_sweep")
    if has_smt:
        score += 1
        reasons.append("smt_div")
    if has_retest:
        score += 2
        reasons.append("fvg_ob_retest")
    if not order_flow_neutral:
        score += 1
        reasons.append("flow_active")
    if rr >= 1.5:
        score += 2
        reasons.append(f"rr_{rr}")
    elif rr >= 1.2:
        score += 1
        reasons.append(f"rr_{rr}")

    in_or_near_zone = (low * 0.997) <= spot <= (high * 1.003)
    if score >= 6 and rr >= 1.5 and not order_flow_neutral:
        status = "APLUS_LIMIT_READY" if in_or_near_zone else "APLUS_LIMIT_WATCH"
    elif score >= 4:
        status = "CANDIDATE_ZONE"
    else:
        status = "NO_SETUP"

    return {
        "radar_status": status,
        "bias": side,
        "limit_midpoint": midpoint,
        "zone": [low, high],
        "rr_to_tp1": rr,
        "score": score,
        "reasons": reasons,
    }


# === STRICT_APLUS_LIMIT_ONLY ===
def filter_aplus_limit_only(radar: dict, min_rr: float = 1.5, min_score: int = 6) -> dict | None:
    if not isinstance(radar, dict):
        return None
    status = str(radar.get("radar_status") or "").upper()
    rr = float(radar.get("rr_to_tp1") or 0.0)
    score = int(radar.get("score") or 0)
    bias = str(radar.get("bias") or "").upper()
    if bias not in ("BUY", "SELL"):
        return None
    if status not in ("APLUS_LIMIT_READY", "APLUS_LIMIT_WATCH"):
        return None
    if rr < min_rr or score < min_score:
        return None
    return radar


# === STICKY_LIMIT_ZONE_RADAR ===
def pin_limit_zone(
    prev_radar: dict | None,
    new_radar: dict | None,
    spot: float,
    sl: float = 0.0,
    tp2: float = 0.0,
    max_drift_pct: float = 0.0035,
) -> dict | None:
    """
    Radar-only sticky zone helper so strong limit levels do not jitter every scan.
    Does NOT modify MT5 execution guardrails.
    """
    if not isinstance(new_radar, dict):
        return prev_radar

    new_bias = str(new_radar.get("bias") or "").upper()
    if not isinstance(prev_radar, dict):
        pinned = dict(new_radar)
        pinned["zone_pinned"] = True
        return pinned

    prev_bias = str(prev_radar.get("bias") or "").upper()
    prev_mid = float(prev_radar.get("limit_midpoint") or 0.0)
    new_mid = float(new_radar.get("limit_midpoint") or 0.0)

    bias_flipped = bool(prev_bias and new_bias and prev_bias != new_bias)
    hit_sl = bool(sl > 0 and ((prev_bias == "BUY" and spot <= sl) or (prev_bias == "SELL" and spot >= sl)))
    hit_tp2 = bool(tp2 > 0 and ((prev_bias == "BUY" and spot >= tp2) or (prev_bias == "SELL" and spot <= tp2)))

    if bias_flipped or hit_sl or hit_tp2:
        pinned = dict(new_radar)
        pinned["zone_pinned"] = False
        pinned["repin_reason"] = "bias_flip" if bias_flipped else ("hit_sl" if hit_sl else "hit_tp2")
        return pinned

    if prev_mid > 0 and new_mid > 0:
        drift = abs(new_mid - prev_mid) / prev_mid
        if drift <= max_drift_pct:
            kept = dict(prev_radar)
            kept["score"] = max(int(prev_radar.get("score") or 0), int(new_radar.get("score") or 0))
            kept["radar_status"] = new_radar.get("radar_status") or prev_radar.get("radar_status")
            kept["zone_pinned"] = True
            return kept

    pinned = dict(new_radar)
    pinned["zone_pinned"] = True
    return pinned


# === SYMBOL_DRIFT_PIN_HELPER ===
def get_symbol_drift_tolerance(symbol: str) -> float:
    sym = str(symbol or "").upper()
    if "BTC" in sym:
        return 0.0060
    if "XAU" in sym or "GOLD" in sym:
        return 0.0020
    return 0.0035

def pin_limit_zone_by_symbol(
    prev_radar: dict | None,
    new_radar: dict | None,
    symbol: str,
    spot: float,
    sl: float = 0.0,
    tp2: float = 0.0,
) -> dict | None:
    tol = get_symbol_drift_tolerance(symbol)
    if "pin_limit_zone" in globals():
        return pin_limit_zone(
            prev_radar=prev_radar,
            new_radar=new_radar,
            spot=spot,
            sl=sl,
            tp2=tp2,
            max_drift_pct=tol,
        )
    return new_radar


# === STRONG_LIMIT_PULLBACK_PLAN ===
def build_strong_limit_plan(
    symbol: str,
    bias: str,
    spot: float,
    zone_low: float,
    zone_high: float,
    sl: float,
    tp1: float,
    score: int = 0,
    min_rr: float = 1.5,
    min_score: int = 6,
) -> dict:
    side = str(bias or "").upper()
    spot = float(spot or 0.0)
    z_low = float(zone_low or 0.0)
    z_high = float(zone_high or 0.0)
    sl = float(sl or 0.0)
    tp1 = float(tp1 or 0.0)

    if side not in ("BUY", "SELL") or spot <= 0 or z_low <= 0 or z_high <= 0 or sl <= 0 or tp1 <= 0:
        return {"order_type": "WAIT", "ready": False, "reason": "MISSING_LEVELS"}

    if z_low > z_high:
        z_low, z_high = z_high, z_low

    mid = (z_low + z_high) / 2.0
    risk = abs(mid - sl)
    reward = abs(tp1 - mid)
    rr = (reward / risk) if risk > 0 else 0.0

    valid_side_placement = (
        (side == "BUY" and z_high < spot and sl < z_low and tp1 > z_high)
        or (side == "SELL" and z_low > spot and sl > z_high and tp1 < z_low)
    )

    if not valid_side_placement:
        return {"order_type": "WAIT", "ready": False, "rr": round(rr, 2), "reason": "ZONE_NOT_PULLBACK"}

    if int(score or 0) < min_score or rr < min_rr:
        return {"order_type": "WAIT", "ready": False, "rr": round(rr, 2), "reason": "BELOW_APLUS_FILTER"}

    return {
        "order_type": f"{side} LIMIT",
        "ready": True,
        "symbol": str(symbol or "").upper(),
        "zone_low": z_low,
        "zone_high": z_high,
        "midpoint": mid,
        "sl": sl,
        "tp1": tp1,
        "rr": round(rr, 2),
        "score": int(score or 0),
        "reason": "STRONG_PULLBACK_LIMIT",
    }


# === PERSISTENT_ENTRY_LOCK_HELPER ===
import json, time
from pathlib import Path

_ENTRY_LOCK_FILE = Path(r"D:\xauusd_signal_desk\.state\entry_locks.json")

def lock_entry_by_symbol_tf(
    symbol: str,
    timeframe: str,
    side: str,
    entry_low: float,
    entry_high: float,
    sl: float,
    tp1: float,
    spot: float,
    ttl_sec: int = 3600,
    force_reset: bool = False,
) -> dict:
    sym = str(symbol or "XAUUSD").upper()
    tf = str(timeframe or "M15").upper()
    sd = str(side or "WAIT").upper()
    key = f"{sym}_{tf}"

    _ENTRY_LOCK_FILE.parent.mkdir(parents=True, exist_ok=True)
    try:
        store = json.loads(_ENTRY_LOCK_FILE.read_text(encoding="utf-8"))
        if not isinstance(store, dict):
            store = {}
    except Exception:
        store = {}

    now = time.time()
    prev = store.get(key)

    tol = 0.006 if "BTC" in sym else (0.002 if ("XAU" in sym or "GOLD" in sym) else 0.0035)
    new_mid = (float(entry_low or 0) + float(entry_high or 0)) / 2.0

    invalidated = False
    if isinstance(prev, dict) and not force_reset:
        expired = (now - float(prev.get("ts") or 0)) > ttl_sec
        flipped = prev.get("side") in ("BUY", "SELL") and sd in ("BUY", "SELL") and prev.get("side") != sd
        prev_sl = float(prev.get("sl") or 0)
        hit_sl = prev_sl > 0 and spot > 0 and (
            (prev.get("side") == "BUY" and spot <= prev_sl) or
            (prev.get("side") == "SELL" and spot >= prev_sl)
        )
        invalidated = expired or flipped or hit_sl

        if not invalidated and prev.get("side") in ("BUY", "SELL"):
            prev_mid = float(prev.get("mid") or 0)
            drift = abs(new_mid - prev_mid) / prev_mid if (prev_mid > 0 and new_mid > 0) else 1.0
            if drift <= tol:
                return dict(prev, locked=True)

    record = {
        "symbol": sym,
        "timeframe": tf,
        "side": sd,
        "entry_low": float(entry_low or 0),
        "entry_high": float(entry_high or 0),
        "mid": new_mid,
        "sl": float(sl or 0),
        "tp1": float(tp1 or 0),
        "ts": now,
        "locked": sd in ("BUY", "SELL"),
    }
    if sd in ("BUY", "SELL"):
        store[key] = record
        _ENTRY_LOCK_FILE.write_text(json.dumps(store, indent=2), encoding="utf-8")
    return record


# === LIMIT_PIN_EXPIRY_HELPER ===
import time as _time

_TF_SECONDS = {
    "M1": 60,
    "M5": 300,
    "M15": 900,
    "M30": 1800,
    "H1": 3600,
    "H4": 14400,
    "D1": 86400,
}

def expire_limit_pin_if_stale(
    pin_record: dict | None,
    timeframe: str = "M15",
    max_candles: int = 3,
    session_tag: str = "",
    now_ts: float | None = None,
) -> dict | None:
    if not isinstance(pin_record, dict):
        return None
    now = float(now_ts if now_ts is not None else _time.time())
    ts = float(pin_record.get("ts") or 0.0)
    tf_sec = _TF_SECONDS.get(str(timeframe or "M15").upper(), 900)
    max_age = tf_sec * max(1, int(max_candles))

    if ts <= 0 or (now - ts) >= max_age:
        return None

    prev_session = str(pin_record.get("session") or "").upper()
    cur_session = str(session_tag or "").upper()
    if prev_session and cur_session and prev_session != cur_session:
        return None

    return pin_record


# === DXY_BUY_LIMIT_AUTO_UNLOCK ===
def should_unlock_buy_limit_on_dxy(
    side: str,
    dxy_now: float | None = None,
    dxy_prev: float | None = None,
    dxy_change_pct: float | None = None,
    max_adverse_pct: float = 0.0025,
    max_adverse_pts: float = 0.30,
) -> tuple[bool, str]:
    """
    Radar/lock helper: returns (True, reason) when DXY moves strongly
    against a pinned BUY limit setup. Does not modify MT5 execution guards.
    """
    if str(side or "").upper() != "BUY":
        return False, "NOT_BUY"

    if dxy_change_pct is not None:
        try:
            pct = float(dxy_change_pct)
            if pct >= max_adverse_pct:
                return True, f"DXY_SPIKE_PCT_{pct:.4f}"
        except (TypeError, ValueError):
            pass

    try:
        now_val = float(dxy_now) if dxy_now is not None else None
        prev_val = float(dxy_prev) if dxy_prev is not None else None
    except (TypeError, ValueError):
        now_val, prev_val = None, None

    if now_val is not None and prev_val is not None and prev_val > 0:
        pct_move = (now_val - prev_val) / prev_val
        pt_move = now_val - prev_val
        if pct_move >= max_adverse_pct or pt_move >= max_adverse_pts:
            return True, f"DXY_AGAINST_BUY_{pt_move:+.2f}"

    return False, "DXY_OK"
# === STRICT_SAFETY_FILTERS_ADDON ===
def apply_strict_safety_filters(
    result: dict,
    min_rr: float = 1.0,
    min_vol_ratio: float = 0.8,
) -> dict:
    """
    Append-only safety filter for /api/analyze_charts_pro & analyze_chart_style.
    Automatically converts BUY/SELL to WAIT when:
      1. Setup grade is [C Sniper]
      2. Volume ratio is below min_vol_ratio (default 0.8x)
      3. DXY is moving against the XAUUSD direction
      4. Risk-to-Reward (R:R) to TP1 is below min_rr (default 1.0)
    """
    if not isinstance(result, dict):
        return result

    side = str(result.get("side") or result.get("signal") or "WAIT").strip().upper()
    if side not in ("BUY", "SELL"):
        return result

    reasons = []
    card_text = " ".join([
        str(result.get("order_flow") or ""),
        str(result.get("reason") or ""),
        str(result.get("summary") or ""),
        str(result.get("dxy_note") or ""),
        " ".join(str(x) for x in (result.get("notes") or [])),
        " ".join(str(x) for x in (result.get("warnings") or [])),
    ]).upper()

    # 1. Block [C Sniper] grade
    if "[C SNIPER]" in card_text or str(result.get("sniper_grade") or "").upper() == "C":
        reasons.append("Weak setup grade ([C Sniper])")

    # 2. Block low volume
    vol_ratio = result.get("vol_ratio")
    if vol_ratio is not None:
        try:
            if float(vol_ratio) < min_vol_ratio:
                reasons.append(f"Low volume ({float(vol_ratio):.2f}x < {min_vol_ratio:.1f}x)")
        except (TypeError, ValueError):
            pass

    # 3. Block counter-DXY setups
    if side == "SELL" and ("DXY DOWN" in card_text or "MOVING AGAINST XAUUSD SELL" in card_text):
        reasons.append("DXY moving DOWN against XAUUSD SELL")
    elif side == "BUY" and ("DXY UP" in card_text or "MOVING AGAINST XAUUSD BUY" in card_text):
        reasons.append("DXY moving UP against XAUUSD BUY")

    # 4. Block low R:R to TP1
    e_lo = result.get("entry_low")
    e_hi = result.get("entry_high")
    zone = result.get("entry_zone")
    if (e_lo is None or e_hi is None) and isinstance(zone, (tuple, list)) and len(zone) == 2:
        e_lo, e_hi = zone[0], zone[1]

    sl = result.get("sl")
    tp1 = result.get("tp1")
    if None not in (e_lo, e_hi, sl, tp1):
        try:
            mid_entry = (float(e_lo) + float(e_hi)) / 2.0
            risk = abs(mid_entry - float(sl))
            reward = abs(float(tp1) - mid_entry)
            if risk > 0:
                rr = reward / risk
                if rr < min_rr:
                    reasons.append(f"R:R to TP1 too low (1:{rr:.2f} < 1:{min_rr:.1f})")
        except (TypeError, ValueError):
            pass
    elif result.get("rr_tp1") is not None:
        try:
            rr_val = float(result["rr_tp1"])
            if rr_val < min_rr:
                reasons.append(f"R:R to TP1 too low (1:{rr_val:.2f} < 1:{min_rr:.1f})")
        except (TypeError, ValueError):
            pass

    if reasons:
        result["side"] = "WAIT"
        result["signal"] = "WAIT"
        result["status"] = "WAIT"
        result["blocked_reason"] = " | ".join(reasons)
        result["reason"] = f"WAIT — Filtered: {result['blocked_reason']}"
        result["ok"] = True

    return result


# === DXY_SELL_LIMIT_AUTO_UNLOCK ===
def should_unlock_sell_limit_on_dxy(
    side: str,
    dxy_now: float | None = None,
    dxy_prev: float | None = None,
    dxy_change_pct: float | None = None,
    max_adverse_pct: float = 0.0025,
    max_adverse_pts: float = 0.30,
) -> tuple[bool, str]:
    """
    Mirror of should_unlock_buy_limit_on_dxy for SELL setups:
    returns (True, reason) when DXY drops strongly against a pinned SELL limit.
    """
    if str(side or "").upper() != "SELL":
        return False, "NOT_SELL"

    if dxy_change_pct is not None:
        try:
            pct = float(dxy_change_pct)
            if pct <= -abs(max_adverse_pct):
                return True, f"DXY_DROP_PCT_{pct:.4f}"
        except (TypeError, ValueError):
            pass

    try:
        now_val = float(dxy_now) if dxy_now is not None else None
        prev_val = float(dxy_prev) if dxy_prev is not None else None
    except (TypeError, ValueError):
        now_val, prev_val = None, None

    if now_val is not None and prev_val is not None and prev_val > 0:
        pct_move = (now_val - prev_val) / prev_val
        pt_move = now_val - prev_val
        if pct_move <= -abs(max_adverse_pct) or pt_move <= -abs(max_adverse_pts):
            return True, f"DXY_AGAINST_SELL_{pt_move:+.2f}"

    return False, "DXY_OK"