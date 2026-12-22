"""NEXUS FUTURES Engine 2 — SMC direction permission and 15m breakout selection.

Only the BTC 30m SMC gate, directional hourly fatigue guards, and each
asset's same-direction 15m SMC breakout determine admission. Ranking is by
direction-aligned 24h change, then 6h change. Engine 3 owns entry timing.
"""
from __future__ import annotations

from typing import Any

from .fatigue_guard import evaluate_hourly_fatigue

SCHEMA_VERSION = "nexus.engine2.smc-selection.v4"
MAX_CANDIDATES = 20
ONE_HOUR_MS = 3_600_000


def _number(value: Any) -> float | None:
    if isinstance(value, bool):
        return None
    try:
        result = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    return result if result == result and abs(result) != float("inf") else None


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
    """Engine 2: BTC SMC 30m permission and same-direction asset SMC 15m selection."""

    @staticmethod
    def _btc_gate(context: dict[str, Any]) -> dict[str, Any]:
        btc = context.get("btc") or {}
        smc = btc.get("smc_30m_latest_breakout") or {}
        event = smc.get("event") or {}
        direction = str(smc.get("direction") or event.get("direction") or "").lower()
        fatigue = btc.get("hourly_fatigue_guard") or {"status": "unknown", "blocked": False}
        fatigue_ok = fatigue.get("status") != "unknown" and not fatigue.get("blocked")
        valid = (
            smc.get("status") == "ok" and direction in ("bullish", "bearish")
            and fatigue_ok
        )
        return {
            "active": valid, "direction": direction if valid else None,
            "hourly_fatigue_guard": fatigue, "fatigue_allowed": fatigue_ok,
            "stage": "smc_breakout" if valid else "unknown",
            "stage_fa": "شکست SMC نیم‌ساعته" if valid else "نامشخص",
            "timeframe": "30m", "source": "Scanner-1 LuxAlgo SMC latest BTC breakout",
            "breakout_color": smc.get("color") or event.get("color"),
            "event": event if valid else None,
            "last_closed_candle_time": event.get("candle_time"),
            "rejection_reasons": [] if valid else (
                ["btc_30m_smc_breakout_unavailable"]
                if smc.get("status") != "ok" or direction not in ("bullish", "bearish")
                else ["btc_hourly_fatigue_blocked_or_unknown"]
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
            asset_fatigue = (
                evaluate_hourly_fatigue(_hourly_candles(asset), direction)
                if direction in ("bullish", "bearish")
                else {"status": "unknown", "blocked": False}
            )
            asset_fatigue_ok = (
                asset_fatigue.get("status") != "unknown"
                and not asset_fatigue.get("blocked")
            )
            daily = _number((asset.get("daily_trend") or {}).get("return_24h_pct"))
            momentum = ((asset.get("timeframes") or {}).get("1h") or {}).get("momentum_pct") or {}
            six_hour = _number(momentum.get("6bar"))
            is_eligible = bool(
                gate_active and asset_fatigue_ok and smc.get("status") == "ok"
                and event and event_direction == direction
            )
            item = {
                "symbol": str(asset.get("symbol") or key).upper(),
                "source_key": str(key), "direction": direction or "unknown",
                "btc_direction": direction, "eligible": is_eligible,
                "evaluation_status": "scored" if is_eligible else "rejected",
                "rejection_reasons": [] if is_eligible else (
                    ["btc_30m_smc_gate_closed"] if not gate_active else
                    ["asset_hourly_fatigue_blocked_or_unknown"] if not asset_fatigue_ok else
                    ["asset_15m_smc_breakout_missing_or_wrong_direction"]
                ),
                "hourly_fatigue_guard": asset_fatigue,
                "smc_15m_breakout": event, "daily_return_24h_pct": daily,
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
        six_hour_order = sorted(
            [x for x in eligible if x["source_key"] not in daily_keys
             and directional_rank(x, "change_6h_pct")[0]],
            key=lambda x: directional_rank(x, "change_6h_pct"), reverse=True,
        )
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
                "policy": "The latest valid BTC 30m SMC breakout sets direction; BTC and each asset must pass directional hourly fatigue guards. Asset trend alignment and 1h zone position are not filters.",
            },
            "selection_policy": {
                "max_selected": MAX_CANDIDATES, "permission_timeframe": "30m SMC",
                "asset_breakout_timeframe": "15m SMC",
                "asset_breakout_window_closed_candles": 3,
                "candidate_retention_minutes": 60,
                "retention_invalidation": "opposite_direction_15m_SMC_box_touch",
                "ranking_priority": ["top_10_aligned_daily_change", "top_10_aligned_6h_change"],
                "note": "A coin enters only after a confirmed same-direction 15m SMC breakout within the latest three closed candles and after BTC plus asset directional hourly fatigue guards pass. Select the ten highest direction-aligned 24h changes first, then ten additional highest direction-aligned 6h changes; remaining same-direction SMC breakouts fill open slots.",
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
                "instruction": "Engine 3 receives the latest 15m SMC list, including candidates retained up to one hour after breakout unless an opposite-direction 15m SMC box is touched.",
                "candidate_symbols": [x["symbol"] for x in selected],
            },
        }
