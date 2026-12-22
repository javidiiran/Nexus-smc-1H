"""NEXUS FUTURES Engine 3: closed-candle entry planning for Engine 2 candidates."""
from __future__ import annotations

from datetime import datetime, timezone
from math import isfinite
from typing import Any

from .engine1 import _closed_candles, _ema, _atr, _macd, _rsi, _bollinger, _dmi_adx, _structure
from .market_data import KrakenPublicClient
from .fatigue_guard import evaluate_hourly_fatigue

SCHEMA_VERSION = "nexus.engine3.entry-plan.v1"
LEVERAGE = 10.0


def _valid_entry_zone(zone: dict[str, Any] | None) -> bool:
    zone = zone or {}
    low, high = zone.get("low"), zone.get("high")
    return (
        isinstance(low, (int, float)) and isinstance(high, (int, float))
        and isfinite(float(low)) and isfinite(float(high))
        and float(low) > 0 and float(high) >= float(low)
    )


def _recent_volume_ratio(candles: list[dict], baseline_bars: int = 20,
                         recent_bars: int = 3) -> float | None:
    """Compare the mean of the last three closed bars with the prior 20-bar mean.

    A single zero-volume final candle can be a Kraken feed/aggregation outlier;
    smoothing across three closed bars avoids suppressing an otherwise valid setup.
    """
    if len(candles) < baseline_bars + recent_bars:
        return None
    prior = [float(x.get("volume") or 0.0)
             for x in candles[-(baseline_bars + recent_bars):-recent_bars]]
    recent = [float(x.get("volume") or 0.0) for x in candles[-recent_bars:]]
    if any(not isfinite(v) or v < 0 for v in prior + recent):
        return None
    baseline = sum(prior) / len(prior) if prior else 0.0
    current = sum(recent) / len(recent) if recent else 0.0
    return current / baseline if baseline > 0 else None


def _limit_entry_zone(last_close: float, swing: float, atr: float,
                      side: str, preferred_entry: float) -> tuple[float, dict[str, float]] | None:
    """Build a pullback limit zone with a real buffer from market and swing.

    Return None when price has no room for a safe retracement; that is a waiting
    state, not a permanently invalid candidate.
    """
    if not all(isfinite(float(v)) and float(v) > 0
               for v in (last_close, swing, atr, preferred_entry)) or atr <= 0:
        return None
    buffer = 0.10 * atr
    if side == "long":
        lower, upper = swing + buffer, last_close - buffer
        if lower > upper:
            return None
        entry = min(max(preferred_entry, lower), upper)
        zone = {"low": max(lower, entry - buffer), "high": min(upper, entry + buffer)}
    elif side == "short":
        lower, upper = last_close + buffer, swing - buffer
        if lower > upper:
            return None
        entry = min(max(preferred_entry, lower), upper)
        zone = {"low": max(lower, entry - buffer), "high": min(upper, entry + buffer)}
    else:
        return None
    return (entry, zone) if _valid_entry_zone(zone) else None


def _ema_series(values: list[float], period: int) -> list[float]:
    if len(values) < period:
        return []
    alpha = 2.0 / (period + 1)
    current = sum(values[:period]) / period
    result = [current]
    for value in values[period:]:
        current = alpha * value + (1.0 - alpha) * current
        result.append(current)
    return result



def _linreg_endpoint(values: list[float]) -> float | None:
    n = len(values)
    if n < 2:
        return None
    x_mean = (n - 1) / 2
    y_mean = sum(values) / n
    denominator = sum((i - x_mean) ** 2 for i in range(n))
    if denominator <= 0:
        return values[-1]
    slope = sum((i - x_mean) * (values[i] - y_mean) for i in range(n)) / denominator
    return y_mean + slope * (n - 1 - x_mean)


def _sqzmom_series(candles: list[dict], length: int = 20) -> list[float]:
    """LazyBear-style squeeze momentum: linreg of detrended price vs range midpoint."""
    highs = [float(x["high"]) for x in candles]
    lows = [float(x["low"]) for x in candles]
    closes = [float(x["close"]) for x in candles]
    raw = []
    for i in range(length - 1, len(candles)):
        hi, lo = max(highs[i-length+1:i+1]), min(lows[i-length+1:i+1])
        sma = sum(closes[i-length+1:i+1]) / length
        raw.append(closes[i] - (((hi + lo) / 2.0 + sma) / 2.0))
    result = []
    for i in range(length, len(raw) + 1):
        value = _linreg_endpoint(raw[i-length:i])
        if value is not None:
            result.append(value)
    return result



def _macd_histogram_series(candles: list[dict]) -> list[float]:
    """Efficient MACD histogram history calculated from closed candles."""
    closes = [float(x["close"]) for x in candles]
    fast, slow = _ema_series(closes, 12), _ema_series(closes, 26)
    if not fast or not slow:
        return []
    fast_aligned = fast[-len(slow):]
    line = [a - b for a, b in zip(fast_aligned, slow)]
    signal = _ema_series(line, 9)
    if not signal:
        return []
    offset = len(line) - len(signal)
    return [line[offset + i] - signal[i] for i in range(len(signal))]




def _macd_color_transition_filter(
    candles: list[dict], direction: str, timeframe: str, lookback_bars: int = 5,
    require_latest_dark: bool = False,
) -> dict[str, Any]:
    """Detect the ordered MACD histogram color transition on closed candles.

    On every entry timeframe (15M, 5M and 1M), the light -> dark pair may
    occur anywhere in the last five closed candles, but the newest closed bar
    must also remain dark and on the correct side of zero.
    """
    side = "long" if direction == "bullish" else "short" if direction == "bearish" else None
    empty = {
        "confirmed": False, "timeframe": timeframe, "direction": direction,
        "lookback_closed_candles": lookback_bars, "color_transition": None, "score": 0,
        "trigger_candle_time_ms": None, "histogram": None,
        "histogram_previous": None, "checks": {},
    }
    if side is None or len(candles) < 36:
        return {**empty, "reason": "insufficient_closed_candles_or_invalid_direction"}
    histogram = _macd_histogram_series(candles)
    if len(histogram) < 3:
        return {**empty, "reason": "macd_histogram_warmup_incomplete"}
    offset = len(candles) - len(histogram)
    transition = "light_red_to_dark_red" if side == "long" else "light_green_to_dark_green"
    if require_latest_dark:
        # First find the light -> dark pair within the last N closed candles.
        # The preceding candle is used only to classify the light bar.
        first_pair_current = max(1, len(histogram) - max(1, int(lookback_bars)) + 1)
        pair_found = False
        for index in range(len(histogram) - 1, first_pair_current - 1, -1):
            older, previous, current = (
                float(histogram[index - 2]), float(histogram[index - 1]), float(histogram[index])
            )
            if side == "long":
                pair_found = previous < 0 and previous > older and current < 0 and current < previous
            else:
                pair_found = previous > 0 and previous < older and current > 0 and current > previous
            if pair_found:
                break
        if not pair_found:
            return {
                **empty,
                "histogram_previous": float(histogram[-2]),
                "histogram": float(histogram[-1]),
                "checks": {
                    "five_closed_candles_checked": True,
                    "ordered_light_to_dark_pair_found": False,
                    "latest_closed_bar_checked": False,
                },
                "reason": "required_light_to_dark_pair_not_found_in_last_five_closed_candles",
            }

        # Only after the pair is found, independently validate the newest closed bar.
        latest_previous, latest = float(histogram[-2]), float(histogram[-1])
        latest_is_dark = (
            latest < 0 and latest < latest_previous
            if side == "long" else latest > 0 and latest > latest_previous
        )
        if not latest_is_dark:
            return {
                **empty,
                "histogram_previous": latest_previous, "histogram": latest,
                "checks": {
                    "five_closed_candles_checked": True,
                    "ordered_light_to_dark_pair_found": True,
                    "latest_closed_bar_is_dark": False,
                    "latest_closed_bar_correct_zero_line_side": bool(
                        latest < 0 if side == "long" else latest > 0
                    ),
                },
                "reason": "latest_closed_bar_is_not_dark_in_signal_direction",
            }

        candle_index = offset + len(histogram) - 1
        raw_time = candles[candle_index].get("time")
        try:
            stamp = int(float(raw_time))
            if stamp < 10_000_000_000:
                stamp *= 1000
        except (TypeError, ValueError, OverflowError):
            stamp = None
        return {
            "confirmed": True, "timeframe": timeframe, "direction": direction,
            "lookback_closed_candles": lookback_bars,
            "color_transition": transition,
            "zero_line_side": "below_zero" if side == "long" else "above_zero",
            "trigger_candle_time_ms": stamp,
            "trigger_candle_close_time_ms": (
                stamp + {"15m": 900, "5m": 300, "1m": 60}.get(timeframe, 0) * 1000
                if stamp is not None else None
            ),
            "histogram_previous": latest_previous, "histogram": latest, "score": 1,
            "checks": {
                "five_closed_candles_checked": True,
                "ordered_light_to_dark_pair_found": True,
                "latest_closed_bar_is_dark": True,
                "latest_closed_bar_correct_zero_line_side": True,
            },
            "reason": "five_bar_transition_and_latest_closed_dark_bar_confirmed",
        }

    first_current = max(2, len(histogram) - max(1, int(lookback_bars)))
    for index in range(len(histogram) - 1, first_current - 1, -1):
        older, previous, current = (
            float(histogram[index - 2]), float(histogram[index - 1]), float(histogram[index])
        )
        if side == "long":
            previous_color = previous < 0 and previous > older
            current_color = current < 0 and current < previous
            transition = "light_red_to_dark_red"
        else:
            previous_color = previous > 0 and previous < older
            current_color = current > 0 and current > previous
            transition = "light_green_to_dark_green"
        if previous_color and current_color:
            candle_index = offset + index
            raw_time = candles[candle_index].get("time")
            try:
                stamp = int(float(raw_time))
                if stamp < 10_000_000_000:
                    stamp *= 1000
            except (TypeError, ValueError, OverflowError):
                stamp = None
            return {
                "confirmed": True, "timeframe": timeframe, "direction": direction,
                "lookback_closed_candles": lookback_bars,
                "color_transition": transition, "zero_line_side": "below_zero" if side == "long" else "above_zero",
                "trigger_candle_time_ms": stamp,
                "trigger_candle_close_time_ms": (
                    stamp + {"15m": 900, "5m": 300, "1m": 60}.get(timeframe, 0) * 1000
                    if stamp is not None else None
                ),
                "histogram_previous": previous, "histogram": current, "score": 1,
                "checks": {
                    "previous_bar_correct_zero_line_side": True,
                    "previous_bar_light_color": True,
                    "current_bar_correct_zero_line_side": True,
                    "current_bar_dark_color": True,
                },
                "reason": "ordered_macd_histogram_color_transition_confirmed",
            }
    return {
        **empty,
        "histogram_previous": float(histogram[-2]),
        "histogram": float(histogram[-1]),
        "checks": {
            "zero_line_side": all(
                value < 0 for value in histogram[-lookback_bars:]
            ) if side == "long" else all(
                value > 0 for value in histogram[-lookback_bars:]
            ),
            "required_color_transition": False,
        },
        "reason": "required_macd_histogram_color_transition_not_found_in_last_five_closed_candles",
    }

def _momentum_turn(values: list[float], side: str, lookback: int = 8) -> bool:
    """Detect counter-momentum followed by two closed bars turning toward the trade."""
    if len(values) < 5:
        return False
    a, b = values[-1], values[-2]
    if side == "long":
        # One closed bar in the signal direction is enough once a recent
        # counter-move has been observed; waiting for a second bar is too late.
        turned = a > b
        counter_move = any(values[i] < values[i - 1]
                           for i in range(max(1, len(values) - lookback - 1), len(values) - 1))
    else:
        turned = a < b
        counter_move = any(values[i] > values[i - 1]
                           for i in range(max(1, len(values) - lookback - 1), len(values) - 1))
    return turned and counter_move


def _macd_directional_cross(candles: list[dict], side: str) -> bool:
    """A real MACD-line / signal-line cross on the last closed candle."""
    closes = [float(x["close"]) for x in candles]
    if len(closes) < 36:
        return False
    previous, current = _macd(closes[:-1]), _macd(closes)
    if None in (previous.get("line"), previous.get("signal"),
                current.get("line"), current.get("signal")):
        return False
    if side == "long":
        return previous["line"] <= previous["signal"] and current["line"] > current["signal"]
    return previous["line"] >= previous["signal"] and current["line"] < current["signal"]


def _timeframe_support(candles: list[dict], side: str) -> dict[str, Any]:
    """Independent confirmation: RSI recovery, EMA9 direction, DMI and volume."""
    closes = [float(x["close"]) for x in candles]
    rsi_now, rsi_prev = _rsi(closes, 14), _rsi(closes[:-1], 14)
    rsi_ok = (rsi_now is not None and rsi_prev is not None and
              (rsi_now > rsi_prev and 25 <= rsi_now <= 70 if side == "long" else
               rsi_now < rsi_prev and 30 <= rsi_now <= 75))
    ema9 = _ema_series(closes, 9)
    ema_ok = bool(ema9 and len(ema9) >= 2 and
                  (closes[-1] > ema9[-1] and ema9[-1] >= ema9[-2] if side == "long" else
                   closes[-1] < ema9[-1] and ema9[-1] <= ema9[-2]))
    dmi = _dmi_adx(candles, 14)
    dmi_ok = (dmi.get("adx") is not None and dmi["adx"] >= 12 and
              (dmi.get("plus_di", 0) > dmi.get("minus_di", 0) if side == "long" else
               dmi.get("minus_di", 0) > dmi.get("plus_di", 0)))
    volume_ratio = _recent_volume_ratio(candles)
    volume_ok = volume_ratio is not None and volume_ratio >= 0.75
    checks = {"rsi_recovery": rsi_ok, "ema9_direction": ema_ok,
              "dmi_adx_direction": dmi_ok, "volume_participation": volume_ok}
    return {"score": sum(bool(v) for v in checks.values()), "checks": checks,
            "rsi14": rsi_now, "dmi_adx": dmi, "volume_ratio": volume_ratio}


def _smc_15m_breakout(candles: list[dict], side: str) -> dict[str, Any]:
    """Require a closed 15M candle to displace beyond a fresh directional order block."""
    atr = _atr(candles, 14)
    box = _smc_order_block(candles, side, atr or 0.0)
    if box.get("status") != "valid":
        return {"confirmed": False, "box": box}
    close = float(candles[-1]["close"])
    confirmed = close > float(box["high"]) if side == "long" else close < float(box["low"])
    return {"confirmed": confirmed, "box": box, "close": close}

def _smc_order_block(candles: list[dict], side: str, atr: float) -> dict[str, Any]:
    """Find the latest opposite candle before displacement on the supplied timeframe."""
    if len(candles) < 16 or atr <= 0:
        return {"status": "unavailable"}
    start = max(10, len(candles) - 12)
    for i in range(len(candles) - 1, start - 1, -1):
        prior = candles[max(0, i - 10):i]
        if len(prior) < 5:
            continue
        candle = candles[i]
        if side == "long" and candle["close"] > max(x["high"] for x in prior):
            for j in range(i - 1, max(-1, i - 6), -1):
                source = candles[j]
                if source["close"] < source["open"]:
                    low, high = float(source["low"]), float(source["open"])
                    return {"status": "valid", "side": "bullish", "low": low, "high": high,
                            "displacement_time": candle.get("time"), "source_time": source.get("time")}
        if side == "short" and candle["close"] < min(x["low"] for x in prior):
            for j in range(i - 1, max(-1, i - 6), -1):
                source = candles[j]
                if source["close"] > source["open"]:
                    low, high = float(source["open"]), float(source["high"])
                    return {"status": "valid", "side": "bearish", "low": low, "high": high,
                            "displacement_time": candle.get("time"), "source_time": source.get("time")}
    return {"status": "no_recent_displacement"}


def _entry_confluence(candles: list[dict], side: str, atr: float) -> dict[str, Any]:
    closes = [float(x["close"]) for x in candles]
    macd_now = _macd(closes)
    macd_prev = _macd(closes[:-1])
    hist_now, hist_prev = macd_now.get("histogram"), macd_prev.get("histogram")
    macd_ok = hist_now is not None and hist_prev is not None and (
        hist_now > hist_prev if side == "long" else hist_now < hist_prev
    )
    sqz = _sqzmom_series(candles)
    sqz_now = sqz[-1] if sqz else None
    sqz_prev = sqz[-2] if len(sqz) >= 2 else None
    sqz_ok = sqz_now is not None and sqz_prev is not None and (
        sqz_now > sqz_prev if side == "long" else sqz_now < sqz_prev
    )
    rsi_now = _rsi(closes, 14)
    rsi_prev = _rsi(closes[:-1], 14)
    rsi_ok = rsi_now is not None and rsi_prev is not None and (
        25 <= rsi_now <= 62 and rsi_now > rsi_prev if side == "long" else
        38 <= rsi_now <= 75 and rsi_now < rsi_prev
    )
    smc = _smc_order_block(candles, side, atr)
    last = closes[-1]
    if smc.get("status") == "valid":
        distance = max(0.0, smc["low"] - last, last - smc["high"]) / atr
        smc["distance_atr"] = distance
        smc_ok = smc["low"] <= last <= smc["high"] or distance <= 0.60
    else:
        smc_ok = False
    volume = [x.get("volume") for x in candles[-21:-1] if x.get("volume") is not None]
    last_volume = candles[-1].get("volume")
    volume_ratio = last_volume / (sum(volume) / len(volume)) if last_volume is not None and volume and sum(volume) > 0 else None
    volume_ok = volume_ratio is not None and volume_ratio >= 0.80
    bollinger = _bollinger(closes, 20)
    bollinger_prev = _bollinger(closes[:-1], 20)
    bb_pct = bollinger.get("percent_b")
    bb_prev_pct = bollinger_prev.get("percent_b")
    bollinger_ok = bb_pct is not None and bb_prev_pct is not None and (
        (bb_pct <= 0.70 and bb_pct > bb_prev_pct) if side == "long" else
        (bb_pct >= 0.30 and bb_pct < bb_prev_pct)
    )
    dmi = _dmi_adx(candles, 14)
    dmi_ok = dmi.get("adx") is not None and dmi["adx"] >= 12 and (
        dmi.get("plus_di", 0) > dmi.get("minus_di", 0) if side == "long" else
        dmi.get("minus_di", 0) > dmi.get("plus_di", 0)
    )
    structure = _structure(candles, 20)
    structure_ok = (
        structure.get("state") == "higher_highs_higher_lows" or structure.get("breakout") == "up"
        if side == "long" else
        structure.get("state") == "lower_highs_lower_lows" or structure.get("breakout") == "down"
    )
    checks = {
        "macd": macd_ok, "sqzmom": sqz_ok, "rsi_recovery": rsi_ok,
        "smc_order_block": smc_ok, "volume": volume_ok,
        "bollinger_pullback": bollinger_ok, "dmi_adx": dmi_ok,
        "market_structure": structure_ok,
    }
    return {
        "score": sum(1 for value in checks.values() if value),
        "checks": checks,
        "macd_confirmation": "momentum_rising" if side == "long" and macd_ok else "momentum_falling" if side == "short" and macd_ok else "not_confirmed",
        "macd_histogram": hist_now,
        "macd_histogram_previous": hist_prev,
        "sqzmom_confirmation": "histogram_rising" if side == "long" and sqz_ok else "histogram_falling" if side == "short" and sqz_ok else "not_confirmed",
        "sqzmom_value": sqz_now,
        "sqzmom_previous": sqz_prev,
        "rsi14": rsi_now,
        "rsi_recovery": rsi_ok,
        "smc_order_block": smc,
        "smc_zone_status": "near_or_inside_valid_order_block" if smc_ok else smc.get("status", "unavailable"),
        "volume_ratio": volume_ratio,
        "volume_ok": volume_ok,
        "bollinger": bollinger,
        "dmi_adx": dmi,
        "structure": structure,
    }


def _hourly_swing_levels(candles: list[dict], side: str, entry: float, atr: float) -> tuple[float | None, dict[str, float]]:
    """Build 1H supply/demand zones and return their intact first-touch edges."""
    if len(candles) < 7 or atr <= 0:
        return None, {}
    highs = [float(x["high"]) for x in candles]
    lows = [float(x["low"]) for x in candles]
    opens = [float(x["open"]) for x in candles]
    closes = [float(x["close"]) for x in candles]
    pivot_highs, pivot_lows = [], []
    for i in range(2, len(candles) - 2):
        if highs[i] > max(highs[i-2:i]) and highs[i] >= max(highs[i+1:i+3]):
            pivot_highs.append(i)
        if lows[i] < min(lows[i-2:i]) and lows[i] <= min(lows[i+1:i+3]):
            pivot_lows.append(i)

    if side == "long":
        # A stop anchor must be an intact, confirmed 1H swing low below entry.
        # A pivot whose level has since been closed through is no longer support.
        intact_floors = [
            i for i in pivot_lows[-72:]
            if lows[i] < entry and not any(closes[j] < lows[i] for j in range(i + 1, len(candles)))
        ]
        floor = lows[intact_floors[-1]] if intact_floors else min(lows[-24:])
        if floor >= entry:
            return None, {}
        stop = floor - 0.25 * atr
        zones = []
        for i in pivot_highs:
            zone_low, zone_high = max(opens[i], closes[i]), highs[i]
            if zone_low <= entry:
                continue
            if any(closes[j] > zone_high for j in range(i + 1, len(candles))):
                continue
            zones.append((zone_low, zone_high))
        zones.sort(key=lambda z: z[0])
        merged = []
        for low, high in zones:
            if not merged or low > merged[-1][1] + 0.25 * atr:
                merged.append([low, high])
            else:
                merged[-1][0] = min(merged[-1][0], low)
                merged[-1][1] = max(merged[-1][1], high)
        values = [zone[0] for zone in merged]
    else:
        # A short stop anchor must be an intact, confirmed 1H swing high above entry.
        intact_ceilings = [
            i for i in pivot_highs[-72:]
            if highs[i] > entry and not any(closes[j] > highs[i] for j in range(i + 1, len(candles)))
        ]
        ceiling = highs[intact_ceilings[-1]] if intact_ceilings else max(highs[-24:])
        if ceiling <= entry:
            return None, {}
        stop = ceiling + 0.25 * atr
        zones = []
        for i in pivot_lows:
            zone_low, zone_high = lows[i], min(opens[i], closes[i])
            if zone_high >= entry:
                continue
            if any(closes[j] < zone_low for j in range(i + 1, len(candles))):
                continue
            zones.append((zone_low, zone_high))
        zones.sort(key=lambda z: z[1], reverse=True)
        merged = []
        for low, high in zones:
            if not merged or high < merged[-1][0] - 0.25 * atr:
                merged.append([low, high])
            else:
                merged[-1][0] = min(merged[-1][0], low)
                merged[-1][1] = max(merged[-1][1], high)
        values = [zone[1] for zone in merged]
    return stop, {f"tp{i}": value for i, value in enumerate(values[:4], 1)}




def _directional_momentum_state(candles: list[dict], side: str,
                               require_counter_move: bool = False) -> dict[str, Any]:
    """Closed-candle momentum evidence; the 15M trigger must turn after a counter-move."""
    closes = [float(x["close"]) for x in candles]
    macd = _macd(closes)
    macd_prev = _macd(closes[:-1])
    macd_now_hist, macd_prev_hist = macd.get("histogram"), macd_prev.get("histogram")
    sqz = _sqzmom_series(candles)
    if require_counter_move:
        # A directional slope alone is not a reversal trigger. Require recent
        # counter-momentum followed by a closed-bar turn in the trade direction.
        macd_history = _macd_histogram_series(candles)
        macd_ok = _momentum_turn(macd_history, side, lookback=8)
        sqz_ok = _momentum_turn(sqz, side, lookback=8)
    else:
        macd_ok = (
            macd_now_hist is not None and macd_prev_hist is not None
            and (macd_now_hist > macd_prev_hist if side == "long" else macd_now_hist < macd_prev_hist)
        )
        sqz_ok = bool(len(sqz) >= 2 and
                      (sqz[-1] > sqz[-2] if side == "long" else sqz[-1] < sqz[-2]))
    rsi_now, rsi_prev = _rsi(closes, 14), _rsi(closes[:-1], 14)
    rsi_ok = bool(
        rsi_now is not None and rsi_prev is not None
        and (rsi_now > rsi_prev if side == "long" else rsi_now < rsi_prev)
        and 20.0 <= rsi_now <= 80.0
    )
    volume_ratio = _recent_volume_ratio(candles, baseline_bars=20, recent_bars=2)
    volume_ok = volume_ratio is not None and volume_ratio >= 0.65
    last = candles[-1]
    candle_ok = (
        float(last["close"]) > float(last["open"]) if side == "long"
        else float(last["close"]) < float(last["open"])
    )
    ema9 = _ema_series(closes, 9)
    ema_ok = bool(ema9 and (
        closes[-1] >= ema9[-1] if side == "long" else closes[-1] <= ema9[-1]
    ))
    macd_opposite = (
        macd_now_hist is not None and macd_prev_hist is not None
        and (macd_now_hist < macd_prev_hist if side == "long" else macd_now_hist > macd_prev_hist)
    )
    sqz_opposite = bool(len(sqz) >= 2 and
                        (sqz[-1] < sqz[-2] if side == "long" else sqz[-1] > sqz[-2]))
    rsi_opposite = bool(
        rsi_now is not None and rsi_prev is not None
        and (rsi_now < rsi_prev if side == "long" else rsi_now > rsi_prev)
    )
    checks = {
        "macd_direction": macd_ok, "sqzmom_direction": sqz_ok,
        "rsi_direction": rsi_ok, "volume_participation": volume_ok,
        "directional_candle": candle_ok, "ema9_position": ema_ok,
    }
    momentum_count = int(macd_ok) + int(sqz_ok)
    score = sum(int(value) for value in checks.values())
    return {
        "confirmed": momentum_count >= 1 and score >= 2,
        "score": score, "momentum_count": momentum_count, "checks": checks,
        "macd_histogram": macd_now_hist, "macd_histogram_previous": macd_prev_hist,
        "sqzmom": sqz[-1] if sqz else None,
        "sqzmom_previous": sqz[-2] if len(sqz) >= 2 else None,
        "rsi14": rsi_now, "volume_ratio": volume_ratio,
        "opposite_momentum_count": int(macd_opposite) + int(sqz_opposite) + int(rsi_opposite),
        "opposite_checks": {"macd": macd_opposite, "sqzmom": sqz_opposite, "rsi": rsi_opposite},
    }


def _macd_line_aligned(candles: list[dict], side: str) -> dict[str, Any]:
    """1M is only a directional trend-alignment filter, not an independent trigger."""
    closes = [float(x["close"]) for x in candles]
    ema9 = _ema_series(closes, 9)
    aligned = bool(
        len(ema9) >= 2
        and (closes[-1] > ema9[-1] and ema9[-1] >= ema9[-2] if side == "long" else
             closes[-1] < ema9[-1] and ema9[-1] <= ema9[-2])
    )
    current = _macd(closes)
    return {
        "confirmed": aligned,
        "trend": "bullish" if aligned and side == "long" else
                 "bearish" if aligned and side == "short" else "not_aligned",
        "ema9": ema9[-1] if ema9 else None,
        "ema9_previous": ema9[-2] if len(ema9) >= 2 else None,
        "line": current.get("line"), "signal": current.get("signal"),
        "histogram": current.get("histogram"),
    }

def _support_without_volume(support: dict[str, Any]) -> bool:
    checks = support.get("checks") or {}
    return any(bool(checks.get(key)) for key in (
        "rsi_recovery", "ema9_direction", "dmi_adx_direction",
    ))


def _15m_trigger_at_latest_closed_candle(candles: list[dict], side: str) -> dict[str, Any]:
    """Evaluate the agreed 15M trigger combination at the latest candle of a prefix."""
    momentum = _directional_momentum_state(candles, side, require_counter_move=True)
    support = _timeframe_support(candles, side)
    smc = _smc_15m_breakout(candles, side)
    macd_cross = _macd_directional_cross(candles, side)
    volume_ratio = _recent_volume_ratio(candles, baseline_bars=20, recent_bars=2)
    volume_ok = volume_ratio is not None and volume_ratio >= 0.65
    momentum_turn = bool(
        momentum.get("momentum_count") or momentum.get("confirmed") or macd_cross
    )
    momentum_path = momentum_turn and _support_without_volume(support) and volume_ok
    smc_path = bool(smc.get("confirmed")) and volume_ok
    confirmed = bool(momentum_path or smc_path)
    trigger_type = (
        "smc_15m_order_block_breakout" if smc_path else
        "15m_momentum_reversal" if momentum_path else None
    )
    checks = {
        "macd_or_sqzmom_counter_move_turn": momentum_turn,
        "macd_line_signal_cross": bool(macd_cross),
        "rsi_ema_or_dmi_support": _support_without_volume(support),
        "volume_participation_0_65x": bool(volume_ok),
        "smc_15m_order_block_breakout": bool(smc.get("confirmed")),
    }
    return {
        "confirmed": confirmed, "score": sum(int(value) for value in checks.values()),
        "checks": checks, "momentum": momentum, "support": support,
        "smc_15m_breakout": smc, "macd_line_signal_cross": bool(macd_cross),
        "volume_ratio": volume_ratio, "volume_confirmation_floor": 0.65,
        "trigger_type": trigger_type,
    }


def _five_minute_trigger_at_latest_closed_candle(candles: list[dict], side: str) -> dict[str, Any]:
    """Evaluate the agreed 5M trigger combination at the latest candle of a prefix."""
    momentum = _directional_momentum_state(candles, side)
    support = _timeframe_support(candles, side)
    macd_cross = _macd_directional_cross(candles, side)
    momentum_turn = bool(
        momentum.get("momentum_count") or momentum.get("confirmed") or macd_cross
    )
    support_ok = _support_without_volume(support)
    confirmed = bool(momentum_turn and support_ok)
    checks = {
        "macd_or_sqzmom_alignment": momentum_turn,
        "macd_line_signal_cross": bool(macd_cross),
        "rsi_ema_or_dmi_support": support_ok,
        "volume_participation": bool((support.get("checks") or {}).get("volume_participation")),
    }
    return {
        "confirmed": confirmed, "score": sum(int(value) for value in checks.values()),
        "checks": checks, "momentum": momentum, "support": support,
        "macd_line_signal_cross": bool(macd_cross),
        "volume_ratio": momentum.get("volume_ratio"),
    }


def _trigger_in_recent_seven_with_followthrough(
    candles: list[dict], side: str, evaluator, timeframe: str
) -> dict[str, Any]:
    """Find a trigger in the last seven closed bars and require a later close in its direction.

    The trigger candle may be any of the seven most recent closed candles, but it
    must have at least one subsequent closed candle that moves beyond its close
    in the trade direction. A trigger on the newest candle is therefore pending
    until directional follow-through is actually observed.
    """
    if len(candles) < 2:
        return {"confirmed": False, "score": 0, "checks": {},
                "reason": f"Insufficient closed {timeframe} candles for follow-through.",
                "trigger_lookback_bars": 7, "trigger_candle_index": None,
                "directional_followthrough": False}
    start = max(0, len(candles) - 7)
    latest_diagnostic = None
    for trigger_index in range(start, len(candles) - 1):
        evaluated = evaluator(candles[:trigger_index + 1], side)
        latest_diagnostic = evaluated
        trigger_close = float(candles[trigger_index]["close"])
        later = candles[trigger_index + 1:]
        followthrough = any(
            float(bar["close"]) > trigger_close if side == "long"
            else float(bar["close"]) < trigger_close
            for bar in later
        )
        if evaluated.get("confirmed") and followthrough:
            result = dict(evaluated)
            result.update({
                "confirmed": True,
                "trigger_lookback_bars": 7,
                "trigger_candle_index": trigger_index,
                "trigger_candle_time": candles[trigger_index].get("time"),
                "trigger_close": trigger_close,
                "directional_followthrough": True,
                "followthrough_close": (
                    next(float(bar["close"]) for bar in later
                         if (float(bar["close"]) > trigger_close if side == "long"
                             else float(bar["close"]) < trigger_close))
                ),
            })
            return result
    result = dict(latest_diagnostic or {"score": 0, "checks": {}})
    result.update({
        "confirmed": False,
        "trigger_lookback_bars": 7,
        "trigger_candle_index": None,
        "directional_followthrough": False,
        "reason": f"No {timeframe} trigger with directional follow-through was found in the last seven closed candles.",
    })
    return result


def _15m_trigger_confirmation(candles: list[dict], side: str) -> dict[str, Any]:
    """A 15M trigger may occur on any of the last seven closed candles."""
    return _trigger_in_recent_seven_with_followthrough(
        candles, side, _15m_trigger_at_latest_closed_candle, "15M"
    )


def _five_minute_alignment(candles: list[dict], side: str) -> dict[str, Any]:
    """A 5M trigger may occur on any of the last seven closed candles."""
    return _trigger_in_recent_seven_with_followthrough(
        candles, side, _five_minute_trigger_at_latest_closed_candle, "5M"
    )


def _recent_15m_protective_stop(candles: list[dict], side: str) -> tuple[float | None, float | None]:
    """Place protection beyond the latest intact 15M swing, buffered by 0.25 ATR."""
    if len(candles) < 20:
        return None, None
    atr = _atr(candles, 14)
    if atr is None or atr <= 0:
        return None, None
    highs = [float(x["high"]) for x in candles]
    lows = [float(x["low"]) for x in candles]
    closes = [float(x["close"]) for x in candles]
    if side == "long":
        pivots = [i for i in range(max(2, len(candles)-24), len(candles)-2)
                  if lows[i] < min(lows[i-2:i]) and lows[i] <= min(lows[i+1:i+3])
                  and not any(closes[j] < lows[i] for j in range(i+1, len(candles)))]
        level = lows[pivots[-1]] if pivots else min(lows[-12:])
        return level - 0.25 * atr, level
    pivots = [i for i in range(max(2, len(candles)-24), len(candles)-2)
              if highs[i] > max(highs[i-2:i]) and highs[i] >= max(highs[i+1:i+3])
              and not any(closes[j] > highs[i] for j in range(i+1, len(candles)))]
    level = highs[pivots[-1]] if pivots else max(highs[-12:])
    return level + 0.25 * atr, level


def _plan_one_triggered(candidate: dict[str, Any], raw_1h: list[dict], raw_15m: list[dict],
                        raw_5m: list[dict], raw_1m: list[dict], now_ms: int,
                        current_price: float | None = None) -> dict[str, Any]:
    """Build a provisional structural plan for every candidate, then gate live entry."""
    direction = candidate.get("direction")
    side = "long" if direction == "bullish" else "short" if direction == "bearish" else None
    result: dict[str, Any] = {
        "symbol": candidate.get("symbol", "unknown"), "direction": direction, "side": side,
        "status": "no_setup", "entry_basis": "preserved_existing_setup_formula",
        "trigger": "15m_macd_histogram_color_transition",
    }
    if side is None:
        result["reason"] = "Engine 2 did not provide a directional candidate."
        return result

    h1 = _closed_candles(raw_1h, 3600, now_ms)
    m15 = _closed_candles(raw_15m, 900, now_ms)
    m5 = _closed_candles(raw_5m, 300, now_ms)
    m1 = _closed_candles(raw_1m, 60, now_ms)
    result.update({"closed_1h_candles": len(h1), "closed_15m_candles": len(m15),
                   "closed_5m_candles": len(m5), "closed_1m_candles": len(m1)})
    # Provisional planning must not wait for the lower-timeframe trigger feeds.
    # 1H + 15M are sufficient to calculate the initial structure; missing 5M/1M
    # data keeps those confirmation stages closed instead of erasing the setup.
    if len(h1) < 55 or len(m15) < 40:
        result.update({"status": "insufficient_data",
                       "reason": "Closed 1H/15M history is insufficient for a structural plan."})
        return result

    fatigue = evaluate_hourly_fatigue(h1, direction)
    result["hourly_fatigue_guard"] = fatigue
    if fatigue.get("status") == "unknown":
        result.update({
            "status": "blocked_fatigue_data",
            "signal_gate_status": "hourly_fatigue_data_unavailable",
            "plan_status": "hourly_fatigue_history_unavailable",
            "reason": "تاریخچهٔ بستهٔ یک‌ساعته برای ارزیابی خستگی کامل نیست؛ برای جلوگیری از عبور بدون کنترل، صدور سیگنال متوقف شد.",
        })
        return result
    if fatigue.get("blocked"):
        result.update({
            "status": "blocked_fatigue",
            "signal_gate_status": "hourly_fatigue_guard_blocked",
            "plan_status": "hourly_fatigue_guard_blocked",
            "reason": "محافظ خستگی همگرا در بازبینی پیش از ورود فعال شد؛ صدور سیگنال متوقف است.",
        })
        return result

    h1_closes = [x["close"] for x in h1]
    h1_e20, h1_e50 = _ema(h1_closes, 20), _ema(h1_closes, 50)
    h1_momentum = h1_closes[-1] / h1_closes[-7] - 1.0 if h1_closes[-7] else 0.0
    hourly_ok = (h1_e20 > h1_e50 and h1_momentum > 0) if side == "long" else (
        h1_e20 < h1_e50 and h1_momentum < 0)
    candidate_hourly = candidate.get("hourly") or {}
    asset_1h_direction = str(
        candidate_hourly.get("asset_1h_trend_direction") or "unknown"
    ).lower()
    h4_direction = str(candidate_hourly.get("four_hour_direction") or "unknown").lower()
    # Engine 2's fresh Engine 1 snapshot is authoritative for the asset's
    # classified 1H/4H trends. Recheck both here so an outdated/malformed
    # candidate can never bypass the scanner's asset-direction agreement.
    four_hour_context_supports_direction = h4_direction == direction
    asset_1h_context_supports_direction = asset_1h_direction == direction
    # Require both the fresh 1H price-trend check and Engine 1's classified
    # 1H direction, plus the 4H confirmation carried in the fresh handoff.
    asset_1h_trend_aligned = bool(hourly_ok and asset_1h_context_supports_direction)
    asset_4h_trend_aligned = bool(four_hour_context_supports_direction)
    higher_timeframe_ok = bool(asset_1h_trend_aligned and asset_4h_trend_aligned)

    m15_atr = _atr(m15, 14)
    h1_atr = _atr(h1, 14)
    reference_candles = m1 if m1 else (m5 if m5 else m15)
    market_reference = (float(current_price) if isinstance(current_price, (int, float))
                        and not isinstance(current_price, bool) and isfinite(float(current_price))
                        and float(current_price) > 0 else float(reference_candles[-1]["close"]))
    if m15_atr is None or h1_atr is None or m15_atr <= 0 or h1_atr <= 0:
        result.update({"status": "insufficient_data", "reason": "15M/1H ATR is unavailable."})
        return result

    stop, stop_level = _recent_15m_protective_stop(m15, side)
    # Choose the closest meaningful 15M pullback reference: a fresh OB midpoint,
    # otherwise EMA20. This is a planning reference only, never the final signal price.
    m15_closes = [float(x["close"]) for x in m15]
    ema20_values = _ema_series(m15_closes, 20)
    ema20 = ema20_values[-1] if ema20_values else None
    ob = _smc_order_block(m15, side, m15_atr)
    preferred_levels = []
    if isinstance(ema20, (int, float)):
        preferred_levels.append(float(ema20))
    if ob.get("status") == "valid":
        preferred_levels.append((float(ob["low"]) + float(ob["high"])) / 2.0)
    if side == "long":
        supports = [x for x in preferred_levels if x < market_reference]
        preferred = max(supports) if supports else market_reference - 0.15 * m15_atr
    else:
        resistances = [x for x in preferred_levels if x > market_reference]
        preferred = min(resistances) if resistances else market_reference + 0.15 * m15_atr

    planned_entry = preferred
    planned_zone = None
    entry_method = "15m_order_block_midpoint_or_ema20_bounded_by_15m_swing_and_atr"
    if stop_level is not None:
        optimized = _limit_entry_zone(market_reference, float(stop_level), m15_atr, side, preferred)
        if optimized:
            planned_entry, planned_zone = optimized
    if planned_zone is None:
        # Keep a visible, bounded planning range even when price is too close to
        # the structural swing for a safe retracement zone.
        half_width = 0.05 * m15_atr
        if side == "long":
            low = max(float(stop or 0.0) + 0.01 * m15_atr, planned_entry - half_width)
            high = min(market_reference, planned_entry + half_width)
        else:
            low = max(market_reference, planned_entry - half_width)
            high = min(float(stop or (planned_entry + half_width)) - 0.01 * m15_atr,
                       planned_entry + half_width)
        if low > high:
            low = high = planned_entry
        planned_zone = {"low": float(low), "high": float(high)}

    # If the preferred pullback reference lands on the wrong side of the
    # protective stop, but the current market reference is still safely beyond
    # that stop, use the market reference as the provisional plan. The final
    # signal will still use a fresh live price after all confirmations.
    safe_market_reference = (
        stop is not None
        and (market_reference > float(stop) if side == "long" else market_reference < float(stop))
    )
    wrong_side_of_stop = (
        stop is not None
        and (planned_entry <= float(stop) if side == "long" else planned_entry >= float(stop))
    )
    if safe_market_reference and wrong_side_of_stop:
        planned_entry = market_reference
        planned_zone = {"low": market_reference, "high": market_reference}
        entry_method = "safe_current_market_reference_no_valid_pullback_zone"

    raw_targets = _hourly_swing_levels(h1, side, planned_entry, h1_atr)[1]
    targets = {
        key: float(value) for key, value in raw_targets.items()
        if (float(value) > planned_entry if side == "long" else float(value) < planned_entry)
    }
    risk = (planned_entry - float(stop) if side == "long" else
            float(stop) - planned_entry) if stop is not None else None
    risk_pct = risk / planned_entry * 100.0 if risk is not None and risk > 0 else None
    margin_loss = risk_pct * LEVERAGE if risk_pct is not None else None

    # Fresh Engine 3 entry chain: strict MACD histogram color transition on
    # closed candles only. Sequence latching and the 90-minute deadline are
    # enforced by the runner; these functions only detect each timeframe event.
    trigger15 = _macd_color_transition_filter(
        m15, direction, "15m", lookback_bars=5, require_latest_dark=True
    )
    align5 = _macd_color_transition_filter(
        m5, direction, "5m", lookback_bars=5, require_latest_dark=True
    )
    macd1 = _macd_color_transition_filter(
        m1, direction, "1m", lookback_bars=5, require_latest_dark=True
    )
    result.update({
        "entry": float(planned_entry), "planned_entry": float(planned_entry),
        "entry_zone": planned_zone, "planned_entry_zone": planned_zone,
        "optimal_entry_method": entry_method,
        "current_reference_price": market_reference,
        "stop_loss": float(stop) if stop is not None else None,
        "stop_reference": "below_15m_swing_low" if side == "long" else "above_15m_swing_high",
        "stop_structure_timeframe": "15m", "stop_structure_level_15m": stop_level,
        "stop_atr_buffer_15m": 0.25 * m15_atr, "stop_atr_15m": m15_atr,
        "targets": targets, "target_timeframe": "1h",
        "target_method": "previous_intact_1h_supply_demand_zone_first_touch_edges",
        "risk_distance": risk, "risk_pct_price": risk_pct,
        "target_distances_pct": {k: abs(v/planned_entry-1.0)*100.0 for k, v in targets.items()},
        "risk_reward": ({k: abs(v-planned_entry)/risk for k, v in targets.items()}
                        if risk is not None and risk > 0 else {}),
        "leverage_assumption": LEVERAGE, "recommended_leverage": LEVERAGE,
        "margin_loss_pct_at_recommended_leverage": margin_loss,
        "estimated_margin_loss_pct_at_10x": margin_loss,
        "trigger": "15m_macd_histogram_color_transition",
        "15m_macd_color_transition": trigger15.get("color_transition"),
        "5m_macd_color_transition": align5.get("color_transition"),
        "1m_macd_color_transition": macd1.get("color_transition"),
        "15m_trigger": trigger15, "5m_alignment": align5,
        "1m_macd_alignment": macd1, "1m_trend_alignment": macd1,
        "entry_setup_confirmed": False,
        "five_minute_trend_confirmed": bool(align5["confirmed"]),
        "five_minute_volume_confirmed": bool((align5.get("checks") or {}).get("volume_participation")),
        "volume_confirmation_floor": trigger15.get("volume_confirmation_floor", 0.65),
        "entry_confluence_score": int(trigger15.get("score") or 0) + int(align5.get("score") or 0),
        "entry_confluence_checks": {"15m": trigger15.get("checks") or {}, "5m": align5.get("checks") or {},
                                    "1m_macd": macd1.get("confirmed") is True},
        "swing_low_15m": min(float(x["low"]) for x in m15[-20:]),
        "swing_high_15m": max(float(x["high"]) for x in m15[-20:]),
        "entry_status": "provisional_plan_until_all_confirmations_then_live_market_entry",
        "plan_status": "provisional_structural_plan",
        "higher_timeframe_direction_confirmed": higher_timeframe_ok,
        "asset_1h_trend_aligned": asset_1h_trend_aligned,
        "asset_4h_trend_aligned": asset_4h_trend_aligned,
        "asset_1h_trend_direction": asset_1h_direction,
        "four_hour_context_direction": h4_direction,
        "four_hour_context_supports_direction": four_hour_context_supports_direction,
    })

    # Structural SL/TP are calculated from the 15M swing and actual 1H levels.
    # The runner requires a valid stop and target at final issuance; the 1M
    # confirmation is directional EMA9 alignment.
    result["structural_diagnostics"] = {
        "protective_stop_available": stop is not None and stop_level is not None,
        "positive_structural_risk": risk is not None and risk > 0,
        "hourly_target_available": bool(targets),
        "margin_loss_within_30pct": margin_loss is None or margin_loss <= 30.0,
        "one_hour_trend_supports_direction": bool(higher_timeframe_ok),
    }
    if not trigger15["confirmed"]:
        result.update({"status": "waiting_confirmation", "signal_gate_status": "waiting_for_15m_macd_color_transition",
                       "reason": "در انتظار تغییر رنگ میله‌های MACD در ۵ کندل بسته‌شده اخیر ۱۵ دقیقه با شرط خط صفر و رنگ مخصوص جهت."})
    elif not align5["confirmed"]:
        result.update({"status": "waiting_confirmation", "signal_gate_status": "waiting_for_5m_macd_color_transition",
                       "reason": "فیلتر MACD پانزده‌دقیقه پاس شده؛ فقط تغییر رنگ MACD در ۵ کندل بسته‌شده اخیر ۵ دقیقه بررسی می‌شود."})
    elif not macd1["confirmed"]:
        result.update({"status": "waiting_confirmation", "signal_gate_status": "waiting_for_1m_macd_color_transition",
                       "reason": "فیلترهای ۱۵ و ۵ دقیقه قفل شده‌اند؛ در انتظار تغییر رنگ MACD در ۵ کندل بسته‌شده اخیر یک‌دقیقه."})
    else:
        result.update({"status": "waiting_confirmation", "signal_gate_status": "waiting_for_final_btc_gate",
                       "plan_status": "technical_conditions_confirmed_waiting_btc",
                       "reason": "تغییر رنگ MACD در زنجیره ۱۵M، سپس ۵M و سپس ۱M تأیید شده است؛ کنترل نهایی جهت یک‌ساعته BTC باقی است."})

    # The ordered 15M -> 5M -> 1M MACD histogram color-transition sequence is
    # the sole technical entry confirmation. Do not run or require the legacy
    # setup planner here: its separate volume and limit-touch gates duplicated
    # older entry rules and could veto a valid current trigger sequence.
    result["entry_setup_confirmed"] = bool(
        trigger15.get("confirmed") and align5.get("confirmed") and macd1.get("confirmed")
    )
    if not trigger15.get("confirmed"):
        result.update({
            "status": "waiting_confirmation",
            "signal_gate_status": "waiting_for_15m_macd_color_transition",
            "reason": "در انتظار تغییر رنگ MACD در ۵ کندل بسته‌شده اخیر ۱۵ دقیقه با شرط خط صفر.",
        })
    elif not align5.get("confirmed"):
        result.update({
            "status": "waiting_confirmation",
            "signal_gate_status": "waiting_for_5m_macd_color_transition",
            "reason": "فیلتر ۱۵ دقیقه پاس شده؛ در انتظار تغییر رنگ MACD در ۵ کندل بسته‌شده اخیر ۵ دقیقه.",
        })
    elif not macd1.get("confirmed"):
        result.update({
            "status": "waiting_confirmation",
            "signal_gate_status": "waiting_for_1m_macd_color_transition",
            "reason": "فیلترهای ۱۵ و ۵ دقیقه پاس شده‌اند؛ در انتظار تغییر رنگ MACD در ۵ کندل بسته‌شده اخیر یک‌دقیقه.",
        })
    else:
        result.update({
            "status": "waiting_confirmation",
            "signal_gate_status": "waiting_for_final_btc_gate",
            "plan_status": "technical_conditions_confirmed_waiting_btc",
            "reason": "زنجیره تغییر رنگ MACD در ۱۵M، ۵M و ۱M کامل شده است؛ کنترل نهایی جهت BTC باقی است.",
        })
    return result

def _plan_one(candidate: dict[str, Any], raw_1h: list[dict], raw_5m: list[dict],
              now_ms: int, raw_15m: list[dict] | None = None,
              raw_1m: list[dict] | None = None) -> dict[str, Any]:
    if raw_1m is not None:
        return _plan_one_triggered(candidate, raw_1h, raw_15m or [], raw_5m, raw_1m, now_ms)
    symbol = candidate.get("symbol", "unknown")
    direction = candidate.get("direction")
    side = "long" if direction == "bullish" else "short" if direction == "bearish" else None
    result: dict[str, Any] = {
        "symbol": symbol, "direction": direction, "side": side,
        "status": "no_setup", "reason": "", "entry_basis": "last_closed_5m_candle",
    }
    if side is None:
        result["reason"] = "Engine 2 did not provide a directional candidate."
        return result

    h1 = _closed_candles(raw_1h, 3600, now_ms)
    m15 = _closed_candles(raw_15m or [], 900, now_ms)
    m5 = _closed_candles(raw_5m, 300, now_ms)
    result["closed_1h_candles"] = len(h1)
    result["closed_15m_candles"] = len(m15)
    result["closed_5m_candles"] = len(m5)
    if len(h1) < 55 or len(m5) < 60:
        result["status"] = "insufficient_data"
        result["reason"] = "Closed 1H/5M history is insufficient for a reliable entry plan."
        return result

    h1_close = [x["close"] for x in h1]
    h1_e20, h1_e50 = _ema(h1_close, 20), _ema(h1_close, 50)
    h1_momentum = (h1_close[-1] / h1_close[-7] - 1.0) if h1_close[-7] else 0.0
    hourly_ok = (h1_e20 > h1_e50 and h1_momentum > 0) if side == "long" else (
        h1_e20 < h1_e50 and h1_momentum < 0)
    engine2_h4 = (candidate.get("hourly") or {}).get("four_hour_direction", "unknown")
    h4_ok = engine2_h4 == direction
    # Keep 4H as diagnostic context; 1H is the operative trend timeframe.
    result["four_hour_context_direction"] = engine2_h4
    result["four_hour_context_supports_direction"] = h4_ok
    if not hourly_ok:
        result["status"] = "invalidated"
        result["reason"] = "1H trend or inherited 4H context no longer supports the Engine 2 direction."
        return result

    closes = [x["close"] for x in m5]
    opens = [x["open"] for x in m5]
    highs = [x["high"] for x in m5]
    lows = [x["low"] for x in m5]
    volumes = [x.get("volume") for x in m5]
    e20_series, e50_series = _ema_series(closes, 20), _ema_series(closes, 50)
    if not e20_series or not e50_series:
        result["status"] = "insufficient_data"
        result["reason"] = "5M moving-average warm-up is incomplete."
        return result
    e20, e50 = e20_series[-1], e50_series[-1]
    # The 20/50 streams share the same final candle but have different warm-up offsets.
    e20_prev, e50_prev = e20_series[-2], e50_series[-2]
    last_close, last_open = closes[-1], opens[-1]
    previous_close = closes[-2]
    atr = _atr(m5, 14)
    if atr is None or atr <= 0:
        result["status"] = "insufficient_data"
        result["reason"] = "5M ATR is unavailable."
        return result

    confluence = _entry_confluence(m5, side, atr)

    prior_high = max(highs[-13:-1])
    prior_low = min(lows[-13:-1])
    breakout = last_close > prior_high if side == "long" else last_close < prior_low
    if side == "long":
        trend_5m = e20 > e50 and last_close > e20
        reclaim = (lows[-1] <= e20 * 1.002 and last_close > e20
                   and previous_close <= e20_prev and last_close > last_open)
        # A healthy continuation pullback may touch the EMA20/EMA50 area over
        # several closed candles, then resume upward without requiring a full
        # close back below EMA20 on the immediately preceding candle.
        recent_touch = any(
            lows[i] <= e20 * 1.006 and closes[i] >= e50 * 0.995
            for i in range(max(0, len(m5) - 6), len(m5) - 1)
        )
        pullback_continuation = (
            recent_touch and last_close > last_open
            and last_close > previous_close and last_close > e20
            and lows[-1] >= e50 * 0.995
        )
    else:
        trend_5m = e20 < e50 and last_close < e20
        reclaim = (highs[-1] >= e20 * 0.998 and last_close < e20
                   and previous_close >= e20_prev and last_close < last_open)
        recent_touch = any(
            highs[i] >= e20 * 0.994 and closes[i] <= e50 * 1.005
            for i in range(max(0, len(m5) - 6), len(m5) - 1)
        )
        pullback_continuation = (
            recent_touch and last_close < last_open
            and last_close < previous_close and last_close < e20
            and highs[-1] <= e50 * 1.005
        )

    # Reversal path: the counter-move turns on 15M first, then 5M confirms.
    m15_ready = len(m15) >= 40
    m15_sqz = _sqzmom_series(m15) if m15_ready else []
    m15_macd_hist = _macd_histogram_series(m15) if m15_ready else []
    m5_sqz = _sqzmom_series(m5)
    m5_macd_hist = _macd_histogram_series(m5)
    m15_sqz_turn = _momentum_turn(m15_sqz, side)
    m15_macd_hist_turn = _momentum_turn(m15_macd_hist, side)
    m5_sqz_turn = _momentum_turn(m5_sqz, side)
    m5_macd_hist_turn = _momentum_turn(m5_macd_hist, side)
    m15_macd_cross = _macd_directional_cross(m15, side) if m15_ready else False
    m5_macd_cross = _macd_directional_cross(m5, side)
    m15_support = _timeframe_support(m15, side) if m15_ready else {
        "score": 0, "checks": {}, "rsi14": None, "dmi_adx": {}, "volume_ratio": None}
    m5_support = _timeframe_support(m5, side)
    m15_smc = _smc_15m_breakout(m15, side) if m15_ready else {
        "confirmed": False, "box": {"status": "insufficient_15m_history"}}
    m15_momentum_turn = m15_sqz_turn or m15_macd_hist_turn or m15_macd_cross
    m5_momentum_turn = m5_sqz_turn or m5_macd_hist_turn or m5_macd_cross
    mtf_reversal_entry = (m15_momentum_turn and m5_momentum_turn
                          and m15_support["score"] >= 1 and m5_support["score"] >= 1)
    smc_15m_entry = (m15_smc["confirmed"] and
                     (m5_momentum_turn or m5_macd_cross or trend_5m))

    volume_ratio = _recent_volume_ratio(m5)
    # A retest is valid only when the latest closed candle actually overlaps
    # the directional 5M order block and closes back in the trend direction.
    smc_box = confluence["smc_order_block"]
    smc_retest = (
        smc_box.get("status") == "valid"
        and smc_box.get("side") == ("bullish" if side == "long" else "bearish")
        and lows[-1] <= smc_box.get("high", float("-inf"))
        and highs[-1] >= smc_box.get("low", float("inf"))
        and (last_close >= smc_box["low"] and last_close > last_open if side == "long" else
             last_close <= smc_box["high"] and last_close < last_open)
    )

    # Breakouts need normal/strong participation. Controlled continuation and
    # genuine SMC retests may use the modest 0.80x participation floor.
    trigger = ("smc_15m_order_block_breakout" if smc_15m_entry else
               "15m_to_5m_momentum_reversal" if mtf_reversal_entry else
               "breakout" if breakout else
               "pullback_reclaim" if reclaim else
               "smc_order_block_retest" if smc_retest else
               "healthy_pullback_continuation" if pullback_continuation else None)
    volume_floor = 0.75 if trigger in ("smc_15m_order_block_breakout",
                                      "15m_to_5m_momentum_reversal",
                                      "healthy_pullback_continuation",
                                      "smc_order_block_retest") else 1.0
    volume_ok = volume_ratio is not None and volume_ratio >= volume_floor
    result.update({
        "last_closed_5m_ms": m5[-1]["time"],
        "entry_reference": last_close,
        "ema20_5m": e20, "ema50_5m": e50, "atr14_5m": atr,
        "volume_ratio_5m": volume_ratio,
        "breakout_confirmed": breakout, "pullback_reclaim_confirmed": reclaim,
        "healthy_pullback_continuation_confirmed": pullback_continuation,
        "15m_sqzmom_turn": m15_sqz_turn,
        "15m_macd_histogram_turn": m15_macd_hist_turn,
        "15m_macd_line_signal_cross": m15_macd_cross,
        "5m_sqzmom_turn": m5_sqz_turn,
        "5m_macd_histogram_turn": m5_macd_hist_turn,
        "5m_macd_line_signal_cross": m5_macd_cross,
        "15m_reversal_support": m15_support,
        "5m_reversal_support": m5_support,
        "15m_smc_breakout": m15_smc,
        "mtf_reversal_entry_confirmed": mtf_reversal_entry,
        "smc_15m_entry_confirmed": smc_15m_entry,
        "volume_confirmation_floor": volume_floor,
        "entry_confluence_score": confluence["score"],
        "entry_confluence_checks": confluence["checks"],
        "macd_confirmation": confluence["macd_confirmation"],
        "macd_histogram_5m": confluence["macd_histogram"],
        "macd_histogram_previous_5m": confluence["macd_histogram_previous"],
        "sqzmom_confirmation": confluence["sqzmom_confirmation"],
        "sqzmom_value_5m": confluence["sqzmom_value"],
        "sqzmom_previous_5m": confluence["sqzmom_previous"],
        "rsi14_5m": confluence["rsi14"],
        "smc_order_block_5m": confluence["smc_order_block"],
        "smc_zone_status": confluence["smc_zone_status"],
        "bollinger_5m": confluence["bollinger"],
        "dmi_adx_5m": confluence["dmi_adx"],
        "structure_5m": confluence["structure"],
    })
    confirmation_reasons = []
    if not trend_5m and not mtf_reversal_entry and not smc_15m_entry:
        confirmation_reasons.append("5M EMA20/EMA50 alignment or a valid 15M-to-5M reversal/SMC path is not confirmed")
    if trigger is None:
        confirmation_reasons.append("no confirmed 15M-to-5M reversal, 15M SMC breakout, or existing 5M entry trigger")
    if not volume_ok:
        confirmation_reasons.append("5M volume is unavailable or below its confirmation threshold")

    # Estimate a patient limit entry at the nearest meaningful pullback zone.
    # Use closed-candle structure only; never chase the current/last close.
    structure_lows = lows[-13:-1]
    structure_highs = highs[-13:-1]
    entry_basis = "calculated_structural_pullback_limit"
    if side == "long":
        swing = min(structure_lows)
        preferred_entry = min(e20 - 0.15 * atr, last_close - 0.10 * atr)
        smc_box = confluence["smc_order_block"]
        if (smc_box.get("status") == "valid" and swing < smc_box["high"]
                and smc_box["low"] < last_close):
            smc_entry = min(smc_box["high"], last_close - 0.10 * atr)
            if swing < smc_entry < last_close:
                preferred_entry = smc_entry
                entry_basis = "smc_order_block_retest"
    else:
        swing = max(structure_highs)
        preferred_entry = max(e20 + 0.15 * atr, last_close + 0.10 * atr)
        smc_box = confluence["smc_order_block"]
        if (smc_box.get("status") == "valid" and smc_box["high"] > swing
                and last_close < smc_box["high"]):
            smc_entry = max(smc_box["low"], last_close + 0.10 * atr)
            if last_close < smc_entry < swing:
                preferred_entry = smc_entry
                entry_basis = "smc_order_block_retest"
    entry_plan = _limit_entry_zone(last_close, swing, atr, side, preferred_entry)
    if entry_plan is None:
        result.update({
            "status": "waiting_confirmation",
            "plan_status": "waiting_for_structural_pullback",
            "entry_status": "waiting_for_valid_pullback_zone",
            "swing_reference": swing,
            "current_reference_price": last_close,
            "atr14_5m": atr,
            "reason": (
                "Price is too close to the recent swing to define a valid buffered pullback limit zone. "
                "Keep monitoring for a new structure; do not invalidate or permanently block this candidate."
            ),
        })
        return result
    entry, entry_zone = entry_plan
    if (side == "long" and entry >= last_close) or (side == "short" and entry <= last_close):
        result["status"] = "invalidated"
        result["reason"] = "Could not calculate a structurally valid limit entry below/above market."
        return result
    h1_atr = _atr(h1, 14)
    if h1_atr is None or h1_atr <= 0:
        result["status"] = "insufficient_data"
        result["reason"] = "1H ATR is unavailable for structural stop and target levels."
        return result
    stop, targets = _hourly_swing_levels(h1, side, entry, h1_atr)
    if stop is None:
        result["status"] = "insufficient_data"
        result["reason"] = "1H swing structure is unavailable for a protective stop."
        return result
    risk = entry - stop if side == "long" else stop - entry
    if risk <= 0:
        result["status"] = "invalidated"
        result["reason"] = "The 1H structural stop is on the wrong side of the entry."
        return result
    risk_pct = risk / entry * 100.0
    distance_from_swing = (entry - swing) if side == "long" else (swing - entry)
    structural_plan = {
        "entry": entry, "limit_entry": entry, "entry_zone": entry_zone,
        "entry_basis": entry_basis,
        "swing_low_5m": min(structure_lows),
        "swing_high_5m": max(structure_highs),
        "hourly_structural_floor_1h": min(float(x["low"]) for x in h1[-24:]),
        "hourly_structural_ceiling_1h": max(float(x["high"]) for x in h1[-24:]),
        "swing_reference": swing,
        "swing_reference_type": "recent_5m_swing_low" if side == "long" else "recent_5m_swing_high",
        "distance_entry_from_swing": distance_from_swing,
        "distance_entry_from_swing_pct": distance_from_swing / swing * 100.0 if swing else None,
        "distance_entry_from_swing_atr": distance_from_swing / atr,
        "current_reference_price": last_close,
        "distance_to_entry_pct": abs(last_close / entry - 1.0) * 100.0,
        "stop_loss": stop, "stop_reference": "below_1h_structural_floor" if side == "long" else "above_1h_structural_ceiling",
        "stop_structure_timeframe": "1h",
        "stop_structure_level_1h": stop + 0.25 * h1_atr if side == "long" else stop - 0.25 * h1_atr,
        "stop_atr_buffer_1h": 0.25 * h1_atr,
        "risk_distance": risk, "risk_pct_price": risk_pct, "targets": targets,
        "target_distances_pct": {
            key: abs(float(value) / entry - 1.0) * 100.0
            for key, value in targets.items()
        },
        "target_method": "intact_1h_supply_demand_zone_first_touch_edges_after_breakout_validation_no_fixed_multiple",
        "target_timeframe": "1h",
        "trigger": trigger, "volume_ratio_5m": volume_ratio,
        "five_minute_trend_confirmed": trend_5m,
        "five_minute_volume_confirmed": volume_ok,
    }
    result.update(structural_plan)
    # Fixed planning leverage requested by the user: 10x.
    # Stop exposure is measured as price-stop distance (%) multiplied by leverage.
    # This is a planning estimate, not Kraken's exact liquidation calculation.
    stop_margin_budget_pct = 20.0
    liquidation_risk_ceiling_pct = 30.0
    recommended_leverage = LEVERAGE
    margin_loss_at_leverage = risk_pct * LEVERAGE
    # Legacy fallback reports leverage exposure but does not veto a setup by
    # a fixed 10x margin-loss ceiling. The active staged path uses the 15M stop
    # and applies the same diagnostic-only treatment in final geometry.
    result.update({
        "leverage_assumption": LEVERAGE,
        "recommended_leverage": LEVERAGE,
        "margin_loss_pct_at_recommended_leverage": margin_loss_at_leverage,
        "stop_margin_budget_pct": stop_margin_budget_pct,
        "liquidation_risk_ceiling_pct": liquidation_risk_ceiling_pct,
    })
    # A setup cannot be called ready when the final-signal validator would
    # reject it for having no intact 1H target. Keep the structural plan visible
    # and wait for a valid target zone rather than presenting a false-ready state.
    if not targets:
        result.update({
            "status": "waiting_confirmation",
            "plan_status": "waiting_for_structural_target",
            "entry_status": "waiting_for_structural_target",
            "reason": "No intact 1H supply/demand target zone is available; keep monitoring and do not issue a final signal until at least one valid structural target exists.",
        })
        return result
    # A zone is touched only when price is inside both structural boundaries.
    # A one-sided comparison incorrectly marked prices far beyond the zone as reached.
    entry_reached = entry_zone["low"] <= last_close <= entry_zone["high"]
    # New multi-timeframe routes carry their own independent confluence.
    # Existing 5M-only routes retain the original 3-of-8 threshold.
    confluence_ok = (confluence["score"] >= 3 or
                     (mtf_reversal_entry and confluence["score"] >= 1) or
                     (smc_15m_entry and confluence["score"] >= 1))
    confirmation_ok = (trigger is not None and volume_ok and
                       (trend_5m or mtf_reversal_entry or smc_15m_entry) and confluence_ok)
    result.update({
        "status": "setup_ready" if confirmation_ok else "waiting_confirmation",
        "plan_status": "confirmed_5m_trigger" if confirmation_ok else "provisional_structural_plan",
        "entry_status": (
            "entry_zone_reached_waiting_live_confirmation" if entry_reached
            else "waiting_for_limit_entry"
        ) if confirmation_ok else "wait_for_5m_confirmation_and_limit_touch",
        "reason": (
            "5M trigger and volume are confirmed. Wait for the calculated limit zone and live structural confirmation."
            if confirmation_ok else
            "Structural entry, stop and targets are calculated for planning only; " +
            "; ".join(confirmation_reasons + ([] if confluence_ok else ["MACD/SQZMOM/RSI/SMC/volume confluence below 3 of 8"])) + ". No confirmed entry signal yet."
        ),
        "leverage_assumption": LEVERAGE,
        "recommended_leverage": recommended_leverage,
        "recommended_leverage_cap": 10.0,
        "stop_margin_budget_pct": stop_margin_budget_pct,
        "liquidation_risk_ceiling_pct": liquidation_risk_ceiling_pct,
        "leverage_formula": "fixed 10x; estimated margin PnL = price move percent × 10",
        "margin_loss_pct_at_recommended_leverage": risk_pct * recommended_leverage,
        "estimated_margin_loss_pct_at_10x": risk_pct * LEVERAGE,
        "leverage_risk_status": "within_20pct_budget" if risk_pct * LEVERAGE <= stop_margin_budget_pct else "above_20pct_budget_below_30pct_ceiling",
        "execution_note": "Limit entry is an estimated pullback level, not a guaranteed future low/high. Wait for live touch and confirmation; fees, slippage and funding are excluded.",
    })
    if risk_pct * LEVERAGE > stop_margin_budget_pct:
        result["risk_warning"] = "At fixed 10x, the stop distance exceeds the 20% margin-loss planning budget but remains below the 30% rejection ceiling. Fees, slippage and maintenance margin are excluded."
    return result


class EntryTradePlanner:
    def __init__(self, client: KrakenPublicClient | None = None):
        self.client = client or KrakenPublicClient()

    def run(self, ranked: dict[str, Any]) -> dict[str, Any]:
        candidates = ranked.get("selected_top_20") or []
        symbols = [str(x.get("symbol")) for x in candidates if x.get("symbol")]
        now_ms = int(datetime.now(timezone.utc).timestamp() * 1000)
        if hasattr(self.client, "get_many_sequential"):
            # Production Engine 3 fetches one unique asset at a time, with at
            # least five seconds between asset starts. Duplicate candidate rows
            # reuse the same candles but are still planned independently below.
            market_data, failed = self.client.get_many_sequential(
                symbols,
                {"1h": 600, "15m": 72, "5m": 24, "1m": 10},
                spacing_seconds=5.0,
            )
            raw_1h, raw_15m = market_data["1h"], market_data["15m"]
            raw_5m, raw_1m = market_data["5m"], market_data["1m"]
            fail_1h, fail_15m = set(failed["1h"]), set(failed["15m"])
            fail_5m, fail_1m = set(failed["5m"]), set(failed["1m"])
        else:
            # Compatibility for injected test clients and older integrations.
            raw_1h, fail_1h = self.client.get_many_1h(symbols, lookback_hours=600)
            raw_15m, fail_15m = self.client.get_many_15m(symbols, lookback_hours=72)
            raw_5m, fail_5m = self.client.get_many_5m(symbols, lookback_hours=24)
            raw_1m, fail_1m = self.client.get_many_1m(symbols, lookback_hours=10)
        plans = []
        for candidate in candidates:
            symbol = candidate.get("symbol", "unknown")
            # A provisional entry/SL/TP plan depends on closed 1H and 15M
            # structure only. Missing 5M/1M feeds must keep confirmation pending,
            # not erase the setup; _plan_one_triggered records those gates as false.
            if symbol in fail_1h or symbol in fail_15m:
                plans.append({
                    "symbol": symbol, "direction": candidate.get("direction"),
                    "status": "data_fetch_failed",
                    "reason": "Kraken 1H/15M structural candle data could not be fetched; no provisional plan generated.",
                    "structural_data_fetch_failed": True,
                    "lower_timeframe_data_fetch_failed": {
                        "5m": symbol in fail_5m, "1m": symbol in fail_1m,
                    },
                })
                continue
            plan = _plan_one_triggered(
                candidate,
                raw_1h.get(symbol, []),
                raw_15m.get(symbol, []),
                raw_5m.get(symbol, []),
                raw_1m.get(symbol, []),
                now_ms,
            )
            plan["lower_timeframe_data_fetch_failed"] = {
                "5m": symbol in fail_5m, "1m": symbol in fail_1m,
            }
            plan["hourly_fatigue_guard"] = plan.get("hourly_fatigue_guard") or candidate.get("hourly_fatigue_guard")
            plan["candidate_score"] = candidate.get("score")
            plan["candidate_phase"] = candidate.get("phase")
            plan["daily_mover_top10_aligned"] = candidate.get("daily_mover_top10_aligned", False)
            plan["daily_adx_er_top10"] = candidate.get("daily_adx_er_top10", False)
            plan["priority_bonus"] = candidate.get("priority_bonus", 0)
            plan["technical_rating"] = candidate.get("technical_rating")
            plan["hourly"] = candidate.get("hourly") or {}
            plan["daily_return_24h_pct"] = candidate.get("daily_return_24h_pct")
            plans.append(plan)
        ready = [x for x in plans if x.get("status") == "setup_ready"]
        planned = [x for x in plans if x.get("entry") is not None and x.get("stop_loss") is not None]
        return {
            "schema_version": SCHEMA_VERSION,
            "engine": "entry_trade_planner",
            "generated_at": datetime.now(timezone.utc).isoformat(),
            "source_engine2_schema": ranked.get("schema_version"),
            "candidate_count": len(candidates),
            "setup_ready_count": len(ready),
            "planned_level_count": len(planned),
            "waiting_confirmation_count": sum(1 for x in plans if x.get("status") == "waiting_confirmation"),
            "plans": plans,
            "policy": {
                "entry_timeframe": "15m_then_5m_then_1m", "trend_validation_timeframe": "Asset 1H/4H trend alignment is informational only; directional hourly fatigue remains a hard gate, and BTC direction comes only from the latest 30m SMC breakout",
                "reversal_confirmation": "strict_ordered_MACD_histogram_color_transition: 15M light_red_to_dark_red_below_zero_for_BUY_or_light_green_to_dark_green_above_zero_for_SELL; then_same_5M_transition_within_last_5_closed_candles_with_latest_dark_bar; then_same_1M_transition_within_last_5_closed_candles_with_latest_dark_bar; each_stage_requires_latest_dark_bar; 90_minute_deadline_from_15M_pass",
                "smc_confirmation": "legacy_SMC_and_volume_entry_filters_removed_from_the_active_15M_5M_1M_confirmation_chain",
                "entry_setups": ["15m_MACD_color_transition", "5m_MACD_color_transition", "1m_MACD_color_transition"],
                "entry_confluence_minimum": "three ordered MACD histogram color-transition filters: 15m, then 5m, then 1m; asset and BTC directional hourly fatigue must remain unblocked",
                "entry_extreme_policy": "provisional entry uses the nearest valid 15M SMC order-block midpoint or EMA20 bounded by the 15M swing and ATR; final signal entry uses live price after all three confirmations",
                "planned_levels_policy": "Every candidate with sufficient closed 1H/15M data receives a provisional structural entry, a stop beyond the confirmed 15M swing low/high with a 0.25 ATR buffer, and up to four next intact 1H structural targets even before trigger confirmation; status remains waiting_confirmation until 15M trigger, 5M alignment and 1M MACD confirmation.",
                "healthy_pullback_rule": "Legacy-only path: EMA20/EMA50 aligned; recent closed candle tests EMA20/EMA50 without losing EMA50 structure; latest closed candle resumes in trend direction.",
                "entry_method": "provisional_15m_structural_entry_then_live_market_entry_after_confirmations",
                "stop_method": "confirmed_15m_swing_low_or_high_with_0.25_ATR_buffer",
                "recommended_leverage_policy": "fixed 10x estimate; report stop-distance margin exposure and warnings only; no separate 20% or 30% threshold veto is applied to the three technical confirmations and BTC daily-direction gate",
                "targets": "first-touch edges of intact 1H supply/demand zones; discard zones after confirmed hourly breakout/breakdown; up to four, no fixed multiple or percentage target",
                "leverage_assumption": LEVERAGE,
                "no_setup_policy": "Never fabricate an entry; report waiting, invalidated or insufficient-data states.",
            },
        }


    def rebuild_final_signal_setup(
        self, candidate: dict[str, Any], live_price: float
    ) -> dict[str, Any]:
        """Rebuild final structural levels from fresh candles anchored to the live entry."""
        symbol = str(candidate.get("symbol") or "")
        direction = str(candidate.get("direction") or "").lower()
        if not symbol or direction not in ("bullish", "bearish"):
            return {"status": "invalid_input", "reason": "نامزد یا جهت معتبر نیست."}
        if not isinstance(live_price, (int, float)) or isinstance(live_price, bool) or not isfinite(float(live_price)) or live_price <= 0:
            return {"status": "live_price_unavailable", "reason": "قیمت زنده برای بازسازی ستاپ معتبر نیست."}
        try:
            raw_1h = self.client.get_candles(symbol, "1h", lookback_hours=600)
            raw_15m = self.client.get_candles(symbol, "15m", lookback_hours=72)
            raw_5m = self.client.get_candles(symbol, "5m", lookback_hours=24)
            raw_1m = self.client.get_candles(symbol, "1m", lookback_hours=10)
        except Exception as exc:
            return {"status": "data_fetch_failed", "reason": f"بازخوانی تازه کندل‌ها ناموفق بود: {type(exc).__name__}"}
        now_ms = int(datetime.now(timezone.utc).timestamp() * 1000)
        rebuilt = _plan_one_triggered(
            candidate, raw_1h, raw_15m, raw_5m, raw_1m, now_ms,
            current_price=float(live_price),
        )
        if rebuilt.get("status") in ("blocked_fatigue", "blocked_fatigue_data", "insufficient_data"):
            return rebuilt
        side = "long" if direction == "bullish" else "short"
        h1 = _closed_candles(raw_1h, 3600, now_ms)
        m15 = _closed_candles(raw_15m, 900, now_ms)
        h1_atr = _atr(h1, 14)
        m15_atr = _atr(m15, 14)
        if len(h1) < 55 or len(m15) < 40 or h1_atr is None or m15_atr is None:
            return {"status": "insufficient_data", "reason": "تاریخچه تازه برای محاسبه مجدد سطوح ساختاری کافی نیست."}
        stop, stop_level = _recent_15m_protective_stop(m15, side)
        raw_targets = _hourly_swing_levels(h1, side, float(live_price), h1_atr)[1]
        targets = {
            key: float(value) for key, value in raw_targets.items()
            if (float(value) > float(live_price) if side == "long" else float(value) < float(live_price))
        }
        m15_closes = [float(x["close"]) for x in m15]
        swing_low = min(float(x["low"]) for x in m15[-20:])
        swing_high = max(float(x["high"]) for x in m15[-20:])
        rebuilt.update({
            "entry": float(live_price), "planned_entry": float(live_price),
            "current_reference_price": float(live_price),
            "entry_zone": {"low": float(live_price), "high": float(live_price)},
            "planned_entry_zone": {"low": float(live_price), "high": float(live_price)},
            "entry_basis": "fresh_structural_rebuild_at_live_market_price_after_three_filters",
            "stop_loss": float(stop) if stop is not None else None,
            "stop_structure_timeframe": "15m",
            "stop_structure_level_15m": stop_level,
            "stop_atr_buffer_15m": 0.25 * m15_atr,
            "stop_atr_15m": m15_atr,
            "swing_low_15m": swing_low, "swing_high_15m": swing_high,
            "targets": targets, "target_timeframe": "1h",
            "risk_distance": (float(live_price) - float(stop) if side == "long" else float(stop) - float(live_price)) if stop is not None else None,
            "final_setup_rebuilt_at": datetime.now(timezone.utc).isoformat(),
            "final_setup_rebuild_source": "fresh_1h_15m_5m_1m_kraken_candles",
        })
        risk = rebuilt["risk_distance"]
        rebuilt["risk_pct_price"] = risk / float(live_price) * 100.0 if isinstance(risk, (int, float)) and risk > 0 else None
        rebuilt["risk_reward"] = {
            key: abs(value - float(live_price)) / risk
            for key, value in targets.items()
        } if isinstance(risk, (int, float)) and risk > 0 else {}
        rebuilt["entry_setup_confirmed"] = True
        return rebuilt
