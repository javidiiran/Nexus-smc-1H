"""NEXUS FUTURES Engine 2 — BTC 30m permission and 1H support/resistance selection.

The original three-condition BTC market window is unchanged. Asset admission
uses its own 1H support/resistance box, 1H RSI/SMA9 alignment and 1H fatigue.
"""
from __future__ import annotations

from typing import Any
from math import log1p
from datetime import datetime, timezone

from .fatigue_guard import evaluate_hourly_fatigue
from .engine1 import _rsi_signal_pair


SCHEMA_VERSION = "nexus.engine2.smc-selection.v8"
MAX_CANDIDATES = 20
ONE_HOUR_MS = 3_600_000
MAX_HOURLY_CANDLE_AGE_MS = 3 * ONE_HOUR_MS


def _number(value: Any) -> float | None:
    if isinstance(value, bool):
        return None
    try:
        result = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    return result if result == result and abs(result) != float("inf") else None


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
    """Return validated, deduplicated and contiguous closed 1H OHLCV from Engine 1."""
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
    """Require price to remain inside the permitted 1H support/resistance box."""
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
    # Asset admission is a location test only: once a valid box is identified,
    # price must be inside it. Candle-turn and momentum clues are not extra gates.
    if outside_favorable_edge:
        state, reason, eligible = "outside_allowed_level_box", "price_outside_1h_level_zone", False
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


def _hourly_swing_zone(asset: dict[str, Any], direction: str) -> dict[str, Any]:
    """Discover valid 1H support/resistance boxes; price must currently be inside the box."""
    if direction not in ("bullish", "bearish"):
        return {"qualified": False, "reason": "btc_1h_direction_unavailable"}
    candles = _hourly_candles(asset)
    price = _number(asset.get("last_price")) or _number(asset.get("last_closed_price"))
    if len(candles) < 80 or price is None or price <= 0:
        return {"qualified": False, "reason": "insufficient_closed_1h_ohlcv"}
    atr = _e2_atr(candles, 14)
    if atr is None or atr <= 0:
        return {"qualified": False, "reason": "hourly_atr_unavailable"}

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
            location = "1h_support"
        else:
            low_box, high_box = level - inward_width, level + outward_buffer
            invalidated = any(x["close"] > high_box + 0.20 * atr
                              for x in window[points[-1]["index"] + 1:])
            location = "1h_resistance"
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
        if not position.get("eligible"):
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
            "qualified": True, "timeframe": "1h", "location": location,
            "zone_low": low_box, "zone_high": high_box, "box_center": (low_box + high_box) / 2.0,
            "level": level,
            "pivot_price": None, "pivot_type": None, "pivot_shape": "price_interaction_cluster",
            "age_bars": age, "age_minutes": age * 60, "distance_atr": distance,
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
                "independent_price_tests": len(points), "lookback_hours": len(window),
                "pivot_confirmation": "deferred_to_engine3",
            },
            "price_position": position.get("state"),
            "level_position": position,
            "reason": position.get("reason"),
        })
    if not candidates:
        reason = rejected_position_reasons[0] if rejected_position_reasons else "no_structural_1h_price_area"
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

def _intraday_swing_zone(asset: dict[str, Any], direction: str) -> dict[str, Any]:
    """15m/30m swings are optional confluence, never a discovery gate."""
    tfs = asset.get("timeframes") or {}
    expected = "low" if direction == "bullish" else "high"
    found = []
    for tf in ("15m", "30m"):
        frame = tfs.get(tf) or {}
        swing = frame.get("swing_trigger") or {}
        if frame.get("status") == "ok" and swing.get("qualified") is True and swing.get("pivot_type") == expected:
            found.append({"timeframe": tf, "qualified": True, "pivot_price": swing.get("pivot_price")})
    return found[0] if found else {"qualified": False}

def _aggregate_six_hour_candles(candles: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Aggregate complete, contiguous closed 1H candles into UTC-aligned 6H bars."""
    buckets: dict[int, list[dict[str, Any]]] = {}
    six_hours_ms = 6 * 60 * 60 * 1000
    for candle in candles:
        stamp = int(candle["time"])
        buckets.setdefault(stamp // six_hours_ms, []).append(candle)
    aggregated = []
    for bucket, rows in sorted(buckets.items()):
        rows = sorted(rows, key=lambda row: row["time"])
        if len(rows) != 6 or any(
            rows[index]["time"] - rows[index - 1]["time"] != ONE_HOUR_MS
            for index in range(1, len(rows))
        ):
            continue
        aggregated.append({
            "time": bucket * six_hours_ms,
            "open": rows[0]["open"],
            "high": max(row["high"] for row in rows),
            "low": min(row["low"] for row in rows),
            "close": rows[-1]["close"],
            "volume": sum(row.get("volume") or 0.0 for row in rows),
        })
    return aggregated

def _timeframe_quality(asset: dict[str, Any], direction: str) -> dict[str, Any]:
    daily = asset.get("daily_trend") or {}
    h1 = (asset.get("timeframes") or {}).get("1h") or {}
    h4 = (asset.get("timeframes") or {}).get("4h") or {}
    daily_adx = _number(daily.get("adx14") or (daily.get("dmi_adx14") or {}).get("adx"))
    daily_er = _number(daily.get("efficiency_ratio_14d") or daily.get("efficiency_ratio_7d"))
    h1_dmi = h1.get("dmi_adx14") or {}
    h1_adx = _number(h1_dmi.get("adx"))
    h1_er = _number(h1.get("efficiency_ratio_14"))
    six_hour_candles = _aggregate_six_hour_candles(_hourly_candles(asset))
    six_hour_dmi = _e2_dmi_adx(six_hour_candles, 14)
    six_hour_closes = [row["close"] for row in six_hour_candles]
    six_hour_adx = _number(six_hour_dmi.get("adx"))
    six_hour_er = _e2_efficiency_ratio(six_hour_closes, 14)
    d_align = _aligned(direction, daily.get("plus_di14", (daily.get("dmi_adx14") or {}).get("plus_di")),
                       daily.get("minus_di14", (daily.get("dmi_adx14") or {}).get("minus_di")))
    h_align = _aligned(direction, h1_dmi.get("plus_di"), h1_dmi.get("minus_di"))
    six_hour_align = _aligned(direction, six_hour_dmi.get("plus_di"), six_hour_dmi.get("minus_di"))
    daily_strength = 0.5*_clamp((daily_adx or 0)/40)+0.5*(daily_er or 0)
    six_hour_strength = 0.5*_clamp((six_hour_adx or 0)/40)+0.5*(six_hour_er or 0)
    hourly_strength = 0.5*_clamp((h1_adx or 0)/40)+0.5*(h1_er or 0)
    daily_strength *= 1.0 if d_align is True else 0.55 if d_align is None else 0.25
    six_hour_strength *= 1.0 if six_hour_align is True else 0.55 if six_hour_align is None else 0.25
    hourly_strength *= 1.0 if h_align is True else 0.55 if h_align is None else 0.25
    smoothness = 0.40*daily_strength + 0.30*six_hour_strength + 0.30*hourly_strength
    return {
        "score": round(100*smoothness, 2),
        "daily": {"adx": daily_adx, "er": daily_er, "di_aligned": d_align},
        "6h": {"adx": six_hour_adx, "er": six_hour_er, "di_aligned": six_hour_align,
               "closed_candles": len(six_hour_candles)},
        "1h": {"adx": h1_adx, "er": h1_er, "di_aligned": h_align},
        "4h": {"direction": h4.get("direction"), "trend_score": h4.get("trend_score")},
    }

def _nexus_1h_priority_score(asset: dict[str, Any], direction: str,
                              zone: dict[str, Any], max_quote_volume: float) -> dict[str, Any]:
    """Nexus 1H ranking score only; it adds no asset admission conditions."""
    quality = _timeframe_quality(asset, direction)
    reversal = _hourly_reversal(asset, direction, zone)
    tfs = asset.get("timeframes") or {}
    h1, h4 = tfs.get("1h") or {}, tfs.get("4h") or {}
    daily = asset.get("daily_trend") or {}
    daily_return = _number(daily.get("return_24h_pct"))
    aligned_return = (daily_return or 0.0) * (1 if direction == "bullish" else -1)
    daily_adx_er = 0.5 * _clamp((quality["daily"].get("adx") or 0) / 40) + 0.5 * (quality["daily"].get("er") or 0)
    six_hour_adx_er = 0.5 * _clamp((quality["6h"].get("adx") or 0) / 40) + 0.5 * (quality["6h"].get("er") or 0)
    hourly_adx_er = 0.5 * _clamp((quality["1h"].get("adx") or 0) / 40) + 0.5 * (quality["1h"].get("er") or 0)
    mover_score = 10.0 * _clamp(max(0.0, aligned_return) / 12.0)
    adx_er_score = 18.0 * daily_adx_er + 6.0 * six_hour_adx_er + 6.0 * hourly_adx_er
    zone_score = 25.0 * _clamp((_number(zone.get("zone_score")) or 0.0) / 100.0)
    confirmation_score = 20.0 * _clamp((reversal.get("confirmation_count") or 0) / 4.0)
    h1_direction = str(h1.get("direction") or "").lower()
    h4_direction = str(h4.get("direction") or "").lower()
    h1_confluence = 4.0 if h1_direction == direction else 2.0 if h1_direction not in ("bullish", "bearish") else 0.0
    h4_confluence = 4.0 if h4_direction == direction else 2.0 if h4_direction not in ("bullish", "bearish") else 0.0
    ratings = (asset.get("technical_rating") or {}).get("ratings") or {}
    expected = "BULLISH" if direction == "bullish" else "BEARISH"
    rating_score = 0.0
    for tf, weight in (("1h", 1.5), ("4h", 1.0), ("1d", 0.5)):
        value = str(ratings.get(tf) or "").upper()
        rating_score += weight if value == expected else weight * 0.5 if value not in ("BULLISH", "BEARISH") else 0.0
    rating_score = min(3.0, rating_score)
    quote_volume = _number((asset.get("derivatives") or {}).get("quote_volume_24h"))
    liquidity_score = 5.0 * (_clamp(log1p(max(0.0, quote_volume)) / log1p(max_quote_volume))
                              if quote_volume and max_quote_volume > 0 else 0.0)
    micro = _intraday_swing_zone(asset, direction)
    micro_bonus = 1.0 if micro.get("qualified") else 0.0
    total = min(100.0, mover_score + adx_er_score + zone_score + confirmation_score
                + h1_confluence + h4_confluence + liquidity_score + rating_score + micro_bonus)
    components = {
        "aligned_daily_return_24h": round(mover_score, 3),
        "daily_adx_er": round(18.0 * daily_adx_er, 3),
        "six_hour_adx_er": round(6.0 * six_hour_adx_er, 3),
        "hourly_adx_er": round(6.0 * hourly_adx_er, 3),
        "daily_adx_er_priority": round(100.0 * daily_adx_er, 3),
        "multi_timeframe_adx_er_smoothness": quality["score"],
        "aligned_24h_return_pct": round(aligned_return, 4),
        "zone_quality": round(zone_score, 3),
        "turn_confirmation": round(confirmation_score, 3),
        "1h_trend_confluence": h1_confluence,
        "4h_trend_confluence": h4_confluence,
        "liquidity": round(liquidity_score, 3),
        "technical_rating": round(rating_score, 3),
        "15m_30m_swing_bonus": micro_bonus,
        "daily_adx": quality["daily"].get("adx"), "daily_er": quality["daily"].get("er"),
        "six_hour_adx": quality["6h"].get("adx"), "six_hour_er": quality["6h"].get("er"),
        "hourly_adx": quality["1h"].get("adx"), "hourly_er": quality["1h"].get("er"),
    }
    return {"score": round(total, 2), "components": components,
            "trend_quality": quality,
            "selection_priority": "aligned_daily_return_then_overall_score",
            "selection_evidence": [key for key, ok in (reversal.get("confirmations") or {}).items() if ok]}


def _historical_hourly_range_pct(asset: dict[str, Any], lookback: int = 72) -> float | None:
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
    dmi = h1.get("dmi_adx14") or {}
    adx = _number(dmi.get("adx")) or 0.0
    er = _number(h1.get("efficiency_ratio_14")) or 0.0
    h4_direction = str(h4.get("direction") or "").lower()
    h4_score = _number(h4.get("trend_score")) or 0.0
    structure = 10.0 if h4_direction == direction else 5.0 if h4_direction not in ("bullish", "bearish") else 0.0
    adx_score = 7.0 * _clamp(adx / 40.0)
    er_score = 7.0 * _clamp(er)
    di_ok = _aligned(direction, dmi.get("plus_di"), dmi.get("minus_di"))
    if di_ok is False:
        adx_score *= 0.45
    elif di_ok is None:
        adx_score *= 0.7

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

    reversal = _hourly_reversal(asset, direction, zone)
    box_score = 8.0 * _clamp((_number(zone.get("zone_score")) or 0.0) / 100.0)
    box_score *= 1.0 if reversal.get("qualified") else 0.55

    price = _number(asset.get("last_price")) or _number(asset.get("last_closed_price"))
    target_space_score = 0.0
    unused_move_score = 0.0
    risk_reward_score = 0.0
    if price and price > 0 and len(candles) >= 24:
        if direction == "bullish":
            levels = [_number(row.get("high")) for row in candles[-96:]]
            targets = [x for x in levels if x is not None and x > price]
            target = min(targets) if targets else None
            prior_pivot = min((_number(row.get("low")) for row in candles[-24:-1]
                               if _number(row.get("low")) is not None), default=None)
        else:
            levels = [_number(row.get("low")) for row in candles[-96:]]
            targets = [x for x in levels if x is not None and x < price]
            target = max(targets) if targets else None
            prior_pivot = max((_number(row.get("high")) for row in candles[-24:-1]
                               if _number(row.get("high")) is not None), default=None)
        if target is not None:
            room_pct = abs(target - price) / price * 100.0
            target_space_score = 10.0 * _clamp(room_pct / max((atr_pct or 0.1) * 12.0, 0.1))
            risk_pct = abs(price - prior_pivot) / price * 100.0 if prior_pivot else None
            if risk_pct and risk_pct > 0:
                risk_reward_score = 5.0 * _clamp((room_pct / risk_pct) / 3.0)
        if prior_pivot is not None:
            consumed_pct = abs(price - prior_pivot) / price * 100.0
            remaining_pct = max(0.0, (atr_pct or 0.0) * 12.0 - consumed_pct)
            unused_move_score = 5.0 * _clamp(remaining_pct / max((atr_pct or 0.1) * 8.0, 0.1))

    # Reward assets with room to move over 12h; penalize historically narrow
    # movers relative to the eligible universe rather than rewarding past pumps.
    range_pct = _historical_hourly_range_pct(asset, 72)
    expected_range_score = 0.0
    low_range_penalty = 0.0
    if range_pct is not None:
        expected_range_score = 15.0 * _clamp((range_pct * 12.0) / 6.0)
        if universe_median_range_pct and universe_median_range_pct > 0 and range_pct < universe_median_range_pct:
            low_range_penalty = 8.0 * _clamp(
                (universe_median_range_pct - range_pct) / universe_median_range_pct
            )
    quote_volume = _number((asset.get("derivatives") or {}).get("quote_volume_24h"))
    liquidity_score = 5.0 * (
        _clamp(log1p(max(0.0, quote_volume)) / log1p(max_quote_volume))
        if quote_volume and max_quote_volume > 0 else 0.0
    )
    reversal_score = 5.0 * _clamp((reversal.get("confirmation_count") or 0) / 4.0)
    trend_score = structure + adx_score + er_score + slope_score + cmf_score
    forward_score = macd_score + box_score + target_space_score + unused_move_score + risk_reward_score + expected_range_score + liquidity_score + reversal_score
    total = max(0.0, min(100.0, trend_score + forward_score - low_range_penalty))
    return {
        "score": round(total, 3),
        "score_type": "uncalibrated_12h_opportunity_score",
        "trend_quality_score": round(trend_score, 3),
        "forward_opportunity_score": round(forward_score, 3),
        "historical_low_range_penalty": round(low_range_penalty, 3),
        "historical_hourly_range_pct": round(range_pct, 5) if range_pct is not None else None,
        "components": {
            "4h_structure": round(structure, 3), "adx": round(adx_score, 3),
            "efficiency_ratio": round(er_score, 3), "slope_acceleration": round(slope_score, 3),
            "volume_pressure_cmf": round(cmf_score, 3), "macd_pre_cross": round(macd_score, 3),
            "1h_box_reaction": round(box_score, 3), "structural_room": round(target_space_score, 3),
            "unused_move": round(unused_move_score, 3), "potential_reward_risk": round(risk_reward_score, 3),
            "12h_range_capacity": round(expected_range_score, 3), "liquidity": round(liquidity_score, 3),
            "turn_confirmation": round(reversal_score, 3),
        },
        "selection_priority": "12h_forward_opportunity_score_descending",
    }


class TrendIntelligenceEngine:
    """Engine 2: unchanged BTC permission window and 1H support/resistance asset selection."""

    @staticmethod
    def _btc_gate(context: dict[str, Any]) -> dict[str, Any]:
        btc = context.get("btc") or {}
        smc = btc.get("smc_30m_latest_breakout") or {}
        event = smc.get("event") or {}
        direction = str(smc.get("direction") or event.get("direction") or "").lower()
        breakout_color = str(smc.get("color") or event.get("color") or "").lower()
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
        valid = smc_ok and fatigue_ok and rsi_aligned
        return {
            "active": valid, "direction": direction if smc_ok else None,
            "hourly_fatigue_guard": fatigue, "fatigue_allowed": fatigue_ok, "hourly_data_fresh": hourly_data_fresh,
            "rsi_1h": {"status": "ok" if rsi_available else "unknown",
                       "value": round(rsi_value, 4) if rsi_value is not None else None,
                       "signal": round(rsi_signal, 4) if rsi_signal is not None else None,
                       "allowed": rsi_aligned, "timeframe": "1h",
                       "rule": "BUY: RSI above SMA9 signal; SELL: RSI below SMA9 signal"},
            "stage": "smc_breakout" if valid else "unknown",
            "stage_fa": "شکست SMC نیم‌ساعته" if valid else "نامشخص",
            "timeframe": "30m", "source": "Scanner-1 LuxAlgo SMC latest BTC breakout",
            "breakout_color": breakout_color,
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
            zone = _hourly_swing_zone(asset, direction) if gate_active else {
                "qualified": False, "reason": "btc_market_window_closed"
            }
            asset_fatigue = evaluate_hourly_fatigue(candles_1h, direction) if hourly_data_fresh else {
                "status": "unknown", "blocked": False, "reason": "stale_or_missing_1h_candles"
            }
            asset_fatigue_ok = (
                gate_active and hourly_data_fresh
                and asset_fatigue.get("status") != "unknown"
                and not asset_fatigue.get("blocked")
            )
            asset_rsi, asset_rsi_signal = _rsi_signal_pair(candles_1h)
            asset_rsi_available = asset_rsi is not None and asset_rsi_signal is not None
            asset_rsi_ok = bool(
                gate_active and asset_rsi_available and (
                    asset_rsi > asset_rsi_signal if direction == "bullish" else
                    asset_rsi < asset_rsi_signal if direction == "bearish" else False
                )
            )
            zone_ok = bool(gate_active and zone.get("qualified") is True
                           and zone.get("level_position", {}).get("eligible") is True)
            is_eligible = bool(zone_ok and asset_rsi_ok and asset_fatigue_ok)

            rejection_reasons = []
            if not gate_active:
                rejection_reasons.append("btc_30m_smc_gate_closed")
            else:
                if not zone_ok:
                    rejection_reasons.append(zone.get("reason") or "outside_or_missing_1h_support_resistance_box")
                if not asset_rsi_ok:
                    rejection_reasons.append("asset_hourly_rsi_signal_misaligned_or_unknown")
                if not asset_fatigue_ok:
                    rejection_reasons.append("asset_hourly_fatigue_blocked_or_unknown")

            symbol = str(asset.get("symbol") or key).upper()
            daily = _number((asset.get("daily_trend") or {}).get("return_24h_pct"))
            momentum = ((asset.get("timeframes") or {}).get("1h") or {}).get("momentum_pct") or {}
            six_hour = _number(momentum.get("6bar"))
            price = _number(asset.get("last_price")) or _number(asset.get("last_closed_price"))
            swing_setup = {
                "qualified": zone_ok, "timeframe": "1h",
                "pivot_timeframe": "engine3", "price_box_atr_timeframe": "1h",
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
                "price_box_rule": "current_price_must_remain_inside_immutable_1h_support_or_resistance_box",
            }
            item = {
                "symbol": symbol, "source_key": str(key),
                "direction": direction or "unknown", "btc_direction": direction,
                "eligible": is_eligible,
                "evaluation_status": "scored" if gate_active else "not_scored",
                "rejection_reasons": rejection_reasons,
                "discovery_setup": {"timeframe": "1h", "zone": zone,
                                    "entry_timeframe_owner": "engine3"},
                "swing_setup": swing_setup,
                "asset_1h_rsi": {
                    "status": "ok" if asset_rsi_available else "unknown",
                    "value": round(asset_rsi, 4) if asset_rsi is not None else None,
                    "signal": round(asset_rsi_signal, 4) if asset_rsi_signal is not None else None,
                    "allowed": asset_rsi_ok, "timeframe": "1h",
                },
                "asset_1h_fatigue_guard": asset_fatigue,
                "asset_1h_fatigue_allowed": asset_fatigue_ok,
                "asset_gate": {"support_resistance_1h": zone_ok, "rsi_1h": asset_rsi_ok,
                               "fatigue_1h": asset_fatigue_ok,
                               "hourly_data_fresh": hourly_data_fresh, "passed": is_eligible},
                "daily_return_24h_pct": daily, "change_6h_pct": six_hour,
                "last_price": price,
                "quote_volume_24h": _number((asset.get("derivatives") or {}).get("quote_volume_24h")),
                "technical_rating": asset.get("technical_rating") or {},
            }
            evaluations.append(item)
            if is_eligible:
                eligible.append(item)

        # Rank every candidate that already passed all mandatory admission gates.
        # No daily/6h mover quotas and no past-return leaderboard remain.
        asset_by_key = {
            str(key): (value if isinstance(value, dict) else {})
            for key, value in assets.items()
        }
        valid_ranges = sorted(
            value for value in (
                _historical_hourly_range_pct(asset_by_key.get(item["source_key"], {}), 72)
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
        selected = sorted(
            eligible,
            key=lambda item: (
                float(item.get("score") or 0.0),
                float((item.get("opportunity") or {}).get("forward_opportunity_score") or 0.0),
                float((item.get("opportunity") or {}).get("components", {}).get("structural_room") or 0.0),
                float(item.get("quote_volume_24h") or 0.0),
            ),
            reverse=True,
        )[:MAX_CANDIDATES]
        for rank, item in enumerate(selected, 1):
            item["rank"] = rank
            item["selection_priority"] = "12h_forward_opportunity_score"

        rejection_counts = {
            reason: sum(reason in (x.get("rejection_reasons") or []) for x in evaluations)
            for reason in sorted({reason for x in evaluations for reason in (x.get("rejection_reasons") or [])})
        }
        return {
            "schema_version": SCHEMA_VERSION,
            "engine": "scanner1_btc_30m_permission_1h_support_resistance_selector",
            "generated_at": engine1_context.get("generated_at"),
            "source_schema": engine1_context.get("schema_version"),
            "btc_gate": gate,
            "btc_timing_alarm": {"role": "disabled", "blocks_coin_scanning": False},
            "market_direction_gate": {
                "active": gate_active, "dominant_direction": direction if gate_active else None,
                "timeframe": "30m", "source": "latest BTC SMC breakout",
                "policy": "The original BTC 30m SMC breakout, BTC 1H fatigue and BTC 1H RSI/SMA9 three-condition window is unchanged. Engine 2 only scans while that window is open.",
            },
            "selection_policy": {
                "max_selected": MAX_CANDIDATES, "discovery_timeframe": "1h",
                "asset_location_rule": "BUY: current price inside a qualified 1H support box; SELL: current price inside a qualified 1H resistance box",
                "asset_hourly_rsi_rule": "BUY: RSI(14) above SMA9 signal; SELL: RSI(14) below SMA9 signal",
                "asset_hourly_fatigue_rule": "Reject missing/stale 1H candles or directional 1H fatigue",
                "candidate_retention": "No fixed time limit. Retain while BTC window/direction remains valid and live price stays inside the candidate's original permitted 1H support/resistance box; remove on box exit.",
                "ranking_priority": ["top_10_aligned_daily_change", "top_10_aligned_6h_change", "remaining_eligible_level_candidates"],
                "note": "The asset 15m SMC breakout selection gate is removed. Asset RSI/SMA9 alignment and own 1H fatigue checks remain mandatory. No 2-hour expiry is applied; candidate persistence is determined by the original 1H level box.",
            },
            "universe_count": len(assets), "scored_count": sum(1 for x in evaluations if x.get("evaluation_status") == "scored"),
            "eligible_count": len(eligible), "selected_count": len(selected),
            "selection_diagnostics": {
                "scored_count": sum(1 for x in evaluations if x.get("evaluation_status") == "scored"),
                "eligible_count": len(eligible), "rejection_counts": rejection_counts,
                "support_box_count": sum(1 for x in evaluations if (x.get("discovery_setup") or {}).get("zone", {}).get("location") == "1h_support" and x.get("eligible")),
                "resistance_box_count": sum(1 for x in evaluations if (x.get("discovery_setup") or {}).get("zone", {}).get("location") == "1h_resistance" and x.get("eligible")),
                "selection_cap": MAX_CANDIDATES,
            },
            "selected_top_20": selected, "all_asset_evaluations": evaluations,
            "handoff_to_engine3": {
                "instruction": "Engine 3 receives only BTC-permitted assets inside their original 1H support/resistance boxes. Engine 3 retains its existing entry filters and signal rules.",
                "candidate_symbols": [x["symbol"] for x in selected],
            },
        }
