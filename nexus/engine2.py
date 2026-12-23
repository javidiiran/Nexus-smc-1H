"""NEXUS FUTURES Engine 2 — BTC 30m SMC permission and asset 15m SMC selection.

The BTC 30m SMC breakout, directional BTC 1H fatigue guard and BTC 1H
RSI(14)/SMA9 signal alignment jointly open the market window. Each asset
must then have a same-direction 15m SMC breakout.
"""
from __future__ import annotations

from typing import Any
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
    # Once price has departed favorably, reject the first confirmed counter-direction
    # candle; the ATR threshold remains a secondary guard for a deeper pullback.
    counter_correction = bool(prior_favorable_departure and (
        last_counter_directional or
        (counter_move_atr >= MAX_COUNTER_MOVE_ATR and not last_directional)
    ))
    if outside_favorable_edge:
        state, reason, eligible = "outside_allowed_level_box", "price_outside_1h_level_zone", False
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



class TrendIntelligenceEngine:
    """Engine 2: three-part BTC market window and asset 15m SMC selection."""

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
            "rejection_reasons": [] if valid else (
                ["btc_30m_smc_breakout_unavailable"] if not smc_ok else
                ["btc_hourly_fatigue_blocked_or_unknown"] if not fatigue_ok else
                ["btc_hourly_rsi_signal_misaligned_or_unknown"]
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

        def directional_rank(item: dict[str, Any], field: str) -> tuple[bool, float]:
            value = _number(item.get(field))
            if value is None:
                return False, float("-inf")
            signed = value if direction == "bullish" else -value
            return signed > 0, signed

        daily_order = sorted(
            [x for x in eligible if directional_rank(x, "daily_return_24h_pct")[0]],
            key=lambda x: directional_rank(x, "daily_return_24h_pct"), reverse=True,
        )
        daily_selected = daily_order[:10]
        daily_keys = {x["source_key"] for x in daily_selected}
        six_hour_order_all = sorted(
            [x for x in eligible if directional_rank(x, "change_6h_pct")[0]],
            key=lambda x: directional_rank(x, "change_6h_pct"), reverse=True,
        )
        six_hour_top10_keys = {x["source_key"] for x in six_hour_order_all[:10]}
        daily_top10_keys = {x["source_key"] for x in daily_selected}
        for item in evaluations:
            item["daily_mover_top10_aligned"] = item["source_key"] in daily_top10_keys
            item["six_hour_mover_top10_aligned"] = item["source_key"] in six_hour_top10_keys
        six_hour_order = [x for x in six_hour_order_all if x["source_key"] not in daily_keys]
        six_hour_selected = six_hour_order[:10]
        selected = daily_selected + six_hour_selected
        selected_keys = {x["source_key"] for x in selected}
        fallback_order = sorted(
            [x for x in eligible if x["source_key"] not in selected_keys],
            key=lambda x: (
                directional_rank(x, "daily_return_24h_pct")[1],
                directional_rank(x, "change_6h_pct")[1],
            ), reverse=True,
        )
        fallback_selected = fallback_order[:max(0, MAX_CANDIDATES - len(selected))]
        selected.extend(fallback_selected)
        for rank, item in enumerate(selected, 1):
            item["rank"] = rank
            item["selection_priority"] = (
                "daily_top10" if rank <= len(daily_selected) else
                "six_hour_top10" if rank <= len(daily_selected) + len(six_hour_selected) else
                "remaining_level_zone_candidates"
            )
            item["score"] = round(
                max(0.0, directional_rank(item, "daily_return_24h_pct")[1]) * 2.0
                + float((item.get("swing_setup") or {}).get("zone_score") or 0.0), 3
            )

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
