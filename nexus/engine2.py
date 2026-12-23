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
            smc = asset.get("smc_15m_breakout") or {}
            event = smc.get("event") or {}
            event_direction = str(event.get("direction") or "").lower()
            daily = _number((asset.get("daily_trend") or {}).get("return_24h_pct"))
            momentum = ((asset.get("timeframes") or {}).get("1h") or {}).get("momentum_pct") or {}
            six_hour = _number(momentum.get("6bar"))
            # Asset admission is a strict three-condition gate after BTC permission:
            # (1) own 15m SMC breakout in the latest three closed candles,
            # (2) own 1H RSI(14) on the correct side of its SMA9 signal,
            # (3) no directional 1H exhaustion for this asset.
            event_color = str(event.get("color") or "").lower()
            expected_color = "green" if direction == "bullish" else "red" if direction == "bearish" else ""
            try:
                smc_lookback = int(smc.get("lookback_closed_candles") or 0)
            except (TypeError, ValueError, OverflowError):
                smc_lookback = 0
            smc_asset_ok = bool(
                smc.get("status") == "ok" and event
                and event_direction == direction
                and smc_lookback == 3
                and event_color == expected_color
            )
            candles_1h = _hourly_candles(asset)
            hourly_data_fresh = _hourly_candles_fresh(
                candles_1h, int(datetime.now(timezone.utc).timestamp() * 1000)
            )
            asset_fatigue = evaluate_hourly_fatigue(candles_1h, direction) if hourly_data_fresh else {
                "status": "unknown", "blocked": False, "reason": "stale_or_missing_1h_candles"
            }
            asset_fatigue_ok = (
                direction in ("bullish", "bearish") and hourly_data_fresh
                and asset_fatigue.get("status") != "unknown"
                and not asset_fatigue.get("blocked")
            )
            asset_rsi, asset_rsi_signal = _rsi_signal_pair(candles_1h)
            asset_rsi_available = asset_rsi is not None and asset_rsi_signal is not None
            asset_rsi_ok = bool(
                asset_rsi_available and (
                    asset_rsi > asset_rsi_signal if direction == "bullish" else
                    asset_rsi < asset_rsi_signal if direction == "bearish" else False
                )
            )
            is_eligible = bool(gate_active and smc_asset_ok and asset_rsi_ok and asset_fatigue_ok)
            rejection_reasons = []
            if not gate_active:
                rejection_reasons.append("btc_30m_smc_gate_closed")
            else:
                if not smc_asset_ok:
                    rejection_reasons.append("asset_15m_smc_breakout_missing_wrong_color_direction_or_outside_last_3")
                if not asset_rsi_ok:
                    rejection_reasons.append("asset_hourly_rsi_signal_misaligned_or_unknown")
                if not asset_fatigue_ok:
                    rejection_reasons.append("asset_hourly_fatigue_blocked_or_unknown")
            item = {
                "symbol": str(asset.get("symbol") or key).upper(),
                "source_key": str(key), "direction": direction or "unknown",
                "btc_direction": direction, "eligible": is_eligible,
                "evaluation_status": "scored" if is_eligible else "rejected",
                "rejection_reasons": rejection_reasons,
                "smc_15m_breakout": event,
                "asset_1h_rsi": {
                    "status": "ok" if asset_rsi_available else "unknown",
                    "value": round(asset_rsi, 4) if asset_rsi is not None else None,
                    "signal": round(asset_rsi_signal, 4) if asset_rsi_signal is not None else None,
                    "allowed": asset_rsi_ok, "timeframe": "1h",
                },
                "asset_1h_fatigue_guard": asset_fatigue,
                "asset_1h_fatigue_allowed": asset_fatigue_ok,
                "asset_gate": {"smc_15m": smc_asset_ok, "rsi_1h": asset_rsi_ok,
                               "fatigue_1h": asset_fatigue_ok, "hourly_data_fresh": hourly_data_fresh, "passed": is_eligible},
                "daily_return_24h_pct": daily,
                "change_6h_pct": six_hour, "last_price": _number(asset.get("last_price")),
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
        # Marker membership is ranked independently for each timeframe.
        # A coin can legitimately belong to both top tens and must show both circles.
        six_hour_order_all = sorted(
            [x for x in eligible if directional_rank(x, "change_6h_pct")[0]],
            key=lambda x: directional_rank(x, "change_6h_pct"), reverse=True,
        )
        six_hour_top10_keys = {x["source_key"] for x in six_hour_order_all[:10]}
        daily_top10_keys = {x["source_key"] for x in daily_selected}
        for item in evaluations:
            item["daily_mover_top10_aligned"] = item["source_key"] in daily_top10_keys
            item["six_hour_mover_top10_aligned"] = item["source_key"] in six_hour_top10_keys

        # Preserve the existing 20-slot composition: first ten daily movers,
        # then ten additional 6H movers not already included in the daily ten.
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
                "remaining_smc_breakouts"
            )
            item["score"] = (
                abs(float(item.get("daily_return_24h_pct") or 0.0))
                if rank <= len(daily_selected) else
                abs(float(item.get("change_6h_pct") or 0.0))
                if rank <= len(daily_selected) + len(six_hour_selected) else 0.0
            )

        return {
            "schema_version": SCHEMA_VERSION,
            "engine": "scanner1_smc_30m_permission_15m_breakout_selector",
            "generated_at": engine1_context.get("generated_at"),
            "source_schema": engine1_context.get("schema_version"),
            "btc_gate": gate,
            "btc_timing_alarm": {"role": "disabled", "blocks_coin_scanning": False},
            "market_direction_gate": {
                "active": gate_active,
                "dominant_direction": direction if gate_active else None,
                "timeframe": "30m", "source": "latest BTC SMC breakout",
                "policy": "The latest valid BTC 30m SMC breakout, absence of directional BTC 1H fatigue, and aligned BTC 1H RSI(14) versus its SMA9 signal line jointly set direction permission; BUY requires RSI above signal and SELL requires RSI below signal. Any missing or failed gate closes the market window. Engine 3 rechecks all BTC gates before issuing a signal.",
            },
            "selection_policy": {
                "max_selected": MAX_CANDIDATES, "permission_timeframe": "30m SMC",
                "asset_breakout_timeframe": "15m SMC",
                "asset_breakout_window_closed_candles": 3,
                "asset_hourly_rsi_rule": "BUY: RSI(14) above SMA9 signal; SELL: RSI(14) below SMA9 signal",
                "asset_hourly_fatigue_rule": "Reject when directional 1H fatigue is blocked or unknown; reject missing or stale 1H candles older than 3 hours",
                "candidate_retention_minutes": 120,
                "retention_invalidation": "opposite_direction_15m_SMC_box_touch",
                "ranking_priority": ["top_10_aligned_daily_change", "top_10_aligned_6h_change"],
                "note": "A coin enters only after its own confirmed same-direction, matching-color 15m SMC breakout within the latest three closed candles, its own 1H RSI(14)/SMA9 signal alignment, and absence of its own directional 1H fatigue; all three asset gates are mandatory. BTC market-window gates must also pass. Any failed or unavailable gate rejects that coin; any failed BTC gate produces an empty list. Engine 3 rechecks all BTC gates immediately before signal issuance. Select the ten highest direction-aligned 24h changes first, then ten additional highest direction-aligned 6h changes; remaining same-direction SMC breakouts fill open slots.",
            },
            "universe_count": len(assets), "scored_count": len(eligible),
            "eligible_count": len(eligible), "selected_count": len(selected),
            "selection_diagnostics": {
                "eligible_smc_breakouts": len(eligible),
                "daily_priority_count": len(daily_selected),
                "six_hour_priority_count": len(six_hour_selected),
                "remaining_smc_breakout_count": len(fallback_selected),
                "rejection_counts": {
                    reason: sum(reason in (x.get("rejection_reasons") or []) for x in evaluations)
                    for reason in sorted({
                        reason for x in evaluations
                        for reason in (x.get("rejection_reasons") or [])
                    })
                },
                "selection_cap": MAX_CANDIDATES,
            },
            "selected_top_20": selected, "all_asset_evaluations": evaluations,
            "handoff_to_engine3": {
                "instruction": "Engine 3 receives the latest 15m SMC list, including each admitted breakout for up to two hours from its first list-entry time unless the BTC window closes, direction changes, or an opposite-direction 15m SMC box is touched.",
                "candidate_symbols": [x["symbol"] for x in selected],
            },
        }
