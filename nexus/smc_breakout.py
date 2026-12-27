"""NEXUS SMC breakout engine, faithfully ported from Scanner-1 LuxAlgo OB logic.
Only closed candles are evaluated. Internal and Swing Order Blocks are enabled;
FVGs are disabled. Box creation candle is never eligible for its own breakout.
"""
from __future__ import annotations
from dataclasses import dataclass
from typing import Optional

SMC_OB_ATR_LENGTH = 200
SMC_INTERNAL_ENABLED = True
SMC_SWING_ENABLED = True
SMC_INTERNAL_LENGTH = 5
SMC_SWING_LENGTH = 50
SMC_OB_DISPLAY_COUNT = 5
SMC_MAX_ACTIVE_OBS = 100

@dataclass(frozen=True)
class Candle:
    time: int
    open: float
    high: float
    low: float
    close: float
    volume: float = 0.0


@dataclass
class OrderBlock:
    # Preserve LuxAlgo's raw parsedHighs/parsedLows order, including its
    # deliberate high-volatility swap. Do not normalize these fields.
    bar_high: float
    bar_low: float
    bias: int
    source_index: int
    created_index: int


def true_ranges(candles: list[Candle]) -> list[float]:
    values = []
    for index, candle in enumerate(candles):
        if index == 0:
            values.append(candle.high - candle.low)
        else:
            previous_close = candles[index - 1].close
            values.append(max(
                candle.high - candle.low,
                abs(candle.high - previous_close),
                abs(candle.low - previous_close),
            ))
    return values


def rma(values: list[float], length: int) -> list[Optional[float]]:
    output: list[Optional[float]] = [None] * len(values)
    if len(values) < length:
        return output

    current = sum(values[:length]) / length
    output[length - 1] = current
    for index in range(length, len(values)):
        current = (
            current * (length - 1) + values[index]
        ) / length
        output[index] = current
    return output


def pine_leg_values(
    candles: list[Candle],
    length: int,
) -> list[int]:
    """Port LuxAlgo's leg(size) pivot-state calculation on closed candles."""
    count = len(candles)
    legs = [0] * count
    state = 0
    highs = [candle.high for candle in candles]
    lows = [candle.low for candle in candles]

    for index in range(count):
        if index >= length:
            pivot_index = index - length
            recent_high = max(highs[index - length + 1:index + 1])
            recent_low = min(lows[index - length + 1:index + 1])
            new_leg_high = highs[pivot_index] > recent_high
            new_leg_low = lows[pivot_index] < recent_low

            if new_leg_high:
                state = 0
            elif new_leg_low:
                state = 1

        legs[index] = state

    return legs


def pine_pivot_levels(
    candles: list[Candle],
    length: int,
) -> tuple[list[Optional[float]], list[Optional[float]]]:
    """Return current LuxAlgo pivot-high/low values on every chart bar."""
    legs = pine_leg_values(candles, length)
    highs = [candle.high for candle in candles]
    lows = [candle.low for candle in candles]
    output_high: list[Optional[float]] = [None] * len(candles)
    output_low: list[Optional[float]] = [None] * len(candles)
    pivot_high = None
    pivot_low = None
    previous_leg = legs[0] if legs else 0

    for index in range(1, len(candles)):
        if legs[index] != previous_leg:
            candidate = index - length
            if candidate >= 0:
                if legs[index] == 1:
                    pivot_low = lows[candidate]
                else:
                    pivot_high = highs[candidate]

        previous_leg = legs[index]
        output_high[index] = pivot_high
        output_low[index] = pivot_low

    if output_high:
        output_high[0] = None
        output_low[0] = None

    return output_high, output_low


def build_order_blocks(
    candles: list[Candle],
    length: int = SMC_INTERNAL_LENGTH,
    kind: str = "internal",
    touch_events: list[dict] | None = None,
    touch_from_index: int = 0,
    history_blocks: list[tuple[str, OrderBlock]] | None = None,
) -> list[tuple[str, OrderBlock]]:
    """
    Port Scanner 10.3 LuxAlgo structure gating, OB extraction, storage,
    HIGHLOW mitigation and newest-five display selection.
    """
    count = len(candles)
    if count < max(SMC_OB_ATR_LENGTH, length) + 2:
        return []

    atr = rma(true_ranges(candles), SMC_OB_ATR_LENGTH)
    parsed_high = []
    parsed_low = []

    for index, candle in enumerate(candles):
        high_volatility = (
            atr[index] is not None
            and (candle.high - candle.low) >= 2.0 * atr[index]
        )
        # LuxAlgo deliberately swaps these parsed values on high-volatility bars.
        parsed_high.append(
            candle.low if high_volatility else candle.high
        )
        parsed_low.append(
            candle.high if high_volatility else candle.low
        )

    legs = pine_leg_values(candles, length)

    if kind == "internal":
        swing_high_levels, swing_low_levels = pine_pivot_levels(
            candles,
            SMC_SWING_LENGTH,
        )
    else:
        swing_high_levels = swing_low_levels = None

    pivot_high = None
    pivot_low = None
    pivot_high_index = -1
    pivot_low_index = -1
    pivot_high_crossed = False
    pivot_low_crossed = False
    active: list[OrderBlock] = []
    previous_leg = legs[0]

    for index in range(1, count):
        if legs[index] != previous_leg:
            candidate = index - length
            if candidate >= 0:
                if legs[index] == 1:
                    pivot_low = candles[candidate].low
                    pivot_low_index = candidate
                    pivot_low_crossed = False
                else:
                    pivot_high = candles[candidate].high
                    pivot_high_index = candidate
                    pivot_high_crossed = False

        previous_leg = legs[index]

        # LuxAlgo's mandatory internal confluence gate:
        # internal pivot must differ from current swing pivot.
        high_extra = (
            kind != "internal"
            or (
                pivot_high is not None
                and swing_high_levels[index] is not None
                and pivot_high != swing_high_levels[index]
            )
        )
        low_extra = (
            kind != "internal"
            or (
                pivot_low is not None
                and swing_low_levels[index] is not None
                and pivot_low != swing_low_levels[index]
            )
        )

        # Structure break stores the extremal parsed candle from pivot bar
        # up to (excluding) the current structure-break candle.
        if (
            high_extra
            and pivot_high is not None
            and not pivot_high_crossed
            and candles[index - 1].close <= pivot_high
            and candles[index].close > pivot_high
        ):
            pivot_high_crossed = True
            if index > pivot_high_index:
                source_index = min(
                    range(max(0, pivot_high_index), index),
                    key=lambda item: parsed_low[item],
                )
                created_block = OrderBlock(
                    parsed_high[source_index],
                    parsed_low[source_index],
                    1,
                    source_index,
                    index,
                )
                if history_blocks is not None:
                    history_blocks.append((kind, created_block))
                active.insert(0, created_block)
                if len(active) > SMC_MAX_ACTIVE_OBS:
                    active.pop()

        if (
            low_extra
            and pivot_low is not None
            and not pivot_low_crossed
            and candles[index - 1].close >= pivot_low
            and candles[index].close < pivot_low
        ):
            pivot_low_crossed = True
            if index > pivot_low_index:
                source_index = max(
                    range(max(0, pivot_low_index), index),
                    key=lambda item: parsed_high[item],
                )
                created_block = OrderBlock(
                    parsed_high[source_index],
                    parsed_low[source_index],
                    -1,
                    source_index,
                    index,
                )
                if history_blocks is not None:
                    history_blocks.append((kind, created_block))
                active.insert(0, created_block)
                if len(active) > SMC_MAX_ACTIVE_OBS:
                    active.pop()

        # Record first-class box contacts before HIGHLOW mitigation removes
        # an opposite-direction box from the active collection.
        if touch_events is not None and index >= touch_from_index:
            candle = candles[index]
            for block in active:
                if index <= block.created_index:
                    continue
                low_bound, high_bound = ob_price_bounds(block)
                if candle.high >= low_bound and candle.low <= high_bound:
                    touch_events.append({
                        "box_direction": "bullish" if block.bias == 1 else "bearish",
                        "kind": kind, "bias": block.bias,
                        "low": low_bound, "high": high_bound,
                        "candle_time": candle.time,
                        "creation_time": candles[block.created_index].time,
                        "source_time": candles[block.source_index].time,
                        "event_id": f"{kind}:{block.bias}:{candles[block.source_index].time}:{candles[block.created_index].time}:touch:{candle.time}",
                    })

        # Scanner 10.3 HIGHLOW mitigation is strict and preserves raw fields.
        survivors = []
        for block in active:
            invalid = (
                block.bias == -1
                and candles[index].high > block.bar_high
            ) or (
                block.bias == 1
                and candles[index].low < block.bar_low
            )
            if not invalid:
                survivors.append(block)
        active = survivors

    return [
        (kind, block)
        for block in active[:SMC_OB_DISPLAY_COUNT]
    ]


def build_all_smc_boxes(
    candles: list[Candle],
    touch_events: list[dict] | None = None,
    touch_from_index: int = 0,
    history_blocks: list[tuple[str, OrderBlock]] | None = None,
) -> list[tuple[str, OrderBlock]]:
    """Build only the valid Internal and Swing OB boxes; FVG is disabled."""
    boxes: list[tuple[str, OrderBlock]] = []

    if SMC_INTERNAL_ENABLED:
        boxes.extend(build_order_blocks(
            candles,
            SMC_INTERNAL_LENGTH,
            "internal", touch_events, touch_from_index, history_blocks,
        ))

    if SMC_SWING_ENABLED:
        boxes.extend(build_order_blocks(
            candles,
            SMC_SWING_LENGTH,
            "swing", touch_events, touch_from_index, history_blocks,
        ))

    return boxes


def ob_price_bounds(block: OrderBlock) -> tuple[float, float]:
    """Geometric price interval, independent of LuxAlgo's raw field order."""
    return (
        min(block.bar_high, block.bar_low),
        max(block.bar_high, block.bar_low),
    )


def first_post_creation_breakout(
    block: OrderBlock,
    candles: list[Candle],
) -> Optional[tuple[int, str]]:
    """
    Return the first post-creation closed candle that closes beyond the box.

    The box-creation candle is never eligible. The first breakout must also
    be the latest closed candle in this scan cycle; older historical breaks
    are not replayed as fresh alerts.
    """
    if not candles or block.created_index >= len(candles) - 1:
        return None

    low, high = ob_price_bounds(block)
    for index in range(block.created_index + 1, len(candles)):
        candle = candles[index]
        if block.bias == 1 and candle.close > high:
            return (index, "BUY")
        if block.bias == -1 and candle.close < low:
            return (index, "SELL")

    return None



def candles_from_rows(rows: list[dict], interval_seconds: int, now_ms: int) -> list[Candle]:
    """Normalize Kraken rows and retain fully closed, chronologically ordered bars."""
    normalized = []
    for row in rows or []:
        try:
            stamp = int(float(row.get("time", row.get("timestamp"))))
            if stamp < 10_000_000_000:
                stamp *= 1000
            candle = Candle(
                time=stamp,
                open=float(row["open"]), high=float(row["high"]),
                low=float(row["low"]), close=float(row["close"]),
                volume=float(row.get("volume", 0.0) or 0.0),
            )
        except (TypeError, ValueError, KeyError, OverflowError):
            continue
        if stamp + interval_seconds * 1000 <= now_ms:
            normalized.append(candle)
    by_time = {item.time: item for item in normalized}
    return sorted(by_time.values(), key=lambda item: item.time)

def latest_smc_breakout(candles: list[Candle], lookback: int | None = None) -> dict | None:
    """Return the most recent valid first-close breakout; optional last-N closed bars."""
    if len(candles) < SMC_OB_ATR_LENGTH + 2:
        return None
    boxes = build_all_smc_boxes(candles)
    latest_index = len(candles) - 1
    first_eligible = 0 if lookback is None else max(0, latest_index - max(1, int(lookback)) + 1)
    events = []
    for kind, block in boxes:
        breakout = first_post_creation_breakout(block, candles)
        if breakout is None:
            continue
        index, direction = breakout
        if index < first_eligible:
            continue
        low, high = ob_price_bounds(block)
        candle = candles[index]
        events.append({
            "direction": "bullish" if direction == "BUY" else "bearish", "direction_raw": direction,
            "color": "green" if direction == "BUY" else "red",
            "kind": kind, "bias": block.bias, "low": low, "high": high,
            "close": candle.close, "candle_time": candle.time,
            "creation_time": candles[block.created_index].time,
            "source_time": candles[block.source_index].time,
            "distance": (candle.close - high) if direction == "BUY" else (low - candle.close),
            "event_id": f"{kind}:{block.bias}:{candles[block.source_index].time}:{candles[block.created_index].time}:{candle.time}",
        })
    if not events:
        return None
    # Prefer the newest breakout candle; on the same candle use Scanner-1's
    # nearest-boundary-first ordering, then the newest-created box.
    return min(events, key=lambda item: (-item["candle_time"], item["distance"], -item["creation_time"]))

def scan_smc_symbol(
    candles: list[Candle],
    lookback: int = 1,
    required_direction: str | None = None,
) -> dict | None:
    """Scanner-1 per-symbol selector: recent first-close breakouts, nearest boundary first."""
    if len(candles) < SMC_OB_ATR_LENGTH + 2:
        return None
    boxes = build_all_smc_boxes(candles)
    latest_index = len(candles) - 1
    first_eligible = max(0, latest_index - max(1, int(lookback)) + 1)
    candidates = []
    for kind, block in boxes:
        breakout = first_post_creation_breakout(block, candles)
        if breakout is None:
            continue
        breakout_index, raw_direction = breakout
        if breakout_index < first_eligible:
            continue
        if required_direction and raw_direction != required_direction.upper():
            continue
        breakout_candle = candles[breakout_index]
        low, high = ob_price_bounds(block)
        distance = (
            breakout_candle.close - high
            if raw_direction == "BUY"
            else low - breakout_candle.close
        )
        creation_time = candles[block.created_index].time
        source_time = candles[block.source_index].time
        candidates.append({
            "direction": "bullish" if raw_direction == "BUY" else "bearish",
            "direction_raw": raw_direction,
            "color": "green" if raw_direction == "BUY" else "red",
            "kind": kind, "bias": block.bias, "low": low, "high": high,
            "close": breakout_candle.close,
            "candle_time": breakout_candle.time,
            "creation_time": creation_time, "source_time": source_time,
            "distance": distance,
            "event_id": f"{kind}:{block.bias}:{source_time}:{creation_time}:{breakout_candle.time}",
        })
    if not candidates:
        return None
    candidates.sort(key=lambda item: (item["distance"], -item["creation_time"]))
    return candidates[0]

def recent_smc_box_touch_events(
    candles: list[Candle],
    lookback_bars: int = 4,
) -> list[dict]:
    """Return closed-candle contacts with active SMC boxes in the latest N bars."""
    if len(candles) < SMC_OB_ATR_LENGTH + 2:
        return []
    events: list[dict] = []
    first_index = max(0, len(candles) - max(1, int(lookback_bars)))
    build_all_smc_boxes(candles, touch_events=events, touch_from_index=first_index)
    # Engine 2 only needs to know whether any opposite-side box was touched
    # after a candidate breakout. The latest contact per side is sufficient.
    latest_by_direction: dict[str, dict] = {}
    for event in events:
        side = str(event.get("box_direction") or "")
        previous = latest_by_direction.get(side)
        if previous is None or (
            int(event.get("candle_time") or 0), int(event.get("creation_time") or 0)
        ) > (
            int(previous.get("candle_time") or 0), int(previous.get("creation_time") or 0)
        ):
            latest_by_direction[side] = event
    return sorted(latest_by_direction.values(), key=lambda item: item["candle_time"])

