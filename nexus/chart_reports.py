"""Small, deterministic 15-minute SMC order-block detector used by Engine 1.

The caller supplies closed Kraken Futures candles. This module is deliberately
limited to reporting the latest confirmed displacement/order-block context;
it does not open or close the BTC directional scan gate.
"""
from __future__ import annotations

from math import isfinite
from typing import Any


def _number(value: Any) -> float | None:
    try:
        number = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    return number if isfinite(number) else None


def find_15m_order_blocks(
    candles: list[dict[str, Any]], *, limit: int | None = None, lookback_bars: int = 12,
) -> list[dict[str, Any]]:
    """Return confirmed 15m order blocks, newest displacement first.

    ``lookback_bars`` controls how far back displacement candles are scanned;
    ``limit`` caps the returned newest boxes. Defaults preserve the short
    latest-breakout reporting behavior used by Engine 1.

    A bullish block is the last bearish candle among the five candles before a
    close above the preceding ten-candle high. A bearish block is the last
    bullish candle before a close below the preceding ten-candle low.
    """
    if not isinstance(candles, list) or len(candles) < 16:
        return []
    if limit is not None and int(limit) <= 0:
        return []

    window = max(12, int(lookback_bars))
    start = max(10, len(candles) - window)
    found: list[dict[str, Any]] = []
    for index in range(len(candles) - 1, start - 1, -1):
        candle = candles[index]
        if not isinstance(candle, dict):
            continue
        close = _number(candle.get("close"))
        if close is None:
            continue

        prior = candles[max(0, index - 10):index]
        if len(prior) < 5:
            continue
        prior_highs = [_number(item.get("high")) for item in prior if isinstance(item, dict)]
        prior_lows = [_number(item.get("low")) for item in prior if isinstance(item, dict)]
        valid_highs = [value for value in prior_highs if value is not None]
        valid_lows = [value for value in prior_lows if value is not None]
        if len(valid_highs) < 5 or len(valid_lows) < 5:
            continue

        side = None
        if close > max(valid_highs):
            side = "bullish"
        elif close < min(valid_lows):
            side = "bearish"
        if side is None:
            continue

        for source_index in range(index - 1, max(-1, index - 6), -1):
            source = candles[source_index]
            if not isinstance(source, dict):
                continue
            open_price = _number(source.get("open"))
            source_close = _number(source.get("close"))
            source_high = _number(source.get("high"))
            source_low = _number(source.get("low"))
            timestamp = source.get("time")
            if None in (open_price, source_close, source_high, source_low):
                continue
            if side == "bullish" and source_close < open_price:
                low, high = source_low, open_price
            elif side == "bearish" and source_close > open_price:
                low, high = open_price, source_high
            else:
                continue
            if low <= 0 or high < low:
                continue
            found.append({
                "time": timestamp,
                "source_time": timestamp,
                "displacement_time": candle.get("time"),
                "side": side,
                "low": low,
                "high": high,
            })
            break
        if limit is not None and len(found) >= max(0, int(limit)):
            break

    return found
