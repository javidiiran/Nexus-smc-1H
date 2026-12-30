"""NEXUS FUTURES Engine 2 — BTC-gated 1H pullback-continuation discovery.

Asset admission requires a healthy directional daily trend, a completed 1H
pullback/base with an initial return toward the main trend, direction-aligned
1H RSI and non-exhausted 1H fatigue. Hourly ADX, hourly ER and 24h price position receive equal ranking weight.
At most 10 candidates are monitored for 60 minutes using the original
5M entry trigger; every selected candidate has a 60-minute signal-search window.
"""
from __future__ import annotations

from typing import Any
from math import exp, log, log1p
from datetime import datetime, timezone

from .fatigue_guard import evaluate_hourly_fatigue
from .engine1 import _rsi_signal_pair


SCHEMA_VERSION = "nexus.engine2.smc-selection.v13"
MAX_CANDIDATES = 10
ONE_HOUR_MS = 3_600_000
FIFTEEN_MINUTES_MS = 15 * 60_000
MAX_HOURLY_CANDLE_AGE_MS = 3 * ONE_HOUR_MS
MAX_15M_CANDLE_AGE_MS = 3 * FIFTEEN_MINUTES_MS


BTC_PERMISSION_WINDOW_MS = 7 * ONE_HOUR_MS

def _smc_breakout_time_ms(event: dict[str, Any] | None) -> int | None:
    """Read the confirmed SMC candle timestamp as Unix milliseconds."""
    event = event if isinstance(event, dict) else {}
    raw = event.get("candle_time") or event.get("time") or event.get("timestamp")
    if raw is None:
        return None
    if isinstance(raw, (int, float)) and not isinstance(raw, bool):
        value = int(raw)
        return value * 1000 if 0 < value < 10_000_000_000 else value if value > 0 else None
    if isinstance(raw, str):
        try:
            numeric = float(raw)
            value = int(numeric)
            return value * 1000 if 0 < value < 10_000_000_000 else value if value > 0 else None
        except (ValueError, OverflowError):
            try:
                parsed = datetime.fromisoformat(raw.replace("Z", "+00:00"))
                if parsed.tzinfo is None:
                    parsed = parsed.replace(tzinfo=timezone.utc)
                return int(parsed.timestamp() * 1000)
            except (ValueError, OverflowError):
                return None
    return None


def _number(value: Any) -> float | None:
    if isinstance(value, bool):
        return None
    try:
        result = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    return result if result == result and abs(result) != float("inf") else None


def _daily_directional_top_10_symbols(
    assets: dict[str, Any], direction: str, limit: int = 10,
) -> set[str]:
    """Return top daily movers only in the permitted direction: gainers for BUY, decliners for SELL."""
    if direction not in ("bullish", "bearish") or limit <= 0:
        return set()
    ranked: list[tuple[float, str]] = []
    for key, raw_asset in (assets or {}).items():
        asset = raw_asset if isinstance(raw_asset, dict) else {}
        symbol = str(asset.get("symbol") or key).strip().upper()
        daily = asset.get("daily_trend") or {}
        change = _number(daily.get("return_24h_pct"))
        if not symbol or change is None:
            continue
        if direction == "bullish" and change > 0:
            ranked.append((change, symbol))
        elif direction == "bearish" and change < 0:
            ranked.append((change, symbol))
    ranked.sort(key=lambda row: (row[0], row[1]), reverse=(direction == "bullish"))
    return {symbol for _, symbol in ranked[:limit]}


def _daily_trend_is_healthy(asset: dict[str, Any], direction: str) -> bool:
    """Require the daily main trend to be healthy and aligned with BTC permission."""
    daily = asset.get("daily_trend") or {}
    stage = str(daily.get("trend_stage") or "").lower()
    return bool(
        direction in ("bullish", "bearish")
        and str(daily.get("direction") or "").lower() == direction
        and stage in ("persistent", "developing")
        and daily.get("range_like") is not True
        and daily.get("late_or_extended") is not True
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
    """Validated, deduplicated chronological closed 1H OHLCV supplied by Engine 1."""
    raw = asset.get("discovery_1h_candles")
    if not isinstance(raw, list):
        return []
    rows = []
    for item in raw[-360:]:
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
    ordered = [unique[key] for key in sorted(unique)][-360:]
    if not ordered:
        return []
    # A missing hourly bar must not discard every older valid candle.
    # Fatigue/RSI/MACD need a usable chronological sample, not a perfectly
    # gap-free series. Keep validated bars and let the freshness gate inspect
    # the newest candle separately.
    return ordered


def _log_regression_midline_value(closes: list[float], length: int = 150) -> float | None:
    """Return the current price-space midline of a log-price linear regression."""
    if len(closes) != length or any(value <= 0 for value in closes):
        return None
    values = [log(value) for value in closes]
    x_mean = (length - 1) / 2.0
    y_mean = sum(values) / length
    denominator = sum((index - x_mean) ** 2 for index in range(length))
    if denominator <= 0:
        return None
    slope = sum((index - x_mean) * (value - y_mean)
                for index, value in enumerate(values)) / denominator
    fitted_log_midline = y_mean + slope * ((length - 1) - x_mean)
    try:
        return exp(fitted_log_midline)
    except OverflowError:
        return None


def _hourly_log_regression_midline(
    asset: dict[str, Any], direction: str, length: int = 300,
) -> dict[str, Any]:
    """Match the chart's fixed-window 300-candle log-regression midline exactly.

    The chart fits log(close) over its latest 300 closed 1H candles, then draws
    the fitted exponential midline across that same window. Compare each of
    the last three closes with its corresponding fitted point on that one line.
    """
    candles = _hourly_candles(asset)
    closes = [_number(row.get("close")) for row in candles]
    if len(closes) < length or any(value is None or value <= 0 for value in closes[-length:]):
        return {
            "status": "unknown", "timeframe": "1h", "length": length,
            "direction": "unknown", "slope": None, "slope_pct": None,
            "previous_midline": None, "current_midline": None,
            "last_closed_candle_close": None, "candle_position": "unknown",
            "recent_candle_positions": [], "matching_candle_count": 0,
            "slope_allowed": False, "recent_candle_position_allowed": False,
            "expected_direction": direction if direction in ("bullish", "bearish") else None,
            "allowed": False, "reason": "insufficient_or_invalid_1h_log_regression_data",
        }

    sample = [float(value) for value in closes[-length:]]
    logs = [log(value) for value in sample]
    n = len(logs)
    x_mean = (n - 1) / 2.0
    y_mean = sum(logs) / n
    denominator = sum((index - x_mean) ** 2 for index in range(n))
    if denominator <= 0:
        slope_log = 0.0
    else:
        slope_log = sum(
            (index - x_mean) * (value - y_mean)
            for index, value in enumerate(logs)
        ) / denominator
    intercept = y_mean - slope_log * x_mean

    def midline_at(index: int) -> float | None:
        try:
            return exp(intercept + slope_log * index)
        except OverflowError:
            return None

    recent_positions = []
    for index in range(n - 3, n):
        close = sample[index]
        midline = midline_at(index)
        if midline is None:
            position = "unknown"
        else:
            tolerance = max(abs(close), abs(midline), 1.0) * 1e-12
            position = (
                "above" if close > midline + tolerance else
                "below" if close < midline - tolerance else "on"
            )
        recent_positions.append({
            "offset": index - (n - 1), "close": close,
            "midline": midline, "position": position,
        })

    previous_midline = midline_at(n - 2)
    current_midline = midline_at(n - 1)
    if previous_midline is None or current_midline is None:
        return {
            "status": "unknown", "timeframe": "1h", "length": length,
            "direction": "unknown", "slope": None, "slope_pct": None,
            "previous_midline": previous_midline, "current_midline": current_midline,
            "last_closed_candle_close": sample[-1], "candle_position": "unknown",
            "recent_candle_positions": recent_positions, "matching_candle_count": 0,
            "slope_allowed": False, "recent_candle_position_allowed": False,
            "expected_direction": direction if direction in ("bullish", "bearish") else None,
            "allowed": False, "reason": "invalid_1h_log_regression_midline",
        }

    slope = current_midline - previous_midline
    slope_direction = (
        "bullish" if slope_log > 1e-12 else
        "bearish" if slope_log < -1e-12 else "neutral"
    )
    slope_allowed = direction in ("bullish", "bearish") and slope_direction == direction
    required_position = (
        "below" if direction == "bullish" else
        "above" if direction == "bearish" else None
    )
    matching_candle_count = sum(
        1 for row in recent_positions if row["position"] == required_position
    ) if required_position else 0
    recent_candle_position_allowed = matching_candle_count >= 1
    allowed = bool(slope_allowed and recent_candle_position_allowed)
    if not slope_allowed:
        reason = "log_regression_midline_slope_misaligned_or_flat"
    elif not recent_candle_position_allowed:
        reason = "no_required_candle_position_in_last_three_closed_1h_candles"
    else:
        reason = None
    return {
        "status": "ok", "timeframe": "1h", "length": length,
        "direction": slope_direction, "slope": slope,
        "slope_pct": slope_log * 100.0,
        "previous_midline": previous_midline, "current_midline": current_midline,
        "last_closed_candle_close": sample[-1],
        "candle_position": recent_positions[-1]["position"],
        "recent_candle_positions": recent_positions,
        "required_recent_candle_position": required_position,
        "matching_candle_count": matching_candle_count,
        "slope_allowed": bool(slope_allowed),
        "recent_candle_position_allowed": bool(recent_candle_position_allowed),
        "expected_direction": direction if direction in ("bullish", "bearish") else None,
        "allowed": allowed, "reason": reason,
    }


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
    """Detect a meaningful 1H swing level from one confirmed V / inverted-V pivot.

    A pivot must be a local extreme, have a decisive rejection candle, follow
    a material approach, and produce a fast close-confirmed reaction. Repeated
    touches/clusters are deliberately not required.
    """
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
    candidates, rejected = [], []
    for i in range(8, len(window) - 2):
        pivot_candle = window[i]
        pivot = float(pivot_candle[side])
        before = window[max(0, i - 8):i]
        after = window[i + 1:min(len(window), i + 7)]
        if len(before) < 4 or len(after) < 2:
            continue
        candle_range = max(float(pivot_candle["high"]) - float(pivot_candle["low"]), 1e-12)
        if direction == "bullish":
            prior_extreme = max(float(row["high"]) for row in before)
            post_extreme = min(float(row["low"]) for row in after)
            is_pivot = pivot <= min(float(row["low"]) for row in before) and pivot <= post_extreme + 0.08 * atr
            approach_atr = (prior_extreme - pivot) / atr
            reaction_atr = (max(float(row["high"]) for row in after) - pivot) / atr
            reaction_threshold = pivot + 0.35 * atr
            rejection_wick = min(float(pivot_candle["open"]), float(pivot_candle["close"])) - pivot
            close_location = (float(pivot_candle["close"]) - pivot) / candle_range
            reaction_bars = next(
                (offset for offset, row in enumerate(after, start=1)
                 if float(row["close"]) >= reaction_threshold), None,
            )
            location = "1h_support"
            zone_low = pivot - 0.22 * atr
            zone_high = pivot + max(0.30 * atr, min(0.65 * atr, 0.005 * price))
        else:
            prior_extreme = min(float(row["low"]) for row in before)
            post_extreme = max(float(row["high"]) for row in after)
            is_pivot = pivot >= max(float(row["high"]) for row in before) and pivot >= post_extreme - 0.08 * atr
            approach_atr = (pivot - prior_extreme) / atr
            reaction_atr = (pivot - min(float(row["low"]) for row in after)) / atr
            reaction_threshold = pivot - 0.35 * atr
            rejection_wick = pivot - max(float(pivot_candle["open"]), float(pivot_candle["close"]))
            close_location = (pivot - float(pivot_candle["close"])) / candle_range
            reaction_bars = next(
                (offset for offset, row in enumerate(after, start=1)
                 if float(row["close"]) <= reaction_threshold), None,
            )
            location = "1h_resistance"
            zone_low = pivot - max(0.30 * atr, min(0.65 * atr, 0.005 * price))
            zone_high = pivot + 0.22 * atr

        if not is_pivot:
            continue
        age = len(window) - 1 - i
        if age > 96:
            continue
        rejection_wick_atr = rejection_wick / atr
        # Accept rounded/stepped reversals: the level is a reaction area,
        # not a single candle that must print a long rejection wick.
        has_reaction = reaction_bars is not None or reaction_atr >= 0.65
        has_rejection_evidence = (
            rejection_wick_atr >= 0.10 or close_location >= 0.40 or reaction_atr >= 0.90
        )
        min_material_move = max(0.35 * atr, 0.0015 * price)
        if (
            approach_atr * atr < min_material_move
            or reaction_atr * atr < min_material_move
            or not has_reaction or not has_rejection_evidence
        ):
            continue
        invalidated = (
            any(float(row["close"]) < zone_low - 0.20 * atr for row in window[i + 1:])
            if direction == "bullish" else
            any(float(row["close"]) > zone_high + 0.20 * atr for row in window[i + 1:])
        )
        if invalidated:
            continue

        position = _classify_level_position(candles, price, direction, zone_low, zone_high, atr)
        if require_price_inside and not position.get("eligible"):
            rejected.append(position.get("reason") or "price_outside_1h_support_resistance_box")
            continue

        reversal_strength = min(approach_atr, reaction_atr)
        strength_score = 35.0 * _clamp(reversal_strength / 1.8)
        reaction_score = 25.0 * _clamp(reaction_atr / 2.2)
        speed_score = (20.0 * _clamp((7.0 - reaction_bars) / 6.0) if reaction_bars is not None
                       else 10.0 * _clamp(reaction_atr / 1.5))
        freshness_score = 20.0 * _clamp(1.0 - age / 96.0)
        structural_score = min(100.0, strength_score + reaction_score + speed_score + freshness_score)
        score = min(100.0, structural_score + float(position.get("proximity_score") or 0.0))
        if score < 30.0:
            continue
        candidates.append({
            "qualified": True, "timeframe": "1h", "location": location,
            "zone_low": zone_low, "zone_high": zone_high,
            "box_center": (zone_low + zone_high) / 2.0, "level": pivot,
            "pivot_price": pivot, "pivot_candle_time": pivot_candle.get("time"),
            "pivot_shape": "reaction_area_reversal",
            "age_bars": age, "age_hours": age, "age_minutes": age * 60,
            "distance_atr": position.get("distance_atr"),
            "center_distance_atr": position.get("center_distance_atr"),
            "signed_center_distance_atr": position.get("signed_center_distance_atr"),
            "atr": atr, "price": price, "touch_count": 1,
            "approach_atr": round(approach_atr, 4),
            "average_rejection_atr": round(reaction_atr, 4),
            "rejection_wick_atr": round(rejection_wick_atr, 4),
            "pivot_close_location": round(close_location, 4),
            "reversal_speed_bars": reaction_bars,
            "reversal_strength_atr": round(reversal_strength, 4),
            "zone_score": round(score, 2),
            "selection_score": round(score + 5.0 * _clamp(1.0 - age / 96.0), 3),
            "price_position": position.get("state"), "level_position": position,
            "price_box_rule": "multi_candle_support_resistance_reaction_area",
            "reason": position.get("reason"),
        })
    if not candidates:
        return {
            "qualified": False, "timeframe": "1h",
            "reason": rejected[0] if rejected else "no_recent_strong_rejection_pivot",
        }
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
    """Recognize a 1H pullback/base and an emerging return to the dominant trend.

    This deliberately accepts rounded and multi-candle bases, not only a single
    two-sided pivot followed by one bullish/bearish candle. Support/resistance
    remains descriptive; this continuation test is the actual discovery gate.
    """
    empty = {"qualified": False, "timeframe": "1h", "direction": direction,
             "reason": "insufficient_1h_history_or_atr"}
    if direction not in ("bullish", "bearish") or len(candles) < 30 or atr is None or atr <= 0:
        return empty

    rows = candles[-48:]
    start = max(3, len(rows) - 14)
    candidates: list[dict[str, Any]] = []
    for i in range(start, len(rows) - 2):
        bar = rows[i]
        pivot = float(bar["low"] if direction == "bullish" else bar["high"])
        prior_rows = rows[max(0, i - 18):i]
        after_rows = rows[i + 1:min(len(rows), i + 7)]
        if len(prior_rows) < 5 or len(after_rows) < 2:
            continue

        if direction == "bullish":
            prior_extreme = max(float(x["high"]) for x in prior_rows)
            depth = (prior_extreme - pivot) / atr
            local_extreme = pivot <= min(float(x["low"]) for x in rows[max(0, i-3):i])
            held = sum(float(x["low"]) >= pivot - 0.18 * atr for x in after_rows) >= max(2, len(after_rows) - 1)
            directional_steps = sum(
                float(after_rows[j]["close"]) > float(after_rows[j-1]["close"])
                for j in range(1, len(after_rows))
            )
            rebound = (float(rows[-1]["close"]) - pivot) / atr
            last_close_progress = float(rows[-1]["close"]) > float(rows[-3]["close"])
            shape = "higher_low_or_rounded_support_base"
        else:
            prior_extreme = min(float(x["low"]) for x in prior_rows)
            depth = (pivot - prior_extreme) / atr
            local_extreme = pivot >= max(float(x["high"]) for x in rows[max(0, i-3):i])
            held = sum(float(x["high"]) <= pivot + 0.18 * atr for x in after_rows) >= max(2, len(after_rows) - 1)
            directional_steps = sum(
                float(after_rows[j]["close"]) < float(after_rows[j-1]["close"])
                for j in range(1, len(after_rows))
            )
            rebound = (pivot - float(rows[-1]["close"])) / atr
            last_close_progress = float(rows[-1]["close"]) < float(rows[-3]["close"])
            shape = "lower_high_or_rounded_resistance_base"

        age = len(rows) - 1 - i
        # A soft local extreme is sufficient when the following candles hold
        # the area; a sharp V/wick or a strict pivot cluster is not required.
        if not local_extreme and not held:
            continue
        base_score = int(bool(held)) + int(bool(local_extreme))
        response_score = int(directional_steps >= 1) + int(last_close_progress)
        qualified = bool(
            depth >= 0.25 and age <= 9 and base_score >= 1
            and response_score >= 1 and 0.03 <= rebound <= 2.75
        )
        candidates.append({
            "qualified": qualified, "index": i, "price": pivot,
            "time": bar.get("time"), "depth": depth, "age": age,
            "base_confirmed": bool(held), "local_extreme": bool(local_extreme),
            "directional_steps": directional_steps,
            "directional_response": bool(response_score >= 1),
            "rebound": rebound, "shape": shape,
            "stage": "early_continuation" if qualified else (
                "base_forming" if base_score else "pullback_in_progress"
            ),
            "score": (min(depth, 1.5) * 20.0 + base_score * 15.0
                      + response_score * 12.0 + max(0.0, 10.0 - age)),
        })

    if not candidates:
        return {**empty, "reason": "no_recent_pullback_or_base_structure"}
    best = max(candidates, key=lambda x: (x["qualified"], x["score"]))
    return {
        "qualified": bool(best["qualified"]), "timeframe": "1h",
        "direction": direction, "shape": best["shape"], "stage": best["stage"],
        "pivot_price": round(float(best["price"]), 10),
        "pivot_candle_time": best["time"], "pivot_age_bars": best["age"],
        "pullback_depth_atr": round(float(best["depth"]), 4),
        "initial_directional_move_atr": round(float(best["rebound"]), 4),
        "base_confirmed": best["base_confirmed"],
        "local_extreme": best["local_extreme"],
        "directional_response": best["directional_response"],
        "directional_steps": best["directional_steps"],
        "reason": None if best["qualified"] else "pullback_or_base_has_not_started_directional_return",
    }



def _directional_adx_er_priority(asset: dict[str, Any], direction: str) -> dict[str, Any]:
    """Directional ADX/ER ranking calculated exclusively from closed 1H candles."""
    candles = _hourly_candles(asset)
    dmi = _e2_dmi_adx(candles, 14)
    adx = _number(dmi.get("adx"))
    plus = _number(dmi.get("plus_di"))
    minus = _number(dmi.get("minus_di"))
    closes = [_number(row.get("close")) for row in candles]
    closes = [value for value in closes if value is not None]
    er = _e2_efficiency_ratio(closes, 14) if len(closes) >= 15 else None
    sign = 1 if direction == "bullish" else -1
    di_aligned = (plus > minus if sign > 0 else minus > plus) if plus is not None and minus is not None else None
    di_factor = 1.0 if di_aligned is True else 0.35 if di_aligned is False else 0.60
    adx_score = 50.0 * _clamp((adx or 0.0) / 40.0) * di_factor
    er_score = 50.0 * _clamp(er or 0.0) * di_factor
    return {
        "score": round(adx_score + er_score, 3),
        "weights": {"adx": 0.50, "er": 0.50},
        "1h": {
            "adx": adx, "plus_di": plus, "minus_di": minus, "er": er,
            "di_aligned": di_aligned,
            "adx_score": round(adx_score, 3), "er_score": round(er_score, 3),
            "score": round(adx_score + er_score, 3),
            "candle_count": len(candles),
        },
        "is_ranking_only": True, "mandatory_minimum": None,
    }



def _directional_24h_price_position(
    candles: list[dict[str, Any]], price: float | None, direction: str,
) -> dict[str, Any]:
    """Score current price location in the prior 24 closed 1H bars.

    BUY favors the 24h low; SELL favors the 24h high. The normalized score
    is 1 at the preferred extreme and 0 at the opposite extreme.
    """
    result = {
        "score": None, "score_0_100": None, "price": price,
        "low_24h": None, "high_24h": None, "position": None,
        "direction": direction, "candle_count": 0,
        "timeframe": "1h", "lookback_closed_candles": 24,
        "reason": "insufficient_24h_closed_1h_candles",
    }
    if direction not in ("bullish", "bearish") or price is None or price <= 0:
        return {**result, "reason": "invalid_price_or_direction"}
    recent = candles[-24:]
    if len(recent) != 24:
        return result
    highs = [_number(row.get("high")) for row in recent]
    lows = [_number(row.get("low")) for row in recent]
    if any(value is None for value in highs + lows):
        return {**result, "candle_count": len(recent), "reason": "invalid_24h_closed_1h_candles"}
    low_24h, high_24h = min(lows), max(highs)
    width = high_24h - low_24h
    if width <= 0:
        return {
            **result, "low_24h": low_24h, "high_24h": high_24h,
            "candle_count": len(recent), "reason": "zero_24h_price_range",
        }
    position = _clamp((price - low_24h) / width)
    score = 1.0 - position if direction == "bullish" else position
    return {
        "score": round(score, 6), "score_0_100": round(score * 100.0, 3),
        "price": price, "low_24h": low_24h, "high_24h": high_24h,
        "position": round(position, 6), "direction": direction,
        "candle_count": len(recent), "timeframe": "1h",
        "lookback_closed_candles": 24, "reason": None,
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


def _continuation_opportunity_score(
    asset: dict[str, Any], direction: str, zone: dict[str, Any],
    max_quote_volume: float, universe_median_range_pct: float | None,
) -> dict[str, Any]:
    """Rank qualified candidates by healthy-trend strength, equal-weight 1H ADX/ER and 24h price position, plus remaining continuation opportunity.

    This is an uncalibrated ranking score, not a forecast or a probability.
    """
    candles = _hourly_candles(asset)
    closes = [float(row["close"]) for row in candles if _number(row.get("close")) is not None]
    adx_er_priority = _directional_adx_er_priority(asset, direction)
    structure = 10.0
    hourly_adx_er = adx_er_priority.get("1h") or {}
    adx_score = 15.0 * _clamp((hourly_adx_er.get("adx_score") or 0.0) / 50.0)
    er_score = 15.0 * _clamp((hourly_adx_er.get("er_score") or 0.0) / 50.0)
    daily_return = _number((asset.get("daily_trend") or {}).get("return_24h_pct"))
    direction_sign = 1.0 if direction == "bullish" else -1.0
    daily_momentum_score = 8.0 * _clamp((daily_return or 0.0) * direction_sign / 12.0)

    slope_score = 0.0
    if len(closes) >= 13:
        short_move = (closes[-1] / closes[-4] - 1.0) * direction_sign
        prior_move = (closes[-4] / closes[-7] - 1.0) * direction_sign
        slope_score = 6.0 * _clamp((short_move + max(0.0, short_move - prior_move)) / 0.025)
    cmf = _e2_cmf(candles, 20)
    cmf_score = 5.0 * _clamp(((cmf or 0.0) * direction_sign + 0.15) / 0.30)

    macd = _e2_macd(closes) if len(closes) >= 40 else {}
    line, signal = _number(macd.get("line")), _number(macd.get("signal"))
    hourly_range_pct = _historical_hourly_range_pct(asset, 24)
    macd_score = 0.0
    if line is not None and signal is not None and hourly_range_pct and hourly_range_pct > 0:
        gap_pct = abs(line - signal) / max(closes[-1], 1e-12) * 100.0
        distance_range = gap_pct / hourly_range_pct
        hist = _number(macd.get("histogram"))
        hist_prev = _number(macd.get("histogram_previous"))
        slope_ok = (hist is not None and hist_prev is not None and
                    (hist > hist_prev if direction == "bullish" else hist < hist_prev))
        pre_cross = (line < signal if direction == "bullish" else line > signal)
        if pre_cross and slope_ok:
            macd_score = 12.0 * _clamp(1.0 - distance_range / 1.5)
        elif not pre_cross and gap_pct <= hourly_range_pct * 0.25:
            macd_score = 7.0

    reversal = _hourly_reversal(asset, direction)
    price = _number(asset.get("last_price")) or _number(asset.get("last_closed_price"))
    structural = (
        _hourly_structural_room_and_risk(candles, direction, price, hourly_range_pct)
        if price and price > 0 else
        {"target": None, "stop": None, "room_pct": None, "risk_pct": None, "reward_risk": None}
    )
    room_pct = structural.get("room_pct")
    reward_risk = structural.get("reward_risk")
    target_space_score = 0.0
    risk_reward_score = 0.0
    price_24h_position = _directional_24h_price_position(candles, price, direction)
    price_24h_position_score = (
        15.0 * _clamp(price_24h_position["score"])
        if price_24h_position.get("score") is not None else 0.0
    )
    if room_pct is not None and hourly_range_pct and hourly_range_pct > 0:
        target_space_score = 10.0 * _clamp(room_pct / max(hourly_range_pct * 3.0, 0.25))
    if reward_risk is not None:
        risk_reward_score = 5.0 * _clamp(reward_risk / 3.0)

    range_pct = _historical_hourly_range_pct(asset, 168)
    low_range_penalty = 0.0
    if range_pct is not None:
        relative_penalty = (
            8.0 * _clamp((universe_median_range_pct - range_pct) / universe_median_range_pct)
            if universe_median_range_pct and universe_median_range_pct > 0 else 0.0
        )
        absolute_reference_hourly_range_pct = 0.5
        absolute_penalty = 8.0 * _clamp(
            (absolute_reference_hourly_range_pct - range_pct) / absolute_reference_hourly_range_pct
        )
        low_range_penalty = max(relative_penalty, absolute_penalty)

    quality_passed = bool(
        room_pct is not None and room_pct > 0
        and reward_risk is not None and reward_risk >= 1.0
    )
    quality_rejection_reasons = []
    if room_pct is None or room_pct <= 0:
        quality_rejection_reasons.append("no_intact_structural_target")
    if reward_risk is None or reward_risk < 1.0:
        quality_rejection_reasons.append("potential_reward_risk_below_1r")

    quote_volume = _number((asset.get("derivatives") or {}).get("quote_volume_24h"))
    liquidity_score = 5.0 * (
        _clamp(log1p(max(0.0, quote_volume)) / log1p(max_quote_volume))
        if quote_volume and max_quote_volume > 0 else 0.0
    )
    reversal_score = 5.0 * _clamp((reversal.get("confirmation_count") or 0) / 4.0)
    trend_score = structure + adx_score + er_score + slope_score + cmf_score + daily_momentum_score
    forward_score = macd_score + target_space_score + price_24h_position_score + risk_reward_score + liquidity_score + reversal_score
    total = 100.0 * _clamp((trend_score + forward_score - low_range_penalty) / 111.0)
    return {
        "score": round(total, 3),
        "score_type": "uncalibrated_continuation_opportunity_score",
        "score_normalization_max_raw": 111.0,
        "trend_quality_score": round(trend_score, 3),
        "adx_er_priority_score": adx_er_priority.get("score"),
        "adx_er_priority": adx_er_priority,
        "price_24h_position": price_24h_position,
        "forward_opportunity_score": round(forward_score, 3),
        "historical_low_range_penalty": round(low_range_penalty, 3),
        "historical_hourly_range_pct": round(range_pct, 5) if range_pct is not None else None,
        "quality_passed": quality_passed,
        "quality_rejection_reasons": quality_rejection_reasons,
        "structural_target_price": round(float(structural["target"]), 10) if structural.get("target") is not None else None,
        "structural_stop_price": round(float(structural["stop"]), 10) if structural.get("stop") is not None else None,
        "structural_room_pct": round(float(room_pct), 5) if room_pct is not None else None,
        "structural_risk_pct": round(float(structural["risk_pct"]), 5) if structural.get("risk_pct") is not None else None,
        "potential_reward_risk": round(float(reward_risk), 4) if reward_risk is not None else None,
        "minimum_structural_room_pct": 0.0,
        "minimum_potential_reward_risk": 1.0,
        "components": {
            "daily_trend_base": round(structure, 3),
            "hourly_adx": round(adx_score, 3),
            "hourly_efficiency_ratio": round(er_score, 3),
            "slope_acceleration": round(slope_score, 3),
            "volume_pressure_cmf": round(cmf_score, 3),
            "daily_directional_momentum": round(daily_momentum_score, 3),
            "macd_pre_cross": round(macd_score, 3),
            "structural_room": round(target_space_score, 3),
            "price_24h_position": round(price_24h_position_score, 3),
            "potential_reward_risk": round(risk_reward_score, 3),
            "liquidity": round(liquidity_score, 3),
            "turn_confirmation": round(reversal_score, 3),
        },
        "selection_priority": "equal_weight_1h_adx_er_24h_price_position_then_continuation_opportunity_score",
    }


class TrendIntelligenceEngine:
    """Engine 2: BTC permission plus healthy-trend 1H pullback/base candidate admission."""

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
        breakout_time_ms = _smc_breakout_time_ms(event)
        breakout_age_ms = now_ms - breakout_time_ms if breakout_time_ms is not None else None
        window_time_valid = (
            breakout_age_ms is not None
            and -5 * 60 * 1000 <= breakout_age_ms <= BTC_PERMISSION_WINDOW_MS
        )
        # Evaluate RSI on the latest fully closed 1H candle available at the
        # moment the 30m SMC breakout candle closed; later RSI movement cannot
        # revoke an already-open seven-hour permission window.
        rsi_candles_at_break = (
            [row for row in candles_1h
             if int(row.get("time") or 0) + ONE_HOUR_MS <= breakout_time_ms]
            if breakout_time_ms is not None else []
        )
        rsi_value, rsi_signal = _rsi_signal_pair(rsi_candles_at_break)
        rsi_available = rsi_value is not None
        rsi_threshold_ok = bool(
            rsi_available and (
                rsi_value < 50.0 if direction == "bullish" else
                rsi_value > 50.0 if direction == "bearish" else False
            )
        )
        smc_ok = (
            smc.get("status") == "ok" and direction in ("bullish", "bearish")
            and breakout_color == expected_color and window_time_valid
        )
        smc_15m_aligned = (
            smc_15m.get("status") == "ok"
            and direction_15m in ("bullish", "bearish")
            and direction_15m == direction
        )
        valid = smc_ok and smc_15m_aligned and fatigue_ok and rsi_threshold_ok
        expires_at_ms = breakout_time_ms + BTC_PERMISSION_WINDOW_MS if breakout_time_ms is not None else None
        return {
            "active": valid, "direction": direction if smc_ok else None,
            "direction_source": "latest_valid_BTC_30m_SMC_breakout",
            "hourly_fatigue_guard": fatigue, "fatigue_allowed": fatigue_ok, "hourly_data_fresh": hourly_data_fresh,
            "rsi_1h": {"status": "ok" if rsi_available else "unknown",
                       "value": round(rsi_value, 4) if rsi_value is not None else None,
                       "signal": round(rsi_signal, 4) if rsi_signal is not None else None,
                       "allowed": rsi_threshold_ok, "timeframe": "1h",
                       "rule": "BUY: RSI below 50 at the SMC breakout; SELL: RSI above 50 at the SMC breakout"},
            "window": {
                "duration_hours": 7,
                "started_at_ms": breakout_time_ms,
                "expires_at_ms": expires_at_ms,
                "remaining_seconds": max(0, int((expires_at_ms - now_ms) / 1000)) if expires_at_ms is not None else 0,
                "active_by_time": window_time_valid,
            },
            "stage": "smc_30m_breakout_7h_window" if valid else "unknown",
            "stage_fa": "پنجره هفت‌ساعته شکست معتبر SMC سی‌دقیقه‌ای" if valid else "نامشخص",
            "timeframe": "30m", "source": "BTC 30m SMC breakout; RSI(14) 1h threshold at breakout",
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
            "rejection_reasons": (
                [] if valid else
                ([ "btc_30m_smc_breakout_unavailable"] if not smc_ok else [])
                + ([ "btc_15m_smc_breakout_missing_or_misaligned_with_30m"] if smc_ok and not smc_15m_aligned else [])
                + ([ "btc_hourly_fatigue_blocked_or_unknown"] if smc_ok and not fatigue_ok else [])
                + ([ "btc_hourly_rsi_not_on_required_side_of_50_at_breakout"] if smc_ok and not rsi_threshold_ok else [])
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
        daily_directional_top_10 = _daily_directional_top_10_symbols(assets, direction)

        for key, raw_asset in assets.items():
            asset = raw_asset if isinstance(raw_asset, dict) else {}
            candles_1h = _hourly_candles(asset)
            now_ms = int(datetime.now(timezone.utc).timestamp() * 1000)
            hourly_data_fresh = _hourly_candles_fresh(candles_1h, now_ms)
            # Candidate admission requires a healthy daily main trend plus the 1H
            # pullback/base, aligned RSI and non-blocked fatigue. Entry belongs to 5M.
            zone = _hourly_swing_zone(asset, direction, require_price_inside=False) if gate_active else {
                "qualified": False, "timeframe": "1h", "reason": "btc_market_window_closed",
            }
            hourly_state = (asset.get("timeframes") or {}).get("1h") or {}
            trend_1h = hourly_state.get("direction")
            trend_1h_ok = bool(
                gate_active and hourly_state.get("status") == "ok"
                and str(trend_1h or "").lower() == direction
            )
            price = _number(asset.get("last_price")) or _number(asset.get("last_closed_price"))
            daily_profile = asset.get("daily_trend") or {}
            daily_trend_ok = _daily_trend_is_healthy(asset, direction)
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
                and asset_fatigue.get("status") == "healthy" and not asset_fatigue.get("blocked")
            )
            asset_rsi, asset_rsi_signal = _rsi_signal_pair(candles_1h)
            asset_rsi_available = asset_rsi is not None and asset_rsi_signal is not None
            asset_rsi_ok = bool(
                gate_active and asset_rsi_available and (
                    asset_rsi > asset_rsi_signal if direction == "bullish" else
                    asset_rsi < asset_rsi_signal if direction == "bearish" else False
                )
            )
            technical_rating = asset.get("technical_rating") or {}
            technical_rating_1h = str(
                ((technical_rating.get("ratings") or {}).get("1h") or "")
            ).upper()
            expected_technical_rating = (
                "BULLISH" if direction == "bullish" else
                "BEARISH" if direction == "bearish" else ""
            )
            technical_rating_1h_ok = bool(
                gate_active and technical_rating.get("status") == "ok"
                and technical_rating_1h == expected_technical_rating
            )
            log_regression_midline = (
                _hourly_log_regression_midline(asset, direction)
                if gate_active and hourly_data_fresh else {
                    "status": "unknown", "timeframe": "1h", "length": 300,
                    "direction": "unknown", "slope": None, "slope_pct": None,
                    "previous_midline": None, "current_midline": None,
                    "expected_direction": direction, "allowed": False,
                    "reason": "stale_or_missing_1h_candles",
                }
            )
            log_regression_midline_ok = bool(
                gate_active and log_regression_midline.get("status") == "ok"
                and log_regression_midline.get("allowed") is True
            )
            is_eligible = bool(
                gate_active and hourly_data_fresh
                and daily_trend_ok
                and continuation_setup.get("qualified") is True
                and asset_fatigue_ok and asset_rsi_ok and technical_rating_1h_ok
                and log_regression_midline_ok
            )
            rejection_reasons = []
            if not gate_active:
                rejection_reasons.append("btc_market_window_closed")
            else:
                if not hourly_data_fresh:
                    rejection_reasons.append("asset_1h_candles_stale_or_missing")
                if not daily_trend_ok:
                    rejection_reasons.append("daily_trend_not_healthy_or_not_aligned")
                if continuation_setup.get("qualified") is not True:
                    rejection_reasons.append(str(continuation_setup.get("reason") or "hourly_pullback_base_not_confirmed"))
                if not asset_fatigue_ok:
                    rejection_reasons.append("asset_hourly_fatigue_blocked_or_unknown")
                if not asset_rsi_ok:
                    rejection_reasons.append("asset_hourly_rsi_signal_misaligned_or_unknown")
                if not technical_rating_1h_ok:
                    rejection_reasons.append("asset_hourly_technical_rating_misaligned_or_unknown")
                if not log_regression_midline_ok:
                    rejection_reasons.append("asset_hourly_log_regression_midline_slope_or_recent_candle_position_misaligned_or_unknown")
            symbol = str(asset.get("symbol") or key).upper()
            daily = _number((asset.get("daily_trend") or {}).get("return_24h_pct"))
            momentum = ((asset.get("timeframes") or {}).get("1h") or {}).get("momentum_pct") or {}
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
                                    "entry_timeframe_owner": "5m_signal_monitor"},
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
                "asset_1h_technical_rating": {
                    "status": technical_rating.get("status", "unavailable"),
                    "rating": technical_rating_1h or None,
                    "expected": expected_technical_rating or None,
                    "allowed": technical_rating_1h_ok, "timeframe": "1h",
                },
                "asset_1h_log_regression_midline": log_regression_midline,
                "pullback_setup": pullback_setup,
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
                    "daily_trend_healthy": daily_trend_ok,
                    "continuation_structure_1h": continuation_setup.get("qualified") is True,
                    "rsi_1h": asset_rsi_ok, "fatigue_1h": asset_fatigue_ok,
                    "technical_rating_1h": technical_rating_1h_ok,
                    "log_regression_midline_1h": log_regression_midline_ok,
                    "entry_trigger": "5m_signal_monitor_only",
                    "hourly_adx_er": "weighted_ranking_only",
                    "passed": is_eligible,
                },
                "daily_return_24h_pct": daily,
                "daily_directional_top_10": symbol in daily_directional_top_10,
                "last_price": price,
                "quote_volume_24h": _number((asset.get("derivatives") or {}).get("quote_volume_24h")),
                "technical_rating": technical_rating,
            }
            evaluations.append(item)
            if is_eligible:
                eligible.append(item)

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
            score = _continuation_opportunity_score(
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
        ranked_eligible = sorted(
            eligible,
            key=lambda item: (
                float(item.get("score") or 0.0),
                float((item.get("opportunity") or {}).get("adx_er_priority_score") or 0.0),
                float((item.get("opportunity") or {}).get("forward_opportunity_score") or 0.0),
                float((item.get("opportunity") or {}).get("trend_quality_score") or 0.0),
                float((item.get("opportunity") or {}).get("components", {}).get("structural_room") or 0.0),
                float(item.get("quote_volume_24h") or 0.0),
            ),
            reverse=True,
        )
        for rank, item in enumerate(ranked_eligible, 1):
            item["rank"] = rank
            item["selection_priority"] = "healthy_daily_trend_then_1h_pullback_base_continuation_then_equal_weight_hourly_adx_er_24h_price_position_and_continuation_score"
        selected = ranked_eligible[:MAX_CANDIDATES]

        rejection_counts = {
            reason: sum(reason in (x.get("rejection_reasons") or []) for x in evaluations)
            for reason in sorted({reason for x in evaluations for reason in (x.get("rejection_reasons") or [])})
        }
        return {
            "schema_version": SCHEMA_VERSION,
            "engine": "scanner1_btc_permission_1h_pullback_continuation_top10_selector_and_integrated_entry_monitor",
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
                "max_selected": MAX_CANDIDATES, "discovery_timeframe": "1h", "signal_search_window_minutes": 60,
                "asset_location_rule": "1h_pullback_base_and_initial_continuation_response; support_resistance_box_is_diagnostic_only",
                "asset_admission_conditions": [
                    "mandatory 1H pullback completion and initial continuation response: higher-low base for BUY or lower-high ceiling for SELL",
                    "mandatory healthy daily trend aligned with BTC direction (persistent/developing; not range-like or late/extended)",
                    "mandatory direction-aligned 1H RSI versus its signal line",
                    "mandatory known and non-blocked 1H fatigue state",
                    "mandatory 1H log-regression midline slope aligned with BTC direction",
                    "weighted daily ADX/ER ranking; no 6H ADX/ER or daily-mover top-10 priority",
                ],
                "primary_selection_trigger": "1H pullback-to-main-trend continuation structure; entry signal is monitored using the original 5M formula",
                "asset_hourly_rsi_rule": "mandatory_admission_gate; BUY RSI above signal, SELL RSI below signal",
                "asset_hourly_fatigue_rule": "mandatory_admission_gate; hourly fatigue must be known and not blocked",
                "asset_smc_alignment_rule": "Asset 15m/30m SMC breakouts are diagnostics only and are not asset-admission gates.",
                "candidate_retention": "Retain only while BTC window, healthy daily trend, 1H pullback/base structure, 1H RSI and 1H fatigue remain valid; every candidate has a fixed 60-minute signal-search window.",
                "ranking_priority": ["healthy_daily_trend", "1h_pullback_base_and_initial_continuation", "weighted_hourly_adx_er_descending", "continuation_opportunity_score", "remaining_structural_room", "liquidity"],
                "score_type": "uncalibrated_continuation_opportunity_proxy_not_a_calibrated_probability",
                "score_weights": {"trend_quality": 59, "continuation_opportunity": 42, "hourly_adx_er_weight": 30},
                "quality_floor": {"minimum_structural_room_pct": 0.0,
                                  "minimum_potential_reward_risk": 1.0,
                                  "role": "ranking_diagnostic_only_not_an_admission_gate"},
                "historical_low_range_penalty": "max(relative_to_eligible_universe_median, absolute_below_0.5_percent_hourly_true_range)",
                "note": "BTC market permission and final signal controls are unchanged. Asset admission requires a healthy daily trend aligned with the permitted direction, completed 1H pullback/base with initial return toward the main trend, aligned 1H RSI and non-blocked known 1H fatigue. Weighted daily ADX/ER and continuation opportunity rank the best 10. No daily-mover top-10 priority, 6H ADX/ER priority, 15M SQZMOM admission gate or 4H asset-trend gate is used. Every selected asset has a 60-minute signal-search window; entry uses the original 5M formula.",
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
                "trend_1h_aligned_count": sum(1 for x in evaluations if (x.get("asset_1h_trend") or {}).get("allowed")),
                "asset_hourly_fatigue_passed_count": sum(1 for x in evaluations if (x.get("asset_gate") or {}).get("fatigue_1h")),
                "asset_hourly_rsi_passed_count": sum(1 for x in evaluations if (x.get("asset_gate") or {}).get("rsi_1h")),
                "support_resistance_box_1h_count": sum(1 for x in evaluations if (x.get("asset_gate") or {}).get("support_resistance_box_1h")),
                "daily_trend_healthy_count": sum(1 for x in evaluations if (x.get("asset_gate") or {}).get("daily_trend_healthy")),
                "selection_cap": MAX_CANDIDATES,
            },
            "selected_top_10": selected,
            "ranked_eligible_candidates": ranked_eligible,
            "all_asset_evaluations": evaluations,
            "handoff_to_engine2_signal": {
                "instruction": "There is no standalone Engine 3 process: Engine 2 continuously monitors its canonical top-10 list. Admission requires healthy daily trend, 1H pullback/base/initial continuation, aligned 1H RSI and non-blocked 1H fatigue while the BTC window is open. Weighted daily ADX/ER and continuation opportunity rank up to 10 candidates. Every candidate has a 60-minute signal-search window; entry is monitored with the original 5M formula.",
                "candidate_symbols": [x["symbol"] for x in selected],
            },
        }
