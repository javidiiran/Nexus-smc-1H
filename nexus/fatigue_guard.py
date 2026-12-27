"""Causal 1H directional-exhaustion guard for NEXUS Engines 2 and 3.

The guard looks for loss of trend quality near a recent extreme, not merely
an overbought RSI or an extended price. It consumes closed 1H candles only.
"""
from __future__ import annotations
from typing import Any

def _num(value: Any) -> float | None:
    try:
        result = float(value)
        return result if result == result and abs(result) != float("inf") else None
    except (TypeError, ValueError, OverflowError):
        return None

def _ema(values: list[float], period: int) -> list[float]:
    if len(values) < period: return []
    alpha = 2.0 / (period + 1.0)
    current = sum(values[:period]) / period
    out = [current]
    for value in values[period:]:
        current = alpha * value + (1.0 - alpha) * current
        out.append(current)
    return out

def _rsi(values: list[float], period: int = 14) -> list[float]:
    if len(values) <= period: return []
    changes = [values[i] - values[i - 1] for i in range(1, len(values))]
    gains, losses = [max(x, 0.0) for x in changes], [max(-x, 0.0) for x in changes]
    avg_gain, avg_loss = sum(gains[:period]) / period, sum(losses[:period]) / period
    def value(gain: float, loss: float) -> float:
        return 100.0 if loss == 0 and gain else 50.0 if loss == 0 else 100.0 - 100.0 / (1.0 + gain / loss)
    out = [value(avg_gain, avg_loss)]
    for i in range(period, len(gains)):
        avg_gain = (avg_gain * (period - 1) + gains[i]) / period
        avg_loss = (avg_loss * (period - 1) + losses[i]) / period
        out.append(value(avg_gain, avg_loss))
    return out

def _atr(candles: list[dict[str, Any]], period: int = 14) -> float | None:
    tr = []
    for i in range(1, len(candles)):
        row, prev = candles[i], candles[i - 1]
        tr.append(max(row["high"] - row["low"], abs(row["high"] - prev["close"]), abs(row["low"] - prev["close"])))
    return sum(tr[-period:]) / period if len(tr) >= period else None

def _macd_histogram(values: list[float]) -> list[float]:
    fast, slow = _ema(values, 12), _ema(values, 26)
    if not fast or not slow: return []
    line = [a - b for a, b in zip(fast[-len(slow):], slow)]
    signal = _ema(line, 9)
    return [line[-len(signal) + i] - signal[i] for i in range(len(signal))] if signal else []

def evaluate_hourly_fatigue(candles: list[dict[str, Any]], direction: str) -> dict[str, Any]:
    """Block only on convergent exhaustion evidence from closed 1H candles."""
    direction = str(direction or "").lower()
    if direction not in ("bullish", "bearish"):
        return {"status": "unknown", "score": None, "blocked": False, "reversal_confirmed": False, "reason": "direction_unavailable"}
    rows = []
    for item in (candles or [])[-240:]:
        if not isinstance(item, dict): continue
        row = {key: _num(item.get(key)) for key in ("open", "high", "low", "close", "volume")}
        if any(row[key] is None for key in ("open", "high", "low", "close")): continue
        if row["high"] < max(row["open"], row["close"], row["low"]) or row["low"] > min(row["open"], row["close"], row["high"]): continue
        row["volume"] = max(0.0, row["volume"] or 0.0)
        rows.append(row)
    if len(rows) < 60:
        return {"status": "unknown", "score": None, "blocked": False, "reversal_confirmed": False, "reason": "insufficient_closed_1h_history"}
    closes = [x["close"] for x in rows]
    e20_series, rsi_series, hist = _ema(closes, 20), _rsi(closes, 14), _macd_histogram(closes)
    atr = _atr(rows, 14)
    if not e20_series or atr is None or atr <= 0 or len(rsi_series) < 5 or len(hist) < 5:
        return {"status": "unknown", "score": None, "blocked": False, "reversal_confirmed": False, "reason": "fatigue_indicators_unavailable"}
    last, rsi_now, ema20 = rows[-1], rsi_series[-1], e20_series[-1]
    rsi_delta = (rsi_now - rsi_series[-4]) * (1 if direction == "bullish" else -1)
    rsi_extreme = rsi_now >= 62 if direction == "bullish" else rsi_now <= 38
    components = {"rsi_rollover": 20 if rsi_extreme and rsi_delta <= -4 else 10 if rsi_extreme and rsi_delta <= -2 else 0}
    groups = {"momentum": components["rsi_rollover"] > 0}
    signed_hist = hist[-1] if direction == "bullish" else -hist[-1]
    signed_old_hist = hist[-4] if direction == "bullish" else -hist[-4]
    hist_fade, hist_adverse = signed_hist >= 0 and signed_hist < signed_old_hist * 0.72, signed_hist < 0
    components["macd_histogram_rollover"] = 25 if hist_adverse else 20 if hist_fade else 0
    groups["momentum"] = groups["momentum"] or components["macd_histogram_rollover"] > 0
    recent = rows[-12:]
    extreme = max(x["high"] for x in recent) if direction == "bullish" else min(x["low"] for x in recent)
    distance = ((extreme - last["close"]) if direction == "bullish" else (last["close"] - extreme)) / atr
    span = max(1e-12, last["high"] - last["low"])
    # Exhaustion at a bullish high is an upper-wick rejection; exhaustion
    # at a bearish low is a lower-wick rejection.
    rejection_wick = ((last["high"] - max(last["open"], last["close"])) / span if direction == "bullish"
                      else (min(last["open"], last["close"]) - last["low"]) / span)
    adverse_close = last["close"] < last["open"] if direction == "bullish" else last["close"] > last["open"]
    near_extreme = distance <= 0.75
    components["extreme_rejection"] = 20 if near_extreme and adverse_close and rejection_wick >= 0.38 else 12 if near_extreme and adverse_close else 0
    groups["price_rejection"] = components["extreme_rejection"] > 0
    prior = rows[-5:-1]
    prior_floor, prior_ceiling = min(x["low"] for x in prior), max(x["high"] for x in prior)
    structural_break = last["close"] < prior_floor if direction == "bullish" else last["close"] > prior_ceiling
    counter_bars = sum(1 for x in rows[-3:] if (x["close"] < x["open"] if direction == "bullish" else x["close"] > x["open"]))
    components["short_term_structure_loss"] = 25 if structural_break else 12 if counter_bars >= 2 else 0
    groups["structure"] = components["short_term_structure_loss"] > 0
    move_recent, move_prior = closes[-1] - closes[-4], closes[-4] - closes[-7]
    slowing = (0 < move_recent < move_prior) if direction == "bullish" else (move_prior < move_recent < 0)
    volume_sum = sum(x["volume"] for x in rows[-20:])
    cmf = (sum((((2*x["close"] - x["high"] - x["low"]) / (x["high"] - x["low"])) if x["high"] > x["low"] else 0.0) * x["volume"] for x in rows[-20:]) / volume_sum if volume_sum > 0 else None)
    opposing_flow = cmf is not None and (cmf < -0.08 if direction == "bullish" else cmf > 0.08)
    components["impulse_and_flow_fade"] = min(15, (8 if slowing else 0) + (7 if opposing_flow else 0))
    groups["pressure"] = components["impulse_and_flow_fade"] >= 8
    score = int(min(100, sum(components.values())))
    below_ema = last["close"] < ema20 if direction == "bullish" else last["close"] > ema20
    adverse_momentum = move_recent < 0 if direction == "bullish" else move_recent > 0
    rsi_turn = rsi_now < rsi_series[-2] if direction == "bullish" else rsi_now > rsi_series[-2]
    macd_cross = hist[-1] < 0 <= hist[-2] if direction == "bullish" else hist[-1] > 0 >= hist[-2]
    reversal_votes = sum((below_ema, adverse_momentum, rsi_turn, macd_cross))
    reversal = bool(below_ema and reversal_votes >= 3)
    evidence_groups = sum(groups.values())
    # A reversal vote alone is too noisy in one-week full-universe replay.
    # Require convergent fatigue score plus independent evidence groups;
    # reversal remains diagnostic and can reinforce the explanation only.
    blocked = bool(score >= 60 and evidence_groups >= 2)
    extension = ((last["close"] - ema20) / atr if direction == "bullish" else (ema20 - last["close"]) / atr)
    return {
        "status": "blocked" if blocked else "caution" if score >= 35 else "healthy",
        "score": score, "blocked": blocked, "reversal_confirmed": reversal,
        "threshold": 60, "minimum_evidence_groups": 2, "evidence_group_count": evidence_groups,
        "evidence_groups": groups, "components": components, "rsi14": round(rsi_now, 2),
        "rsi_3h_change": round(rsi_delta, 2), "macd_histogram": hist[-1],
        "macd_histogram_3h_ago": hist[-4], "ema20": ema20, "atr14": atr,
        "extension_atr_diagnostic_only": round(extension, 3),
        "cmf20": round(cmf, 4) if cmf is not None else None, "reversal_votes": reversal_votes,
        "reason": "multi_signal_hourly_fatigue_with_reversal_confirmation" if blocked and reversal else "multi_signal_hourly_fatigue" if blocked else None,
        "method": "directional_convergent_exhaustion_v5_closed_1h",
    }
