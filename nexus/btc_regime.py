"""Auxiliary BTC 1H/4H market-regime classifier for reports and context.

Uses closed OHLCV candles only. BTC's 1H direction sets the allowed side; the lifecycle
stage opens a separate three-hour admission window on direction flips or entry into
the early stage. Each candidate asset's 1H direction must be confirmed by its own 4H direction.
"""
from __future__ import annotations

from typing import Any
from math import sqrt


def _ema_series(values: list[float], period: int) -> list[float]:
    if len(values) < period:
        return []
    alpha = 2.0 / (period + 1.0)
    current = sum(values[:period]) / period
    result = [None] * (period - 1) + [current]
    for value in values[period:]:
        current = alpha * value + (1.0 - alpha) * current
        result.append(current)
    return result


def _atr_series(candles: list[dict], period: int = 14) -> list[float | None]:
    if len(candles) < 2:
        return [None] * len(candles)
    tr = [None]
    for i in range(1, len(candles)):
        cur, prev = candles[i], candles[i - 1]
        tr.append(max(cur["high"] - cur["low"],
                      abs(cur["high"] - prev["close"]),
                      abs(cur["low"] - prev["close"])))
    result: list[float | None] = [None] * len(candles)
    if len(candles) <= period:
        return result
    seed = sum(x for x in tr[1:period + 1] if x is not None) / period
    result[period] = seed
    current = seed
    for i in range(period + 1, len(candles)):
        current = (current * (period - 1) + float(tr[i])) / period
        result[i] = current
    return result


def _rsi_series(values: list[float], period: int = 14) -> list[float | None]:
    result: list[float | None] = [None] * len(values)
    if len(values) <= period:
        return result
    changes = [values[i] - values[i - 1] for i in range(1, len(values))]
    avg_gain = sum(max(x, 0.0) for x in changes[:period]) / period
    avg_loss = sum(max(-x, 0.0) for x in changes[:period]) / period
    def value(gain: float, loss: float) -> float:
        if loss == 0:
            return 100.0 if gain > 0 else 50.0
        return 100.0 - 100.0 / (1.0 + gain / loss)
    result[period] = value(avg_gain, avg_loss)
    for i in range(period + 1, len(values)):
        change = changes[i - 1]
        avg_gain = (avg_gain * (period - 1) + max(change, 0.0)) / period
        avg_loss = (avg_loss * (period - 1) + max(-change, 0.0)) / period
        result[i] = value(avg_gain, avg_loss)
    return result


def _dmi_series(candles: list[dict], period: int = 14) -> tuple[list[float | None], list[float | None], list[float | None]]:
    size = len(candles)
    plus_out: list[float | None] = [None] * size
    minus_out: list[float | None] = [None] * size
    adx_out: list[float | None] = [None] * size
    if size < period * 2 + 2:
        return plus_out, minus_out, adx_out
    plus, minus, tr = [], [], []
    for i in range(1, size):
        cur, prev = candles[i], candles[i - 1]
        up = cur["high"] - prev["high"]
        down = prev["low"] - cur["low"]
        plus.append(up if up > down and up > 0 else 0.0)
        minus.append(down if down > up and down > 0 else 0.0)
        tr.append(max(cur["high"] - cur["low"],
                      abs(cur["high"] - prev["close"]),
                      abs(cur["low"] - prev["close"])))
    p_sum, m_sum, t_sum = sum(plus[:period]), sum(minus[:period]), sum(tr[:period])
    dx: list[tuple[int, float]] = []
    for j in range(period, len(tr)):
        p_sum = p_sum - p_sum / period + plus[j]
        m_sum = m_sum - m_sum / period + minus[j]
        t_sum = t_sum - t_sum / period + tr[j]
        pdi = 100.0 * p_sum / t_sum if t_sum else 0.0
        mdi = 100.0 * m_sum / t_sum if t_sum else 0.0
        index = j + 1
        plus_out[index], minus_out[index] = pdi, mdi
        dx.append((index, 100.0 * abs(pdi - mdi) / (pdi + mdi) if pdi + mdi else 0.0))
    if len(dx) < period:
        return plus_out, minus_out, adx_out
    current = sum(x[1] for x in dx[:period]) / period
    adx_out[dx[period - 1][0]] = current
    for index, value in dx[period:]:
        current = (current * (period - 1) + value) / period
        adx_out[index] = current
    return plus_out, minus_out, adx_out


def _macd_histogram_series(values: list[float]) -> list[float | None]:
    fast, slow = _ema_series(values, 12), _ema_series(values, 26)
    result: list[float | None] = [None] * len(values)
    if not fast or not slow:
        return result
    macd_line: list[float | None] = [
        (fast[i] - slow[i]) if fast[i] is not None and slow[i] is not None else None
        for i in range(len(values))
    ]
    valid_start = next((i for i, x in enumerate(macd_line) if x is not None), len(values))
    line_values = [float(x) for x in macd_line[valid_start:] if x is not None]
    signal = _ema_series(line_values, 9)
    if not signal:
        return result
    signal_start = valid_start + next((i for i, x in enumerate(signal) if x is not None), len(signal))
    for i in range(signal_start, len(values)):
        if macd_line[i] is not None and signal[i - valid_start] is not None:
            result[i] = float(macd_line[i]) - float(signal[i - valid_start])
    return result


def _confirmed_swings(candles: list[dict], wing: int = 3) -> tuple[list[tuple[int, float]], list[tuple[int, float]]]:
    highs, lows = [], []
    # A pivot is used only after its right-hand confirmation candles have closed.
    for i in range(wing, len(candles) - wing):
        high = candles[i]["high"]
        low = candles[i]["low"]
        if all(high > candles[j]["high"] for j in range(i - wing, i)) and all(
            high >= candles[j]["high"] for j in range(i + 1, i + wing + 1)
        ):
            highs.append((i, high))
        if all(low < candles[j]["low"] for j in range(i - wing, i)) and all(
            low <= candles[j]["low"] for j in range(i + 1, i + wing + 1)
        ):
            lows.append((i, low))
    return highs, lows


def _supertrend_direction(candles: list[dict], period: int = 10, multiplier: float = 3.0) -> int | None:
    atr = _atr_series(candles, period)
    if len(candles) < period + 2 or atr[-1] is None:
        return None
    final_upper = final_lower = None
    direction = 1
    for i in range(period, len(candles)):
        if atr[i] is None:
            continue
        mid = (candles[i]["high"] + candles[i]["low"]) / 2.0
        basic_upper = mid + multiplier * float(atr[i])
        basic_lower = mid - multiplier * float(atr[i])
        if final_upper is None:
            final_upper, final_lower = basic_upper, basic_lower
            direction = 1 if candles[i]["close"] >= mid else -1
            continue
        prev_close = candles[i - 1]["close"]
        final_upper = basic_upper if basic_upper < final_upper or prev_close > final_upper else final_upper
        final_lower = basic_lower if basic_lower > final_lower or prev_close < final_lower else final_lower
        if direction > 0 and candles[i]["close"] < final_lower:
            direction = -1
        elif direction < 0 and candles[i]["close"] > final_upper:
            direction = 1
    return direction


def _classify_timeframe(candles: list[dict], higher_direction: str | None = None) -> dict[str, Any]:
    closes = [float(x["close"]) for x in candles]
    if len(closes) < 80:
        return {"status": "insufficient_history", "direction": "neutral",
                "direction_fa": "خنثی", "stage": "range", "stage_fa": "رنج",
                "confidence": None, "confidence_label_fa": "داده ناکافی"}
    last = closes[-1]
    ema20s, ema50s, ema200s = (_ema_series(closes, n) for n in (20, 50, 200))
    atrs = _atr_series(candles, 14)
    rsis = _rsi_series(closes, 14)
    plus, minus, adx = _dmi_series(candles, 14)
    hist = _macd_histogram_series(closes)
    st_direction = _supertrend_direction(candles, 10, 3.0)
    atr = atrs[-1]
    ema20, ema50, ema200 = ema20s[-1], ema50s[-1], ema200s[-1]
    if atr is None or ema20 is None or ema50 is None:
        return {"status": "insufficient_indicators", "direction": "neutral",
                "direction_fa": "خنثی", "stage": "range", "stage_fa": "رنج",
                "confidence": None, "confidence_label_fa": "داده ناکافی"}
    slope_ref = ema20s[-7] if len(ema20s) >= 7 else None
    ema_slope_atr = ((ema20 - slope_ref) / atr) if slope_ref is not None and atr else None
    ema_dir = 1 if ema20 > ema50 and (ema_slope_atr or 0) > 0.025 else (
        -1 if ema20 < ema50 and (ema_slope_atr or 0) < -0.025 else 0)
    adx_now = adx[-1]
    pdi, mdi = plus[-1], minus[-1]
    dmi_dir = 1 if adx_now is not None and adx_now >= 16 and pdi is not None and mdi is not None and pdi > mdi + 2 else (
        -1 if adx_now is not None and adx_now >= 16 and pdi is not None and mdi is not None and mdi > pdi + 2 else 0)
    st_dir = st_direction or 0
    macd_now = hist[-1]
    macd_dir = 1 if macd_now is not None and macd_now > 0 else (-1 if macd_now is not None and macd_now < 0 else 0)
    rsi_now = rsis[-1]
    rsi_dir = 1 if rsi_now is not None and rsi_now >= 52 else (-1 if rsi_now is not None and rsi_now <= 48 else 0)

    swing_highs, swing_lows = _confirmed_swings(candles[-160:], 3)
    offset = max(0, len(candles) - 160)
    swing_highs = [(i + offset, p) for i, p in swing_highs]
    swing_lows = [(i + offset, p) for i, p in swing_lows]
    structure_dir = 0
    if len(swing_highs) >= 2 and len(swing_lows) >= 2:
        hh = swing_highs[-1][1] > swing_highs[-2][1]
        hl = swing_lows[-1][1] > swing_lows[-2][1]
        lh = swing_highs[-1][1] < swing_highs[-2][1]
        ll = swing_lows[-1][1] < swing_lows[-2][1]
        structure_dir = 1 if hh and hl else (-1 if lh and ll else 0)
    prior_high = swing_highs[-1] if swing_highs else None
    prior_low = swing_lows[-1] if swing_lows else None
    breakout_dir = 1 if prior_high and closes[-1] > prior_high[1] else (
        -1 if prior_low and closes[-1] < prior_low[1] else 0)
    bars_since_breakout = None
    if breakout_dir:
        level = prior_high[1] if breakout_dir > 0 else prior_low[1]
        for i in range(len(candles) - 1, -1, -1):
            if (breakout_dir > 0 and candles[i]["close"] <= level) or (
                breakout_dir < 0 and candles[i]["close"] >= level
            ):
                bars_since_breakout = len(candles) - 1 - i
                break
        if bars_since_breakout is None:
            bars_since_breakout = len(candles) - 1 - (prior_high[0] if breakout_dir > 0 else prior_low[0])
    structure_vote = structure_dir or breakout_dir
    obv_slope = None
    if all(x.get("volume") is not None for x in candles[-21:]):
        obv = [0.0]
        recent = candles[-21:]
        for i in range(1, len(recent)):
            delta = recent[i]["volume"]
            obv.append(obv[-1] + (delta if recent[i]["close"] > recent[i - 1]["close"] else (
                -delta if recent[i]["close"] < recent[i - 1]["close"] else 0.0)))
        denominator = sum(x["volume"] for x in recent[-20:]) or 1.0
        obv_slope = (obv[-1] - obv[0]) / denominator
    volume_dir = 1 if obv_slope is not None and obv_slope > 0.08 else (
        -1 if obv_slope is not None and obv_slope < -0.08 else 0)

    votes = [
        ("structure", structure_vote, 30),
        ("ema_stack_slope", ema_dir, 20),
        ("dmi_adx", dmi_dir, 15),
        ("supertrend_10_3", st_dir, 15),
        ("macd_momentum", macd_dir, 10),
        ("rsi_momentum", rsi_dir, 5),
        ("obv_participation", volume_dir, 5),
    ]
    available = {
        "structure": len(swing_highs) >= 2 and len(swing_lows) >= 2 or bool(breakout_dir),
        "ema_stack_slope": ema20 is not None and ema50 is not None and ema_slope_atr is not None,
        "dmi_adx": adx_now is not None and pdi is not None and mdi is not None,
        "supertrend_10_3": st_direction is not None,
        "macd_momentum": macd_now is not None,
        "rsi_momentum": rsi_now is not None,
        "obv_participation": obv_slope is not None,
    }
    available_weight = sum(weight for name, _, weight in votes if available.get(name, False))
    raw_score = sum(direction * weight for name, direction, weight in votes if available.get(name, False))
    score = round(raw_score / max(available_weight, 1) * 100.0, 1)
    direction = "bullish" if score >= 25 else ("bearish" if score <= -25 else "neutral")
    structure_aligned = structure_dir == (1 if direction == "bullish" else -1) if direction != "neutral" else False
    ema_aligned = ema_dir == (1 if direction == "bullish" else -1) if direction != "neutral" else False
    sign = 1 if direction == "bullish" else -1 if direction == "bearish" else 0
    extension = abs(last - ema20) / atr if atr else None
    hist_recent = [x for x in hist[-4:] if x is not None]
    macd_fading = len(hist_recent) >= 3 and (
        (sign > 0 and hist_recent[-1] < hist_recent[0]) or
        (sign < 0 and hist_recent[-1] > hist_recent[0]))
    rsi_extreme = rsi_now is not None and (rsi_now >= 72 if sign > 0 else rsi_now <= 28) if sign else False
    adx_recent = [x for x in adx[-6:] if x is not None]
    adx_rolling_over = len(adx_recent) >= 4 and adx_recent[-1] < max(adx_recent[:-1]) - 1.0
    opposite_breakout = breakout_dir == -sign if sign else False
    exhaustion_evidence = {
        "extension_over_2_2_atr": bool(extension is not None and extension >= 2.2),
        "rsi_extreme": bool(rsi_extreme),
        "macd_momentum_fading": bool(macd_fading),
        "adx_rolling_over": bool(adx_rolling_over),
        "opposite_structure_break": bool(opposite_breakout),
    }
    exhaustion_count = sum(exhaustion_evidence.values())
    exhaustion_confirmed = (
        (exhaustion_evidence["extension_over_2_2_atr"] and rsi_extreme and macd_fading)
        or (opposite_breakout and macd_fading)
        or (adx_now is not None and adx_now >= 30 and adx_rolling_over and rsi_extreme)
    )
    er_window = closes[-15:]
    path = sum(abs(er_window[i] - er_window[i - 1]) for i in range(1, len(er_window)))
    efficiency_ratio = abs(er_window[-1] - er_window[0]) / path if path else 0.0
    noisy_or_weak = adx_now is not None and adx_now < 15 and efficiency_ratio < 0.18
    if direction == "neutral" or noisy_or_weak:
        direction = "neutral"
        sign = 0
        stage, stage_fa = "range", "رنج"
    elif exhaustion_confirmed:
        stage, stage_fa = "late", "انتهای روند"
    elif (breakout_dir == sign and bars_since_breakout is not None and bars_since_breakout <= 8
          and abs(score) >= 25):
        stage, stage_fa = "early", "ابتدای روند"
    else:
        stage, stage_fa = "middle", "میانهٔ روند"

    higher_alignment = 1 if higher_direction == direction and direction != "neutral" else (
        -1 if higher_direction in ("bullish", "bearish") and direction in ("bullish", "bearish") else 0)
    coverage = available_weight / 100.0
    confidence = abs(score) * (0.72 + 0.28 * coverage)
    confidence += 8 if higher_alignment > 0 else (-8 if higher_alignment < 0 else 0)
    if stage == "range":
        confidence = min(confidence, 68.0)
    confidence = round(max(0.0, min(99.0, confidence)), 1)
    strength = ("بسیار زیاد" if adx_now is not None and adx_now >= 35 else
                "زیاد" if adx_now is not None and adx_now >= 25 else
                "متوسط" if adx_now is not None and adx_now >= 20 else "ضعیف")
    reasons = []
    if breakout_dir == sign and sign:
        reasons.append("شکست ساختار هم‌جهت")
    if structure_aligned:
        reasons.append("ساختار سقف/کف هم‌جهت")
    if ema_aligned:
        reasons.append("چیدمان و شیب EMA20/50 هم‌جهت")
    if dmi_dir == sign and sign:
        reasons.append("تأیید جهت با DI و قدرت ADX")
    if st_dir == sign and sign:
        reasons.append("تأیید Supertrend")
    if exhaustion_confirmed:
        reasons.append("همگرایی نشانه‌های فرسودگی")
    if higher_alignment > 0:
        reasons.append("هم‌جهت با زمینه 4H")
    elif higher_alignment < 0:
        reasons.append("مخالف زمینه 4H؛ احتمال حرکت اصلاحی")
    return {
        "status": "ok",
        "direction": direction,
        "direction_fa": "صعودی" if direction == "bullish" else "نزولی" if direction == "bearish" else "خنثی",
        "trend_score": score,
        "trend_strength_fa": strength,
        "adx14": round(adx_now, 2) if adx_now is not None else None,
        "plus_di14": round(pdi, 2) if pdi is not None else None,
        "minus_di14": round(mdi, 2) if mdi is not None else None,
        "ema20": ema20, "ema50": ema50, "ema200": ema200,
        "ema20_slope_atr_6bars": round(ema_slope_atr, 4) if ema_slope_atr is not None else None,
        "rsi14": round(rsi_now, 2) if rsi_now is not None else None,
        "macd_histogram": macd_now,
        "macd_fading": macd_fading,
        "supertrend_direction": "bullish" if st_dir > 0 else "bearish" if st_dir < 0 else "neutral",
        "structure_direction": "bullish" if structure_dir > 0 else "bearish" if structure_dir < 0 else "mixed",
        "structure_breakout": "bullish" if breakout_dir > 0 else "bearish" if breakout_dir < 0 else "none",
        "bars_since_breakout": bars_since_breakout,
        "extension_from_ema20_atr": round(extension, 3) if extension is not None else None,
        "efficiency_ratio_14": round(efficiency_ratio, 3),
        "obv_slope_20": round(obv_slope, 4) if obv_slope is not None else None,
        "stage": stage, "stage_fa": stage_fa,
        "confidence": confidence,
        "confidence_label_fa": "بسیار بالا" if confidence >= 85 else "بالا" if confidence >= 70 else "متوسط" if confidence >= 50 else "پایین",
        "higher_timeframe_alignment": "aligned" if higher_alignment > 0 else "opposed" if higher_alignment < 0 else "neutral_or_unknown",
        "exhaustion_evidence": exhaustion_evidence,
        "exhaustion_confirmed": exhaustion_confirmed,
        "evidence_fa": reasons,
        "closed_candles": len(candles),
    }




def _independent_direction_confirmation(info: dict[str, Any], proposed: str) -> bool:
    """Require a structural vote and at least one independent technical-family vote."""
    sign = 1 if proposed == "bullish" else -1 if proposed == "bearish" else 0
    if not sign:
        return False
    structure = 1 if info.get("structure_direction") == "bullish" else (-1 if info.get("structure_direction") == "bearish" else 0)
    breakout = 1 if info.get("structure_breakout") == "bullish" else (-1 if info.get("structure_breakout") == "bearish" else 0)
    slope = info.get("ema20_slope_atr_6bars") or 0
    ema = 1 if slope > 0.025 else -1 if slope < -0.025 else 0
    plus_di, minus_di = info.get("plus_di14") or 0, info.get("minus_di14") or 0
    adx = info.get("adx14") or 0
    dmi = 1 if plus_di > minus_di + 2 and adx >= 16 else (-1 if minus_di > plus_di + 2 and adx >= 16 else 0)
    st = 1 if info.get("supertrend_direction") == "bullish" else (-1 if info.get("supertrend_direction") == "bearish" else 0)
    return (structure == sign or breakout == sign) and any(vote == sign for vote in (ema, dmi, st))


def _apply_direction_confidence_gate(info: dict[str, Any], previous_accepted: str | None = None) -> dict[str, Any]:
    """Model B: confidence>=50 is necessary, never sufficient, for a direction flip."""
    candidate = info.get("direction", "neutral")
    previous = previous_accepted if previous_accepted in ("bullish", "bearish") else "neutral"
    confidence = info.get("confidence")
    confirmation = _independent_direction_confirmation(info, candidate)
    if candidate == "neutral":
        accepted, reason = "neutral", "candidate_neutral"
    elif candidate == previous:
        accepted, reason = previous, "direction_maintained"
    elif confidence is not None and confidence >= 50 and confirmation:
        accepted, reason = candidate, "confidence_and_independent_confirmation"
    else:
        accepted = previous
        reason = "confidence_below_50" if confidence is None or confidence < 50 else "independent_confirmation_missing"
    result = dict(info)
    result["candidate_direction"] = candidate
    result["direction"] = accepted
    result["direction_fa"] = "صعودی" if accepted == "bullish" else "نزولی" if accepted == "bearish" else "خنثی"
    result["direction_gate"] = {
        "model": "B_confidence50_plus_independent_confirmation",
        "minimum_confidence_for_flip": 50,
        "confidence_is_necessary_not_sufficient": True,
        "previous_accepted_direction": previous,
        "candidate_direction": candidate,
        "independent_confirmation": confirmation,
        "accepted_direction": accepted,
        "reason": reason,
    }
    return result


def analyze_btc_market_regime(candles_1h: list[dict], candles_4h: list[dict], previous_accepted_direction: str | None = None) -> dict[str, Any]:
    """Return BTC 1H lifecycle plus independent 4H background; closed candles only."""
    four_hour = _classify_timeframe(candles_4h)
    higher_direction = four_hour.get("direction")
    one_hour = _classify_timeframe(candles_1h, higher_direction)
    if one_hour.get("status") == "ok":
        one_hour = _apply_direction_confidence_gate(one_hour, previous_accepted_direction)
    one_hour["last_closed_candle_time"] = candles_1h[-1].get("time") if candles_1h else None
    four_hour["last_closed_candle_time"] = candles_4h[-1].get("time") if candles_4h else None
    return {
        "status": "ok" if one_hour.get("status") == "ok" else one_hour.get("status"),
        "mode": "directional_scan_gate",
        "timeframes": {"1h": one_hour, "4h": four_hour},
        "method": "confirmed_swings+EMA20/50/200+ADX_DI+Supertrend10_3+MACD+RSI+OBV+ATR",
    }
