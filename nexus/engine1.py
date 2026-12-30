"""NEXUS FUTURES Engine 1: market regime + per-contract multi-indicator intelligence.

Only closed candles are used. This engine describes conditions; it never emits trade orders.
"""
from __future__ import annotations

from datetime import datetime, timezone
from math import sqrt
from statistics import pstdev
from typing import Any
import json
import os

from .market_data import KrakenPublicClient
from .technical_ratings import fetch_technical_ratings
from .fatigue_guard import evaluate_hourly_fatigue

SCHEMA_VERSION = "nexus.engine1.context.v3"
BTC_SYMBOL = "PF_XBTUSD"


def _num(value: Any) -> float | None:
    try:
        n = float(value)
        return n if n == n and abs(n) != float("inf") else None
    except (TypeError, ValueError):
        return None


def _closed_candles(raw: list[dict], interval_seconds: int, now_ms: int) -> list[dict]:
    rows = []
    for c in raw:
        ts = _num(c.get("time"))
        if ts is None:
            continue
        if ts < 10_000_000_000:
            ts *= 1000
        if ts + interval_seconds * 1000 > now_ms:
            continue
        row = {"time": int(ts)}
        for k in ("open", "high", "low", "close", "volume"):
            row[k] = _num(c.get(k))
        if all(row[k] is not None for k in ("open", "high", "low", "close")):
            rows.append(row)
    return sorted({r["time"]: r for r in rows}.values(), key=lambda r: r["time"])


def _ema(v: list[float], n: int) -> float | None:
    if len(v) < n:
        return None
    a = 2 / (n + 1)
    out = sum(v[:n]) / n
    for x in v[n:]:
        out = a * x + (1 - a) * out
    return out


def _sma(v: list[float], n: int) -> float | None:
    return sum(v[-n:]) / n if len(v) >= n else None


def _rsi(v: list[float], n: int = 14) -> float | None:
    if len(v) <= n:
        return None
    changes = [v[i] - v[i - 1] for i in range(1, len(v))]
    gains = [max(x, 0) for x in changes]
    losses = [max(-x, 0) for x in changes]
    avg_g, avg_l = sum(gains[:n]) / n, sum(losses[:n]) / n
    for i in range(n, len(gains)):
        avg_g = (avg_g * (n - 1) + gains[i]) / n
        avg_l = (avg_l * (n - 1) + losses[i]) / n
    if avg_l == 0:
        return 100.0 if avg_g > 0 else 50.0
    return 100 - 100 / (1 + avg_g / avg_l)

def _rsi_signal_pair(candles: list[dict[str, Any]], period: int = 14,
                     signal_period: int = 9) -> tuple[float | None, float | None]:
    """Return the latest RSI(14) and its SMA(9) signal line, matching chart RSI."""
    closes = [_num(row.get("close")) for row in candles if isinstance(row, dict)]
    if len(closes) < 2 or any(value is None for value in closes):
        return None, None
    gains, losses = [0.0], [0.0]
    for previous, current in zip(closes, closes[1:]):
        change = float(current) - float(previous)
        gains.append(max(change, 0.0))
        losses.append(max(-change, 0.0))
    def smma(values: list[float], length: int) -> list[float]:
        if not values:
            return []
        result = [values[0]]
        for value in values[1:]:
            result.append((result[-1] * (length - 1) + value) / length)
        return result
    avg_gain, avg_loss = smma(gains, period), smma(losses, period)
    rsi = [
        50.0 if gain + loss == 0 else
        100.0 if loss == 0 else
        100.0 - 100.0 / (1.0 + gain / loss)
        for gain, loss in zip(avg_gain, avg_loss)
    ]
    if len(rsi) < signal_period:
        return None, None
    return rsi[-1], sum(rsi[-signal_period:]) / signal_period


def _macd(v: list[float]) -> dict[str, float | None]:
    if len(v) < 35:
        return {"line": None, "signal": None, "histogram": None, "histogram_previous": None}
    # Calculate EMA streams so signal is derived from the full MACD series.
    def ema_series(values: list[float], n: int) -> list[float]:
        if len(values) < n:
            return []
        a = 2 / (n + 1)
        seed = sum(values[:n]) / n
        result = [seed]
        for x in values[n:]:
            result.append(a * x + (1 - a) * result[-1])
        return result
    fast, slow = ema_series(v, 12), ema_series(v, 26)
    offset = len(v) - len(slow)
    fast_aligned = fast[-len(slow):]
    line_series = [a - b for a, b in zip(fast_aligned, slow)]
    sig_series = ema_series(line_series, 9)
    if not sig_series:
        return {"line": None, "signal": None, "histogram": None, "histogram_previous": None}
    line = line_series[-1]
    sig = sig_series[-1]
    hist = line - sig
    prev_hist = line_series[-2] - sig_series[-2] if len(line_series) >= 2 and len(sig_series) >= 2 else None
    return {"line": line, "signal": sig, "histogram": hist, "histogram_previous": prev_hist}


def _true_ranges(c: list[dict]) -> list[float]:
    out = []
    for i in range(1, len(c)):
        cur, prev = c[i], c[i - 1]
        out.append(max(cur["high"] - cur["low"], abs(cur["high"] - prev["close"]),
                       abs(cur["low"] - prev["close"])))
    return out


def _atr(c: list[dict], n: int = 14) -> float | None:
    tr = _true_ranges(c)
    return sum(tr[-n:]) / n if len(tr) >= n else None


def _dmi_adx(c: list[dict], n: int = 14) -> dict[str, float | None]:
    if len(c) < n * 2 + 1:
        return {"plus_di": None, "minus_di": None, "adx": None}
    plus, minus, tr = [], [], []
    for i in range(1, len(c)):
        up = c[i]["high"] - c[i - 1]["high"]
        down = c[i - 1]["low"] - c[i]["low"]
        plus.append(up if up > down and up > 0 else 0.0)
        minus.append(down if down > up and down > 0 else 0.0)
        tr.append(max(c[i]["high"] - c[i]["low"], abs(c[i]["high"] - c[i-1]["close"]),
                      abs(c[i]["low"] - c[i-1]["close"])))
    dx = []
    p_s, m_s, t_s = sum(plus[:n]), sum(minus[:n]), sum(tr[:n])
    for i in range(n, len(tr)):
        p_s = p_s - p_s / n + plus[i]
        m_s = m_s - m_s / n + minus[i]
        t_s = t_s - t_s / n + tr[i]
        pdi = 100 * p_s / t_s if t_s else 0
        mdi = 100 * m_s / t_s if t_s else 0
        dx.append(100 * abs(pdi - mdi) / (pdi + mdi) if pdi + mdi else 0)
    if len(dx) < n:
        return {"plus_di": None, "minus_di": None, "adx": None}
    adx = sum(dx[:n]) / n
    for x in dx[n:]:
        adx = (adx * (n - 1) + x) / n
    last_p = 100 * p_s / t_s if t_s else 0
    last_m = 100 * m_s / t_s if t_s else 0
    return {"plus_di": last_p, "minus_di": last_m, "adx": adx}


def _bollinger(v: list[float], n: int = 20) -> dict[str, float | None]:
    if len(v) < n:
        return {"middle": None, "upper": None, "lower": None, "width_pct": None, "percent_b": None}
    mean = _sma(v, n)
    sd = pstdev(v[-n:])
    upper, lower = mean + 2 * sd, mean - 2 * sd
    width = (upper - lower) / mean * 100 if mean else None
    pb = (v[-1] - lower) / (upper - lower) if upper != lower else 0.5
    return {"middle": mean, "upper": upper, "lower": lower, "width_pct": width, "percent_b": pb}


def _volume_stats(c: list[dict], n: int = 20) -> dict[str, float | None]:
    volumes = [x.get("volume") for x in c if x.get("volume") is not None]
    if len(volumes) < n + 1:
        return {"last_volume": volumes[-1] if volumes else None, "volume_sma20": None, "volume_ratio": None,
                "obv_slope_20": None}
    avg = sum(volumes[-n-1:-1]) / n
    obv = [0.0]
    for i in range(1, len(c)):
        vol = c[i].get("volume") or 0
        obv.append(obv[-1] + (vol if c[i]["close"] > c[i-1]["close"] else
                              -vol if c[i]["close"] < c[i-1]["close"] else 0))
    return {"last_volume": volumes[-1], "volume_sma20": avg,
            "volume_ratio": volumes[-1] / avg if avg else None,
            "obv_slope_20": (obv[-1] - obv[-min(21, len(obv))]) / max(sum(volumes[-20:]), 1e-12)}


def _structure(c: list[dict], n: int = 20) -> dict[str, Any]:
    """Describe recent range and confirmed, chronological 1H swing structure."""
    s = c[-n:]
    if len(s) < n:
        return {"state": "insufficient_data", "range_high": None, "range_low": None,
                "breakout": "unknown", "swing": {"status": "insufficient_data"}}
    mid = len(s) // 2
    h1, h2 = max(x["high"] for x in s[:mid]), max(x["high"] for x in s[mid:])
    l1, l2 = min(x["low"] for x in s[:mid]), min(x["low"] for x in s[mid:])
    state = "higher_highs_higher_lows" if h2 > h1 and l2 > l1 else (
        "lower_highs_lower_lows" if h2 < h1 and l2 < l1 else "mixed_or_range")
    prior = s[:-1]
    close = s[-1]["close"]
    breakout = "up" if close > max(x["high"] for x in prior) else (
        "down" if close < min(x["low"] for x in prior) else "none")

    window = c[-min(len(c), 120):]
    raw_pivots = []
    for i in range(2, len(window) - 2):
        bar = window[i]
        if bar["high"] > max(window[j]["high"] for j in (i-2, i-1, i+1, i+2)):
            raw_pivots.append({"type": "high", "price": bar["high"], "index": i})
        if bar["low"] < min(window[j]["low"] for j in (i-2, i-1, i+1, i+2)):
            raw_pivots.append({"type": "low", "price": bar["low"], "index": i})
    raw_pivots.sort(key=lambda p: (p["index"], 0 if p["type"] == "low" else 1))
    pivots = []
    for pivot in raw_pivots:
        if pivots and pivots[-1]["type"] == pivot["type"]:
            more_extreme = (pivot["price"] > pivots[-1]["price"] if pivot["type"] == "high"
                            else pivot["price"] < pivots[-1]["price"])
            if more_extreme:
                pivots[-1] = pivot
        else:
            pivots.append(pivot)
    highs = [p for p in pivots if p["type"] == "high"]
    lows = [p for p in pivots if p["type"] == "low"]
    latest_high, latest_low = (highs[-1] if highs else None), (lows[-1] if lows else None)
    high_age = len(window) - 1 - latest_high["index"] if latest_high else None
    low_age = len(window) - 1 - latest_low["index"] if latest_low else None
    last_price = c[-1]["close"]
    atr = _atr(c, 14)
    high_distance_atr = abs(last_price - latest_high["price"]) / atr if atr and latest_high else None
    low_distance_atr = abs(last_price - latest_low["price"]) / atr if atr and latest_low else None
    recent = pivots[-4:]
    alternating = len(recent) == 4 and all(recent[i]["type"] != recent[i-1]["type"] for i in range(1, 4))
    bull_sequence = alternating and [p["type"] for p in recent] == ["low", "high", "low", "high"]
    bear_sequence = alternating and [p["type"] for p in recent] == ["high", "low", "high", "low"]
    higher_lows = len(lows) >= 2 and lows[-1]["price"] > lows[-2]["price"]
    higher_highs = len(highs) >= 2 and highs[-1]["price"] > highs[-2]["price"]
    lower_lows = len(lows) >= 2 and lows[-1]["price"] < lows[-2]["price"]
    lower_highs = len(highs) >= 2 and highs[-1]["price"] < highs[-2]["price"]
    swing_state = ("higher_highs_higher_lows" if bull_sequence and higher_highs and higher_lows else
                   "lower_highs_lower_lows" if bear_sequence and lower_highs and lower_lows else
                   "mixed_or_range")
    buy_swing = bool(atr and swing_state == "higher_highs_higher_lows" and latest_low
                     and low_age is not None and 2 <= low_age <= 12
                     and 0 <= (last_price-latest_low["price"]) / atr <= 1.1)
    sell_swing = bool(atr and swing_state == "lower_highs_lower_lows" and latest_high
                      and high_age is not None and 2 <= high_age <= 12
                      and 0 <= (latest_high["price"]-last_price) / atr <= 1.1)
    return {
        "state": state, "range_high": max(x["high"] for x in s),
        "range_low": min(x["low"] for x in s), "breakout": breakout,
        "swing": {
            "status": "ok" if highs and lows else "insufficient_pivots",
            "trend_state": swing_state,
            "latest_swing_high": latest_high["price"] if latest_high else None,
            "latest_swing_low": latest_low["price"] if latest_low else None,
            "swing_high_age_bars": high_age, "swing_low_age_bars": low_age,
            "distance_to_swing_high_atr": round(high_distance_atr, 4) if high_distance_atr is not None else None,
            "distance_to_swing_low_atr": round(low_distance_atr, 4) if low_distance_atr is not None else None,
            "buy_swing_valid": buy_swing, "sell_swing_valid": sell_swing,
            "pivot_confirmation_bars": 2, "lookback_bars": len(window),
            "confirmed_pivot_count": len(pivots),
            "recent_pivot_sequence": [{"type": p["type"], "price": p["price"],
                                       "age_bars": len(window)-1-p["index"]} for p in pivots[-6:]],
            "structure_sequence_valid": bool(bull_sequence or bear_sequence),
        },
    }




def _linear_regression_last(values: list[float], n: int) -> float | None:
    if len(values) < n:
        return None
    y = values[-n:]
    x_mean = (n - 1) / 2.0
    y_mean = sum(y) / n
    denominator = sum((i - x_mean) ** 2 for i in range(n))
    if denominator <= 0:
        return y[-1]
    slope = sum((i - x_mean) * (y[i] - y_mean) for i in range(n)) / denominator
    return y_mean + slope * (n - 1 - x_mean)


def _sqzmom(c: list[dict], n: int = 20) -> dict[str, Any]:
    """LazyBear-style squeeze momentum: BB/KC squeeze plus regression momentum."""
    if len(c) < 2 * n:
        return {"histogram": None, "histogram_previous": None, "squeeze_on": None}
    closes = [x["close"] for x in c]
    source = []
    for end in range(n - 1, len(c)):
        window = c[end - n + 1:end + 1]
        highest = max(x["high"] for x in window)
        lowest = min(x["low"] for x in window)
        mean_close = sum(x["close"] for x in window) / n
        source.append(closes[end] - ((highest + lowest) / 2.0 + mean_close) / 2.0)
    histogram = _linear_regression_last(source, n)
    previous = _linear_regression_last(source[:-1], n)
    close_window = closes[-n:]
    middle = sum(close_window) / n
    deviation = pstdev(close_window)
    true_ranges = _true_ranges(c)
    range_mean = sum(true_ranges[-n:]) / n if len(true_ranges) >= n else None
    squeeze_on = None
    if range_mean is not None:
        bb_upper, bb_lower = middle + 2.0 * deviation, middle - 2.0 * deviation
        kc_upper, kc_lower = middle + 1.5 * range_mean, middle - 1.5 * range_mean
        squeeze_on = bb_lower > kc_lower and bb_upper < kc_upper
    return {"histogram": histogram, "histogram_previous": previous,
            "slope": histogram - previous if histogram is not None and previous is not None else None,
            "squeeze_on": squeeze_on}


def _aggregate_15m_to_30m(candles: list[dict]) -> list[dict]:
    """Aggregate only complete pairs of closed 15m candles into 30m candles."""
    buckets: dict[int, list[dict]] = {}
    for candle in candles:
        stamp = candle.get("time")
        if not isinstance(stamp, (int, float)):
            continue
        bucket = int(stamp // 1_800_000)
        buckets.setdefault(bucket, []).append(candle)
    aggregated = []
    for bucket, rows in sorted(buckets.items()):
        rows.sort(key=lambda item: item["time"])
        if len(rows) != 2:
            continue
        first, last = rows
        aggregated.append({
            "time": bucket * 1_800_000,
            "open": first["open"],
            "high": max(row["high"] for row in rows),
            "low": min(row["low"] for row in rows),
            "close": last["close"],
            "volume": sum(float(row.get("volume") or 0.0) for row in rows),
        })
    return aggregated


def _swing_trigger_15m(c: list[dict], direction: str, live_price: float | None = None,
                       timeframe_minutes: int = 15) -> dict[str, Any]:
    """Find a confirmed intraday counter-swing pivot and measure directional trigger evidence."""
    if len(c) < 50 or direction not in ("bullish", "bearish"):
        return {"status": "insufficient_history", "direction": direction,
                "swing_trigger": {"qualified": False, "ready": False}}
    window = c[-96:]
    raw = []
    for i in range(2, len(window) - 2):
        bar = window[i]
        if bar["high"] > max(window[j]["high"] for j in (i-2, i-1, i+1, i+2)):
            raw.append({"type": "high", "price": bar["high"], "index": i})
        if bar["low"] < min(window[j]["low"] for j in (i-2, i-1, i+1, i+2)):
            raw.append({"type": "low", "price": bar["low"], "index": i})
    raw.sort(key=lambda p: p["index"])
    pivots = []
    for pivot in raw:
        if pivots and pivots[-1]["type"] == pivot["type"]:
            more_extreme = (pivot["price"] > pivots[-1]["price"] if pivot["type"] == "high"
                            else pivot["price"] < pivots[-1]["price"])
            if more_extreme:
                pivots[-1] = pivot
        else:
            pivots.append(pivot)
    expected_type = "low" if direction == "bullish" else "high"
    # Select the newest confirmed pivot of the required type. A later
    # opposite-side pivot must not hide a valid resistance high / support low.
    relevant = [p for p in pivots if p["type"] == expected_type]
    latest = relevant[-1] if relevant else None
    prior_relevant = relevant[-2] if len(relevant) >= 2 else None
    age = len(window) - 1 - latest["index"] if latest else None
    atr = _atr(c, 14)
    price = live_price if isinstance(live_price, (int, float)) and live_price > 0 else c[-1]["close"]
    distance = None
    if latest and atr and atr > 0:
        distance = ((price - latest["price"]) / atr if direction == "bullish"
                    else (latest["price"] - price) / atr)
    pivot_shape = (
        "higher_low" if direction == "bullish" and prior_relevant and latest
        and latest["price"] > prior_relevant["price"] else
        "lower_high" if direction == "bearish" and prior_relevant and latest
        and latest["price"] < prior_relevant["price"] else "first_or_unconfirmed_sequence"
    )
    # ATR normalizes the distance across assets; a two-ATR envelope and
    # six-hour maximum age are deliberately permissive discovery bounds.
    max_distance_atr = 2.0
    max_pivot_age_minutes = 360
    pivot_qualified = bool(
        latest and age is not None and 2 <= age <= max(2, max_pivot_age_minutes // timeframe_minutes)
        and distance is not None and 0.0 <= distance <= max_distance_atr
    )
    closes = [x["close"] for x in c]
    macd = _macd(closes)
    macd_hist, macd_prev = macd.get("histogram"), macd.get("histogram_previous")
    sign = 1.0 if direction == "bullish" else -1.0
    macd_turning = bool(
        isinstance(macd_hist, (int, float)) and isinstance(macd_prev, (int, float))
        and (macd_hist - macd_prev) * sign > 0
    )
    sqz = _sqzmom(c)
    sqz_hist, sqz_prev = sqz.get("histogram"), sqz.get("histogram_previous")
    sqz_turning = bool(
        isinstance(sqz_hist, (int, float)) and isinstance(sqz_prev, (int, float))
        and (sqz_hist - sqz_prev) * sign > 0
    )
    volume = _volume_stats(c)
    volume_ratio, obv_slope = volume.get("volume_ratio"), volume.get("obv_slope_20")
    volume_confirmed = bool(
        isinstance(volume_ratio, (int, float)) and volume_ratio >= 1.10
        and isinstance(obv_slope, (int, float)) and obv_slope * sign > 0
    )
    # SMC continuation confirmation: a CLOSED 15m candle must break the
    # last confirmed opposing pivot after the current counter-swing pivot.
    # This contributes to trigger ranking/readiness but never hard-blocks the universe.
    offset = len(c) - len(window)
    prior_structure = next(
        (p for p in reversed(pivots)
         if latest and p["index"] < latest["index"]
         and p["type"] == ("high" if direction == "bullish" else "low")),
        None,
    ) if latest else None
    break_level = prior_structure.get("price") if prior_structure else None
    pivot_abs_index = offset + latest["index"] if latest else -1
    smc_break = {
        "confirmed": False, "side": direction, "break_level": break_level,
        "break_time": None, "age_bars": None, "displacement_atr": None,
        "volume_ratio": None, "order_block": None,
    }
    if break_level is not None and atr and atr > 0:
        first_break_index = max(pivot_abs_index + 2, len(c) - 4, 1)
        for break_index in range(len(c) - 1, first_break_index - 1, -1):
            current_bar, previous_bar = c[break_index], c[break_index - 1]
            crossed = (
                previous_bar["close"] <= break_level < current_bar["close"]
                if direction == "bullish"
                else previous_bar["close"] >= break_level > current_bar["close"]
            )
            if not crossed:
                continue
            displacement_atr = abs(current_bar["close"] - current_bar["open"]) / atr
            prior_volumes = [
                float(x.get("volume") or 0.0)
                for x in c[max(0, break_index - 20):break_index]
                if isinstance(x.get("volume"), (int, float))
            ]
            current_volume = current_bar.get("volume")
            volume_ratio_break = (
                float(current_volume) / (sum(prior_volumes) / len(prior_volumes))
                if prior_volumes and isinstance(current_volume, (int, float))
                and sum(prior_volumes) > 0 else None
            )
            order_block = None
            for source_index in range(break_index - 1, max(-1, break_index - 6), -1):
                source = c[source_index]
                if direction == "bullish" and source["close"] < source["open"]:
                    order_block = {
                        "time": source.get("time"), "side": "bullish",
                        "low": source["low"], "high": source["open"],
                    }
                    break
                if direction == "bearish" and source["close"] > source["open"]:
                    order_block = {
                        "time": source.get("time"), "side": "bearish",
                        "low": source["open"], "high": source["high"],
                    }
                    break
            smc_break = {
                "confirmed": displacement_atr >= 0.25,
                "side": direction, "break_level": float(break_level),
                "break_time": current_bar.get("time"),
                "age_bars": len(c) - 1 - break_index,
                "displacement_atr": round(displacement_atr, 4),
                "volume_ratio": round(volume_ratio_break, 4) if volume_ratio_break is not None else None,
                "order_block": order_block,
            }
            break

    confirmations = {
        "macd_histogram_turning_toward_trend": macd_turning,
        "sqzmom_turning_toward_trend": sqz_turning,
        "volume_and_obv_confirming": volume_confirmed,
        "smc_structure_break": smc_break["confirmed"],
    }
    momentum_confirmation_count = sum(
        1 for key, value in confirmations.items()
        if key != "smc_structure_break" and value
    )
    confirmation_count = sum(1 for value in confirmations.values() if value)
    recent = c[-32:]
    recent_low = min(x["low"] for x in recent)
    recent_high = max(x["high"] for x in recent)
    price_position = ((price - recent_low) / (recent_high - recent_low)
                      if recent_high > recent_low else None)
    ready = bool(pivot_qualified and confirmation_count >= 2)
    return {
        "status": "ok", "direction": direction,
        "last_closed_candle_time": c[-1].get("time"),
        "atr14": atr, "macd_12_26_9": macd, "sqzmom_20": sqz, "volume": volume,
        "swing_trigger": {
            "qualified": pivot_qualified, "ready": ready,
            "pivot_type": latest["type"] if latest else None,
            "pivot_price": latest["price"] if latest else None,
            "pivot_age_bars": age, "pivot_age_minutes": age * timeframe_minutes if age is not None else None,
            "pivot_timeframe": f"{timeframe_minutes}m",
            "pivot_confirmation_bars": 2, "pivot_shape": pivot_shape,
            "distance_to_pivot_atr": round(distance, 4) if distance is not None else None,
            "max_distance_atr": max_distance_atr, "max_pivot_age_minutes": max_pivot_age_minutes,
            "price_position_32bars": price_position,
            "momentum_confirmations": confirmations,
            "momentum_confirmation_count": momentum_confirmation_count,
            "trigger_confirmation_count": confirmation_count,
            "required_momentum_confirmations": 2,
            "required_trigger_confirmations": 2,
            "smc_break": smc_break,
            "trigger_policy": f"{timeframe_minutes}m confirmed counter-swing pivot plus any two of MACD histogram slope, SQZMOM slope, directional volume/OBV, and a closed-candle SMC break of the prior opposing pivot; SMC is a soft confirmation, not a separate hard universe gate",
            "recent_pivot_sequence": [
                {"type": p["type"], "price": p["price"],
                 "age_bars": len(window) - 1 - p["index"]} for p in pivots[-6:]
            ],
        },
    }

def _correlation(a: list[float], b: list[float], limit: int = 48) -> float | None:
    size = min(len(a), len(b), limit)
    if size < 12:
        return None
    x, y = a[-size:], b[-size:]
    mx, my = sum(x)/size, sum(y)/size
    vx, vy = sum((z-mx)**2 for z in x), sum((z-my)**2 for z in y)
    if vx <= 0 or vy <= 0:
        return None
    return sum((x[i]-mx)*(y[i]-my) for i in range(size)) / sqrt(vx*vy)


def _returns(v: list[float]) -> list[float]:
    return [v[i]/v[i-1]-1 for i in range(1, len(v)) if v[i-1] > 0]



def _efficiency_ratio(closes: list[float], period: int = 14) -> float | None:
    if len(closes) < period + 1:
        return None
    window = closes[-period-1:]
    path = sum(abs(window[i] - window[i-1]) for i in range(1, len(window)))
    return abs(window[-1] - window[0]) / path if path > 0 else 0.0


def _daily_trend_profile(candles: list[dict]) -> dict[str, Any]:
    closes = [x["close"] for x in candles]
    if len(closes) < 22:
        return {"status": "insufficient_history", "direction": "unknown"}
    last = closes[-1]
    ema20 = _ema(closes, 20)
    ema20_prev = _ema(closes[:-5], 20)
    adx = _dmi_adx(candles, 14)
    er7, er14 = _efficiency_ratio(closes, 7), _efficiency_ratio(closes, 14)
    returns = [closes[i] / closes[i-1] - 1 for i in range(1, len(closes)) if closes[i-1] > 0]
    recent = returns[-7:]
    positive_days = sum(x > 0 for x in recent)
    negative_days = sum(x < 0 for x in recent)
    ret3 = (closes[-1] / closes[-4] - 1) * 100 if len(closes) >= 4 else None
    ret5 = (closes[-1] / closes[-6] - 1) * 100 if len(closes) >= 6 else None
    ret7 = (closes[-1] / closes[-8] - 1) * 100 if len(closes) >= 8 else None
    direction = "bullish" if ema20 and ema20_prev and last > ema20 and ema20 > ema20_prev and (ret7 or 0) > 0 else (
        "bearish" if ema20 and ema20_prev and last < ema20 and ema20 < ema20_prev and (ret7 or 0) < 0 else "neutral")
    directional_days = positive_days if direction == "bullish" else negative_days if direction == "bearish" else max(positive_days, negative_days)
    consistency = directional_days / max(len(recent), 1)
    smoothness = er7
    atr = _atr(candles, 14)
    atr_pct = atr / last * 100 if atr and last else None
    extension_atr = abs(last - ema20) / atr if ema20 and atr else None
    rsi = _rsi(closes, 14)
    adx_value = adx.get("adx")
    range_like = (er14 is not None and er14 < 0.18 and er7 is not None and er7 < 0.20 and (adx_value is None or adx_value < 20))
    late = bool(extension_atr is not None and extension_atr > 3.0 and
                ((direction == "bullish" and (rsi or 0) >= 72) or
                 (direction == "bearish" and (rsi or 100) <= 28)))
    stage = "range_or_choppy" if range_like else "late_or_extended" if late else (
        "persistent" if adx_value is not None and adx_value >= 23 and er14 is not None and er14 >= 0.30
        and consistency >= 0.65 else "developing" if direction != "neutral" else "neutral")
    return {
        "status": "ok", "direction": direction, "trend_stage": stage,
        "last_closed_candle_time": candles[-1].get("time"),
        "adx14": adx_value, "plus_di14": adx.get("plus_di"), "minus_di14": adx.get("minus_di"),
        "efficiency_ratio_7d": er7, "efficiency_ratio_14d": er14,
        "directional_days_last_7": directional_days, "directional_consistency_7d": consistency,
        "positive_days_last_7": positive_days, "negative_days_last_7": negative_days,
        "return_3d_pct": ret3, "return_5d_pct": ret5, "return_7d_pct": ret7,
        "ema20": ema20, "ema20_slope_5d_pct": ((ema20 / ema20_prev - 1) * 100 if ema20 and ema20_prev else None),
        "atr14": atr, "atr_pct": atr_pct, "extension_from_ema20_atr": extension_atr,
        "rsi14": rsi, "range_like": range_like, "late_or_extended": late,
        "smoothness_7d": smoothness,
    }

def _classify_market_state(bull_pct: float, bear_pct: float, btc_1h: dict, btc_4h: dict) -> str:
    """Classify market breadth using the authoritative Model B BTC timeframe outputs."""
    btc_adx = btc_1h.get("adx14") or 0.0
    score = btc_1h.get("trend_score") or 0
    if (bull_pct >= 60 and btc_1h.get("status") == "ok" and btc_4h.get("status") == "ok"
            and btc_1h.get("direction") == "bullish" and btc_4h.get("direction") == "bullish"
            and score >= 65 and btc_adx >= 25):
        return "strong_bullish"
    if (bear_pct >= 60 and btc_1h.get("status") == "ok" and btc_4h.get("status") == "ok"
            and btc_1h.get("direction") == "bearish" and btc_4h.get("direction") == "bearish"
            and score <= -65 and btc_adx >= 25):
        return "strong_bearish"
    return "range"


def _annotate_btc_smc_permission_on_assets(
    assets: dict[str, dict[str, Any]], direction: str | None,
) -> None:
    """Attach BTC market permission separately without overwriting each asset's Model B trend."""
    for asset in assets.values():
        if not isinstance(asset, dict):
            continue
        asset["btc_smc_permission_direction"] = direction
        asset["btc_smc_permission_source"] = "Scanner_1_SMC_30m_latest_breakout"


def _snapshot(symbol: str, c1: list[dict], c4: list[dict], btc_ret: list[float],
              btc_momentum: float | None, ticker: dict[str, Any], c1d: list[dict] | None = None) -> dict[str, Any]:
    closes = [x["close"] for x in c1]
    last = closes[-1] if closes else None
    vol_quote = _num(ticker.get("volumeQuote"))
    last_price = _num(ticker.get("last"))
    oi = _num(ticker.get("openInterest"))
    funding = _num(ticker.get("fundingRate"))
    daily_profile = _daily_trend_profile(c1d or [])
    rolling_change = next((_num(ticker.get(k)) for k in
                           ("changePct", "changePercent", "change_pct", "priceChangePercent")
                           if _num(ticker.get(k)) is not None), None)
    if rolling_change is not None:
        daily_profile["return_24h_pct"] = rolling_change * (100.0 if abs(rolling_change) <= 1 else 1.0)
        daily_profile["return_24h_source"] = "ticker_rolling_24h"
    elif len(c1d or []) >= 2 and c1d[-2]["close"]:
        daily_profile["return_24h_pct"] = (c1d[-1]["close"] / c1d[-2]["close"] - 1) * 100
        daily_profile["return_24h_source"] = "last_completed_daily_candle"
    else:
        daily_profile["return_24h_pct"] = None
        daily_profile["return_24h_source"] = "unavailable"
    base: dict[str, Any] = {
        "symbol": symbol, "data_status": "ok" if len(c1) >= 55 else
        ("candle_fetch_failed_or_empty" if not c1 else "insufficient_history"),
        "last_closed_price": last, "last_price": last_price, "last_price_source": "last" if last_price is not None else None, "last_closed_candle_ms": c1[-1]["time"] if c1 else None,
        "closed_1h_candles": len(c1), "closed_4h_candles": len(c4),
        "timeframes": {}, "daily_trend": daily_profile, "relative_strength_vs_btc": {},
        # Bounded closed 1h OHLCV history for Engine 2 RSI/fatigue gates and true 6h aggregation.
        "discovery_1h_candles": [dict(row) for row in c1[-360:]],
        "derivatives": {
            "quote_volume_24h": vol_quote, "open_interest": oi, "funding_rate": funding,
            "funding_context": "positive" if funding is not None and funding > 0 else
                               "negative" if funding is not None and funding < 0 else "unavailable"},
    }
    for tf, candles in (("1h", c1), ("4h", c4)):
        v = [x["close"] for x in candles]
        if len(v) < 55:
            base["timeframes"][tf] = {"status": "insufficient_history", "direction": "unknown"}
            continue
        e20, e50, e200 = _ema(v,20), _ema(v,50), _ema(v,200)
        # 200 EMA is intentionally nullable unless enough bars exist.
        mom1 = (v[-1]/v[-2]-1)*100 if v[-2] else None
        mom6 = (v[-1]/v[-7]-1)*100 if v[-7] else None
        mom24 = (v[-1]/v[-25]-1)*100 if len(v)>=25 and v[-25] else None
        atr = _atr(candles)
        rsi = _rsi(v)
        macd = _macd(v)
        dmi = _dmi_adx(candles)
        bb = _bollinger(v)
        volume = _volume_stats(candles)
        structure = _structure(candles)
        direction = "bullish" if e20 and e50 and e20 > e50 and (mom6 or 0) > 0 else (
            "bearish" if e20 and e50 and e20 < e50 and (mom6 or 0) < 0 else "neutral")
        trend_score = 0
        trend_score += 25 if direction == "bullish" else -25 if direction == "bearish" else 0
        trend_score += 15 if dmi["adx"] is not None and dmi["adx"] >= 25 and dmi["plus_di"] > dmi["minus_di"] else (
            -15 if dmi["adx"] is not None and dmi["adx"] >= 25 and dmi["minus_di"] > dmi["plus_di"] else 0)
        trend_score += 10 if macd["histogram"] is not None and macd["histogram"] > 0 else (
            -10 if macd["histogram"] is not None and macd["histogram"] < 0 else 0)
        trend_score += 10 if structure["state"] == "higher_highs_higher_lows" else (
            -10 if structure["state"] == "lower_highs_lower_lows" else 0)
        trend_score += 10 if e200 and last > e200 and e20 > e50 else (
            -10 if e200 and last < e200 and e20 < e50 else 0)
        trend_score += 5 if rsi is not None and rsi >= 55 else (
            -5 if rsi is not None and rsi <= 45 else 0)
        trend_score = max(-100, min(100, trend_score))
        base["timeframes"][tf] = {
            "status": "ok", "direction": direction, "trend_score": trend_score,
            "trend_strength_abs": abs(trend_score), "momentum_pct": {"1bar": mom1, "6bar": mom6, "24bar": mom24},
            "ema": {"ema20": e20, "ema50": e50, "ema200": e200},
            "rsi14": rsi, "macd_12_26_9": macd, "dmi_adx14": dmi,
            "atr14": atr, "atr_pct": atr/last*100 if atr and last else None,
            "bollinger20_2": bb, "volume": volume, "structure": structure,
            "trend_stage": "strong_trend" if abs(trend_score)>=65 else
                           "developing_trend" if abs(trend_score)>=35 else
                           "weak_or_range" if abs(trend_score)<25 else "mixed",
        }
    own_returns = _returns(closes)
    momentum = (last/closes[-25]-1)*100 if len(closes)>=25 and closes[-25] else None
    relative = momentum-btc_momentum if momentum is not None and btc_momentum is not None else None
    base["relative_strength_vs_btc"] = {
        "momentum_24h_difference_pct": relative,
        "return_24h_pct": momentum,
        "correlation_1h_returns_48bars": _correlation(own_returns, btc_ret),
        "classification": "outperforming" if relative is not None and relative > 0.5 else
                          "underperforming" if relative is not None and relative < -0.5 else "inline_or_unknown"}
    # A concise cross-timeframe readout; it is descriptive, not a pass/fail.
    d1 = base["timeframes"].get("1h", {}).get("direction", "unknown")
    d4 = base["timeframes"].get("4h", {}).get("direction", "unknown")
    base["market_relationship"] = "aligned_bullish" if d1 == d4 == "bullish" else (
        "aligned_bearish" if d1 == d4 == "bearish" else
        "1h_countertrend_4h" if d1 in ("bullish","bearish") and d4 in ("bullish","bearish") else "mixed_or_unknown")
    return base


class MarketIntelligenceEngine:
    def __init__(self, client: KrakenPublicClient | None = None):
        self.client = client or KrakenPublicClient()

    def run(self, previous_btc_direction: str | None = None) -> dict[str, Any]:
        now_ms = int(datetime.now(timezone.utc).timestamp()*1000)
        tickers = self.client.get_perpetual_tickers()
        ticker_map = {str(t["symbol"]).upper(): t for t in tickers if t.get("symbol")}
        universe = sorted(ticker_map)
        symbols = sorted(set(universe) | {BTC_SYMBOL})
        candles1, fail1 = self.client.get_many_1h(symbols, lookback_hours=360)
        candles4, fail4 = self.client.get_many_4h(symbols, lookback_hours=24*60)
        candles1d, fail1d = self.client.get_many_1d(symbols, lookback_days=60)
        btc1 = _closed_candles(candles1.get(BTC_SYMBOL, []), 3600, now_ms)
        btc4 = _closed_candles(candles4.get(BTC_SYMBOL, []), 4*3600, now_ms)
        if len(btc1) < 55:
            raise RuntimeError("BTC 1h closed-candle history is insufficient; no reliable market snapshot.")
        btc_mom = (btc1[-1]["close"]/btc1[-25]["close"]-1)*100 if len(btc1)>=25 else None
        btc_ret = _returns([x["close"] for x in btc1])
        assets = {}
        for sym in universe:
            c1 = _closed_candles(candles1.get(sym, []),3600,now_ms)
            c4 = _closed_candles(candles4.get(sym, []),4*3600,now_ms)
            c1d = _closed_candles(candles1d.get(sym, []),24*3600,now_ms)
            assets[sym] = _snapshot(sym,c1,c4,btc_ret,btc_mom,ticker_map[sym],c1d)
        valid = [a for a in assets.values() if a["timeframes"]["1h"].get("status")=="ok"]
        dirs = [a["timeframes"]["1h"]["direction"] for a in valid]
        bull, bear, neutral = dirs.count("bullish"), dirs.count("bearish"), dirs.count("neutral")
        n = len(valid)
        bull_pct, bear_pct = (bull/n*100 if n else 0), (bear/n*100 if n else 0)
        # Provisional breadth is not enough: BTC must confirm the same strong
        # direction on both 1h and 4h before the market is classified one-sided.
        mom = [a["relative_strength_vs_btc"]["return_24h_pct"] for a in valid
               if a["relative_strength_vs_btc"]["return_24h_pct"] is not None]
        rs = [a["relative_strength_vs_btc"]["momentum_24h_difference_pct"] for a in valid
              if a["relative_strength_vs_btc"]["momentum_24h_difference_pct"] is not None]
        avg_rs = sum(rs)/len(rs) if rs else None
        sorted_assets = sorted(valid,key=lambda a:a["relative_strength_vs_btc"]["momentum_24h_difference_pct"]
                               if a["relative_strength_vs_btc"]["momentum_24h_difference_pct"] is not None else -1e9,reverse=True)
        btc1d = _closed_candles(candles1d.get(BTC_SYMBOL, []),24*3600,now_ms)
        btc_state = _snapshot(
            BTC_SYMBOL, btc1, btc4, btc_ret, btc_mom,
            ticker_map.get(BTC_SYMBOL, {}), btc1d,
        )
        from .btc_regime import analyze_btc_market_regime
        btc_regime = analyze_btc_market_regime(btc1, btc4, previous_btc_direction)
        btc_state["regime_analysis"] = btc_regime
        btc_regime_1h = (btc_regime.get("timeframes") or {}).get("1h") or {}
        btc_scan_direction = btc_regime_1h.get("direction")
        btc_state["hourly_fatigue_guard"] = evaluate_hourly_fatigue(
            btc1, btc_scan_direction
        )
        # The BTC permission window is based on the latest valid 30m SMC break,
        # its aligned 15m SMC confirmation, BTC 1H RSI/SMA9, and BTC 1H fatigue.
        # Asset admission uses the 15m SQZMOM reversal trigger plus asset 1H
        # RSI/fatigue and aligned latest 15m/30m SMC breaks; support/resistance
        # boxes and asset 1H trend are not admission or persistence gates.
        from .smc_breakout import candles_from_rows, latest_smc_breakout, scan_smc_symbol, recent_smc_box_touch_events
        swing_scan_symbols = sorted(assets)
        candles15, fail15 = {}, []
        if swing_scan_symbols and hasattr(self.client, "get_many_15m"):
            try:
                candles15, fail15 = self.client.get_many_15m(swing_scan_symbols, lookback_hours=72)
            except Exception:
                fail15 = list(swing_scan_symbols)
        else:
            fail15 = list(swing_scan_symbols)
        for sym, asset in assets.items():
            if sym in fail15:
                asset["discovery_15m_candles"] = []
                asset["smc_15m_breakout"] = {"status": "fetch_error", "event": None}
                asset["smc_15m_latest_breakout"] = {"status": "fetch_error", "timeframe": "15m", "event": None}
                asset["smc_15m_box_touch_events_status"] = "fetch_error"
                asset["smc_15m_box_touch_events"] = []
                continue
            c15 = _closed_candles(candles15.get(sym, []), 15 * 60, now_ms)
            # Engine 2 uses these closed 15m OHLCV candles for SMC confirmation
            # and the five-closed-candle SQZMOM reversal trigger.
            asset["discovery_15m_candles"] = [dict(row) for row in c15[-480:]]
            smc_candles = candles_from_rows(c15, 15 * 60, now_ms)
            event = scan_smc_symbol(smc_candles, lookback=3)
            latest_event = latest_smc_breakout(smc_candles)
            box_touches = recent_smc_box_touch_events(smc_candles, lookback_bars=4)
            asset["smc_15m_breakout"] = {
                "status": "ok" if event else "no_recent_breakout",
                "timeframe": "15m", "lookback_closed_candles": 3,
                "event": event,
            }
            asset["smc_15m_latest_breakout"] = {
                "status": "ok" if latest_event else "no_valid_breakout",
                "timeframe": "15m", "event": latest_event,
            }
            asset["smc_15m_box_touch_events"] = box_touches
            asset["smc_15m_box_touch_events_status"] = "ok" if len(smc_candles) >= 202 else "insufficient_history"
            asset["timeframes"]["15m"] = {
                "status": "ok" if c15 else "insufficient_history",
                "direction": event.get("direction") if event else "unknown",
                "smc_breakout": event,
            }

        # Fetch 30m SMC for every candidate symbol (and BTC) so Engine 2 can
        # require the latest valid 15m and 30m breaks to agree independently.
        smc_30m_symbols = sorted(set(swing_scan_symbols) | {BTC_SYMBOL})
        candles30, fail30 = {}, []
        if smc_30m_symbols and hasattr(self.client, "get_many_30m"):
            try:
                candles30, fail30 = self.client.get_many_30m(smc_30m_symbols, lookback_hours=240)
            except Exception:
                fail30 = list(smc_30m_symbols)
        else:
            fail30 = list(smc_30m_symbols)
        for sym, asset in assets.items():
            if sym in fail30:
                asset["discovery_30m_candles"] = []
                asset["smc_30m_latest_breakout"] = {
                    "status": "fetch_error", "timeframe": "30m", "event": None,
                }
                continue
            c30_asset = _closed_candles(candles30.get(sym, []), 30 * 60, now_ms)
            smc30_asset = candles_from_rows(c30_asset, 30 * 60, now_ms)
            event30_asset = latest_smc_breakout(smc30_asset)
            asset["discovery_30m_candles"] = [dict(row) for row in c30_asset[-480:]]
            asset["smc_30m_latest_breakout"] = {
                "status": "ok" if event30_asset else "no_valid_breakout",
                "timeframe": "30m", "event": event30_asset,
            }

        # BTC's latest valid 30m SMC breakout is the persistent market direction.
        btc_smc = {"status": "unavailable", "direction": None, "color": None, "event": None}
        try:
            if BTC_SYMBOL not in fail30:
                c30 = _closed_candles(candles30.get(BTC_SYMBOL, []), 30 * 60, now_ms)
                smc30 = candles_from_rows(c30, 30 * 60, now_ms)
                event30 = latest_smc_breakout(smc30)
                if event30:
                    btc_smc = {
                        "status": "ok", "timeframe": "30m",
                        "direction": event30["direction"],
                        "color": event30["color"], "event": event30,
                        "last_closed_candle_time": smc30[-1].time if smc30 else None,
                    }
                else:
                    btc_smc["status"] = "no_valid_breakout"
            else:
                btc_smc["status"] = "fetch_error"
        except Exception as exc:
            btc_smc = {"status": "fetch_error", "direction": None, "color": None,
                       "event": None, "error": str(exc)}
        btc_state["smc_30m_latest_breakout"] = btc_smc
        # Keep Model B's 1H/4H trend labels and lifecycle stages intact.
        # The latest 30m SMC breakout is a separate permission source; it sets
        # the scan/gate direction and the BTC fatigue evaluation only.
        if btc_smc.get("direction") in ("bullish", "bearish"):
            btc_scan_direction = btc_smc["direction"]
            btc_state["smc_permission_direction"] = btc_scan_direction
            btc_state["smc_permission_direction_source"] = "Scanner_1_SMC_30m_latest_breakout"
        # Re-evaluate BTC fatigue only after the latest SMC 30m direction is known.
        btc_state["hourly_fatigue_guard"] = evaluate_hourly_fatigue(btc1, btc_scan_direction)
        # Preserve asset Model B 1H/4H trends; attach BTC permission as separate metadata.
        _annotate_btc_smc_permission_on_assets(assets, btc_scan_direction)
        # Model B is the sole source of BTC 1H/4H trend and stage reporting.
        # SMC 30m permission remains independent and must not overwrite Model B.
        regime_frames = btc_regime.get("timeframes") or {}
        btc_state["timeframes"]["1h"] = dict(regime_frames.get("1h") or {})
        btc_state["timeframes"]["4h"] = dict(regime_frames.get("4h") or {})
        btc_state["regime_analysis"] = btc_regime
        btc_state["direction_source"] = "Model_B_only"
        btc_state["smc_permission_direction"] = btc_scan_direction
        btc_state["smc_permission_direction_source"] = "Scanner_1_SMC_30m_latest_breakout"
        btc_1h = btc_state["timeframes"]["1h"]
        btc_4h = btc_state["timeframes"]["4h"]
        if hasattr(self.client, "get_many_15m"):
            try:
                raw_15m, failed_15m = self.client.get_many_15m([BTC_SYMBOL], lookback_hours=72)
                btc15 = _closed_candles(raw_15m.get(BTC_SYMBOL, []), 15 * 60, now_ms)
                if BTC_SYMBOL in failed_15m:
                    btc_state["smc_15m_latest_breakout"] = {
                        "status": "fetch_error", "timeframe": "15m", "event": None,
                    }
                else:
                    btc15_smc_candles = candles_from_rows(btc15, 15 * 60, now_ms)
                    btc15_event = latest_smc_breakout(btc15_smc_candles)
                    btc_state["smc_15m_latest_breakout"] = {
                        "status": "ok" if btc15_event else "no_valid_breakout",
                        "timeframe": "15m", "event": btc15_event,
                    }
            except Exception as exc:
                btc_state["smc_15m_latest_breakout"] = {
                    "status": "fetch_error", "timeframe": "15m", "event": None,
                    "error": str(exc)[:240],
                }
        btc_1h = btc_state["timeframes"].get("1h", {})
        btc_4h = btc_state["timeframes"].get("4h", {})
        btc_adx = btc_1h.get("adx14") or 0.0
        btc_score = btc_1h.get("trend_score") or 0
        btc_confirms_bullish = (
            btc_1h.get("status") == "ok" and btc_4h.get("status") == "ok"
            and btc_1h.get("direction") == "bullish" and btc_4h.get("direction") == "bullish"
            and btc_score >= 65 and btc_adx >= 25
        )
        btc_confirms_bearish = (
            btc_1h.get("status") == "ok" and btc_4h.get("status") == "ok"
            and btc_1h.get("direction") == "bearish" and btc_4h.get("direction") == "bearish"
            and btc_score <= -65 and btc_adx >= 25
        )
        regime = _classify_market_state(bull_pct, bear_pct, btc_1h, btc_4h)
        technical_ratings = fetch_technical_ratings(sorted(set(universe) | {BTC_SYMBOL}))
        from .technical_ratings import fetch_technical_macd
        btc_technical_macd = fetch_technical_macd(BTC_SYMBOL)
        for symbol, asset in assets.items():
            asset["technical_rating"] = technical_ratings.get(symbol, {})
        btc_state["technical_rating"] = technical_ratings.get(BTC_SYMBOL, {})
        btc_state["technical_macd"] = btc_technical_macd
        market_phase = (
            "strong_bullish_trend" if regime == "strong_bullish" else
            "strong_bearish_trend" if regime == "strong_bearish" else
            "range_or_transition"
        )
        return {
            "schema_version": SCHEMA_VERSION, "engine":"market_intelligence",
            "generated_at":datetime.now(timezone.utc).isoformat(),
            "as_of_closed_1h_candle_ms":btc1[-1]["time"],
            "btc":btc_state,
            "market":{
                "regime":regime,
                "market_state":regime,
                "dominant_direction":"bullish" if regime == "strong_bullish" else
                                     "bearish" if regime == "strong_bearish" else None,
                "market_phase": market_phase,
                "btc_direction_confirmation":{
                    "1h_direction":btc_1h.get("direction"),
                    "1h_trend_score":btc_1h.get("trend_score"),
                    "1h_adx14":btc_adx,
                    "4h_direction":btc_4h.get("direction"),
                    "confirmed_bullish":btc_confirms_bullish,
                    "confirmed_bearish":btc_confirms_bearish,
                },
                "perpetual_universe_count":len(universe),
                "contracts_with_sufficient_1h_data":n,"contracts_without_sufficient_1h_data":len(universe)-n,
                "bullish_count":bull,"bearish_count":bear,"neutral_count":neutral,
                "bullish_pct":round(bull_pct,2),"bearish_pct":round(bear_pct,2),
                "average_alt_return_24h_pct":sum(mom)/len(mom) if mom else None,
                "average_relative_strength_vs_btc_pct":avg_rs,
                "relative_to_btc":"alts_outperforming" if avg_rs is not None and avg_rs>0.5 else
                                  "alts_underperforming" if avg_rs is not None and avg_rs< -0.5 else "near_parity_or_unknown",
                "alt_return_dispersion_24h_pct":pstdev(mom) if len(mom)>1 else 0.0,
                "breadth_quality":"reliable" if n>=max(10,int(len(universe)*0.6)) else "limited_data",
            },
            "leaders":[{"symbol":a["symbol"],"relative_strength_vs_btc":a["relative_strength_vs_btc"],
                        "trend_1h":a["timeframes"]["1h"]} for a in sorted_assets[:15]],
            "laggards":[{"symbol":a["symbol"],"relative_strength_vs_btc":a["relative_strength_vs_btc"],
                         "trend_1h":a["timeframes"]["1h"]} for a in list(reversed(sorted_assets[-15:]))],
            "assets":assets,
            "handoff":{
                "engine2":{"scope":"all_active_kraken_futures_perpetuals",
                    "instruction":"Only scan during the seven-hour permission window opened by the latest valid BTC 30m SMC breakout. At the breakout, BTC 1H RSI must be below 50 for BUY or above 50 for SELL, and directional BTC 1H fatigue must not block. A newer opposite BTC 30m SMC breakout immediately cancels and replaces the previous window. The latest valid BTC 15m SMC breakout must confirm the same direction. After the BTC window opens, each asset must pass all four admission checks: a confirmed 15m SQZMOM V-shaped trough below zero for BUY or inverted-V peak above zero for SELL, with its pivot among the latest five closed 15m candles; asset 1H RSI/SMA9 aligned with the BTC direction; asset 1H directional fatigue not blocking; and the latest valid asset 15m and 30m SMC breakouts both aligned with BTC. Support/resistance boxes and asset 1H trend are informational only and never gate admission or persistence. Rank admitted assets by daily directional top-ten priority followed by the unchanged 12h opportunity score and its structural target, range-capacity, and reward/risk quality floor. Each selected candidate persists for one hour from selection while the BTC window remains open; a repeated SQZMOM pivot does not extend that hour, while a different confirmed pivot creates a new selection with a new one-hour lifetime. Engine 3 entry filters and signal rules remain unchanged.",
                    "per_symbol_records":len(assets),"records_include_insufficient_data":True},
                "engine3":{"scope":"engine2_active_candidates","instruction":"For each candidate in the current Engine 2 handoff, apply the asset 1H directional fatigue guard and the final BTC 1H directional fatigue guard, while rechecking that the BTC 30m SMC direction and 15m confirmation still agree with the handoff. Engine 2 has already required the candidate's latest 15m and 30m SMC breaks to align with BTC. Require the three simultaneous MACD-histogram slope checks on 15m, 5m, and 1m: BUY requires each of the last two closed histogram tips to slope upward; SELL requires them to slope downward. Do not require the histogram to be above/below zero or use the last bar color. After all three pass, rebuild the complete entry/SL/TP setup from fresh candles anchored to the current live price."}
            },
            "data_quality":{
                "perpetual_universe_count":len(universe),"asset_records_emitted":len(assets),
                "candle_1h_failures":fail1,"candle_4h_failures":fail4,"candle_1d_failures":fail1d,
                "candle_15m_failures":fail15,"15m_swing_scan_symbol_count":len(swing_scan_symbols),
                "30m_swing_aggregate_symbol_count":sum(
                    1 for a in assets.values()
                    if (a.get("timeframes") or {}).get("30m", {}).get("status") == "ok"
                ),
                "15m_smc_break_count":sum(
                    1 for a in assets.values()
                    if (((a.get("timeframes") or {}).get("15m") or {}).get("swing_trigger") or {}).get("smc_break", {}).get("confirmed")
                ),
                "btc_1h_closed_candles":len(btc1),"btc_4h_closed_candles":len(btc4),"btc_1d_closed_candles":len(btc1d),
                "funding_available_count":sum(a["derivatives"]["funding_rate"] is not None for a in assets.values()),
                "open_interest_available_count":sum(a["derivatives"]["open_interest"] is not None for a in assets.values()),
                "technical_rating_available_count":sum(x.get("status") == "ok" for x in technical_ratings.values()),
            }
        }


def write_report(report: dict[str, Any], path: str) -> None:
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    with open(path,"w",encoding="utf-8") as f:
        json.dump(report,f,ensure_ascii=False,indent=2)
