"""NEXUS FUTURES Engine 2 — BTC-gated 1H pullback-continuation discovery.

Asset admission requires a confirmed 1H pullback/base structure, a directional
15m SQZMOM trigger, non-exhausted 1H fatigue, direction-aligned 1H RSI, and
the existing daily/4H trend permissions. Support/resistance-box origin is not
required. ADX/ER on 1D and 6H rank admitted assets only; directional daily
top-10 movers receive first priority within the eligible pool. Up to 20
candidates are handed to the integrated signal monitor for at most 60 minutes.
"""
from __future__ import annotations

from typing import Any
from math import log1p
from datetime import datetime, timezone

from .fatigue_guard import evaluate_hourly_fatigue
from .engine1 import _rsi_signal_pair


SCHEMA_VERSION = "nexus.engine2.smc-selection.v12"
MAX_CANDIDATES = 20
ONE_HOUR_MS = 3_600_000
FIFTEEN_MINUTES_MS = 15 * 60_000
MAX_HOURLY_CANDLE_AGE_MS = 3 * ONE_HOUR_MS
MAX_15M_CANDLE_AGE_MS = 3 * FIFTEEN_MINUTES_MS


def _number(value: Any) -> float | None:
    if isinstance(value, bool):
        return None
    try:
        result = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    return result if result == result and abs(result) != float("inf") else None


def _is_directional_trend_leader(asset: dict[str, Any], direction: str) -> bool:
    """Require a confirmed daily + 4H trend in the permitted market direction."""
    daily = asset.get("daily_trend") or {}
    frames = asset.get("timeframes") or {}
    four_hour = frames.get("4h") or {}
    daily_stage = str(daily.get("trend_stage") or "").lower()
    four_hour_stage = str(four_hour.get("trend_stage") or "").lower()
    daily_ok = (
        str(daily.get("direction") or "").lower() == direction
        and daily_stage in ("persistent", "developing")
        and daily.get("range_like") is not True
        and daily.get("late_or_extended") is not True
    )
    four_hour_score = _number(four_hour.get("trend_score"))
    four_hour_score_ok = (
        four_hour_score is not None
        and (four_hour_score >= 35 if direction == "bullish" else four_hour_score <= -35)
    )
    four_hour_ok = (
        str(four_hour.get("status") or "").lower() == "ok"
        and str(four_hour.get("direction") or "").lower() == direction
        and four_hour_stage in ("strong_trend", "developing_trend")
        and four_hour_score_ok
    )
    return bool(daily_ok and four_hour_ok)


def _four_hour_trend_aligned(asset: dict[str, Any], direction: str) -> bool:
    """Confirm a directional 4H trend before classifying a 1H pullback."""
    four_hour = ((asset.get("timeframes") or {}).get("4h") or {})
    score = _number(four_hour.get("trend_score"))
    score_ok = score is not None and (
        score >= 35 if direction == "bullish" else score <= -35
    )
    return bool(
        direction in ("bullish", "bearish")
        and four_hour.get("status") == "ok"
        and str(four_hour.get("direction") or "").lower() == direction
        and str(four_hour.get("trend_stage") or "").lower()
            in ("strong_trend", "developing_trend")
        and score_ok
    )


def _hourly_pullback_setup(
    asset: dict[str, Any], direction: str, price: float | None,
) -> dict[str, Any]:
    """Find a controlled 1H retracement near EMA20 or EMA50 in a 4H trend."""
    hourly = ((asset.get("timeframes") or {}).get("1h") or {})
    ema = hourly.get("ema") or {}
    ema20, ema50 = _number(ema.get("ema20")), _number(ema.get("ema50"))
    atr = _number(hourly.get("atr14"))
    empty = {
        "qualified": False, "timeframe": "1h", "direction": direction,
        "price": price, "ema20": ema20, "ema50": ema50, "atr14": atr,
        "nearest_ema_distance_atr": None, "reason": "missing_1h_price_ema_or_atr",
    }
    if price is None or ema20 is None or ema50 is None or atr is None or atr <= 0:
        return empty
    stacked = ema20 > ema50 if direction == "bullish" else ema20 < ema50
    if not stacked:
        return {**empty, "reason": "1h_ema20_ema50_not_stacked_in_market_direction"}
    distance20 = abs(price - ema20) / atr
    distance50 = abs(price - ema50) / atr
    nearest = min(distance20, distance50)
    bounded = (
        price >= ema50 - 0.25 * atr and price <= ema20 + 0.15 * atr
        if direction == "bullish" else
        price <= ema50 + 0.25 * atr and price >= ema20 - 0.15 * atr
    )
    qualified = nearest <= 0.75 and bounded
    return {
        "qualified": bool(qualified), "timeframe": "1h", "direction": direction,
        "price": price, "ema20": ema20, "ema50": ema50, "atr14": atr,
        "distance_to_ema20_atr": round(distance20, 4),
        "distance_to_ema50_atr": round(distance50, 4),
        "nearest_ema_distance_atr": round(nearest, 4),
        "max_nearest_ema_distance_atr": 0.75,
        "reason": None if qualified else "price_not_near_1h_ema20_or_ema50_pullback_zone",
    }


def _hourly_candles_fresh(candles: list[dict[str, Any]], now_ms: int) -> bool:
    """Reject missing, future-dated or stale 1H data; last closed candle may be up to 3h old."""
    if not candles:
        return False
    try:
        age_ms = now_ms - int(candles[-1].get("time") or 0)
    except (TypeError, ValueError, OverflowError):
        return False
    return -5 * 60 * 1000 <= age_ms <= MAX_HOURLY_CANDLE_AGE_MS


def _hourly_candles(asset: dict[str, Any]) -> list[dict[str, Any]]:
    """Validated, deduplicated and contiguous closed 1H OHLCV supplied by Engine 1."""
    raw = asset.get("discovery_1h_candles")
    if not isinstance(raw, list):
        return []
    rows = []
    for item in raw[-240:]:
        if not isinstance(item, dict):
            continue
        row = {key: _number(item.get(key)) for key in
               ("time", "open", "high", "low", "close", "volume")}
        if any(row[key] is None for key in ("time", "open", "high", "low", "close")):
            continue
        if row["high"] < max(row["open"], row["close"], row["low"]):
            continue
        if row["low"] > min(row["open"], row["close"], row["high"]):
            continue
        row["time"] = int(row["time"])
        row["volume"] = max(0.0, row["volume"] or 0.0)
        rows.append(row)
    unique = {row["time"]: row for row in rows}
    ordered = [unique[key] for key in sorted(unique)][-240:]
    if not ordered:
        return []
    contiguous = [ordered[-1]]
    for row in reversed(ordered[:-1]):
        if contiguous[-1]["time"] - row["time"] != ONE_HOUR_MS:
            break
        contiguous.append(row)
    return list(reversed(contiguous))



def _quarter_hour_candles(asset: dict[str, Any]) -> list[dict[str, Any]]:
    """Validated, deduplicated and contiguous closed 15m OHLCV supplied by Engine 1."""
    raw = asset.get("discovery_15m_candles")
    if not isinstance(raw, list):
        return []
    rows = []
    for item in raw[-480:]:
        if not isinstance(item, dict):
            continue
        row = {key: _number(item.get(key)) for key in
               ("time", "open", "high", "low", "close", "volume")}
        if any(row[key] is None for key in ("time", "open", "high", "low", "close")):
            continue
        if row["high"] < max(row["open"], row["close"], row["low"]):
            continue
        if row["low"] > min(row["open"], row["close"], row["high"]):
            continue
        row["time"] = int(row["time"])
        row["volume"] = max(0.0, row["volume"] or 0.0)
        rows.append(row)
    unique = {row["time"]: row for row in rows}
    ordered = [unique[key] for key in sorted(unique)][-480:]
    if not ordered:
        return []
    contiguous = [ordered[-1]]
    for row in reversed(ordered[:-1]):
        if contiguous[-1]["time"] - row["time"] != FIFTEEN_MINUTES_MS:
            break
        contiguous.append(row)
    return list(reversed(contiguous))



SQZMOM_LENGTH = 20
SQZMOM_TRIGGER_LOOKBACK_BARS = 5


def _sqzmom_histogram_series(candles: list[dict[str, Any]], length: int = SQZMOM_LENGTH) -> list[float]:
    """LazyBear SQZMOM regression histogram series, matching Engine 1's _sqzmom."""
    if len(candles) < 2 * length:
        return []
    source: list[float] = []
    closes = [float(row["close"]) for row in candles]
    for end in range(length - 1, len(candles)):
        window = candles[end - length + 1:end + 1]
        highest = max(float(row["high"]) for row in window)
        lowest = min(float(row["low"]) for row in window)
        mean_close = sum(float(row["close"]) for row in window) / length
        source.append(closes[end] - ((highest + lowest) / 2.0 + mean_close) / 2.0)
    histogram: list[float] = []
    x_mean = (length - 1) / 2.0
    denominator = sum((i - x_mean) ** 2 for i in range(length))
    for end in range(length - 1, len(source)):
        values = source[end - length + 1:end + 1]
        y_mean = sum(values) / length
        slope = sum((i - x_mean) * (values[i] - y_mean) for i in range(length)) / denominator
        histogram.append(y_mean + slope * (length - 1 - x_mean))
    return histogram


def _sqzmom_reversal_trigger(
    candles: list[dict[str, Any]], direction: str,
    lookback_bars: int = SQZMOM_TRIGGER_LOOKBACK_BARS,
) -> dict[str, Any]:
    """Detect a five-closed-bar SQZMOM histogram turn; zero-line position is irrelevant."""
    empty = {
        "qualified": False, "direction": direction, "timeframe": "15m",
        "lookback_closed_candles": lookback_bars, "shape": None,
        "pivot_value": None, "pivot_candle_time": None, "age_bars": None,
        "histogram": None, "reason": "no_confirmed_sqzmom_reversal_in_last_five_closed_candles",
    }
    if direction not in ("bullish", "bearish") or len(candles) < 2 * SQZMOM_LENGTH:
        return {**empty, "reason": "insufficient_sqzmom_history_or_direction"}
    values = _sqzmom_histogram_series(candles)
    if len(values) < 3:
        return {**empty, "reason": "insufficient_sqzmom_histogram"}
    first_candle_index = len(candles) - len(values)
    first_pivot = max(1, len(values) - lookback_bars + 1)
    last_pivot = len(values) - 2
    pivots = []
    for i in range(first_pivot, last_pivot + 1):
        previous, current, following = values[i - 1], values[i], values[i + 1]
        if direction == "bullish" and previous > current < following:
            pivots.append((i, "V_trough"))
        elif direction == "bearish" and previous < current > following:
            pivots.append((i, "inverted_V_peak"))
    if not pivots:
        return {**empty, "histogram": values[-1]}
    pivot_index, shape = pivots[-1]
    pivot_candle_index = first_candle_index + pivot_index
    age = len(candles) - 1 - pivot_candle_index
    current_value = values[-1]
    turned = current_value > values[pivot_index] if direction == "bullish" else current_value < values[pivot_index]
    if not turned or age > lookback_bars - 1:
        return {**empty, "histogram": current_value, "reason": "sqzmom_pivot_not_confirmed_or_outside_five_bar_window"}
    candle_time = candles[pivot_candle_index].get("time")
    return {
        "qualified": True, "direction": direction, "timeframe": "15m",
        "lookback_closed_candles": lookback_bars, "shape": shape,
        "pivot_value": round(values[pivot_index], 10),
        "pivot_candle_time": candle_time, "age_bars": age,
        "histogram": round(current_value, 10),
        "histogram_previous": round(values[-2], 10),
        "event_id": "sqzmom15:{}:{}".format(direction, candle_time),
        "confirmation": "five_bar_histogram_contraction_then_directional_expansion",
        "zero_line_position_required": False, "reason": None,
    }
def _quarter_hour_candles_fresh(candles: list[dict[str, Any]], now_ms: int) -> bool:
    """Reject missing, future-dated or stale 15m data; allow at most three closed bars of age."""
    if not candles:
        return False
    try:
        age_ms = now_ms - int(candles[-1].get("time") or 0)
    except (TypeError, ValueError, OverflowError):
        return False
    return -2 * 60 * 1000 <= age_ms <= MAX_15M_CANDLE_AGE_MS


def _hourly_trend_direction(candles: list[dict[str, Any]]) -> str:
    """Match Engine 1's 1H direction rule: EMA20/EMA50 alignment plus six-bar slope."""
    closes = [_number(row.get("close")) for row in candles if isinstance(row, dict)]
    if len(closes) < 55 or any(value is None for value in closes):
        return "unknown"
    values = [float(value) for value in closes]
    ema20, ema50 = _ema(values, 20), _ema(values, 50)
    if not ema20 or not ema50:
        return "unknown"
    momentum_6 = (values[-1] / values[-7] - 1.0) if values[-7] else 0.0
    if ema20[-1] > ema50[-1] and momentum_6 > 0:
        return "bullish"
    if ema20[-1] < ema50[-1] and momentum_6 < 0:
        return "bearish"
    return "neutral"

def _clamp(value: float, low: float = 0.0, high: float = 1.0) -> float:
    return max(low, min(high, value))


def _true_ranges(candles: list[dict[str, Any]]) -> list[float]:
    out = []
    for i in range(1, len(candles)):
        c, p = candles[i], candles[i - 1]
        out.append(max(c["high"] - c["low"],
                       abs(c["high"] - p["close"]),
                       abs(c["low"] - p["close"])))
    return out


def _e2_atr(candles: list[dict[str, Any]], period: int = 14) -> float | None:
    tr = _true_ranges(candles)
    return sum(tr[-period:]) / period if len(tr) >= period else None

MAX_FAVORABLE_LEVEL_EXTENSION_ATR = 0.75
MAX_COUNTER_MOVE_ATR = 0.50


def _classify_level_position(
    candles: list[dict[str, Any]], price: float, direction: str,
    zone_low: float, zone_high: float, atr: float,
) -> dict[str, Any]:
    """Require price to remain inside the permitted timeframe-specific support/resistance box."""
    if direction not in ("bullish", "bearish") or atr <= 0 or zone_high <= zone_low:
        return {"eligible": False, "state": "unknown", "reason": "invalid_level_geometry"}
    if direction == "bullish" and price < zone_low:
        return {"eligible": False, "state": "wrong_side", "reason": "price_below_bullish_support"}
    if direction == "bearish" and price > zone_high:
        return {"eligible": False, "state": "wrong_side", "reason": "price_above_bearish_resistance"}

    # Measure proximity from the box midpoint (not its near edge).
    # The signed value is positive only when price is beyond the midpoint
    # in the permitted direction; the absolute coefficient is reported too.
    box_center = (zone_low + zone_high) / 2.0
    signed_center_distance_atr = ((price - box_center) / atr if direction == "bullish"
                                  else (box_center - price) / atr)
    center_distance_atr = abs(price - box_center) / atr
    # A price that is still inside the allowed box is not an extension,
    # even when it is on the signal-facing side of the midpoint. The ATR
    # distance is measured from the box center only after price exits the box.
    outside_favorable_edge = (
        price > zone_high if direction == "bullish" else price < zone_low
    )
    extension = max(0.0, signed_center_distance_atr) if outside_favorable_edge else 0.0
    recent = candles[-6:] if len(candles) >= 6 else candles
    last = candles[-1] if candles else {}
    previous = candles[-2] if len(candles) >= 2 else {}
    end_close = last.get("close")
    last_directional = bool(previous and (
        (last.get("close", 0) > last.get("open", 0) and last.get("close", 0) > previous.get("close", 0))
        if direction == "bullish" else
        (last.get("close", 0) < last.get("open", 0) and last.get("close", 0) < previous.get("close", 0))
    ))
    last_counter_directional = bool(previous and (
        (last.get("close", 0) < last.get("open", 0) and last.get("close", 0) < previous.get("close", 0))
        if direction == "bullish" else
        (last.get("close", 0) > last.get("open", 0) and last.get("close", 0) > previous.get("close", 0))
    ))
    start_close = recent[0].get("close") if recent else None
    move_3bar_atr = ((end_close - start_close) / atr if direction == "bullish"
                     else (start_close - end_close) / atr) if start_close is not None and end_close is not None else 0.0
    moving_toward = bool(last_directional and move_3bar_atr >= 0.05)
    counter_move_atr = 0.0
    if len(recent) >= 2 and end_close is not None:
        if direction == "bullish":
            counter_move_atr = max(0.0, (max(x.get("high", x.get("close", 0)) for x in recent) - end_close) / atr)
        else:
            counter_move_atr = max(0.0, (end_close - min(x.get("low", x.get("close", 0)) for x in recent)) / atr)
    prior_favorable_departure = bool(recent and (
        max(x.get("high", x.get("close", 0)) for x in recent) > zone_high + 0.15 * atr
        if direction == "bullish" else
        min(x.get("low", x.get("close", 0)) for x in recent) < zone_low - 0.15 * atr
    ))
    # Once price has departed favorably, reject the first confirmed counter-direction
    # candle; the ATR threshold remains a secondary guard for a deeper pullback.
    counter_correction = bool(prior_favorable_departure and (
        last_counter_directional or
        (counter_move_atr >= MAX_COUNTER_MOVE_ATR and not last_directional)
    ))
    if outside_favorable_edge:
        state, reason, eligible = "outside_allowed_level_box", "price_outside_allowed_level_box", False
    elif counter_correction:
        state, reason, eligible = "counter_correction", "directional_departure_already_correcting", False
    elif moving_toward:
        state, reason, eligible = "inside_box_directional_start", None, True
    else:
        state, reason, eligible = "inside_box_range", None, True
    proximity_score = {
        "inside_box_range": 8.0,
        "inside_box_directional_start": 16.0,
        "initial_directional_move": 17.0,
        "early_directional_exit": 20.0,
    }.get(state, 0.0)
    if extension > 0 and eligible:
        proximity_score *= max(0.0, 1.0 - extension / MAX_FAVORABLE_LEVEL_EXTENSION_ATR * 0.35)
    return {
        "eligible": eligible, "state": state, "reason": reason,
        "distance_atr": round(center_distance_atr, 4),
        "center_distance_atr": round(center_distance_atr, 4),
        "signed_center_distance_atr": round(signed_center_distance_atr, 4),
        "extension_atr": round(extension, 4),
        "counter_move_atr": round(counter_move_atr, 4), "move_3bar_atr": round(move_3bar_atr, 4),
        "moving_toward_signal": moving_toward, "last_closed_candle_directional": last_directional,
        "last_closed_candle_counter_directional": last_counter_directional,
        "proximity_score": round(proximity_score, 3),
        "max_favorable_extension_atr": MAX_FAVORABLE_LEVEL_EXTENSION_ATR,
    }



def _hourly_swing_zone(
    asset: dict[str, Any], direction: str, require_price_inside: bool = True,
) -> dict[str, Any]:
    """Discover the active 1H support/resistance box and its current price position."""
    if direction not in ("bullish", "bearish"):
        return {"qualified": False, "timeframe": "1h", "reason": "direction_unavailable"}
    candles = _hourly_candles(asset)
    now_ms = int(datetime.now(timezone.utc).timestamp() * 1000)
    if not _hourly_candles_fresh(candles, now_ms):
        return {"qualified": False, "timeframe": "1h", "reason": "1h_candles_stale_or_missing"}
    price = _number(asset.get("last_price")) or _number(asset.get("last_closed_price"))
    if len(candles) < 60 or price is None or price <= 0:
        return {"qualified": False, "timeframe": "1h", "reason": "insufficient_closed_1h_ohlcv"}
    atr = _e2_atr(candles, 14)
    if atr is None or atr <= 0:
        return {"qualified": False, "timeframe": "1h", "reason": "1h_atr_unavailable"}
    window = candles[-168:]
    side = "low" if direction == "bullish" else "high"
    observations = [{"index": i, "price": float(bar[side])} for i, bar in enumerate(window)]
    observations.sort(key=lambda item: item["price"])
    clusters: list[dict[str, Any]] = []
    for point in observations:
        target = next((cluster for cluster in clusters
                       if abs(cluster["mean"] - point["price"]) <= 0.45 * atr), None)
        if target is None:
            target = {"points": [], "mean": point["price"]}
            clusters.append(target)
        target["points"].append(point)
    candidates, rejected = [], []
    for cluster in clusters:
        chronological = sorted(cluster["points"], key=lambda item: item["index"])
        independent = []
        for point in chronological:
            if independent and point["index"] - independent[-1]["index"] < 4:
                old = independent[-1]
                if ((side == "low" and point["price"] < old["price"]) or
                        (side == "high" and point["price"] > old["price"])):
                    independent[-1] = point
            else:
                independent.append(point)
        if len(independent) < 2:
            continue
        level = sum(item["price"] for item in independent) / len(independent)
        age = len(window) - 1 - independent[-1]["index"]
        if age > 120:
            continue
        inward_width = max(0.65 * atr, min(1.10 * atr, 0.0075 * price))
        outward_buffer = 0.12 * atr
        if side == "low":
            zone_low, zone_high = level - outward_buffer, level + inward_width
            invalidated = any(row["close"] < zone_low - 0.20 * atr
                              for row in window[independent[-1]["index"] + 1:])
            location = "1h_support"
        else:
            zone_low, zone_high = level - inward_width, level + outward_buffer
            invalidated = any(row["close"] > zone_high + 0.20 * atr
                              for row in window[independent[-1]["index"] + 1:])
            location = "1h_resistance"
        if invalidated:
            continue
        reactions = []
        for point in independent:
            future = window[point["index"] + 1:min(len(window), point["index"] + 9)]
            if not future:
                continue
            reaction = ((max(row["high"] for row in future) - point["price"]) / atr
                        if side == "low" else
                        (point["price"] - min(row["low"] for row in future)) / atr)
            reactions.append(max(0.0, reaction))
        average_reaction = sum(reactions) / len(reactions) if reactions else 0.0
        position = _classify_level_position(candles, price, direction, zone_low, zone_high, atr)
        if require_price_inside and not position.get("eligible"):
            rejected.append(position.get("reason") or "price_outside_1h_support_resistance_box")
            continue
        touch_score = 18.0 * _clamp(len(independent) / 4.0)
        reaction_score = 14.0 * _clamp(average_reaction / 1.8)
        freshness_score = 10.0 * _clamp(1.0 - age / 120.0)
        score = min(100.0, touch_score + reaction_score + freshness_score
                    + float(position.get("proximity_score") or 0.0))
        if score < 18.0:
            continue
        candidates.append({
            "qualified": True, "timeframe": "1h", "location": location,
            "zone_low": zone_low, "zone_high": zone_high,
            "box_center": (zone_low + zone_high) / 2.0, "level": level,
            "age_bars": age, "age_hours": age, "age_minutes": age * 60,
            "distance_atr": position.get("distance_atr"),
            "center_distance_atr": position.get("center_distance_atr"),
            "signed_center_distance_atr": position.get("signed_center_distance_atr"),
            "atr": atr, "price": price, "touch_count": len(independent),
            "average_rejection_atr": average_reaction, "zone_score": round(score, 2),
            "selection_score": round(score + 5.0 * _clamp(1.0 - age / 120.0), 3),
            "price_position": position.get("state"), "level_position": position,
            "price_box_rule": "mandatory_price_inside_original_1h_support_resistance_box",
            "reason": position.get("reason"),
        })
    if not candidates:
        return {"qualified": False, "timeframe": "1h",
                "reason": rejected[0] if rejected else "no_structural_1h_support_resistance_box"}
    return max(candidates, key=lambda item: item["selection_score"])




def _e2_dmi_adx(candles: list[dict[str, Any]], period: int = 14) -> dict[str, float | None]:
    if len(candles) < period * 2 + 1:
        return {"plus_di": None, "minus_di": None, "adx": None}
    plus_dm, minus_dm, tr = [], [], []
    for i in range(1, len(candles)):
        c, p = candles[i], candles[i - 1]
        up, down = c["high"] - p["high"], p["low"] - c["low"]
        plus_dm.append(up if up > down and up > 0 else 0.0)
        minus_dm.append(down if down > up and down > 0 else 0.0)
        tr.append(max(c["high"] - c["low"], abs(c["high"] - p["close"]),
                      abs(c["low"] - p["close"])))
    ps, ms, ts = sum(plus_dm[:period]), sum(minus_dm[:period]), sum(tr[:period])
    dx = []
    for i in range(period, len(tr)):
        ps += plus_dm[i] - ps / period
        ms += minus_dm[i] - ms / period
        ts += tr[i] - ts / period
        pdi, mdi = (100 * ps / ts, 100 * ms / ts) if ts else (0.0, 0.0)
        dx.append(100 * abs(pdi - mdi) / (pdi + mdi) if pdi + mdi else 0.0)
    if len(dx) < period:
        return {"plus_di": None, "minus_di": None, "adx": None}
    adx = sum(dx[:period]) / period
    for value in dx[period:]:
        adx = (adx * (period - 1) + value) / period
    return {
        "plus_di": 100 * ps / ts if ts else 0.0,
        "minus_di": 100 * ms / ts if ts else 0.0,
        "adx": adx,
    }


def _e2_efficiency_ratio(closes: list[float], period: int = 14) -> float | None:
    if len(closes) < period + 1:
        return None
    w = closes[-period-1:]
    path = sum(abs(w[i] - w[i-1]) for i in range(1, len(w)))
    return abs(w[-1] - w[0]) / path if path else 0.0


def _e2_rsi(closes: list[float], period: int = 14) -> float | None:
    if len(closes) <= period:
        return None
    changes = [closes[i] - closes[i-1] for i in range(1, len(closes))]
    gains, losses = [max(x, 0.0) for x in changes], [max(-x, 0.0) for x in changes]
    ag, al = sum(gains[:period]) / period, sum(losses[:period]) / period
    for i in range(period, len(gains)):
        ag = (ag * (period-1) + gains[i]) / period
        al = (al * (period-1) + losses[i]) / period
    return 100.0 if al == 0 and ag > 0 else 50.0 if al == 0 else 100 - 100/(1 + ag/al)


def _ema(values: list[float], period: int) -> list[float]:
    if len(values) < period:
        return []
    alpha = 2.0 / (period + 1.0)
    value = sum(values[:period]) / period
    result = [value]
    for x in values[period:]:
        value = alpha*x + (1-alpha)*value
        result.append(value)
    return result


def _e2_macd(closes: list[float]) -> dict[str, float | None]:
    if len(closes) < 35:
        return {"line": None, "signal": None, "histogram": None, "histogram_previous": None}
    fast, slow = _ema(closes, 12), _ema(closes, 26)
    line = [a-b for a, b in zip(fast[-len(slow):], slow)]
    sig = _ema(line, 9)
    if not sig:
        return {"line": None, "signal": None, "histogram": None, "histogram_previous": None}
    return {"line": line[-1], "signal": sig[-1], "histogram": line[-1]-sig[-1],
            "histogram_previous": line[-2]-sig[-2] if len(sig) > 1 else None}


def _e2_cmf(candles: list[dict[str, Any]], period: int = 20) -> float | None:
    rows = candles[-period:]
    if len(rows) < period:
        return None
    volume_sum = sum(row.get("volume") or 0.0 for row in rows)
    if volume_sum <= 0:
        return None
    flow = 0.0
    for row in rows:
        span = row["high"] - row["low"]
        multiplier = ((2*row["close"] - row["high"] - row["low"]) / span) if span > 0 else 0.0
        flow += multiplier * (row.get("volume") or 0.0)
    return flow / volume_sum


def _aligned(direction: str, plus: Any, minus: Any) -> bool | None:
    p, m = _number(plus), _number(minus)
    if p is None or m is None:
        return None
    return p > m if direction == "bullish" else m > p


def _approx_volume_profile(candles: list[dict[str, Any]], bins_count: int = 48) -> dict[str, Any]:
    """OHLCV-distributed volume-at-price approximation; not trade-level VP."""
    low = min(row["low"] for row in candles)
    high = max(row["high"] for row in candles)
    if high <= low:
        return {"poc": None, "hvn": [], "bin_size": None}
    size = (high-low)/bins_count
    bins = [0.0]*bins_count
    for row in candles:
        first = max(0, min(bins_count-1, int((row["low"]-low)/size)))
        last = max(0, min(bins_count-1, int((row["high"]-low)/size)))
        count = last-first+1
        for index in range(first, last+1):
            bins[index] += (row.get("volume") or 0.0)/count
    peak = max(bins)
    if peak <= 0:
        return {"poc": None, "hvn": [], "bin_size": size}
    poc_index = bins.index(peak)
    hvn = [low+(i+0.5)*size for i, value in enumerate(bins) if value >= peak*0.70]
    return {"poc": low+(poc_index+0.5)*size, "hvn": hvn, "bin_size": size}


def _quarter_hour_swing_zone(
    asset: dict[str, Any], direction: str, require_price_inside: bool = True,
) -> dict[str, Any]:
    """Discover 15m support/resistance boxes; selection requires inside-price by default.

    Charting may set require_price_inside=False to preserve the latest calculated
    historical box after price has moved away. This option is never used for admission.
    """
    if direction not in ("bullish", "bearish"):
        return {"qualified": False, "reason": "direction_unavailable"}
    candles = _quarter_hour_candles(asset)
    now_ms = int(datetime.now(timezone.utc).timestamp() * 1000)
    if not _quarter_hour_candles_fresh(candles, now_ms):
        return {"qualified": False, "reason": "15m_candles_stale_or_missing"}
    price = _number(asset.get("last_price")) or _number(asset.get("last_closed_price"))
    if len(candles) < 80 or price is None or price <= 0:
        return {"qualified": False, "reason": "insufficient_closed_15m_ohlcv"}
    atr = _e2_atr(candles, 14)
    if atr is None or atr <= 0:
        return {"qualified": False, "reason": "15m_atr_unavailable"}

    window = candles[-168:]
    side = "low" if direction == "bullish" else "high"
    profile = _approx_volume_profile(window)
    # Collect repeated tests of price areas. This is deliberately not a pivot
    # detector: no left/right-bar confirmation or delayed pivot admission.
    observations = []
    for i, bar in enumerate(window):
        level = bar["low"] if side == "low" else bar["high"]
        observations.append({"index": i, "price": level})
    observations.sort(key=lambda x: x["price"])

    clusters = []
    for point in observations:
        target = next((item for item in clusters
                       if abs(item["mean"] - point["price"]) <= 0.45 * atr), None)
        if target is None:
            target = {"points": [], "mean": point["price"]}
            clusters.append(target)
        target["points"].append(point)
    for cluster in clusters:
        chronological = sorted(cluster["points"], key=lambda x: x["index"])
        independent = []
        for point in chronological:
            if independent and point["index"] - independent[-1]["index"] < 4:
                # Keep the most extreme price from one continuous visit.
                old = independent[-1]
                if ((side == "low" and point["price"] < old["price"]) or
                        (side == "high" and point["price"] > old["price"])):
                    independent[-1] = point
            else:
                independent.append(point)
        cluster["points"] = independent
        cluster["mean"] = (sum(x["price"] for x in independent) / len(independent)
                           if independent else 0.0)

    candidates = []
    rejected_position_reasons = []
    for cluster in clusters:
        points = sorted(cluster["points"], key=lambda x: x["index"])
        if not points:
            continue
        level = cluster["mean"]
        age = len(window) - 1 - points[-1]["index"]
        if age > 120:
            continue
        inward_width = max(0.45 * atr, min(0.85 * atr, 0.0075 * price))
        outward_buffer = 0.12 * atr
        if side == "low":
            low_box, high_box = level - outward_buffer, level + inward_width
            invalidated = any(x["close"] < low_box - 0.20 * atr
                              for x in window[points[-1]["index"] + 1:])
            location = "15m_support"
        else:
            low_box, high_box = level - inward_width, level + outward_buffer
            invalidated = any(x["close"] > high_box + 0.20 * atr
                              for x in window[points[-1]["index"] + 1:])
            location = "15m_resistance"
        if invalidated:
            continue

        reactions = []
        for point in points:
            future = window[point["index"] + 1:min(len(window), point["index"] + 9)]
            if not future:
                continue
            reaction = ((max(x["high"] for x in future) - point["price"]) / atr
                        if side == "low" else
                        (point["price"] - min(x["low"] for x in future)) / atr)
            reactions.append(max(0.0, reaction))
        avg_reaction = sum(reactions) / len(reactions) if reactions else 0.0
        touch_score = 18.0 * _clamp(len(points) / 4.0)
        reaction_score = 14.0 * _clamp(avg_reaction / 1.8)
        freshness_score = 10.0 * _clamp(1.0 - age / 120.0)
        profile_prices = ([profile["poc"]] if profile.get("poc") is not None else []) + profile.get("hvn", [])
        profile_distance = min((abs(level - value) / atr for value in profile_prices), default=None)
        volume_score = 14.0 * _clamp(1.0 - profile_distance / 0.9) if profile_distance is not None else 0.0

        displacement = 0.0
        for j in range(max(0, points[-1]["index"] - 16), min(len(window) - 2, points[-1]["index"] + 1)):
            base = window[j]
            follow = window[j + 1:j + 4]
            if not follow:
                continue
            impulse = ((max(x["close"] for x in follow) - base["high"]) / atr
                       if side == "low" else
                       (base["low"] - min(x["close"] for x in follow)) / atr)
            displacement = max(displacement, impulse)
        displacement_score = 12.0 * _clamp(displacement / 1.5)

        anchor_rows = window[points[-1]["index"]:]
        v_sum = sum(x.get("volume") or 0.0 for x in anchor_rows)
        avwap = (sum(((x["high"] + x["low"] + x["close"]) / 3) * (x.get("volume") or 0.0)
                     for x in anchor_rows) / v_sum) if v_sum > 0 else None
        avwap_dist = abs(level - avwap) / atr if avwap is not None else None
        vwap_score = 7.0 * _clamp(1.0 - avwap_dist) if avwap_dist is not None else 0.0
        fib_segment = window[max(0, points[-1]["index"] - 72):points[-1]["index"] + 1]
        fib = None
        if fib_segment:
            if side == "low":
                hi = max(x["high"] for x in fib_segment)
                fib = hi - 0.618 * (hi - level)
            else:
                lo = min(x["low"] for x in fib_segment)
                fib = lo + 0.618 * (level - lo)
        fib_dist = abs(level - fib) / atr if fib is not None else None
        fib_score = 7.0 * _clamp(1.0 - fib_dist / 0.9) if fib_dist is not None else 0.0

        # Hard admission rule: the current price must be inside this exact support/resistance box.
        position = _classify_level_position(candles, price, direction, low_box, high_box, atr)
        if not position.get("eligible") and require_price_inside:
            rejected_position_reasons.append(position.get("reason") or "invalid_level_position")
            continue
        distance = position.get("distance_atr", 0.0)
        proximity_score = float(position.get("proximity_score") or 0.0)
        structural_score = (touch_score + reaction_score + freshness_score +
                            volume_score + displacement_score + vwap_score + fib_score)
        score = min(100.0, structural_score + proximity_score)
        if score < 18.0:
            continue

        candidates.append({
            "qualified": True, "timeframe": "15m", "location": location,
            "zone_low": low_box, "zone_high": high_box, "box_center": (low_box + high_box) / 2.0,
            "level": level,
            "pivot_price": None, "pivot_type": None, "pivot_shape": "price_interaction_cluster",
            "age_bars": age, "age_minutes": age * 15, "distance_atr": distance,
            "atr": atr, "price": price, "center_distance_atr": position.get("center_distance_atr"),
            "signed_center_distance_atr": position.get("signed_center_distance_atr"),
            "touch_count": len(points),
            "average_rejection_atr": avg_reaction, "zone_score": round(score, 2),
            "zone_strength": round(structural_score, 2),
            "selection_score": round(score + 5 * _clamp(1 - age / 120), 3),
            "last_pivot_index": None, "supply_demand_zone": None,
            "market_indicators": {
                "approx_volume_profile_poc": profile.get("poc"),
                "approx_volume_profile_hvn": profile.get("hvn", []),
                "zone_to_volume_profile_atr": profile_distance,
                "anchored_vwap": avwap, "zone_to_anchored_vwap_atr": avwap_dist,
                "fibonacci_0_618": fib, "zone_to_fibonacci_atr": fib_dist,
                "displacement_atr": displacement,
                "independent_price_tests": len(points), "lookback_15m_candles": len(window),
                "pivot_confirmation": "deferred_to_engine2_signal",
            },
            "price_position": position.get("state"),
            "level_position": position,
            "reason": position.get("reason"),
        })
    if not candidates:
        reason = rejected_position_reasons[0] if rejected_position_reasons else "no_structural_15m_price_area"
        return {"qualified": False, "reason": reason}
    return max(candidates, key=lambda x: x["selection_score"])



def _e2_dmi_adx(candles: list[dict[str, Any]], period: int = 14) -> dict[str, float | None]:
    if len(candles) < period * 2 + 1:
        return {"plus_di": None, "minus_di": None, "adx": None}
    plus_dm, minus_dm, tr = [], [], []
    for i in range(1, len(candles)):
        c, p = candles[i], candles[i - 1]
        up, down = c["high"] - p["high"], p["low"] - c["low"]
        plus_dm.append(up if up > down and up > 0 else 0.0)
        minus_dm.append(down if down > up and down > 0 else 0.0)
        tr.append(max(c["high"] - c["low"], abs(c["high"] - p["close"]),
                      abs(c["low"] - p["close"])))
    ps, ms, ts = sum(plus_dm[:period]), sum(minus_dm[:period]), sum(tr[:period])
    dx = []
    for i in range(period, len(tr)):
        ps += plus_dm[i] - ps / period
        ms += minus_dm[i] - ms / period
        ts += tr[i] - ts / period
        pdi, mdi = (100 * ps / ts, 100 * ms / ts) if ts else (0.0, 0.0)
        dx.append(100 * abs(pdi - mdi) / (pdi + mdi) if pdi + mdi else 0.0)
    if len(dx) < period:
        return {"plus_di": None, "minus_di": None, "adx": None}
    adx = sum(dx[:period]) / period
    for value in dx[period:]:
        adx = (adx * (period - 1) + value) / period
    return {
        "plus_di": 100 * ps / ts if ts else 0.0,
        "minus_di": 100 * ms / ts if ts else 0.0,
        "adx": adx,
    }

def _e2_efficiency_ratio(closes: list[float], period: int = 14) -> float | None:
    if len(closes) < period + 1:
        return None
    w = closes[-period-1:]
    path = sum(abs(w[i] - w[i-1]) for i in range(1, len(w)))
    return abs(w[-1] - w[0]) / path if path else 0.0

def _e2_rsi(closes: list[float], period: int = 14) -> float | None:
    if len(closes) <= period:
        return None
    changes = [closes[i] - closes[i-1] for i in range(1, len(closes))]
    gains, losses = [max(x, 0.0) for x in changes], [max(-x, 0.0) for x in changes]
    ag, al = sum(gains[:period]) / period, sum(losses[:period]) / period
    for i in range(period, len(gains)):
        ag = (ag * (period-1) + gains[i]) / period
        al = (al * (period-1) + losses[i]) / period
    return 100.0 if al == 0 and ag > 0 else 50.0 if al == 0 else 100 - 100/(1 + ag/al)

def _ema(values: list[float], period: int) -> list[float]:
    if len(values) < period:
        return []
    alpha = 2.0 / (period + 1.0)
    value = sum(values[:period]) / period
    result = [value]
    for x in values[period:]:
        value = alpha*x + (1-alpha)*value
        result.append(value)
    return result

def _e2_macd(closes: list[float]) -> dict[str, float | None]:
    if len(closes) < 35:
        return {"line": None, "signal": None, "histogram": None, "histogram_previous": None}
    fast, slow = _ema(closes, 12), _ema(closes, 26)
    line = [a-b for a, b in zip(fast[-len(slow):], slow)]
    sig = _ema(line, 9)
    if not sig:
        return {"line": None, "signal": None, "histogram": None, "histogram_previous": None}
    return {"line": line[-1], "signal": sig[-1], "histogram": line[-1]-sig[-1],
            "histogram_previous": line[-2]-sig[-2] if len(sig) > 1 else None}

def _e2_cmf(candles: list[dict[str, Any]], period: int = 20) -> float | None:
    rows = candles[-period:]
    if len(rows) < period:
        return None
    volume_sum = sum(row.get("volume") or 0.0 for row in rows)
    if volume_sum <= 0:
        return None
    flow = 0.0
    for row in rows:
        span = row["high"] - row["low"]
        multiplier = ((2*row["close"] - row["high"] - row["low"]) / span) if span > 0 else 0.0
        flow += multiplier * (row.get("volume") or 0.0)
    return flow / volume_sum

def _aligned(direction: str, plus: Any, minus: Any) -> bool | None:
    p, m = _number(plus), _number(minus)
    if p is None or m is None:
        return None
    return p > m if direction == "bullish" else m > p

def _hourly_reversal(asset: dict[str, Any], direction: str,
                     zone: dict[str, Any] | None = None) -> dict[str, Any]:
    """Moderate 1H directional-turn confirmation; at least 2 of 4 clues."""
    candles = _hourly_candles(asset)
    if len(candles) < 40:
        return {"qualified": False, "continuation_confirmed": False, "reason": "insufficient_confirmation_history"}
    closes = [x["close"] for x in candles]
    last, prev = candles[-1], candles[-2]
    rsi_now, rsi_prev = _e2_rsi(closes, 14), _e2_rsi(closes[:-1], 14)
    macd_now, macd_prev = _e2_macd(closes), _e2_macd(closes[:-1])
    cmf = _e2_cmf(candles, 20)
    # Candle must show directional response, but a small body is not disqualifying.
    candle_ok = last["close"] > prev["close"] if direction == "bullish" else last["close"] < prev["close"]
    rsi_ok = (rsi_now is not None and rsi_prev is not None and
              (rsi_now > rsi_prev and rsi_now >= 35 if direction == "bullish"
               else rsi_now < rsi_prev and rsi_now <= 65))
    hist, old_hist = macd_now.get("histogram"), macd_now.get("histogram_previous")
    macd_ok = (hist is not None and old_hist is not None and
               (hist > old_hist if direction == "bullish" else hist < old_hist))
    cmf_ok = cmf is not None and (cmf > -0.05 if direction == "bullish" else cmf < 0.05)
    checks = {"price_action": bool(candle_ok), "rsi_turn": bool(rsi_ok),
              "macd_histogram_turn": bool(macd_ok), "cmf_pressure": bool(cmf_ok)}
    momentum_count = int(checks["rsi_turn"])+int(checks["macd_histogram_turn"])
    count = sum(checks.values())
    confirmed = count >= 2 and momentum_count >= 1
    return {
        "qualified": confirmed, "continuation_confirmed": confirmed,
        "confirmation_count": count, "confirmations": checks,
        "rsi14": rsi_now, "cmf20": cmf,
        "macd_histogram": hist, "macd_histogram_previous": old_hist,
        "reason": None if confirmed else "waiting_for_two_moderate_turn_confirmations",
    }


def _hourly_continuation_structure(
    candles: list[dict[str, Any]], direction: str, atr: float | None,
) -> dict[str, Any]:
    """Require a recent 1H pullback, confirmed base pivot and first directional response."""
    empty = {"qualified": False, "timeframe": "1h", "direction": direction,
             "reason": "insufficient_1h_history_or_atr"}
    if direction not in ("bullish", "bearish") or len(candles) < 24 or atr is None or atr <= 0:
        return empty
    rows = candles[-24:]
    pivots = []
    for i in range(max(2, len(rows) - 8), len(rows) - 2):
        bar = rows[i]
        if direction == "bullish":
            is_pivot = (bar["low"] <= rows[i-1]["low"] and bar["low"] <= rows[i-2]["low"]
                        and bar["low"] < rows[i+1]["low"] and bar["low"] <= rows[i+2]["low"])
            prior = max(x["high"] for x in rows[max(0, i-12):i])
            depth = (prior - bar["low"]) / atr
            base = rows[i+1]["low"] > bar["low"] and rows[i+2]["low"] > bar["low"]
            response = rows[-1]["close"] > rows[-2]["close"] and rows[-1]["close"] > rows[-1]["open"]
            initial = (rows[-1]["close"] - bar["low"]) / atr
            pivot_price = bar["low"]
        else:
            is_pivot = (bar["high"] >= rows[i-1]["high"] and bar["high"] >= rows[i-2]["high"]
                        and bar["high"] > rows[i+1]["high"] and bar["high"] >= rows[i+2]["high"])
            prior = min(x["low"] for x in rows[max(0, i-12):i])
            depth = (bar["high"] - prior) / atr
            base = rows[i+1]["high"] < bar["high"] and rows[i+2]["high"] < bar["high"]
            response = rows[-1]["close"] < rows[-2]["close"] and rows[-1]["close"] < rows[-1]["open"]
            initial = (bar["high"] - rows[-1]["close"]) / atr
            pivot_price = bar["high"]
        if is_pivot:
            pivots.append({
                "index": i, "price": pivot_price, "time": bar.get("time"),
                "pullback_depth_atr": depth, "base_confirmed": base,
                "directional_response": response, "initial_move_atr": initial,
            })
    if not pivots:
        return {**empty, "reason": "no_recent_confirmed_base_pivot"}
    pivot = pivots[-1]
    age = len(rows) - 1 - pivot["index"]
    qualified = bool(
        pivot["pullback_depth_atr"] >= 0.35 and pivot["base_confirmed"]
        and pivot["directional_response"] and 0.05 <= pivot["initial_move_atr"] <= 1.50
        and age <= 5
    )
    return {
        "qualified": qualified, "timeframe": "1h", "direction": direction,
        "shape": "higher_lows_after_pullback" if direction == "bullish" else "lower_highs_after_pullback",
        "pivot_price": round(float(pivot["price"]), 10), "pivot_candle_time": pivot["time"],
        "pivot_age_bars": age, "pullback_depth_atr": round(float(pivot["pullback_depth_atr"]), 4),
        "initial_directional_move_atr": round(float(pivot["initial_move_atr"]), 4),
        "base_confirmed": bool(pivot["base_confirmed"]),
        "directional_response": bool(pivot["directional_response"]),
        "reason": None if qualified else "pullback_base_or_initial_directional_response_not_confirmed",
    }


def _six_hour_candles(candles: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Aggregate complete, contiguous 1H candles into UTC-aligned 6H bars."""
    buckets: dict[int, list[dict[str, Any]]] = {}
    bucket_ms = 6 * ONE_HOUR_MS
    for row in candles:
        buckets.setdefault(int(row["time"]) // bucket_ms, []).append(row)
    result = []
    for key in sorted(buckets):
        rows = sorted(buckets[key], key=lambda x: x["time"])
        if len(rows) != 6 or any(rows[i]["time"] - rows[i-1]["time"] != ONE_HOUR_MS for i in range(1, 6)):
            continue
        result.append({
            "time": rows[0]["time"], "open": rows[0]["open"],
            "high": max(x["high"] for x in rows), "low": min(x["low"] for x in rows),
            "close": rows[-1]["close"], "volume": sum(x.get("volume") or 0.0 for x in rows),
        })
    return result


def _directional_adx_er_priority(asset: dict[str, Any], direction: str) -> dict[str, Any]:
    """Continuous ranking score from directional ADX and ER on 1D and 6H only."""
    candles_1h = _hourly_candles(asset)
    candles_6h = _six_hour_candles(candles_1h)
    daily = asset.get("daily_trend") or {}
    d6 = _e2_dmi_adx(candles_6h, 14)
    closes_6h = [float(x["close"]) for x in candles_6h]
    er6 = _e2_efficiency_ratio(closes_6h, 14)
    erd = _number(daily.get("efficiency_ratio_14d"))
    if erd is None:
        erd = _number(daily.get("efficiency_ratio_7d"))
    sign = 1 if direction == "bullish" else -1

    def frame_score(adx: Any, plus: Any, minus: Any, er: Any, move: Any) -> dict[str, Any]:
        a, p, m, e, delta = map(_number, (adx, plus, minus, er, move))
        di_aligned = (p > m if sign > 0 else m > p) if p is not None and m is not None else None
        move_aligned = (delta * sign > 0) if delta is not None else None
        di_factor = 1.0 if di_aligned is True else 0.35 if di_aligned is False else 0.60
        er_factor = 1.0 if move_aligned is True else 0.35 if move_aligned is False else 0.60
        adx_part = _clamp((a or 0.0) / 40.0) * di_factor
        er_part = _clamp(e or 0.0) * er_factor
        return {
            "adx": a, "plus_di": p, "minus_di": m, "er": e,
            "di_aligned": di_aligned, "directional_efficiency_aligned": move_aligned,
            "score": round(50.0 * adx_part + 50.0 * er_part, 3),
        }

    daily_move = _number(daily.get("return_7d_pct"))
    if daily_move is None:
        daily_move = _number(daily.get("return_5d_pct"))
    six_move = closes_6h[-1] - closes_6h[-15] if len(closes_6h) >= 15 else None
    profiles = {
        "1d": frame_score(daily.get("adx14"), daily.get("plus_di14"), daily.get("minus_di14"), erd, daily_move),
        "6h": frame_score(d6.get("adx"), d6.get("plus_di"), d6.get("minus_di"), er6, six_move),
    }
    score = 0.60 * profiles["1d"]["score"] + 0.40 * profiles["6h"]["score"]
    return {
        "score": round(score, 3), "weights": {"1d": 0.60, "6h": 0.40},
        **profiles, "is_ranking_only": True, "mandatory_minimum": None,
    }


def _historical_hourly_range_pct(asset: dict[str, Any], lookback: int = 168) -> float | None:
    """Median hourly true-range percentage over closed 1H candles."""
    candles = _hourly_candles(asset)[-lookback:]
    if len(candles) < 24:
        return None
    values = []
    previous_close = None
    for candle in candles:
        close = _number(candle.get("close"))
        high = _number(candle.get("high"))
        low = _number(candle.get("low"))
        if close is None or close <= 0 or high is None or low is None:
            continue
        true_range = high - low
        if previous_close is not None:
            true_range = max(true_range, abs(high - previous_close), abs(low - previous_close))
        values.append(100.0 * true_range / close)
        previous_close = close
    if len(values) < 24:
        return None
    values.sort()
    return values[len(values) // 2]


def _hourly_structural_room_and_risk(
    candles: list[dict[str, Any]], direction: str, entry: float, atr_pct: float | None,
) -> dict[str, float | None]:
    """Measure runway to the nearest intact confirmed 1H swing zone and risk to the opposite swing."""
    if len(candles) < 12 or direction not in ("bullish", "bearish") or entry <= 0:
        return {"target": None, "stop": None, "room_pct": None, "risk_pct": None, "reward_risk": None}
    highs = [_number(row.get("high")) for row in candles[-96:]]
    lows = [_number(row.get("low")) for row in candles[-96:]]
    opens = [_number(row.get("open")) for row in candles[-96:]]
    closes = [_number(row.get("close")) for row in candles[-96:]]
    if any(value is None for series in (highs, lows, opens, closes) for value in series):
        return {"target": None, "stop": None, "room_pct": None, "risk_pct": None, "reward_risk": None}
    pivot_highs, pivot_lows = [], []
    for i in range(2, len(candles[-96:]) - 2):
        if highs[i] > max(highs[i-2:i]) and highs[i] >= max(highs[i+1:i+3]):
            pivot_highs.append(i)
        if lows[i] < min(lows[i-2:i]) and lows[i] <= min(lows[i+1:i+3]):
            pivot_lows.append(i)
    buffer = entry * max(0.0, float(atr_pct or 0.0)) / 100.0 * 0.25
    if direction == "bullish":
        target_levels = [
            max(opens[i], closes[i]) for i in pivot_highs
            if max(opens[i], closes[i]) > entry
            and not any(closes[j] > highs[i] for j in range(i + 1, len(closes)))
        ]
        stop_levels = [
            lows[i] - buffer for i in pivot_lows
            if lows[i] < entry
            and not any(closes[j] < lows[i] for j in range(i + 1, len(closes)))
        ]
        target = min(target_levels) if target_levels else None
        stop = max(stop_levels) if stop_levels else None
    else:
        target_levels = [
            min(opens[i], closes[i]) for i in pivot_lows
            if min(opens[i], closes[i]) < entry
            and not any(closes[j] < lows[i] for j in range(i + 1, len(closes)))
        ]
        stop_levels = [
            highs[i] + buffer for i in pivot_highs
            if highs[i] > entry
            and not any(closes[j] > highs[i] for j in range(i + 1, len(closes)))
        ]
        target = max(target_levels) if target_levels else None
        stop = min(stop_levels) if stop_levels else None
    room_pct = abs(target - entry) / entry * 100.0 if target is not None else None
    risk_pct = abs(entry - stop) / entry * 100.0 if stop is not None else None
    reward_risk = room_pct / risk_pct if room_pct is not None and risk_pct and risk_pct > 0 else None
    return {
        "target": target, "stop": stop, "room_pct": room_pct,
        "risk_pct": risk_pct, "reward_risk": reward_risk,
    }


def _nexus_12h_opportunity_score(
    asset: dict[str, Any], direction: str, zone: dict[str, Any],
    max_quote_volume: float, universe_median_range_pct: float | None,
) -> dict[str, Any]:
    """Rank already-qualified assets by trend quality and forward 12h opportunity.

    This is an opportunity score, not a calibrated probability. Admission rules
    remain exclusively in TrendIntelligenceEngine.run.
    """
    candles = _hourly_candles(asset)
    closes = [float(row["close"]) for row in candles if _number(row.get("close")) is not None]
    tfs = asset.get("timeframes") or {}
    h1, h4 = tfs.get("1h") or {}, tfs.get("4h") or {}
    adx_er_priority = _directional_adx_er_priority(asset, direction)
    h4_direction = str(h4.get("direction") or "").lower()
    h4_score = _number(h4.get("trend_score")) or 0.0
    structure = 10.0 if h4_direction == direction else 5.0 if h4_direction not in ("bullish", "bearish") else 0.0
    adx_score = 14.0 * _clamp(adx_er_priority.get("score", 0.0) / 100.0)
    er_score = 0.0

    # Daily and six-hour directional continuation strength. This is a ranking
    # input, not a probability estimate; admission separately requires a
    # healthy daily trend in the permitted direction.
    daily_return = _number((asset.get("daily_trend") or {}).get("return_24h_pct"))
    six_hour_return = _number((h1.get("momentum_pct") or {}).get("6bar"))
    direction_sign = 1.0 if direction == "bullish" else -1.0
    daily_momentum_score = 8.0 * _clamp((daily_return or 0.0) * direction_sign / 12.0)
    six_hour_momentum_score = 10.0 * _clamp((six_hour_return or 0.0) * direction_sign / 5.0)

    # 1H directional slope and acceleration.
    slope_score = 0.0
    if len(closes) >= 13:
        short_move = (closes[-1] / closes[-4] - 1.0) * (1 if direction == "bullish" else -1)
        prior_move = (closes[-4] / closes[-7] - 1.0) * (1 if direction == "bullish" else -1)
        slope_score = 6.0 * _clamp((short_move + max(0.0, short_move - prior_move)) / 0.025)
    cmf = _e2_cmf(candles, 20)
    cmf_score = 5.0 * _clamp(((cmf or 0.0) * (1 if direction == "bullish" else -1) + 0.15) / 0.30)

    macd = _e2_macd(closes) if len(closes) >= 40 else {}
    line, signal = _number(macd.get("line")), _number(macd.get("signal"))
    atr_pct = _historical_hourly_range_pct(asset, 24)
    macd_score = 0.0
    if line is not None and signal is not None and atr_pct and atr_pct > 0:
        gap_pct = abs(line - signal) / max(closes[-1], 1e-12) * 100.0
        distance_atr = gap_pct / atr_pct
        hist = _number(macd.get("histogram"))
        hist_prev = _number(macd.get("histogram_previous"))
        slope_ok = (hist is not None and hist_prev is not None and
                    (hist > hist_prev if direction == "bullish" else hist < hist_prev))
        pre_cross = (line < signal if direction == "bullish" else line > signal)
        if pre_cross and slope_ok:
            macd_score = 12.0 * _clamp(1.0 - distance_atr / 1.5)
        elif not pre_cross and gap_pct <= atr_pct * 0.25:
            macd_score = 7.0

    # Support/resistance zones do not gate admission, persistence, or ranking.
    reversal = _hourly_reversal(asset, direction)

    price = _number(asset.get("last_price")) or _number(asset.get("last_closed_price"))
    target_space_score = 0.0
    unused_move_score = 0.0
    risk_reward_score = 0.0
    structural = (
        _hourly_structural_room_and_risk(candles, direction, price, atr_pct)
        if price and price > 0 else
        {"target": None, "stop": None, "room_pct": None, "risk_pct": None, "reward_risk": None}
    )
    room_pct = structural.get("room_pct")
    reward_risk = structural.get("reward_risk")
    expected_12h_range_pct = max(0.0, (atr_pct or 0.0) * 12.0)
    if room_pct is not None and expected_12h_range_pct > 0:
        target_space_score = 10.0 * _clamp(room_pct / expected_12h_range_pct)
    if reward_risk is not None:
        risk_reward_score = 5.0 * _clamp(reward_risk / 3.0)
    if price and price > 0 and expected_12h_range_pct > 0 and candles:
        recent = candles[-24:]
        if direction == "bullish":
            directional_origin = min(
                (_number(row.get("low")) for row in recent if _number(row.get("low")) is not None),
                default=None,
            )
        else:
            directional_origin = max(
                (_number(row.get("high")) for row in recent if _number(row.get("high")) is not None),
                default=None,
            )
        consumed_move_pct = (
            abs(price - directional_origin) / price * 100.0
            if directional_origin is not None else None
        )
        if consumed_move_pct is not None:
            remaining_pct = max(0.0, expected_12h_range_pct - consumed_move_pct)
            unused_move_score = 5.0 * _clamp(
                remaining_pct / max(expected_12h_range_pct * 0.67, 0.1)
            )

    # Reward contracts with room to move over the requested 12h horizon.
    # The absolute 0.5% hourly-range reference prevents a uniformly quiet
    # eligible universe from hiding historically narrow assets.
    range_pct = _historical_hourly_range_pct(asset, 168)
    expected_range_score = 0.0
    low_range_penalty = 0.0
    if range_pct is not None:
        expected_12h_range_pct = max(0.0, range_pct * 12.0)
        expected_range_score = 15.0 * _clamp(
            log1p(expected_12h_range_pct) / log1p(12.0)
        )
        relative_penalty = (
            8.0 * _clamp((universe_median_range_pct - range_pct) / universe_median_range_pct)
            if universe_median_range_pct and universe_median_range_pct > 0 else 0.0
        )
        absolute_reference_hourly_range_pct = 0.5
        absolute_penalty = 8.0 * _clamp(
            (absolute_reference_hourly_range_pct - range_pct) / absolute_reference_hourly_range_pct
        )
        low_range_penalty = max(relative_penalty, absolute_penalty)

    # A name only enters the ranked shortlist if there is both a meaningful
    # structural runway and at least 1R to the nearest intact swing target.
    # This is a conservative structural quality gate, not a probability claim.
    minimum_structural_room_fraction_12h = 0.15
    minimum_potential_reward_risk = 1.0
    quality_passed = bool(
        room_pct is not None and expected_12h_range_pct > 0
        and room_pct >= expected_12h_range_pct * minimum_structural_room_fraction_12h
        and reward_risk is not None and reward_risk >= minimum_potential_reward_risk
    )
    quote_volume = _number((asset.get("derivatives") or {}).get("quote_volume_24h"))
    liquidity_score = 5.0 * (
        _clamp(log1p(max(0.0, quote_volume)) / log1p(max_quote_volume))
        if quote_volume and max_quote_volume > 0 else 0.0
    )
    reversal_score = 5.0 * _clamp((reversal.get("confirmation_count") or 0) / 4.0)
    trend_score = structure + adx_score + er_score + slope_score + cmf_score + daily_momentum_score + six_hour_momentum_score
    forward_score = macd_score + target_space_score + unused_move_score + risk_reward_score + expected_range_score + liquidity_score + reversal_score
    total = max(0.0, min(100.0, trend_score + forward_score - low_range_penalty))
    return {
        "score": round(total, 3),
        "score_type": "uncalibrated_12h_opportunity_score",
        "trend_quality_score": round(trend_score, 3),
        "adx_er_priority_score": adx_er_priority.get("score"),
        "adx_er_priority": adx_er_priority,
        "forward_opportunity_score": round(forward_score, 3),
        "historical_low_range_penalty": round(low_range_penalty, 3),
        "historical_hourly_range_pct": round(range_pct, 5) if range_pct is not None else None,
        "quality_passed": quality_passed,
        "quality_rejection_reasons": (
            [] if quality_passed else
            (["insufficient_12h_structural_room"] if room_pct is None or expected_12h_range_pct <= 0
             or room_pct < expected_12h_range_pct * minimum_structural_room_fraction_12h else [])
            + (["potential_reward_risk_below_1r"] if reward_risk is None or reward_risk < minimum_potential_reward_risk else [])
        ),
        "structural_target_price": round(float(structural["target"]), 10) if structural.get("target") is not None else None,
        "structural_stop_price": round(float(structural["stop"]), 10) if structural.get("stop") is not None else None,
        "structural_room_pct": round(float(room_pct), 5) if room_pct is not None else None,
        "structural_risk_pct": round(float(structural["risk_pct"]), 5) if structural.get("risk_pct") is not None else None,
        "potential_reward_risk": round(float(reward_risk), 4) if reward_risk is not None else None,
        "minimum_structural_room_fraction_12h": minimum_structural_room_fraction_12h,
        "minimum_potential_reward_risk": minimum_potential_reward_risk,
        "components": {
            "4h_structure": round(structure, 3), "adx_er_priority_score": round(adx_score, 3),
            "adx": round(adx_score, 3), "efficiency_ratio": round(er_score, 3),
            "slope_acceleration": round(slope_score, 3),
            "volume_pressure_cmf": round(cmf_score, 3), "daily_directional_momentum": round(daily_momentum_score, 3),
            "six_hour_directional_momentum": round(six_hour_momentum_score, 3), "macd_pre_cross": round(macd_score, 3),
            "structural_room": round(target_space_score, 3),
            "unused_move": round(unused_move_score, 3), "potential_reward_risk": round(risk_reward_score, 3),
            "12h_range_capacity": round(expected_range_score, 3), "liquidity": round(liquidity_score, 3),
            "turn_confirmation": round(reversal_score, 3),
        },
        "selection_priority": "12h_forward_opportunity_score_descending",
    }


class TrendIntelligenceEngine:
    """Engine 2: four-condition BTC window and six-condition per-asset admission."""

    @staticmethod
    def _btc_gate(context: dict[str, Any]) -> dict[str, Any]:
        btc = context.get("btc") or {}
        smc = btc.get("smc_30m_latest_breakout") or {}
        event = smc.get("event") or {}
        direction = str(smc.get("direction") or event.get("direction") or "").lower()
        breakout_color = str(smc.get("color") or event.get("color") or "").lower()
        smc_15m = btc.get("smc_15m_latest_breakout") or {}
        event_15m = smc_15m.get("event") or {}
        direction_15m = str(smc_15m.get("direction") or event_15m.get("direction") or "").lower()
        expected_color = "green" if direction == "bullish" else "red" if direction == "bearish" else ""
        candles_1h = _hourly_candles(btc)
        now_ms = int(datetime.now(timezone.utc).timestamp() * 1000)
        hourly_data_fresh = _hourly_candles_fresh(candles_1h, now_ms)
        fatigue = evaluate_hourly_fatigue(candles_1h, direction) if hourly_data_fresh else {
            "status": "unknown", "blocked": False, "reason": "stale_or_missing_1h_candles"
        }
        fatigue_ok = hourly_data_fresh and fatigue.get("status") != "unknown" and not fatigue.get("blocked")
        rsi_value, rsi_signal = _rsi_signal_pair(candles_1h)
        rsi_available = rsi_value is not None and rsi_signal is not None
        rsi_aligned = bool(
            rsi_available and (
                rsi_value > rsi_signal if direction == "bullish" else
                rsi_signal > rsi_value if direction == "bearish" else False
            )
        )
        smc_ok = (
            smc.get("status") == "ok" and direction in ("bullish", "bearish")
            and breakout_color == expected_color
        )
        smc_15m_aligned = (
            smc_15m.get("status") == "ok"
            and direction_15m in ("bullish", "bearish")
            and direction_15m == direction
        )
        valid = smc_ok and smc_15m_aligned and fatigue_ok and rsi_aligned
        return {
            "active": valid, "direction": direction if smc_ok else None,
            "hourly_fatigue_guard": fatigue, "fatigue_allowed": fatigue_ok, "hourly_data_fresh": hourly_data_fresh,
            "rsi_1h": {"status": "ok" if rsi_available else "unknown",
                       "value": round(rsi_value, 4) if rsi_value is not None else None,
                       "signal": round(rsi_signal, 4) if rsi_signal is not None else None,
                       "allowed": rsi_aligned, "timeframe": "1h",
                       "rule": "BUY: RSI above SMA9 signal; SELL: RSI below SMA9 signal"},
            "stage": "smc_15m_30m_aligned_breakout" if valid else "unknown",
            "stage_fa": "شکست‌های هم‌جهت SMC در ۱۵ و ۳۰ دقیقه" if valid else "نامشخص",
            "timeframe": "15m+30m", "source": "Scanner-1 LuxAlgo SMC latest aligned BTC 15m/30m breakouts",
            "breakout_color": breakout_color,
            "smc_15m_confirmation": {
                "status": smc_15m.get("status", "unavailable"),
                "direction": direction_15m or None,
                "event": event_15m,
                "aligned_with_30m": smc_15m_aligned,
                "timeframe": "15m",
            },
            "event": event if valid else None,
            "last_closed_candle_time": event.get("candle_time"),
            # Preserve every independently failed mandatory BTC gate condition.
            # Direction-dependent RSI/fatigue checks are only meaningful after a
            # valid directional 30m SMC breakout has been identified.
            "rejection_reasons": (
                []
                if valid else
                (
                    (["btc_30m_smc_breakout_unavailable"] if not smc_ok else [])
                    + (["btc_15m_smc_breakout_missing_or_misaligned_with_30m"] if smc_ok and not smc_15m_aligned else [])
                    + (["btc_hourly_fatigue_blocked_or_unknown"] if smc_ok and not fatigue_ok else [])
                    + (["btc_hourly_rsi_signal_misaligned_or_unknown"] if smc_ok and not rsi_aligned else [])
                )
            ),
            "confidence": None,
        }

    def run(self, engine1_context: dict[str, Any]) -> dict[str, Any]:
        assets = engine1_context.get("assets") or {}
        gate = self._btc_gate(engine1_context)
        direction = gate.get("direction")
        gate_active = bool(gate.get("active"))
        evaluations: list[dict[str, Any]] = []
        eligible: list[dict[str, Any]] = []

        for key, raw_asset in assets.items():
            asset = raw_asset if isinstance(raw_asset, dict) else {}
            candles_1h = _hourly_candles(asset)
            now_ms = int(datetime.now(timezone.utc).timestamp() * 1000)
            hourly_data_fresh = _hourly_candles_fresh(candles_1h, now_ms)
            candles_15m = _quarter_hour_candles(asset)
            fifteen_data_fresh = _quarter_hour_candles_fresh(candles_15m, now_ms)
            # Admission is structural only: 1H pullback/base/first response plus aligned 15m turn.
            zone = _hourly_swing_zone(asset, direction, require_price_inside=False) if gate_active else {
                "qualified": False, "timeframe": "1h", "reason": "btc_market_window_closed",
            }
            sqzmom_trigger = _sqzmom_reversal_trigger(candles_15m, direction) if gate_active and fifteen_data_fresh else {
                "qualified": False, "direction": direction, "timeframe": "15m",
                "lookback_closed_candles": SQZMOM_TRIGGER_LOOKBACK_BARS,
                "reason": "btc_market_window_closed" if not gate_active else "15m_candles_stale_or_missing",
            }
            sqzmom_ok = bool(sqzmom_trigger.get("qualified") is True
                             and sqzmom_trigger.get("direction") == direction)
            hourly_state = (asset.get("timeframes") or {}).get("1h") or {}
            trend_1h = hourly_state.get("direction")
            trend_1h_ok = bool(
                gate_active and hourly_state.get("status") == "ok"
                and str(trend_1h or "").lower() == direction
            )
            price = _number(asset.get("last_price")) or _number(asset.get("last_closed_price"))
            trend_4h_ok = _four_hour_trend_aligned(asset, direction)
            daily_profile = asset.get("daily_trend") or {}
            daily_trend_ok = bool(
                str(daily_profile.get("direction") or "").lower() == direction
                and daily_profile.get("range_like") is not True
                and daily_profile.get("late_or_extended") is not True
            )
            pullback_setup = _hourly_pullback_setup(asset, direction, price)
            atr = _e2_atr(candles_1h, 14) if hourly_data_fresh else None
            continuation_setup = _hourly_continuation_structure(candles_1h, direction, atr)
            smc_15m = asset.get("smc_15m_breakout") or {}
            smc_15m_event = smc_15m.get("event") or {}
            smc_15m_latest = asset.get("smc_15m_latest_breakout") or {}
            smc_15m_latest_event = smc_15m_latest.get("event") or {}
            smc_30m_latest = asset.get("smc_30m_latest_breakout") or {}
            smc_30m_latest_event = smc_30m_latest.get("event") or {}
            smc_15m_latest_direction = str(
                smc_15m_latest.get("direction") or smc_15m_latest_event.get("direction") or ""
            ).lower()
            smc_30m_latest_direction = str(
                smc_30m_latest.get("direction") or smc_30m_latest_event.get("direction") or ""
            ).lower()
            smc_15m_latest_ok = smc_15m_latest.get("status") == "ok" and smc_15m_latest_direction == direction
            smc_30m_latest_ok = smc_30m_latest.get("status") == "ok" and smc_30m_latest_direction == direction
            smc_asset_break_ok = smc_15m_latest_ok
            asset_fatigue = evaluate_hourly_fatigue(candles_1h, direction) if hourly_data_fresh else {
                "status": "unknown", "blocked": False, "reason": "stale_or_missing_1h_candles"
            }
            asset_fatigue_ok = (
                gate_active and hourly_data_fresh
                and asset_fatigue.get("status") != "unknown" and not asset_fatigue.get("blocked")
            )
            asset_rsi, asset_rsi_signal = _rsi_signal_pair(candles_1h)
            asset_rsi_available = asset_rsi is not None and asset_rsi_signal is not None
            asset_rsi_ok = bool(
                gate_active and asset_rsi_available and (
                    asset_rsi > asset_rsi_signal if direction == "bullish" else
                    asset_rsi < asset_rsi_signal if direction == "bearish" else False
                )
            )
            is_eligible = bool(
                gate_active and hourly_data_fresh and fifteen_data_fresh
                and daily_trend_ok and trend_4h_ok
                and continuation_setup.get("qualified") is True and sqzmom_ok
                and asset_fatigue_ok and asset_rsi_ok
            )
            rejection_reasons = []
            if not gate_active:
                rejection_reasons.append("btc_market_window_closed")
            else:
                if not hourly_data_fresh:
                    rejection_reasons.append("asset_1h_candles_stale_or_missing")
                if not fifteen_data_fresh:
                    rejection_reasons.append("asset_15m_candles_stale_or_missing")
                if not daily_trend_ok:
                    rejection_reasons.append("asset_daily_trend_not_aligned_or_unhealthy")
                if not trend_4h_ok:
                    rejection_reasons.append("asset_4h_trend_missing_or_misaligned")
                if continuation_setup.get("qualified") is not True:
                    rejection_reasons.append(str(continuation_setup.get("reason") or "hourly_pullback_base_not_confirmed"))
                if not sqzmom_ok:
                    rejection_reasons.append(str(sqzmom_trigger.get("reason") or "15m_directional_trigger_not_confirmed"))
                if not asset_fatigue_ok:
                    rejection_reasons.append("asset_hourly_fatigue_blocked_or_unknown")
                if not asset_rsi_ok:
                    rejection_reasons.append("asset_hourly_rsi_signal_misaligned_or_unknown")
            symbol = str(asset.get("symbol") or key).upper()
            daily = _number((asset.get("daily_trend") or {}).get("return_24h_pct"))
            momentum = ((asset.get("timeframes") or {}).get("1h") or {}).get("momentum_pct") or {}
            six_hour = _number(momentum.get("6bar"))
            swing_setup = {
                "qualified": zone.get("qualified") is True, "informational_only": False, "timeframe": "1h",
                "pivot_timeframe": "1h", "price_box_atr_timeframe": "1h",
                "location": zone.get("location"),
                "allowed_price_box_low": zone.get("zone_low"),
                "allowed_price_box_high": zone.get("zone_high"),
                "supply_demand_zone_low": zone.get("zone_low"),
                "supply_demand_zone_high": zone.get("zone_high"),
                "current_price": price, "distance_atr": zone.get("distance_atr"),
                "center_distance_atr": zone.get("center_distance_atr"),
                "signed_center_distance_atr": zone.get("signed_center_distance_atr"),
                "box_center": zone.get("box_center"), "atr": zone.get("atr"),
                "zone_score": zone.get("zone_score"),
                "level_position": zone.get("level_position") or {},
                "price_position": zone.get("price_position"),
                "max_favorable_extension_atr": 0.0,
                "price_box_rule": "diagnostic_only_not_an_admission_gate",
            }
            item = {
                "symbol": symbol, "source_key": str(key),
                "direction": direction or "unknown", "btc_direction": direction,
                "eligible": is_eligible,
                "evaluation_status": "scored" if gate_active else "not_scored",
                "rejection_reasons": rejection_reasons,
                "discovery_setup": {"timeframe": "1h", "zone": zone,
                                    "continuation_structure": continuation_setup,
                                    "trigger_15m": sqzmom_trigger,
                                    "entry_timeframe_owner": "engine2_signal"},
                "continuation_structure": continuation_setup,
                "swing_setup": swing_setup,
                "asset_1h_rsi": {
                    "status": "ok" if asset_rsi_available else "unknown",
                    "value": round(asset_rsi, 4) if asset_rsi is not None else None,
                    "signal": round(asset_rsi_signal, 4) if asset_rsi_signal is not None else None,
                    "allowed": asset_rsi_ok, "timeframe": "1h",
                },
                "asset_1h_trend": {"status": "ok" if trend_1h in ("bullish", "bearish") else "unknown",
                                   "direction": trend_1h, "allowed": trend_1h_ok, "informational_only": True,
                                   "timeframe": "1h"},
                "asset_4h_trend": {
                    "direction": (((asset.get("timeframes") or {}).get("4h") or {}).get("direction")),
                    "trend_score": (((asset.get("timeframes") or {}).get("4h") or {}).get("trend_score")),
                    "allowed": trend_4h_ok, "timeframe": "4h",
                },
                "pullback_setup": pullback_setup,
                "asset_15m_sqzmom_trigger": {"status": "ok" if sqzmom_ok else "not_qualified",
                                           "event": sqzmom_trigger, "allowed": sqzmom_ok,
                                           "timeframe": "15m", "lookback_closed_candles": 5,
                                           "informational_only": False},
                "asset_latest_smc_breaks": {
                    "15m": {"status": smc_15m_latest.get("status"),
                            "direction": smc_15m_latest_direction or None,
                            "event": smc_15m_latest_event},
                    "30m": {"status": smc_30m_latest.get("status"),
                            "direction": smc_30m_latest_direction or None,
                            "event": smc_30m_latest_event},
                    "aligned_with_market_window": smc_asset_break_ok,
                },
                "asset_1h_fatigue_guard": asset_fatigue,
                "asset_1h_fatigue_allowed": asset_fatigue_ok,
                "asset_gate": {
                    "continuation_structure_1h": continuation_setup.get("qualified") is True,
                    "directional_trigger_15m": sqzmom_ok,
                    "trend_4h_aligned": trend_4h_ok,
                    "daily_trend_aligned": daily_trend_ok,
                    "adx_er_daily_6h": "ranking_only",
                    "rsi_1h": asset_rsi_ok, "fatigue_1h": asset_fatigue_ok,
                    "passed": is_eligible,
                },
                "daily_return_24h_pct": daily, "change_6h_pct": six_hour,
                "trend_leader_alignment": {
                    "daily_direction": (asset.get("daily_trend") or {}).get("direction"),
                    "daily_trend_stage": (asset.get("daily_trend") or {}).get("trend_stage"),
                    "four_hour_direction": (((asset.get("timeframes") or {}).get("4h") or {}).get("direction")),
                    "four_hour_trend_score": (((asset.get("timeframes") or {}).get("4h") or {}).get("trend_score")),
                    "confirmed": _is_directional_trend_leader(asset, direction),
                    "informational_only": False,
                },
                "last_price": price,
                "quote_volume_24h": _number((asset.get("derivatives") or {}).get("quote_volume_24h")),
                "technical_rating": asset.get("technical_rating") or {},
            }
            evaluations.append(item)
            if is_eligible:
                eligible.append(item)

        # Restore daily directional top-10 priority without bypassing any admission gate.
        daily_rows = []
        for key, raw_asset in assets.items():
            row_asset = raw_asset if isinstance(raw_asset, dict) else {}
            daily_return = _number((row_asset.get("daily_trend") or {}).get("return_24h_pct"))
            if daily_return is not None and (
                (direction == "bullish" and daily_return > 0)
                or (direction == "bearish" and daily_return < 0)
            ):
                daily_rows.append((str(key), daily_return))
        daily_rows.sort(key=lambda pair: pair[1], reverse=(direction != "bearish"))
        daily_top_keys = {key for key, _ in daily_rows[:10]}
        for item in eligible:
            item["daily_top_10_priority"] = item["source_key"] in daily_top_keys
            item["trend_and_daily_top_10_priority"] = bool(
                item["daily_top_10_priority"]
                and (item.get("trend_leader_alignment") or {}).get("confirmed") is True
            )
            item["daily_directional_rank"] = (
                next((rank for rank, (key, _) in enumerate(daily_rows, 1)
                      if key == item["source_key"]), None)
            )

        # Rank every candidate that already passed all mandatory admission gates.
        asset_by_key = {
            str(key): (value if isinstance(value, dict) else {})
            for key, value in assets.items()
        }
        valid_ranges = sorted(
            value for value in (
                _historical_hourly_range_pct(asset_by_key.get(item["source_key"], {}), 168)
                for item in eligible
            ) if value is not None
        )
        universe_median_range = (
            valid_ranges[len(valid_ranges) // 2] if valid_ranges else None
        )
        max_quote_volume = max(
            (_number(item.get("quote_volume_24h")) or 0.0 for item in eligible),
            default=0.0,
        )
        for item in eligible:
            score = _nexus_12h_opportunity_score(
                asset_by_key.get(item["source_key"], {}), direction,
                item.get("discovery_setup", {}).get("zone") or {},
                max_quote_volume, universe_median_range,
            )
            item["opportunity"] = score
            item["score"] = score["score"]
        quality_eligible = [
            item for item in eligible
            if (item.get("opportunity") or {}).get("quality_passed") is True
        ]
        selected = sorted(
            eligible,
            key=lambda item: (
                int(bool(item.get("daily_top_10_priority"))),
                float((item.get("opportunity") or {}).get("adx_er_priority_score") or 0.0),
                float(item.get("score") or 0.0),
                float((item.get("opportunity") or {}).get("forward_opportunity_score") or 0.0),
                float((item.get("opportunity") or {}).get("trend_quality_score") or 0.0),
                float((item.get("opportunity") or {}).get("components", {}).get("structural_room") or 0.0),
                float(item.get("quote_volume_24h") or 0.0),
            ),
            reverse=True,
        )[:MAX_CANDIDATES]
        for rank, item in enumerate(selected, 1):
            item["rank"] = rank
            item["selection_priority"] = "daily_directional_top_10_first_then_directional_adx_er_1d_6h_then_12h_forward_opportunity"

        rejection_counts = {
            reason: sum(reason in (x.get("rejection_reasons") or []) for x in evaluations)
            for reason in sorted({reason for x in evaluations for reason in (x.get("rejection_reasons") or [])})
        }
        return {
            "schema_version": SCHEMA_VERSION,
            "engine": "scanner1_btc_permission_1h_pullback_continuation_top20_selector_and_integrated_entry_monitor",
            "generated_at": engine1_context.get("generated_at"),
            "source_schema": engine1_context.get("schema_version"),
            "btc_gate": gate,
            "btc_timing_alarm": {"role": "disabled", "blocks_coin_scanning": False},
            "market_direction_gate": {
                "active": gate_active, "dominant_direction": direction if gate_active else None,
                "timeframe": "15m+30m", "source": "latest aligned BTC 15m/30m SMC breakouts",
                "policy": "BTC permission requires four simultaneous checks: latest BTC 30m SMC breakout, latest BTC 15m SMC breakout aligned with 30m, non-blocking directional BTC 1H fatigue, and direction-aligned BTC 1H RSI/SMA9. Engine 2 scans only while all four pass.",
            },
            "selection_policy": {
                "max_selected": MAX_CANDIDATES, "discovery_timeframe": "1h",
                "asset_location_rule": "1h_pullback_base_and_initial_continuation_response; support_resistance_box_is_diagnostic_only",
                "asset_admission_conditions": [
                    "daily and 4H trend align with the permitted BTC direction; daily trend is not range-like or late/extended",
                    "mandatory 1H pullback followed by higher-low base and initial bullish response for BUY, or lower-high ceiling and initial bearish response for SELL",
                    "mandatory direction-aligned 15m SQZMOM reversal trigger in the latest five closed candles",
                    "mandatory non-blocked 1H fatigue and direction-aligned 1H RSI versus its signal line",
                    "ADX/ER on 1D and 6H are ranking-only; no minimum threshold",
                ],
                "primary_selection_trigger": "1h pullback-base continuation structure plus direction-aligned 15m SQZMOM turn; 15m/5m MACD slope sequence remains the entry confirmation",
                "asset_hourly_rsi_rule": "mandatory_admission_gate; BUY RSI above signal, SELL RSI below signal",
                "asset_hourly_fatigue_rule": "mandatory_admission_gate; hourly fatigue must be known and not blocked",
                "asset_smc_alignment_rule": "Asset 15m/30m SMC breakouts are diagnostics only and are not asset-admission gates.",
                "candidate_retention": "Retain only while the current structural setup remains qualified and for at most 60 minutes from first selection; remove immediately on structural invalidation or BTC window closure.",
                "ranking_priority": ["daily_directional_top_10_first_after_all_admission_gates", "directional_adx_er_1d_6h_score_descending", "12h_forward_opportunity_score_descending", "remaining_structural_room", "liquidity"],
                "score_type": "uncalibrated_12h_opportunity_score_not_a_calibrated_probability",
                "score_weights": {"trend_quality": 35, "forward_opportunity": 65},
                "quality_floor": {"minimum_structural_room_fraction_of_12h_range": 0.15,
                                  "minimum_potential_reward_risk": 1.0,
                                  "role": "ranking_diagnostic_only_not_an_admission_gate"},
                "historical_low_range_penalty": "max(relative_to_eligible_universe_median, absolute_below_0.5_percent_hourly_true_range)",
                "note": "BTC market permission is unchanged. Asset admission requires the 1H pullback/base/continuation pattern, aligned 15m SQZMOM, non-blocked known 1H fatigue and direction-aligned 1H RSI. Daily directional top-10 status is a ranking priority only after all mandatory gates; ADX/ER on 1D and 6H rank candidates only and never reject them. No support/resistance-origin trigger is required; each selected candidate has a 60-minute signal window.",
            },
            "universe_count": len(assets), "scored_count": sum(1 for x in evaluations if x.get("evaluation_status") == "scored"),
            "eligible_count": len(eligible), "selected_count": len(selected),
            "selection_diagnostics": {
                "scored_count": sum(1 for x in evaluations if x.get("evaluation_status") == "scored"),
                "eligible_count": len(eligible), "opportunity_quality_passed_count": len(quality_eligible),
                "adx_er_ranked_candidate_count": len(selected),
                "opportunity_quality_rejected_count": len(eligible) - len(quality_eligible),
                "rejection_counts": rejection_counts,
                "support_box_count": sum(1 for x in evaluations if (x.get("discovery_setup") or {}).get("zone", {}).get("location") == "1h_support" and x.get("eligible")),
                "resistance_box_count": sum(1 for x in evaluations if (x.get("discovery_setup") or {}).get("zone", {}).get("location") == "1h_resistance" and x.get("eligible")),
                "trend_4h_aligned_count": sum(1 for x in evaluations if (x.get("asset_gate") or {}).get("trend_4h_aligned")),
                "daily_trend_aligned_count": sum(1 for x in evaluations if (x.get("asset_gate") or {}).get("daily_trend_aligned")),
                "trend_1h_aligned_count": sum(1 for x in evaluations if (x.get("asset_1h_trend") or {}).get("allowed")),
                "asset_hourly_fatigue_passed_count": sum(1 for x in evaluations if (x.get("asset_gate") or {}).get("fatigue_1h")),
                "asset_hourly_rsi_passed_count": sum(1 for x in evaluations if (x.get("asset_gate") or {}).get("rsi_1h")),
                "support_resistance_box_1h_count": sum(1 for x in evaluations if (x.get("asset_gate") or {}).get("support_resistance_box_1h")),
                "trend_and_daily_top_10_count": sum(1 for x in eligible if x.get("trend_and_daily_top_10_priority")),
                "selection_cap": MAX_CANDIDATES,
            },
            "selected_top_10": selected, "selected_top_20": selected, "all_asset_evaluations": evaluations,
            "handoff_to_engine2_signal": {
                "instruction": "There is no standalone Engine 3 process: Engine 2 continuously monitors its canonical twenty-asset list. Each candidate passes the 1H pullback/higher-low or lower-high continuation structure, 15m SQZMOM trigger, mandatory direction-aligned 1H RSI and non-blocked 1H fatigue, plus the daily/4H direction gates. No support/resistance-box origin is required. Daily directional top-10 candidates are ranked first among assets that passed every mandatory gate; ADX/ER 1D and 6H are ranking-only. Each candidate has a maximum 60-minute signal window. Entry is a 15m MACD slope trigger followed by 5m MACD slope confirmation.",
                "candidate_symbols": [x["symbol"] for x in selected],
            },
        }
