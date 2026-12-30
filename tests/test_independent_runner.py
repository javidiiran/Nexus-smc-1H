import json
import copy
import unittest
from datetime import datetime, timedelta, timezone
from unittest.mock import MagicMock, patch

from nexus import independent_runner as runner


def _level_asset_fixture(now, price):
    now_ms = int(now.timestamp() * 1000)
    return {
        "symbol": "PF_EXITUSD", "data_status": "ok", "last_price": price,
        "daily_trend": {"return_24h_pct": 1.0, "direction": "bullish",
                          "trend_stage": "persistent", "range_like": False, "late_or_extended": False},
        "timeframes": {"1h": {"status": "ok", "direction": "bullish",
                              "momentum_pct": {"6bar": 0.5}}},
        "discovery_1h_candles": [
            {"time": now_ms - 89 * 3600000 + i * 3600000, "open": 100.0,
             "high": 100.3, "low": 99.8, "close": 100.0 + i * 0.001, "volume": 1000.0}
            for i in range(90)
        ],
        "discovery_15m_candles": [
            {"time": now_ms - 89 * 15 * 60_000 + i * 15 * 60_000, "open": 100.0,
             "high": 100.3, "low": 99.8, "close": 100.0 + i * 0.001, "volume": 1000.0}
            for i in range(90)
        ],
        "smc_15m_latest_breakout": {
            "status": "ok", "event": {"direction": "bullish", "event_id": "fixture-15m"},
        },
        "smc_30m_latest_breakout": {
            "status": "ok", "event": {"direction": "bullish", "event_id": "fixture-30m"},
        },
    }

from nexus.independent_runner import (
    MAX_ACTIVE_CANDIDATES,
    MAX_ENGINE1_AGE_SECONDS,
    INTERVALS,
    _candidate_key,
    _candidate_swing_box_status,
    _pending_event_is_current_candidate,
    _is_final_signal_resolution,
    _dispatch_engine2_refill,
    _btc_final_signal_gate,
    _engine2_signal_live_market_window,
    _merge_level_box_candidate_retention,
    _publish_btc_lifecycle_transition,
    _btc_three_state,
    _btc_summary,
    _btc_regime_transition_changed,
    run_engine1_cycle,
    run_engine2_cycle,
    send_telegram,
    _telegram_inline_keyboard,
    _deliver_pending_signal_events,
    _signal_message,
    _signal_time_details,
    engine1_snapshot_is_fresh,
    engine2_handoff_is_fresh,
    live_entry_confirmed,
    run_engine2_signal_cycle,
    _reconcile_symbol_signal_cooldowns,
    _reconcile_legacy_archive_pending_events,
    _suppress_pending_signals_during_symbol_cooldown,
    _signal_chart_level_range,
    supplement_missing_engine1_futures_data,
)



class SignalChartLevelRangeTests(unittest.TestCase):
    def test_sell_signal_carries_original_15m_resistance_box_to_chart(self):
        event = {
            "symbol": "PF_TESTUSD", "direction": "bearish",
            "swing_setup": {
                "allowed_price_box_low": 101.25,
                "allowed_price_box_high": 103.75,
            },
        }
        self.assertEqual(_signal_chart_level_range(event), {
            "low": 101.25, "high": 103.75, "direction": "SELL",
        })

    def test_buy_signal_carries_original_15m_support_box_to_chart(self):
        event = {
            "symbol": "PF_TESTUSD", "direction": "bullish",
            "swing_setup": {
                "allowed_price_box_low": 98.25,
                "allowed_price_box_high": 99.75,
            },
        }
        self.assertEqual(_signal_chart_level_range(event), {
            "low": 98.25, "high": 99.75, "direction": "BUY",
        })


class SymbolSignalCooldownRecoveryTests(unittest.TestCase):
    def test_recent_archived_or_pending_signal_restores_one_hour_lock(self):
        now = datetime(2026, 12, 23, 20, 0, tzinfo=timezone.utc)
        records = [{"symbol": "PF_TESTUSD", "signal_id": "sig-1",
                    "signal_at": (now - timedelta(minutes=20)).isoformat()}]
        result = _reconcile_symbol_signal_cooldowns({}, records, now)
        self.assertIn("PF_TESTUSD", result)
        self.assertEqual(result["PF_TESTUSD"]["signal_id"], "sig-1")
        self.assertAlmostEqual(result["PF_TESTUSD"]["until_ts"],
                               (now + timedelta(minutes=40)).timestamp())

    def test_recent_signal_issued_resolution_restores_lock_even_if_archive_was_cleared(self):
        now = datetime(2026, 12, 23, 20, 0, tzinfo=timezone.utc)
        records = [{"symbol": "PF_EGLDUSD", "reason": "signal_issued",
                    "resolved_at": (now - timedelta(minutes=12)).isoformat()}]
        result = _reconcile_symbol_signal_cooldowns(
            {}, records, now, cleared_at=(now - timedelta(minutes=5)).isoformat(),
        )
        self.assertIn("PF_EGLDUSD", result)
        self.assertAlmostEqual(result["PF_EGLDUSD"]["until_ts"],
                               (now + timedelta(minutes=48)).timestamp())

    def test_expired_signal_does_not_restore_lock_but_cleared_recent_signal_still_does(self):
        now = datetime(2026, 12, 23, 20, 0, tzinfo=timezone.utc)
        records = [
            {"symbol": "PF_OLDUSD", "signal_at": (now - timedelta(hours=2)).isoformat()},
            {"symbol": "PF_CLEAREDUSD", "signal_id": "cleared-signal",
             "signal_at": (now - timedelta(minutes=10)).isoformat()},
        ]
        result = _reconcile_symbol_signal_cooldowns(
            {}, records, now, cleared_at=(now - timedelta(minutes=5)).isoformat(),
        )
        self.assertNotIn("PF_OLDUSD", result)
        self.assertIn("PF_CLEAREDUSD", result)
        self.assertEqual(result["PF_CLEAREDUSD"]["signal_id"], "cleared-signal")
        self.assertAlmostEqual(
            result["PF_CLEAREDUSD"]["until_ts"],
            (now + timedelta(minutes=50)).timestamp(),
        )

    def test_keeps_the_longest_existing_or_recovered_cooldown(self):
        now = datetime(2026, 12, 23, 20, 0, tzinfo=timezone.utc)
        existing_until = now + timedelta(minutes=50)
        records = [{"symbol": "PF_TESTUSD", "signal_at": (now - timedelta(minutes=20)).isoformat()}]
        result = _reconcile_symbol_signal_cooldowns(
            {"PF_TESTUSD": {"until_ts": existing_until.timestamp(), "signal_id": "later"}},
            records, now,
        )
        self.assertEqual(result["PF_TESTUSD"]["signal_id"], "later")
        self.assertAlmostEqual(result["PF_TESTUSD"]["until_ts"], existing_until.timestamp())


    def test_archive_copy_of_signal_owning_active_lock_is_never_requeued(self):
        now = datetime(2026, 12, 24, 22, 0, tzinfo=timezone.utc)
        archived = [{
            "symbol": "PF_LTCUSD", "signal_id": "ltc-signal",
            "delivery_status": "pending",
        }]
        pending = []
        cooldowns = {
            "PF_LTCUSD": {
                "signal_id": "ltc-signal",
                "until_ts": (now + timedelta(minutes=45)).timestamp(),
            },
        }
        changed = _reconcile_legacy_archive_pending_events(
            archived, pending, cooldowns, now.timestamp(),
        )
        self.assertTrue(changed)
        self.assertEqual(pending, [])
        self.assertEqual(archived[0]["delivery_status"], "delivery_unknown")
        self.assertIn("automatic_replay_disabled", archived[0]["delivery_error"])

    def test_unlocked_legacy_archive_pending_signal_is_recovered(self):
        now = datetime(2026, 12, 24, 22, 0, tzinfo=timezone.utc)
        archived = [{
            "symbol": "PF_LTCUSD", "signal_id": "ltc-signal",
            "delivery_status": "pending",
        }]
        pending = []
        changed = _reconcile_legacy_archive_pending_events(
            archived, pending, {}, now.timestamp(),
        )
        self.assertFalse(changed)
        self.assertEqual(len(pending), 1)
        self.assertEqual(pending[0]["signal_id"], "ltc-signal")

    def test_suppresses_other_pending_signals_for_locked_symbol(self):
        now = datetime(2026, 12, 23, 20, 0, tzinfo=timezone.utc)
        events = [
            {"symbol": "PF_TESTUSD", "signal_id": "locked", "delivery_status": "pending"},
            {"symbol": "PF_TESTUSD", "signal_id": "duplicate", "delivery_status": "pending"},
            {"symbol": "PF_OTHERUSD", "signal_id": "other", "delivery_status": "pending"},
        ]
        cooldowns = {
            "PF_TESTUSD": {
                "signal_id": "locked",
                "until_ts": (now + timedelta(minutes=30)).timestamp(),
            },
        }
        changed = _suppress_pending_signals_during_symbol_cooldown(
            events, cooldowns, now.timestamp(),
        )
        self.assertTrue(changed)
        self.assertEqual(events[0]["delivery_status"], "pending")
        self.assertEqual(events[1]["delivery_status"], "suppressed_symbol_cooldown")
        self.assertEqual(events[2]["delivery_status"], "pending")

    def test_expired_symbol_lock_does_not_suppress_pending_signal(self):
        now = datetime(2026, 12, 23, 20, 0, tzinfo=timezone.utc)
        events = [{"symbol": "PF_TESTUSD", "signal_id": "next", "delivery_status": "pending"}]
        cooldowns = {
            "PF_TESTUSD": {
                "signal_id": "previous",
                "until_ts": (now - timedelta(seconds=1)).timestamp(),
            },
        }
        changed = _suppress_pending_signals_during_symbol_cooldown(
            events, cooldowns, now.timestamp(),
        )
        self.assertFalse(changed)
        self.assertEqual(events[0]["delivery_status"], "pending")


class OneHourBoxPersistentCandidateTests(unittest.TestCase):
    def setUp(self):
        self.now = datetime.now(timezone.utc)
        self.now_ms = int(self.now.timestamp() * 1000)

    def engine1_context(self, symbols_prices):
        assets = {}
        for symbol, price, daily_return in symbols_prices:
            candles = []
            start = self.now_ms - 99 * 60 * 60 * 1000
            for index in range(100):
                close = 99.5 + index * 0.004
                candles.append({
                    "time": start + index * 60 * 60 * 1000,
                    "open": close - 0.01, "high": close + 0.5,
                    "low": close - 0.5, "close": close, "volume": 1000.0,
                })
            assets[symbol] = {
                "symbol": symbol, "last_price": price, "last_closed_price": price,
                "daily_trend": {
                    "return_24h_pct": daily_return, "direction": "bullish",
                    "trend_stage": "persistent", "range_like": False,
                    "late_or_extended": False,
                },
                "timeframes": {
                    "1h": {"status": "ok", "direction": "bullish",
                           "momentum_pct": {"6bar": 0.6}},
                    "4h": {"status": "ok", "direction": "bullish",
                           "trend_score": 70.0, "trend_stage": "strong_trend"},
                },
                "discovery_1h_candles": candles,
                "derivatives": {"quote_volume_24h": 1_000_000.0},
            }
        return {"generated_at": self.now.isoformat(), "assets": assets}

    def candidate(self, symbol="PF_KEEPUSD", event_id="pivot-1", score=10.0,
                  selected_at=None, zone_low=99.0, zone_high=101.0, daily=1.0):
        selected_at = selected_at or self.now.isoformat()
        zone = {
            "qualified": True, "timeframe": "1h", "location": "1h_support",
            "zone_low": zone_low, "zone_high": zone_high, "atr": 1.0,
            "price": 100.0, "level_position": {"eligible": True, "state": "inside_box_range"},
        }
        return {
            "candidate_id": f"id-{symbol}", "symbol": symbol, "source_key": symbol,
            "direction": "bullish", "eligible": True, "score": score,
            "daily_return_24h_pct": daily, "change_6h_pct": 0.6,
            "asset_1h_rsi": {"status": "ok", "allowed": True, "value": 65.0, "signal": 50.0},
            "asset_1h_fatigue_guard": {"status": "healthy", "blocked": False},
            "asset_1h_fatigue_allowed": True,
            "opportunity": {
                "score": score, "adx_er_priority_score": score,
                "forward_opportunity_score": score, "trend_quality_score": score / 2,
                "components": {"structural_room": 1.0},
            },
            "discovery_setup": {"zone": zone, "continuation_structure": {
                "qualified": True, "timeframe": "1h", "direction": "bullish",
            }, "trigger_15m": {
                "qualified": True, "direction": "bullish", "event_id": event_id,
                "pivot_candle_time": self.now_ms,
            }},
            "swing_setup": {
                "qualified": True, "timeframe": "1h",
                "allowed_price_box_low": zone_low, "allowed_price_box_high": zone_high,
            },
            "selected_at": selected_at,
            "selection_expires_at_ms": self.now_ms - 1,
            "selection_policy_version": runner.SELECTION_POLICY_VERSION,
            "asset_gate": {"daily_trend_healthy": True, "rsi_1h": True, "fatigue_1h": True},
        }

    def merge(self, fresh, previous, context, now_ms=None):
        with patch.object(runner, "_rsi_signal_pair", return_value=(65.0, 50.0)), \
             patch.object(runner, "evaluate_hourly_fatigue",
                          return_value={"status": "healthy", "blocked": False, "score": 5}), \
             patch.object(runner, "_continuation_opportunity_score", side_effect=lambda asset, direction, zone, *_: {
                 "score": 10.0, "forward_opportunity_score": 8.0,
                 "trend_quality_score": 2.0, "quality_passed": True,
             }):
            return _merge_level_box_candidate_retention(
                fresh, previous, context, "bullish", now_ms or self.now_ms,
            )

    def test_legacy_candidate_identity_is_reset_for_the_new_selection_policy(self):
        old = self.candidate(
            selected_at=(self.now - timedelta(minutes=45)).isoformat(),
        )
        old["selection_policy_version"] = "legacy_top20_3h"
        fresh = self.candidate(selected_at=old["selected_at"])
        selected = self.merge(
            [fresh], [old], self.engine1_context([(old["symbol"], 100.0, 1.0)]),
        )
        self.assertEqual(len(selected), 1)
        self.assertNotEqual(selected[0]["candidate_id"], old["candidate_id"])
        self.assertEqual(selected[0]["selection_policy_version"], runner.SELECTION_POLICY_VERSION)
        self.assertEqual(selected[0]["signal_search_window_minutes"], 60)

    def test_candidate_expires_after_60_minutes_even_when_pool_is_small(self):
        selected_at = (self.now - timedelta(hours=4)).isoformat()
        candidate = self.candidate(selected_at=selected_at)
        retained = self.merge([candidate], [candidate], self.engine1_context([(candidate["symbol"], 100.0, 1.0)]))
        self.assertEqual(retained, [])

    def test_previous_candidate_is_not_retained_without_a_current_fresh_setup(self):
        legacy = self.candidate()
        legacy.pop("selection_policy_version", None)
        legacy.pop("asset_gate", None)
        legacy["discovery_setup"].pop("trigger_15m", None)
        retained = self.merge([], [legacy], self.engine1_context([(legacy["symbol"], 100.0, 1.0)]))
        self.assertEqual(retained, [])

    def test_original_1h_support_resistance_box_is_not_an_admission_gate(self):
        candidate = self.candidate()
        candidate["discovery_setup"].pop("zone")
        candidate.pop("swing_setup", None)
        retained = self.merge([candidate], [], self.engine1_context([(candidate["symbol"], 100.0, 1.0)]))
        self.assertEqual(len(retained), 1)

    def test_hourly_rsi_misalignment_removes_candidate_during_live_revalidation(self):
        candidate = self.candidate()
        candidate["asset_1h_rsi"]["allowed"] = False
        selected = self.merge(
            [candidate], [candidate],
            self.engine1_context([(candidate["symbol"], 100.0, 1.0)]),
        )
        self.assertEqual(selected, [])

    def test_hourly_fatigue_exhaustion_removes_candidate_during_live_revalidation(self):
        candidate = self.candidate()
        candidate["asset_1h_fatigue_allowed"] = False
        candidate["asset_1h_fatigue_guard"] = {
            "status": "blocked", "blocked": True,
        }
        selected = self.merge(
            [candidate], [candidate],
            self.engine1_context([(candidate["symbol"], 100.0, 1.0)]),
        )
        self.assertEqual(selected, [])

    def test_missing_adx_er_score_does_not_block_structurally_valid_candidate(self):
        candidate = self.candidate()
        candidate["opportunity"]["adx_er_priority_score"] = 0.0
        selected = self.merge(
            [candidate], [],
            self.engine1_context([(candidate["symbol"], 100.0, 1.0)]),
        )
        self.assertEqual([x["symbol"] for x in selected], [candidate["symbol"]])

    def test_one_hour_deadline_expires_candidates_and_caps_watchlist_at_ten(self):
        fresh = [self.candidate(f"PF_POOL{i:02d}") for i in range(20)]
        old = self.candidate("PF_POOL00", selected_at=(self.now - timedelta(hours=2)).isoformat())
        fresh[0]["selected_at"] = old["selected_at"]
        context = self.engine1_context([(item["symbol"], 100.0, 1.0) for item in fresh])
        selected = self.merge(fresh, [old], context)
        self.assertNotIn("PF_POOL00", [item["symbol"] for item in selected])
        self.assertEqual(len(selected), 10)

    def test_daily_mover_status_cannot_extend_the_fixed_60_minute_window(self):
        fresh = [self.candidate(f"PF_TOP{i:02d}") for i in range(12)]
        old = self.candidate(
            "PF_TOP00", selected_at=(self.now - timedelta(hours=2)).isoformat(),
        )
        fresh[0]["selected_at"] = old["selected_at"]
        fresh[0]["daily_top_10_priority"] = True
        old["daily_top_10_priority"] = True
        context = self.engine1_context([(item["symbol"], 100.0, 1.0) for item in fresh])
        selected = self.merge(fresh, [old], context)
        self.assertNotIn("PF_TOP00", [item["symbol"] for item in selected])
        self.assertEqual(len(selected), 10)
        self.assertTrue(all(item["signal_search_window_minutes"] == 60 for item in selected))

    def test_signal_window_is_always_fixed_at_60_minutes(self):
        selected_at = (self.now - timedelta(minutes=61)).isoformat()
        old = self.candidate("PF_FIXED", selected_at=selected_at)
        fresh = self.candidate("PF_FIXED", selected_at=selected_at)
        selected = self.merge(
            [fresh], [old], self.engine1_context([(old["symbol"], 100.0, 1.0)]),
        )
        self.assertEqual(selected, [])

    def test_same_sqzmom_event_does_not_change_candidate_identity_or_selected_at(self):
        candidate = self.candidate()
        fresh = self.candidate(event_id="pivot-1", zone_low=98.0, zone_high=102.0)
        selected = self.merge(
            [fresh], [candidate], self.engine1_context([(candidate["symbol"], 100.0, 1.0)]),
            self.now_ms + 20 * 60 * 1000,
        )
        self.assertEqual(len(selected), 1)
        self.assertEqual(selected[0]["candidate_id"], candidate["candidate_id"])
        self.assertEqual(selected[0]["selected_at"], candidate["selected_at"])
        self.assertEqual(selected[0]["selection_origin"], "persistent_incumbent")
        self.assertEqual(selected[0]["selection_expires_at_ms"],
                         int(datetime.fromisoformat(candidate["selected_at"]).timestamp() * 1000) + 3600000)

    def test_new_sqzmom_event_does_not_restart_candidate_or_replace_original_box(self):
        old = self.candidate(event_id="pivot-old")
        fresh = self.candidate(event_id="pivot-new", zone_low=98.0, zone_high=102.0)
        selected = self.merge(
            [fresh], [old], self.engine1_context([(old["symbol"], 100.0, 1.0)]),
            self.now_ms + 20 * 60 * 1000,
        )
        self.assertEqual(len(selected), 1)
        self.assertEqual(selected[0]["candidate_id"], old["candidate_id"])
        self.assertEqual(selected[0]["selected_at"], old["selected_at"])
        self.assertEqual(selected[0]["discovery_setup"]["trigger_15m"]["event_id"], "pivot-new")

    def test_valid_continuation_setup_is_not_rejected_for_leaving_the_old_box(self):
        old = self.candidate()
        fresh = self.candidate()
        retained = self.merge([fresh], [old], self.engine1_context([(old["symbol"], 102.0, 1.0)]))
        self.assertEqual(len(retained), 1)

    def test_daily_mover_priority_is_removed_and_continuation_score_ranks_candidates(self):
        daily = self.candidate("PF_DAILY", "daily-pivot", score=1.0, daily=1.0)
        daily["daily_top_10_priority"] = True
        high_score = self.candidate("PF_SCORE", "score-pivot", score=99.0, daily=-5.0)
        rows = [(daily["symbol"], 100.0, 1.0), (high_score["symbol"], 100.0, -5.0)]
        rows.extend((f"PF_MID{i}", 100.0, float(10 - i)) for i in range(9))
        selected = self.merge([daily, high_score], [], self.engine1_context(rows))
        self.assertEqual(selected[0]["symbol"], "PF_SCORE")
        self.assertNotIn("daily_top_10_priority", selected[0])
        self.assertGreater(
            selected[0]["opportunity"]["adx_er_priority_score"],
            0.0,
        )




class AutomaticSignalGateTests(unittest.TestCase):
    def test_engine2_signal_requires_live_btc_market_window_to_match_engine2_handoff(self):
        client = object()
        handoff = {"active": True, "direction": "bullish"}
        with patch("nexus.independent_runner._btc_final_signal_gate",
                   return_value={"allowed": True, "btc_direction": "bullish"}):
            self.assertTrue(_engine2_signal_live_market_window(client, handoff)["allowed"])
        with patch("nexus.independent_runner._btc_final_signal_gate",
                   return_value={"allowed": False, "reason": "btc_hourly_rsi_signal_misaligned",
                                 "btc_direction": "bullish"}):
            closed = _engine2_signal_live_market_window(client, handoff)
        self.assertFalse(closed["allowed"])
        self.assertEqual(closed["reason"], "btc_hourly_rsi_signal_misaligned")
        with patch("nexus.independent_runner._btc_final_signal_gate",
                   return_value={"allowed": True, "btc_direction": "bearish"}):
            changed = _engine2_signal_live_market_window(client, handoff)
        self.assertFalse(changed["allowed"])
        self.assertEqual(changed["reason"], "btc_live_direction_changed_since_engine2_handoff")

    def test_engine2_signal_rejects_a_closed_engine2_market_window_without_live_data(self):
        with patch("nexus.independent_runner._btc_final_signal_gate") as live_check:
            result = _engine2_signal_live_market_window(object(), {"active": False, "direction": "bullish"})
        self.assertFalse(result["allowed"])
        live_check.assert_not_called()

    def setUp(self):
        fatigue_patcher = patch("nexus.independent_runner.evaluate_hourly_fatigue", return_value={"status": "healthy", "blocked": False})
        fatigue_patcher.start()
        self.addCleanup(fatigue_patcher.stop)
        hourly_patcher = patch("nexus.independent_runner._hourly_candles", return_value=[
            {"time": i * 3600000, "open": 100.0, "high": 100.2,
             "low": 99.8, "close": 100.1, "volume": 1000.0}
            for i in range(90)
        ])
        hourly_patcher.start()
        self.addCleanup(hourly_patcher.stop)
        trend_patcher = patch("nexus.independent_runner._hourly_trend_direction", return_value="bullish")
        trend_patcher.start()
        self.addCleanup(trend_patcher.stop)
        freshness_patcher = patch("nexus.independent_runner._hourly_candles_fresh", return_value=True)
        freshness_patcher.start()
        self.addCleanup(freshness_patcher.stop)
        rsi_patcher = patch("nexus.independent_runner._rsi_signal_pair", return_value=(60.0, 50.0))
        rsi_patcher.start()
        self.addCleanup(rsi_patcher.stop)
        live_gate_patcher = patch(
            "nexus.independent_runner._btc_final_signal_gate",
            side_effect=lambda client, direction: {
                "allowed": True, "btc_direction": direction,
                "reason": "test_live_btc_market_window_open",
            },
        )
        live_gate_patcher.start()
        self.addCleanup(live_gate_patcher.stop)

    def test_new_btc_30m_breakout_report_is_queued_until_telegram_delivery_succeeds(self):
        stamp = int(datetime(2026, 12, 22, 12, 0, tzinfo=timezone.utc).timestamp() * 1000)
        event = {
            "event_id": "breakout-new", "direction": "bearish",
            "candle_time": stamp, "low": 91000, "high": 92000, "close": 90900,
        }
        context = {"btc": {"smc_30m_latest_breakout": {"status": "ok", "event": event}}}
        state = {"last_btc_30m_breakout_event_id": "breakout-old"}
        with patch.object(runner, "send_telegram", return_value=False) as send:
            runner._queue_and_deliver_btc_30m_breakouts(context, state)
        self.assertEqual(len(state["pending_btc_30m_breakout_reports"]), 1)
        self.assertEqual(state["last_btc_30m_breakout_event_id"], "breakout-old")
        with patch.object(runner, "send_telegram", return_value=True) as send:
            runner._queue_and_deliver_btc_30m_breakouts(context, state)
        self.assertEqual(state["pending_btc_30m_breakout_reports"], [])
        self.assertEqual(state["last_btc_30m_breakout_event_id"], "breakout-new")
        self.assertTrue(state["last_notification_delivered"])
        self.assertEqual(state["last_btc_30m_breakout_delivery_status"], "delivered")
        self.assertEqual(state["automatic_btc_30m_breakout_reports"], "enabled")
        self.assertEqual(send.call_count, 1)

    def test_btc_30m_breakout_notification_contains_breakout_and_six_tf_indicators(self):
        stamp = int(datetime(2026, 12, 22, 12, 0, tzinfo=timezone.utc).timestamp() * 1000)
        context = {"btc": {
            "smc_30m_latest_breakout": {"status": "ok", "event": {
                "event_id": "breakout-1", "direction": "bullish",
                "candle_time": stamp, "low": 90000, "high": 91000, "close": 91200,
            }},
            "smc_15m_latest_breakout": {"status": "ok", "event": {
                "event_id": "breakout-15m", "direction": "bullish",
            }},
            "technical_rating": {"ratings": {
                "5m": "BULLISH", "15m": "BEARISH", "30m": "NEUTRAL",
                "1h": "BULLISH", "4h": "BEARISH", "1d": "BULLISH",
            }},
            "technical_macd": {"timeframes": {
                tf: {"direction": "BULLISH", "macd": 2.0, "signal": 1.0}
                for tf in ("5m", "15m", "30m", "1h", "4h", "1d")
            }},
        }}
        report = runner._btc_30m_breakout_notification(context)
        self.assertIn("شکست جدید بیت‌کوین در ۳۰ دقیقه", report)
        self.assertIn("جهت شکست SMC در ۳۰ دقیقه: صعودی / BUY", report)
        self.assertIn("تأیید آخرین شکست SMC در ۱۵ دقیقه: هم‌جهت", report)
        self.assertIn("زمان کندل شکست:", report)
        self.assertIn("Technical Rating ALL [5m,15m,30m,1h,4h,1d]", report)
        self.assertIn("MACD [5m,15m,30m,1h,4h,1d]", report)
        self.assertIn("90000 تا 91000", report)

    def test_btc_summary_uses_the_same_authoritative_regime_as_the_scan_gate(self):
        context = {"btc": {
            "daily_trend": {"trend_stage": "developing"},
            "smc_30m_latest_breakout": {"status": "ok", "timeframe": "30m", "direction": "bullish", "color": "green", "event": {}},
            "smc_15m_latest_breakout": {"status": "no_valid_breakout", "timeframe": "15m", "event": None},
            "regime_analysis": {"status": "ok", "timeframes": {
                "1h": {"status": "ok", "direction": "bullish", "stage": "middle",
                       "stage_fa": "میانهٔ روند", "trend_score": 42.5, "adx14": 22.0},
                "4h": {"status": "ok", "direction": "bullish", "stage": "early",
                       "stage_fa": "ابتدای روند", "trend_score": 55.0, "adx14": 28.0},
            }},
            "timeframes": {
                "1h": {"direction": "bearish", "trend_stage": "late",
                       "trend_score": -35, "dmi_adx14": {"adx": 27.0}},
                "4h": {"direction": "bearish", "trend_stage": "developing",
                       "trend_score": -45, "dmi_adx14": {"adx": 33.0}},
            },
        }}
        gate = {"active": True, "direction": "bullish", "stage": "middle",
                "stage_fa": "میانه روند", "rejection_reasons": []}
        with patch.object(runner.TrendIntelligenceEngine, "_btc_gate", return_value=gate):
            summary = _btc_summary(context)
        self.assertEqual(summary["direction"], "bullish")
        self.assertEqual(summary["hourly_context"]["1h_direction"], "bullish")
        self.assertEqual(summary["hourly_context"]["4h_direction"], "bullish")
        self.assertEqual(summary["hourly_context"]["1h_trend_score"], 42.5)
        self.assertEqual(summary["hourly_context"]["1h_adx14"], 22.0)
        self.assertEqual(summary["smc_30m_status"], "ok")
        self.assertEqual(summary["smc_30m_color"], "green")
        self.assertEqual(summary["smc_15m_status"], "no_valid_breakout")
        self.assertEqual(summary["smc_15m_confirmation_status"], "no_valid_breakout")


    def test_neutral_to_bullish_middle_reports_current_stage_not_start_stage(self):
        now = datetime(2026, 12, 21, 12, 0, tzinfo=timezone.utc)
        state = {
            "btc_lifecycle_1h_direction": "neutral",
            "btc_lifecycle_1h_stage_key": None,
        }
        context = {"btc": {"regime_analysis": {"timeframes": {"1h": {
            "status": "ok", "direction": "bullish", "stage": "middle",
        }}}}}
        with patch.object(runner, "utc_now", return_value=now), patch.object(
            runner, "send_telegram", return_value=True
        ) as send:
            self.assertTrue(_publish_btc_lifecycle_transition(
                context, state, "token", "owner/repo"
            ))
        report = send.call_args.args[0]
        self.assertIn("مرحله فعلی روند جدید: ادامه", report)
        self.assertNotIn("مرحله آغازین جهت جدید", report)
        self.assertNotIn("پنج ساعت", report)
        self.assertEqual(state["btc_lifecycle_1h_stage_key"], "bullish:middle")
        self.assertNotIn("btc_direction_signal_window", state)

    def test_engine2_signal_status_writer_skips_clock_and_price_only_changes(self):
        old_signature = runner._LAST_ENGINE2_SIGNAL_STATUS_SIGNATURE
        old_published_at = runner._LAST_ENGINE2_SIGNAL_STATUS_PUBLISHED_AT
        try:
            runner._LAST_ENGINE2_SIGNAL_STATUS_SIGNATURE = None
            runner._LAST_ENGINE2_SIGNAL_STATUS_PUBLISHED_AT = 0.0
            status = {
                "checked_at": "t1", "candidate_count": 1,
                "source_engine2_generated_at": "engine2-1",
                "plans": [{
                    "candidate_id": "candidate-1", "hourly_fatigue_guard": {"status": "healthy", "blocked": False}, "symbol": "PF_TESTUSD",
                    "direction": "bullish", "status": "waiting_confirmation",
                    "live_price": 100.0,
                    "condition_status": {"btc_direction_matches": True},
                }],
            }
            with patch.object(runner, "save_json") as save:
                self.assertTrue(runner._save_engine2_signal_status_if_due(
                    status, "token", "owner/repo", "status"
                ))
                clock_and_price_only = json.loads(json.dumps(status))
                clock_and_price_only["checked_at"] = "t2"
                clock_and_price_only["plans"][0]["live_price"] = 101.0
                self.assertFalse(runner._save_engine2_signal_status_if_due(
                    clock_and_price_only, "token", "owner/repo", "status"
                ))
                actionable_change = json.loads(json.dumps(clock_and_price_only))
                actionable_change["plans"][0]["status"] = "setup_ready"
                self.assertTrue(runner._save_engine2_signal_status_if_due(
                    actionable_change, "token", "owner/repo", "status"
                ))
                runner._LAST_ENGINE2_SIGNAL_STATUS_PUBLISHED_AT = 0.0
                self.assertTrue(runner._save_engine2_signal_status_if_due(
                    actionable_change, "token", "owner/repo", "status"
                ))
                self.assertEqual(save.call_count, 3)
        finally:
            runner._LAST_ENGINE2_SIGNAL_STATUS_SIGNATURE = old_signature
            runner._LAST_ENGINE2_SIGNAL_STATUS_PUBLISHED_AT = old_published_at

    def test_engine2_signal_state_writer_skips_updated_at_only_changes(self):
        previous = {
            "schema_version": "nexus.engine3.state.v1",
            "updated_at": "t1", "resolved_candidates": {},
            "candidate_windows": {},
        }
        changed_clock = dict(previous, updated_at="t2")
        with patch.object(runner, "save_json") as save:
            self.assertFalse(runner._save_engine2_signal_state_if_changed(
                changed_clock, previous, "token", "owner/repo", "state"
            ))
            changed_state = dict(changed_clock, candidate_windows={"candidate-1": {"symbol": "PF_TESTUSD"}})
            self.assertTrue(runner._save_engine2_signal_state_if_changed(
                changed_state, previous, "token", "owner/repo", "state"
            ))
            save.assert_called_once()

    def test_candidate_level_window_allows_early_departure_but_not_overextension(self):
        candidate = {
            "direction": "bullish",
            "swing_setup": {
                "price_box_atr_timeframe": "15m",
                "allowed_price_box_low": 100.0,
                "allowed_price_box_high": 102.0,
                "atr": 1.0,
                "level_position": {
                    "state": "inside_box_directional_start",
                    "moving_toward_signal": True,
                },
            },
        }
        self.assertTrue(_candidate_swing_box_status(candidate, 101.5))
        self.assertFalse(_candidate_swing_box_status(candidate, 102.8))
        self.assertFalse(_candidate_swing_box_status(candidate, 99.9))

    def test_candidate_favorable_departure_without_directional_evidence_is_rejected(self):
        candidate = {
            "direction": "bullish",
            "swing_setup": {
                "price_box_atr_timeframe": "15m",
                "allowed_price_box_low": 100.0,
                "allowed_price_box_high": 102.0,
                "atr": 1.0,
                "level_position": {"state": "inside_box_range", "moving_toward_signal": False},
            },
        }
        self.assertFalse(_candidate_swing_box_status(candidate, 102.2))

    @patch("nexus.independent_runner.utc_now", return_value=datetime(2026, 12, 16, 12, 5, tzinfo=timezone.utc))
    def test_final_signal_time_is_rendered_in_tehran_with_elapsed_age(self, now):
        local_time, age = _signal_time_details("2026-12-16T12:00:00+00:00")
        self.assertEqual(local_time, "2026-12-16 15:30:00")
        self.assertIn("5 دقیقه و 0 ثانیه", age)
        self.assertIn("تازه", age)

    @patch("nexus.independent_runner.utc_now", return_value=datetime(2026, 12, 16, 12, 31, tzinfo=timezone.utc))
    def test_final_signal_older_than_thirty_minutes_is_explicitly_flagged(self, now):
        local_time, age = _signal_time_details("2026-12-16T12:00:00+00:00")
        self.assertEqual(local_time, "2026-12-16 15:30:00")
        self.assertIn("⚠️", age)
        self.assertIn("سیگنال قدیمی است", age)

    def test_engine2_signal_refresh_interval_matches_ten_candidate_cycle(self):
        self.assertEqual(INTERVALS["engine2"], 30)

    def test_candidate_rows_use_source_key_and_allow_duplicate_symbols(self):
        first = {"symbol": "PF_DUPUSD", "source_key": "daily_basket", "direction": "bullish"}
        second = {"symbol": "PF_DUPUSD", "source_key": "weekly_basket", "direction": "bullish"}
        self.assertNotEqual(_candidate_key(first), _candidate_key(second))

    def test_pending_signal_delivery_requires_exact_current_engine2_candidate(self):
        current = [{
            "symbol": "PF_TESTUSD", "direction": "bullish",
            "candidate_id": "current-box-id",
        }]
        event = {
            "symbol": "PF_TESTUSD", "direction": "bullish",
            "candidate_id": "current-box-id",
        }
        self.assertTrue(_pending_event_is_current_candidate(event, current))
        self.assertFalse(_pending_event_is_current_candidate(
            {**event, "candidate_id": "old-box-id"}, current
        ))
        self.assertFalse(_pending_event_is_current_candidate(
            {**event, "direction": "bearish"}, current
        ))
        self.assertFalse(_pending_event_is_current_candidate(
            {**event, "symbol": "PF_OTHERUSD"}, current
        ))
        self.assertFalse(_pending_event_is_current_candidate(
            {**event, "candidate_id": ""}, current
        ))

    def test_only_final_signal_resolution_blocks_same_symbol_and_direction(self):
        self.assertTrue(_is_final_signal_resolution({
            "symbol": "PF_TESTUSD", "direction": "bullish", "reason": "signal_issued",
        }))
        self.assertTrue(_is_final_signal_resolution({
            "symbol": "PF_TESTUSD", "direction": "bullish", "reason": "signal_already_archived",
        }))
        for reason in (
            "engine2_signal_invalidated", "five_hour_engine2_signal_entry_window_expired",
            "btc_final_direction_mismatch", "insufficient_data", "no_setup",
        ):
            self.assertFalse(_is_final_signal_resolution({
                "symbol": "PF_TESTUSD", "direction": "bullish", "reason": reason,
            }), reason)

    def test_engine2_fetches_missing_engine1_fields_from_kraken_futures(self):
        complete = {
            "data_status": "ok", "last_price": 100.0,
            "timeframes": {"1h": {"status": "ok"}, "4h": {"status": "ok"}},
            "daily_trend": {"status": "ok", "direction": "bullish"},
            "derivatives": {"quote_volume_24h": 1000000.0},
        }
        context = {
            "btc": copy.deepcopy(complete),
            "assets": {"PF_TESTUSD": {"data_status": "candle_fetch_failed_or_empty"}},
        }
        supplemental = {
            "data_status": "ok", "last_price": 12.5, "last_price_source": "last",
            "last_closed_price": 12.4, "last_closed_candle_ms": 123,
            "closed_1h_candles": 100, "closed_4h_candles": 60,
            "timeframes": {"1h": {"status": "ok", "direction": "bullish"},
                           "4h": {"status": "ok", "direction": "bullish"}},
            "daily_trend": {"status": "ok", "direction": "bullish", "adx14": 30.0},
            "derivatives": {"quote_volume_24h": 5000000.0},
        }
        with patch("nexus.independent_runner.KrakenPublicClient") as client_class, \
             patch("nexus.independent_runner._closed_candles", return_value=[]), \
             patch("nexus.independent_runner._snapshot", return_value=supplemental):
            client = client_class.return_value
            client.get_perpetual_tickers.return_value = [
                {"symbol": "PF_XBTUSD"}, {"symbol": "PF_TESTUSD"}
            ]
            client.get_many_1h.return_value = ({}, [])
            client.get_many_4h.return_value = ({}, [])
            client.get_many_1d.return_value = ({}, [])
            metadata = supplement_missing_engine1_futures_data(context)
        self.assertEqual(metadata["attempted"], 1)
        self.assertEqual(metadata["updated"], 1)
        self.assertEqual(context["assets"]["PF_TESTUSD"]["timeframes"]["1h"]["direction"], "bullish")
        self.assertEqual(context["assets"]["PF_TESTUSD"]["daily_trend"]["adx14"], 30.0)
        self.assertEqual(context["assets"]["PF_TESTUSD"]["derivatives"]["quote_volume_24h"], 5000000.0)
        self.assertEqual(context["futures_fallback"]["source"], "Kraken Futures")

    def test_engine2_does_not_make_futures_fallback_requests_when_engine1_is_complete(self):
        complete = {
            "data_status": "ok", "last_price": 100.0,
            "timeframes": {"1h": {"status": "ok"}, "4h": {"status": "ok"}},
            "daily_trend": {"status": "ok", "direction": "bearish"},
            "derivatives": {"quote_volume_24h": 1000000.0},
        }
        context = {"btc": copy.deepcopy(complete), "assets": {"PF_TESTUSD": copy.deepcopy(complete)}}
        with patch("nexus.independent_runner.KrakenPublicClient") as client_class:
            metadata = supplement_missing_engine1_futures_data(context)
        client_class.assert_not_called()
        self.assertEqual(metadata["attempted"], 0)
        self.assertEqual(metadata["updated"], 0)

    @patch("nexus.independent_runner.requests.post")
    def test_engine2_signal_can_dispatch_engine2_to_refill_invalidated_candidates(self, post):
        response = post.return_value
        response.status_code = 204
        self.assertTrue(_dispatch_engine2_refill("token", "owner/repo"))
        post.assert_called_once()
        args, kwargs = post.call_args
        self.assertEqual(args[0], "https://api.github.com/repos/owner/repo/actions/workflows/nexus-engine2.yml/dispatches")
        self.assertEqual(kwargs["json"], {"ref": "main"})
        self.assertEqual(kwargs["timeout"], 30)

    @patch("nexus.independent_runner.requests.post")
    @patch("nexus.independent_runner.requests.get")
    def test_engine1_does_not_queue_another_long_lived_engine2_monitor(self, get, post):
        get.return_value.json.return_value = {
            "workflow_runs": [{
                "head_branch": "main", "status": "in_progress",
                "run_started_at": "2026-12-24T17:00:00+00:00",
            }]
        }
        self.assertTrue(_dispatch_engine2_refill(
            "token", "owner/repo", source_generated_at="2026-12-24T18:00:00+00:00"
        ))
        get.assert_called_once()
        post.assert_not_called()

    @patch("nexus.independent_runner.requests.post")
    def test_engine1_package_dispatches_engine2_with_force_reselect_only_when_requested(self, post):
        post.return_value.status_code = 204
        self.assertTrue(_dispatch_engine2_refill("token", "owner/repo", force_reselect=True))
        self.assertEqual(
            post.call_args.kwargs["json"],
            {"ref": "main", "inputs": {"force_reselect": "true"}},
        )

    def test_engine2_signal_receives_at_most_the_final_ten_engine2_candidates(self):
        self.assertEqual(MAX_ACTIVE_CANDIDATES, 10)

    def test_engine2_snapshot_freshness_matches_fifteen_minute_agreement(self):
        self.assertEqual(MAX_ENGINE1_AGE_SECONDS, 15 * 60)
        self.assertEqual(INTERVALS["engine1"], 10 * 60)

    def test_engine1_snapshot_freshness_allows_small_clock_skew_only(self):
        now = datetime.now(timezone.utc)
        self.assertTrue(engine1_snapshot_is_fresh(
            {"generated_at": (now - timedelta(minutes=14)).isoformat()}, now
        ))
        self.assertTrue(engine1_snapshot_is_fresh(
            {"generated_at": (now + timedelta(minutes=1)).isoformat()}, now
        ))
        self.assertFalse(engine1_snapshot_is_fresh(
            {"generated_at": (now + timedelta(minutes=6)).isoformat()}, now
        ))
        self.assertFalse(engine1_snapshot_is_fresh(
            {"generated_at": (now - timedelta(minutes=31)).isoformat()}, now
        ))
        self.assertFalse(engine1_snapshot_is_fresh({}, now))

    def test_engine2_handoff_requires_fresh_engine2_and_engine1_snapshots(self):
        now = datetime.now(timezone.utc)
        current = now.isoformat()
        fresh = {
            "generated_at": current,
            "source_engine1_generated_at": current,
            "source_engine1_fresh": True,
        }
        self.assertTrue(engine2_handoff_is_fresh(fresh, now))
        self.assertFalse(engine2_handoff_is_fresh({**fresh, "source_engine1_fresh": False}, now))
        self.assertTrue(engine2_handoff_is_fresh({**fresh, "generated_at": (now - timedelta(minutes=14)).isoformat()}, now))
        self.assertFalse(engine2_handoff_is_fresh({**fresh, "generated_at": (now - timedelta(minutes=16)).isoformat()}, now))
        self.assertTrue(engine2_handoff_is_fresh({
            **fresh,
            "generated_at": (now + timedelta(minutes=1)).isoformat(),
            "source_engine1_generated_at": (now + timedelta(minutes=1)).isoformat(),
        }, now))
        self.assertFalse(engine2_handoff_is_fresh({
            **fresh,
            "generated_at": (now + timedelta(minutes=6)).isoformat(),
        }, now))
        self.assertFalse(engine2_handoff_is_fresh({"generated_at": current}, now))

    @patch("nexus.independent_runner.send_telegram", return_value=True)
    @patch("nexus.independent_runner.save_json")
    @patch("nexus.independent_runner.TrendIntelligenceEngine")
    @patch("nexus.independent_runner.supplement_missing_engine1_futures_data", return_value={})
    @patch("nexus.independent_runner.engine1_snapshot_is_fresh", return_value=True)
    def test_engine2_drops_incumbent_outside_daily_top_ten(
        self, fresh_check, supplement, engine_class, save, send
    ):
        now = datetime.now(timezone.utc)
        old_candidate = {
            "candidate_id": "incumbent-1", "source_key": "PF_KEEPUSD",
            "symbol": "PF_KEEPUSD", "direction": "bullish", "score": 70.0,
            "swing_setup": {
                "pivot_timeframe": "1h", "price_box_atr_timeframe": "15m",
                "allowed_price_box_low": 99.0, "allowed_price_box_high": 101.0,
            },
            "components": {"multi_timeframe_adx_er_smoothness": 80.0},
        }
        context = {
            "generated_at": now.isoformat(),
            "btc": {"daily_trend": {
                "status": "ok", "direction": "bullish", "trend_stage": "late_or_extended",
                "last_closed_candle_time": int(now.timestamp() * 1000) - 24 * 3600 * 1000,
                "late_or_extended": True, "range_like": False,
            }},
            "assets": {"PF_KEEPUSD": {
                "data_status": "ok", "last_price": 100.0,
                "timeframes": {
                    "1h": {"status": "ok", "direction": "bullish"},
                    "4h": {"status": "ok", "direction": "bullish"},
                    "technical_rating": {"ratings": {}},
                },
            }},
        }
        raw_result = {
            "btc_gate": {"active": True, "direction": "bullish", "stage": "late_or_extended",
                         "rejection_reasons": []},
            "selected_top_10": [], "all_asset_evaluations": [],
            "eligible_count": 0, "universe_count": 1,
        }
        engine_class._btc_gate.return_value = raw_result["btc_gate"]
        engine_class.return_value.run.return_value = raw_result
        previous = {
            "btc_hourly_direction": "bullish",
            "btc_gate": {"active": True, "direction": "bullish"},
            "active_candidates": [old_candidate], "resolved_blocks": {},
        }
        with patch("nexus.independent_runner.load_json", side_effect=[
            (context, "engine1-sha"), (previous, "engine2-sha"),
            ({"resolved_candidates": {}, "candidate_windows": {}}, "engine2_signal-state-sha"),
        ]), \
             patch("nexus.independent_runner._btc_final_signal_gate",
                   return_value={"allowed": True, "btc_direction": "bullish"}), \
             patch("nexus.independent_runner.KrakenPublicClient"), \
             patch("nexus.independent_runner._rsi_signal_pair", return_value=(60.0, 50.0)), \
             patch("nexus.independent_runner.evaluate_hourly_fatigue",
                   return_value={"status": "healthy", "blocked": False, "score": 0}):
            run_engine2_cycle("token", "owner/repo")
        documents = [call.args[1] for call in save.call_args_list
                     if call.args[0] == "data/engine2_candidates.json"]
        self.assertTrue(documents)
        self.assertEqual(documents[-1]["selected_count"], 0)
        self.assertEqual(documents[-1]["selected_top_10"], [])
        self.assertEqual(documents[-1]["btc_hourly_direction"], "bullish")
        send.assert_not_called()

    @patch("nexus.independent_runner.send_telegram", return_value=True)
    @patch("nexus.independent_runner.save_json")
    @patch("nexus.independent_runner.TrendIntelligenceEngine")
    @patch("nexus.independent_runner.supplement_missing_engine1_futures_data", return_value={})
    @patch("nexus.independent_runner.engine1_snapshot_is_fresh", return_value=True)
    def test_engine2_drops_incumbent_when_current_asset_trends_are_not_aligned(
        self, fresh_check, supplement, engine_class, save, send
    ):
        now = datetime.now(timezone.utc)
        old_candidate = {
            "candidate_id": "incumbent-rank", "source_key": "PF_KEEPUSD",
            "symbol": "PF_KEEPUSD", "direction": "bullish", "score": 40.0,
            "swing_setup": {
                "pivot_timeframe": "1h", "price_box_atr_timeframe": "15m",
                "allowed_price_box_low": 99.0, "allowed_price_box_high": 101.0,
            },
            "components": {"multi_timeframe_adx_er_smoothness": 30.0},
        }
        context = {
            "generated_at": now.isoformat(),
            "btc": {"daily_trend": {
                "status": "ok", "direction": "bullish", "trend_stage": "persistent",
                "last_closed_candle_time": int(now.timestamp() * 1000) - 24 * 3600 * 1000,
                "late_or_extended": False, "range_like": False,
            }},
            "assets": {"PF_KEEPUSD": {"data_status": "ok", "last_price": 100.0, "timeframes": {
                "1h": {"status": "ok", "direction": "bearish"},
                "4h": {"status": "ok", "direction": "neutral"},
            }}},
        }
        evaluation = {
            "source_key": "PF_KEEPUSD", "symbol": "PF_KEEPUSD", "direction": "bullish",
            "eligible": False, "score": 95.0,
            "rejection_reasons": ["no_valid_15m_or_30m_swing_at_directional_support_resistance"],
            "components": {"multi_timeframe_adx_er_smoothness": 90.0},
            "daily": {"adx14": 35.0}, "hourly": {"direction": "bullish"},
        }
        raw_result = {
            "btc_gate": {"active": True, "direction": "bullish", "stage": "persistent",
                         "rejection_reasons": []},
            "selected_top_10": [], "all_asset_evaluations": [evaluation],
            "eligible_count": 0, "universe_count": 1,
        }
        engine_class._btc_gate.return_value = raw_result["btc_gate"]
        engine_class.return_value.run.return_value = raw_result
        previous = {"btc_hourly_direction": "bullish", "active_candidates": [old_candidate],
                    "resolved_blocks": {}}
        with patch("nexus.independent_runner.load_json", side_effect=[
            (context, "engine1-sha"), (previous, "engine2-sha"),
            ({"resolved_candidates": {}, "candidate_windows": {}}, "engine2_signal-state-sha"),
        ]):
            run_engine2_cycle("token", "owner/repo")
        documents = [call.args[1] for call in save.call_args_list
                     if call.args[0] == "data/engine2_candidates.json"]
        self.assertTrue(documents)
        self.assertEqual(documents[-1]["selected_count"], 0)
        self.assertEqual(documents[-1]["active_candidates"], [])
        self.assertEqual(documents[-1]["newly_selected_count"], 0)

    @patch("nexus.independent_runner.send_telegram", return_value=True)
    @patch("nexus.independent_runner.save_json")
    @patch("nexus.independent_runner.TrendIntelligenceEngine")
    @patch("nexus.independent_runner.supplement_missing_engine1_futures_data", return_value={})
    @patch("nexus.independent_runner.engine1_snapshot_is_fresh", return_value=True)
    def test_engine2_does_not_readmit_same_zone_after_price_exits_fixed_swing_box(
        self, fresh_check, supplement, engine_class, save, send
    ):
        now = datetime.now(timezone.utc)
        original_box = {
            "qualified": True, "timeframe": "15m", "location": "15m_support",
            "pivot_timeframe": "engine2_signal", "price_box_atr_timeframe": "15m",
            "allowed_price_box_low": 99.0, "allowed_price_box_high": 101.0,
            "supply_demand_zone_low": 99.5, "supply_demand_zone_high": 100.5,
                "atr": 1.0, "level_position": {"state": "overextended", "moving_toward_signal": False},
        }
        old_candidate = {
            "candidate_id": "box-exit-1", "source_key": "PF_EXITUSD",
            "symbol": "PF_EXITUSD", "direction": "bullish",
            "swing_setup": dict(original_box),
        }
        context = {
            "generated_at": now.isoformat(),
            "btc": {"daily_trend": {
                "status": "ok", "direction": "bullish", "trend_stage": "persistent",
                "last_closed_candle_time": int(now.timestamp() * 1000) - 24 * 3600 * 1000,
                "late_or_extended": False, "range_like": False,
            }},
            "assets": {"PF_EXITUSD": _level_asset_fixture(now, 102.0)},
        }
        eligible_again = {
            "source_key": "PF_EXITUSD", "symbol": "PF_EXITUSD", "direction": "bullish",
            "eligible": True, "score": 90.0, "swing_setup": dict(original_box),
        }
        raw_result = {
            "btc_gate": {"active": True, "direction": "bullish", "stage": "persistent",
                         "rejection_reasons": []},
            "selected_top_10": [eligible_again],
            "all_asset_evaluations": [eligible_again],
            "eligible_count": 1, "universe_count": 1,
        }
        engine_class._btc_gate.return_value = raw_result["btc_gate"]
        engine_class.return_value.run.return_value = raw_result
        previous = {"btc_hourly_direction": "bullish", "active_candidates": [old_candidate],
                    "resolved_blocks": {}}
        with patch("nexus.independent_runner.load_json", side_effect=[
            (context, "engine1-sha"), (previous, "engine2-sha"),
            ({"resolved_candidates": {}, "candidate_windows": {}}, "engine2_signal-state-sha"),
        ]):
            run_engine2_cycle("token", "owner/repo")
        documents = [call.args[1] for call in save.call_args_list
                     if call.args[0] == "data/engine2_candidates.json"]
        self.assertTrue(documents)
        self.assertEqual(documents[-1]["selected_count"], 0)
        self.assertEqual(documents[-1]["resolved_blocks"], {})

    @patch("nexus.independent_runner.send_telegram", return_value=True)
    @patch("nexus.independent_runner.save_json")
    @patch("nexus.independent_runner.TrendIntelligenceEngine")
    @patch("nexus.independent_runner.supplement_missing_engine1_futures_data", return_value={})
    @patch("nexus.independent_runner.engine1_snapshot_is_fresh", return_value=True)
    def test_engine2_reselects_after_a_new_sqzmom_event_despite_old_engine2_signal_resolution(
        self, fresh_check, supplement, engine_class, save, send
    ):
        now = datetime.now(timezone.utc)
        old_box = {
            "qualified": True, "timeframe": "1h", "location": "1h_support",
            "pivot_timeframe": "1h", "price_box_atr_timeframe": "1h",
            "zone_low": 99.0, "zone_high": 101.0, "atr": 1.0,
            "allowed_price_box_low": 99.0, "allowed_price_box_high": 101.0,
            "supply_demand_zone_low": 99.5, "supply_demand_zone_high": 100.5,
            "current_price": 100.0,
            "level_position": {"eligible": True, "state": "inside_box_range"},
        }
        candidate = {
            "candidate_id": "exit-from-engine2_signal", "source_key": "PF_EXITUSD",
            "symbol": "PF_EXITUSD", "direction": "bullish", "score": 80.0,
            "eligible": True, "swing_setup": dict(old_box),
            "asset_1h_rsi": {"status": "ok", "allowed": True, "value": 65.0, "signal": 50.0},
            "asset_1h_fatigue_guard": {"status": "healthy", "blocked": False},
            "asset_1h_fatigue_allowed": True,
            "asset_1h_rsi": {"status": "ok", "allowed": True, "value": 65.0, "signal": 50.0},
            "asset_1h_fatigue_guard": {"status": "healthy", "blocked": False},
            "asset_1h_fatigue_allowed": True,
            "asset_gate": {"daily_trend_healthy": True, "rsi_1h": True, "fatigue_1h": True},
            "discovery_setup": {"timeframe": "1h", "continuation_structure": {
                "qualified": True, "timeframe": "1h", "direction": "bullish",
            }, "zone": {
                "qualified": True, "timeframe": "1h", "location": "1h_support",
                "zone_low": 99.0, "zone_high": 101.0, "atr": 1.0, "price": 100.0,
                "level_position": {"eligible": True, "state": "inside_box_range"},
            }, "trigger_15m": {"qualified": True, "direction": "bullish", "event_id": "sqzmom15:new-event"}},
        }
        context = {
            "generated_at": now.isoformat(),
            "btc": {"daily_trend": {
                "status": "ok", "direction": "bullish", "trend_stage": "persistent",
                "last_closed_candle_time": int(now.timestamp() * 1000) - 24 * 3600 * 1000,
                "late_or_extended": False, "range_like": False,
            }},
            "assets": {"PF_EXITUSD": _level_asset_fixture(now, 100.0)},
        }
        raw_result = {
            "btc_gate": {"active": True, "direction": "bullish", "stage": "persistent",
                         "rejection_reasons": []},
            "selected_top_10": [candidate],
            "all_asset_evaluations": [{
                key: value for key, value in candidate.items() if key != "candidate_id"
            } | {"eligible": True}],
            "eligible_count": 1, "universe_count": 1,
        }
        engine_class._btc_gate.return_value = raw_result["btc_gate"]
        engine_class.return_value.run.return_value = raw_result
        previous_candidate = dict(candidate)
        previous_candidate["discovery_setup"] = {"timeframe": "1h", "zone": {
            "qualified": True, "timeframe": "1h", "location": "1h_support",
            "zone_low": 99.0, "zone_high": 101.0, "atr": 1.0, "price": 100.0,
            "level_position": {"eligible": True, "state": "inside_box_range"},
        }, "trigger_15m": {"event_id": "sqzmom15:old-event"}}
        previous = {"btc_hourly_direction": "bullish", "active_candidates": [previous_candidate],
                    "resolved_blocks": {}}
        engine2_signal_state = {"resolved_candidates": {
            "exit-from-engine2_signal": {
                "symbol": "PF_EXITUSD", "direction": "bullish",
                "reason": "swing_box_exit",
                "resolved_at": (now - timedelta(minutes=2)).isoformat(),
                "swing_setup": dict(old_box),
            },
        }, "candidate_windows": {}}
        with patch("nexus.independent_runner.load_json", side_effect=[
            (context, "engine1-sha"), (previous, "engine2-sha"),
            (engine2_signal_state, "engine2_signal-state-sha"),
        ]):
            run_engine2_cycle("token", "owner/repo")
        documents = [call.args[1] for call in save.call_args_list
                     if call.args[0] == "data/engine2_candidates.json"]
        self.assertTrue(documents)
        self.assertEqual(documents[-1]["selected_count"], 1)
        self.assertEqual(documents[-1]["resolved_blocks"], {})

    @patch("nexus.independent_runner.send_telegram", return_value=True)
    @patch("nexus.independent_runner.save_json")
    @patch("nexus.independent_runner.TrendIntelligenceEngine")
    @patch("nexus.independent_runner.supplement_missing_engine1_futures_data", return_value={})
    @patch("nexus.independent_runner.engine1_snapshot_is_fresh", return_value=True)
    def test_engine2_allows_reentry_after_a_new_sqzmom_pivot_forms(
        self, fresh_check, supplement, engine_class, save, send
    ):
        now = datetime.now(timezone.utc)
        old_box = {
            "qualified": True, "timeframe": "1h", "location": "1h_support",
            "pivot_timeframe": "1h", "price_box_atr_timeframe": "1h",
            "zone_low": 99.0, "zone_high": 101.0, "atr": 1.0,
            "allowed_price_box_low": 99.0, "allowed_price_box_high": 101.0,
            "supply_demand_zone_low": 99.5, "supply_demand_zone_high": 100.5,
            "current_price": 100.0,
            "level_position": {"eligible": True, "state": "inside_box_range"},
            "pivot_price": 100.0, "pivot_age_bars": 7,
        }
        new_box = dict(old_box, pivot_age_bars=2)
        evaluation = {
            "source_key": "PF_EXITUSD", "symbol": "PF_EXITUSD", "direction": "bullish",
            "eligible": True, "score": 90.0, "swing_setup": new_box,
            "asset_1h_rsi": {"status": "ok", "allowed": True, "value": 65.0, "signal": 50.0},
            "asset_1h_fatigue_guard": {"status": "healthy", "blocked": False},
            "asset_1h_fatigue_allowed": True,
            "asset_1h_rsi": {"status": "ok", "allowed": True, "value": 65.0, "signal": 50.0},
            "asset_1h_fatigue_guard": {"status": "healthy", "blocked": False},
            "asset_1h_fatigue_allowed": True,
            "asset_gate": {"daily_trend_healthy": True, "rsi_1h": True, "fatigue_1h": True},
            "discovery_setup": {"timeframe": "1h", "continuation_structure": {
                "qualified": True, "timeframe": "1h", "direction": "bullish",
            }, "zone": {
                "qualified": True, "timeframe": "1h", "location": "1h_support",
                "zone_low": 99.0, "zone_high": 101.0, "atr": 1.0, "price": 100.0,
                "level_position": {"eligible": True, "state": "inside_box_range"},
            }, "trigger_15m": {"qualified": True, "direction": "bullish", "event_id": "sqzmom15:new-pivot"}},
        }
        context = {
            "generated_at": now.isoformat(),
            "btc": {"daily_trend": {
                "status": "ok", "direction": "bullish", "trend_stage": "persistent",
                "last_closed_candle_time": int(now.timestamp() * 1000) - 24 * 3600 * 1000,
                "late_or_extended": False, "range_like": False,
            }},
            "assets": {"PF_EXITUSD": _level_asset_fixture(now, 100.0)},
        }
        raw_result = {
            "btc_gate": {"active": True, "direction": "bullish", "stage": "persistent",
                         "rejection_reasons": []},
            "selected_top_10": [evaluation], "all_asset_evaluations": [evaluation],
            "eligible_count": 1, "universe_count": 1,
        }
        engine_class._btc_gate.return_value = raw_result["btc_gate"]
        engine_class.return_value.run.return_value = raw_result
        previous = {
            "btc_hourly_direction": "bullish", "active_candidates": [],
            "resolved_blocks": {"PF_EXITUSD|bullish": {
                "candidate_id": "old-exited-id",
                "blocked_at": (now - timedelta(minutes=2)).isoformat(),
                "reason": "swing_box_exit", "swing_setup": old_box,
            }},
        }
        with patch("nexus.independent_runner.load_json", side_effect=[
            (context, "engine1-sha"), (previous, "engine2-sha"),
            ({"resolved_candidates": {}, "candidate_windows": {}}, "engine2_signal-state-sha"),
        ]):
            run_engine2_cycle("token", "owner/repo")
        documents = [call.args[1] for call in save.call_args_list
                     if call.args[0] == "data/engine2_candidates.json"]
        self.assertTrue(documents)
        self.assertEqual(documents[-1]["selected_count"], 1)
        self.assertEqual(documents[-1]["selected_top_10"][0]["swing_setup"]["pivot_age_bars"], 2)

    @patch("nexus.independent_runner.send_telegram", return_value=True)
    @patch("nexus.independent_runner.save_json")
    @patch("nexus.independent_runner.TrendIntelligenceEngine")
    @patch("nexus.independent_runner.supplement_missing_engine1_futures_data", return_value={})
    @patch("nexus.independent_runner.engine1_snapshot_is_fresh", return_value=True)
    def test_engine2_drops_incumbent_when_btc_hourly_direction_changes(
        self, fresh_check, supplement, engine_class, save, send
    ):
        now = datetime.now(timezone.utc)
        old_candidate = {
            "candidate_id": "incumbent-2", "source_key": "PF_OLDUSD",
            "symbol": "PF_OLDUSD", "direction": "bullish",
            "swing_setup": {
                "pivot_timeframe": "1h", "price_box_atr_timeframe": "15m",
                "allowed_price_box_low": 99.0, "allowed_price_box_high": 101.0,
            },
        }
        context = {
            "generated_at": now.isoformat(),
            "btc": {"daily_trend": {
                "status": "ok", "direction": "bullish", "trend_stage": "persistent",
                "last_closed_candle_time": int(now.timestamp() * 1000) - 24 * 3600 * 1000,
                "late_or_extended": False, "range_like": False,
            }, "regime_analysis": {"status": "ok", "timeframes": {"1h": {
                "status": "ok", "direction": "bearish", "stage": "middle",
                "last_closed_candle_time": int(now.timestamp() * 1000) - 60 * 60 * 1000,
            }}}},
            "assets": {"PF_OLDUSD": {"last_price": 100.0, "timeframes": {
                "1h": {"direction": "bullish"}, "4h": {"direction": "bullish"},
            }}},
        }
        raw_result = {
            "btc_gate": {"active": True, "direction": "bearish", "stage": "persistent",
                         "rejection_reasons": []},
            "selected_top_10": [], "all_asset_evaluations": [],
            "eligible_count": 0, "universe_count": 1,
        }
        engine_class._btc_gate.return_value = raw_result["btc_gate"]
        engine_class.return_value.run.return_value = raw_result
        previous = {"btc_hourly_direction": "bullish", "active_candidates": [old_candidate],
                    "resolved_blocks": {}}
        with patch("nexus.independent_runner.load_json", side_effect=[
            (context, "engine1-sha"), (previous, "engine2-sha"),
            ({"resolved_candidates": {}, "candidate_windows": {}}, "engine2_signal-state-sha"),
        ]):
            run_engine2_cycle("token", "owner/repo")
        documents = [call.args[1] for call in save.call_args_list
                     if call.args[0] == "data/engine2_candidates.json"]
        self.assertTrue(documents)
        self.assertEqual(documents[-1]["selected_count"], 0)
        self.assertEqual(documents[-1]["active_candidates"], [])

    @patch("nexus.independent_runner.send_telegram", return_value=True)
    @patch("nexus.independent_runner.save_json")
    @patch("nexus.independent_runner.TrendIntelligenceEngine")
    @patch("nexus.independent_runner.supplement_missing_engine1_futures_data", return_value={})
    @patch("nexus.independent_runner.engine1_snapshot_is_fresh", return_value=True)
    def test_engine2_drops_triggered_candidate_when_it_falls_outside_latest_top10(
        self, fresh_check, supplement, engine_class, save, send
    ):
        now = datetime.now(timezone.utc)
        candidate = {
            "candidate_id": "triggered-outside-top10",
            "symbol": "PF_TRIGGERUSD", "direction": "bearish",
            "score": 55.0, "hourly": {"four_hour_direction": "bearish"},
            # The candidate is retained only while it remains in the current
            # Engine 2 handoff; its 15M trigger has its own one-hour confirmation window.
            "first_seen_at": (now - timedelta(hours=6)).isoformat(),
            "expires_at": now.timestamp() - 60 * 60,
        }
        pending = {
            "started_at": (now - timedelta(minutes=10)).isoformat(),
            "expires_at": now.timestamp() + 50 * 60,
            "direction": "bearish",
        }
        context = {
            "generated_at": now.isoformat(),
            "assets": {"PF_TRIGGERUSD": {
                "technical_rating": {"ratings": {}},
                "timeframes": {"4h": {"direction": "bearish"}},
            }},
            "btc": {},
        }
        raw_result = {
            "btc_gate": {"active": True, "direction": "bearish", "stage": "early"},
            "selected_top_10": [],
            "all_asset_evaluations": [],
            "eligible_count": 0, "universe_count": 1,
        }
        engine_class._btc_gate.return_value = raw_result["btc_gate"]
        engine_class.return_value.run.return_value = raw_result
        previous = {"active_candidates": [candidate], "resolved_blocks": {}}
        engine2_signal_state = {"resolved_candidates": {}, "candidate_windows": {
            candidate["candidate_id"]: {"first_seen_at": candidate["first_seen_at"],
                "expires_at": candidate["expires_at"], "pending_15m_trigger": pending}
        }}
        with patch("nexus.independent_runner.load_json", side_effect=[
            (context, "engine1-sha"), (previous, "engine2-sha"),
            (engine2_signal_state, "engine2_signal-state-sha"),
        ]):
            run_engine2_cycle("token", "owner/repo")
        documents = [call.args[1] for call in save.call_args_list
                     if call.args[0] == "data/engine2_candidates.json"]
        self.assertTrue(documents)
        self.assertEqual(documents[-1]["selected_count"], 0)
        self.assertEqual(documents[-1]["selected_top_10"], [])
        self.assertEqual(documents[-1]["active_candidates"], [])

    def plan(self, **updates):
        value = {
            "status": "waiting_confirmation",
            "15m_trigger": {"confirmed": True},
            "5m_alignment": {"confirmed": True},
            "1m_macd_alignment": {"confirmed": True},
            "entry_setup_confirmed": True,
            "legacy_setup_ready": True,
            "entry_zone": {"low": 99.5, "high": 100.5},
        }
        value.update(updates)
        return value

    def test_signal_requires_5m_trigger_and_live_market_price(self):
        self.assertTrue(live_entry_confirmed(self.plan(), 100.0))
        self.assertFalse(live_entry_confirmed(self.plan(), None))
        self.assertTrue(live_entry_confirmed(self.plan(), 101.0))

    def test_5m_is_the_only_macd_timeframe_gate(self):
        plan = self.plan()
        plan["15m_trigger"] = {"confirmed": False}
        self.assertTrue(live_entry_confirmed(plan, 100.0), "15m is informational")
        plan = self.plan()
        plan["5m_alignment"] = {"confirmed": False}
        self.assertFalse(live_entry_confirmed(plan, 100.0), "5m is mandatory")
        plan = self.plan()
        plan["1m_macd_alignment"] = {"confirmed": False}
        self.assertTrue(live_entry_confirmed(plan, 100.0), "1m is informational")

    def test_live_price_stop_target_reward_risk_and_btc_are_not_additional_signal_gates(self):
        plan = self.plan(
            stop_loss=None, targets={}, side="short",
            signal_gate_status="waiting_for_final_btc_gate",
            btc_final_check={"allowed": False},
            entry_zone={"low": 500.0, "high": 501.0},
        )
        self.assertTrue(live_entry_confirmed(plan, 500.5))


    def test_btc_market_state_uses_hourly_direction_and_lifecycle_only(self):
        def context(direction, stage="middle", status="ok"):
            return {"btc": {"regime_analysis": {
                "status": status, "timeframes": {"1h": {
                    "status": status, "direction": direction, "stage": stage,
                    "last_closed_candle_time": int(datetime.now(timezone.utc).timestamp() * 1000) - 60 * 60 * 1000,
                }},
            }}}
        self.assertEqual(_btc_three_state(context("bullish")), "bullish")
        self.assertEqual(_btc_three_state(context("bearish")), "bearish")
        self.assertEqual(_btc_three_state(context("neutral", "range")), "neutral")
        # Stage/gate closure must not overwrite the actual 1H direction.
        self.assertEqual(_btc_three_state(context("bullish", "range")), "bullish")
        self.assertEqual(_btc_three_state(context("bearish", "late")), "bearish")
        self.assertEqual(_btc_three_state(context("unknown")), "unknown")
        self.assertEqual(_btc_three_state(context("bullish", status="unavailable")), "unknown")

    def test_btc_transition_notice_only_triggers_on_regime_nature_change(self):
        # Legacy tuple/list keys may contain stage and gate fields; those must be ignored.
        self.assertFalse(_btc_regime_transition_changed(
            ["bullish", "bullish", "bullish", "early", "middle", True], "bullish"
        ))
        self.assertTrue(_btc_regime_transition_changed("bullish", "bearish"))
        self.assertTrue(_btc_regime_transition_changed("bearish", "range"))
        self.assertTrue(_btc_regime_transition_changed("range", "bullish"))
        self.assertTrue(_btc_regime_transition_changed("bullish", "neutral"))
        self.assertTrue(_btc_regime_transition_changed(None, "bearish"))
        self.assertFalse(_btc_regime_transition_changed("bullish", "unknown"))

    @patch("nexus.independent_runner._dispatch_engine2_refill", return_value=True)
    @patch("nexus.independent_runner.send_telegram", return_value=True)
    @patch("nexus.independent_runner.save_json")
    @patch("nexus.independent_runner.load_json", return_value=({"btc_lifecycle_1h_direction": "bullish", "btc_lifecycle_1h_stage_key": "bullish:early"}, "state-sha"))
    @patch("nexus.independent_runner._btc_summary", return_value={
        "direction_fa": "نزولی", "stage_fa": "ابتدای روند", "scan_allowed": True,
        "scan_reasons_fa": [],
    })
    @patch("nexus.independent_runner.MarketIntelligenceEngine")
    def test_engine1_keeps_hourly_lifecycle_silent_without_changing_scan_dispatch(
        self, engine_class, summary, load, save, send, dispatch
    ):
        engine_class.return_value.run.return_value = {
            "generated_at": "2026-12-16T00:00:00+00:00",
            "btc": {"regime_analysis": {"timeframes": {"1h": {
                "status": "ok", "direction": "bearish", "stage": "early",
            }}}},
        }
        run_engine1_cycle("token", "owner/repo")
        send.assert_not_called()
        self.assertEqual(send.call_count, 0)
        state_writes = [call.args[1] for call in save.call_args_list
                        if call.args[0].endswith("engine1_state.json")]
        self.assertEqual(state_writes[-1]["btc_lifecycle_1h_direction"], "bearish")
        self.assertEqual(state_writes[-1]["btc_lifecycle_1h_stage_key"], "bearish:early")
        self.assertEqual(state_writes[-1]["automatic_signal_reports_unchanged"], True)
        dispatch.assert_called_once_with("token", "owner/repo", force_reselect=False, source_generated_at="2026-12-16T00:00:00+00:00")

    @patch("nexus.independent_runner.requests.post")
    def test_automatic_telegram_alerts_include_all_scanner_buttons(self, post):
        post.return_value.status_code = 200
        post.return_value.json.return_value = {"ok": True, "result": {}}
        with patch.dict("os.environ", {
            "TELEGRAM_BOT_TOKEN": "test-token", "TELEGRAM_CHAT_ID": "123"
        }):
            self.assertTrue(send_telegram("BTC 1H direction changed"))
        payload = post.call_args.kwargs["json"]
        self.assertEqual(payload["reply_markup"], _telegram_inline_keyboard())
        self.assertEqual(
            [row[0]["callback_data"] for row in payload["reply_markup"]["inline_keyboard"]],
            ["current_assets", "market_report", "show_top10", "entry_points", "full_scan", "signal_archive", "clear_signal_archive", "market_window_status"],
        )
        post.reset_mock()
        with patch.dict("os.environ", {
            "TELEGRAM_BOT_TOKEN": "test-token", "TELEGRAM_CHAT_ID": "123"
        }):
            self.assertTrue(send_telegram("Signal report body", include_menu=False))
        self.assertNotIn("reply_markup", post.call_args.kwargs["json"])

    def test_signal_message_contains_btc_gold_and_asset_market_blocks(self):
        snapshot = {"data_status": "ok", "symbol": "PF_XBTUSD", "live_price_at_signal": 100.0,
                    "timeframes": {"1h": {"rsi14": 56.0}}, "daily_trend": {"direction": "bullish"},
                    "regime_analysis": {"status": "ok", "timeframes": {"1h": {
                        "status": "ok", "direction": "bullish", "stage": "middle",
                    }}}}
        event = {
            "symbol": "PF_TESTUSD", "direction": "bullish", "candidate_score": 81.5, "signal_at": "now",
            "live_price": 100.0, "entry_price": 99.0, "entry_zone": {"low": 98.8, "high": 99.2},
            "stop_loss": 97.0, "targets": {"tp1": 102.0}, "risk_pct_price": 2.0,
            "recommended_leverage": 10.0, "margin_loss_pct_at_recommended_leverage": 20.0,
            "trigger": "15m_macd_histogram_two_tip_slope", "entry_confluence_score": 4,
            "15m_trigger": {"slope_pattern": "two_bar_tip_slope_up"},
            "5m_alignment": {"slope_pattern": "two_bar_tip_slope_up"},
            "1m_macd_alignment": {"slope_pattern": "two_bar_tip_slope_up"},
            "entry_setup_confirmed": True,
            "hourly_fatigue_guard": {"status": "caution", "score": 42, "blocked": False,
                                     "reversal_confirmed": False, "evidence_group_count": 2},
            "volume_ratio_5m": 1.35, "volume_confirmation_floor": 0.75,
            "volume_ratio_15m": 1.60, "volume_participation_15m_confirmed": True,
            "risk_reward": {"tp1": 1.8}, "nearest_target_reward_risk": 1.8,
            "minimum_signal_reward_risk": 1.0,
            "planned_entry": 99.0, "planned_entry_zone": {"low": 98.8, "high": 99.2},
            "five_minute_trend_confirmed": True, "five_minute_volume_confirmed": True,
            "entry_confluence_checks": {"macd": True, "sqzmom": True},
            "macd_confirmation": "momentum_rising", "sqzmom_confirmation": "histogram_rising",
            "btc_final_check": {"allowed": True, "reason": "btc_15m_30m_smc_fatigue_and_rsi_confirmed",
                                "btc_direction": "bullish", "direction_source": "latest_aligned_BTC_15m_30m_SMC_breakouts",
                                "hourly_fatigue_guard": {"status": "healthy", "score": 12, "blocked": False,
                                      "reversal_confirmed": False, "evidence_group_count": 1},
                                "rsi_1h": {"status": "ok", "value": 60.0, "signal": 55.0, "allowed": True}},
            "technical_rating": {"5m": "BULLISH", "15m": "NEUTRAL", "30m": "BEARISH",
                                 "1h": "BULLISH", "4h": "BULLISH", "1d": "BEARISH"},
            "btc_market": snapshot,
            "gold_market": {**snapshot, "symbol": "PF_XAUTUSD"},
            "asset_market": {**snapshot, "symbol": "PF_TESTUSD"},
        }
        message = _signal_message(event)
        self.assertIn("🟢 PF_TESTUSD | خستگی ۱H: 42/100 (احتیاط/خارج از فهرست) | رشد روزانه: ناموجود | رشد ساعتی: ناموجود", message)
        self.assertNotIn("81.5/100", message)
        self.assertIn("امتیاز: 42/100", message)
        self.assertIn("🟢🟡🔴", message)
        self.assertIn("بیت‌کوین", message)
        self.assertIn("طلا / XAUT", message)
        self.assertNotIn("ارز سیگنال", message)
        self.assertIn("مجوز نهایی BTC (شکست SMC ۳۰دقیقه + خستگی جهت‌دار ۱H + RSI/سیگنال ۱H): تأیید شد", message)
        self.assertIn("خستگی ۱H ارز: هشدار خستگی | امتیاز: 42/100 | مسدودکننده: خیر | شواهد مستقل: 2", message)
        self.assertIn("خستگی ۱H بیت‌کوین: سالم و بدون خستگی مؤثر | امتیاز: 12/100 | مسدودکننده: خیر | شواهد مستقل: 1", message)
        self.assertIn("RSI: 60.0 | سیگنال: 55.0", message)
        self.assertIn("RSI(14) یک‌ساعته ارز PF_TESTUSD: 56.0", message)
        self.assertIn("RSI(14) یک‌ساعته بیت‌کوین: 56.0", message)
        self.assertNotIn("شیب دو نوک هیستوگرام MACD 15M:", message)
        self.assertIn("شیب دو نوک هیستوگرام MACD 5M: two_bar_tip_slope_up", message)
        self.assertIn("شیب دو نوک هیستوگرام MACD 1M: two_bar_tip_slope_up", message)
        self.assertNotIn("حجم تریگر 15M:", message)
        self.assertIn("نسبت سود به ریسک هدف‌ها: TP1 1.80R", message)
        self.assertIn("محدوده مرجع اولیه: 98.8 تا 99.2", message)
        self.assertIn("وضعیت تأیید ستاپ موتور دوم: تکمیل شده", message)
        self.assertNotIn("SQZMOM", message)
        self.assertIn("MACD", message)
        self.assertIn("RSI(14)", message)
        self.assertNotIn("ADX", message)
        self.assertNotIn("ATR", message)
        self.assertNotIn("محرک ورود:", message)

    def _run_btc_final_gate(self, profile=None, direction="bullish", stale_hours=1,
                            fatigue_result=None, smc_direction=None, smc_event=True,
                            rsi_aligned=True, smc_15m_direction=None):
        from unittest.mock import Mock
        client = Mock()
        now_ms = int(datetime.now(timezone.utc).timestamp() * 1000)
        aligned_direction = direction if rsi_aligned else ("bearish" if direction == "bullish" else "bullish")
        closed_1h = []
        previous_close = 100.0
        for i in range(90):
            close = 100.0 if i <= 84 else 100.0 + (i - 84) * (0.1 if aligned_direction == "bullish" else -0.1)
            closed_1h.append({
                "time": now_ms - int(stale_hours * 3600 * 1000) - (89-i) * 3600 * 1000,
                "open": previous_close, "close": close,
                "high": max(previous_close, close) + 0.1,
                "low": min(previous_close, close) - 0.1,
                "volume": 1000.0,
            })
            previous_close = close
        closed_30m = [
            {"time": now_ms - 30 * 60 * 1000 - (89-i) * 30 * 60 * 1000,
             "open": 100.0, "close": 100.0, "high": 101.0, "low": 99.0,
             "volume": 1000.0}
            for i in range(90)
        ]
        closed_15m = [
            {"time": now_ms - 15 * 60 * 1000 - (209-i) * 15 * 60 * 1000,
             "open": 100.0, "close": 100.0, "high": 101.0, "low": 99.0,
             "volume": 1000.0}
            for i in range(210)
        ]
        client.get_candles.side_effect = lambda symbol, timeframe, lookback_hours: (
            closed_30m if timeframe == "30m" else closed_15m if timeframe == "15m" else closed_1h
        )
        fatigue_result = fatigue_result or {
            "status": "healthy", "score": 0, "blocked": False,
            "evidence_group_count": 0,
        }
        live_direction = smc_direction or direction
        breakout = ({
            "direction": live_direction,
            "color": "green" if live_direction == "bullish" else "red",
            "event_id": "btc-live-breakout",
        } if smc_event else None)
        live_15m_direction = smc_15m_direction or live_direction
        breakout_15m = ({
            "direction": live_15m_direction,
            "color": "green" if live_15m_direction == "bullish" else "red",
            "event_id": "btc-live-15m-breakout",
        } if smc_event else None)
        if rsi_aligned:
            rsi_pair = (40.0, 50.0) if direction == "bullish" else (60.0, 50.0)
        else:
            rsi_pair = (60.0, 50.0) if direction == "bullish" else (40.0, 50.0)
        breakout_time_ms = int(datetime.now(timezone.utc).timestamp() * 1000) - 30 * 60 * 1000
        if breakout is not None:
            breakout["candle_time"] = breakout_time_ms
        with patch("nexus.independent_runner._closed_candles", side_effect=lambda raw, interval, now: raw):
            with patch("nexus.smc_breakout.latest_smc_breakout", side_effect=[breakout, breakout_15m]):
                with patch("nexus.independent_runner.evaluate_hourly_fatigue", return_value=fatigue_result):
                    with patch("nexus.independent_runner._rsi_signal_pair", return_value=rsi_pair):
                        return _btc_final_signal_gate(client, direction)

    def test_btc_final_gate_revalidates_live_30m_smc_and_1h_fatigue(self):
        result = self._run_btc_final_gate(direction="bullish", smc_direction="bullish")
        self.assertTrue(result["allowed"])
        self.assertEqual(result["btc_direction"], "bullish")
        self.assertEqual(result["direction_source"], "latest_aligned_BTC_15m_30m_SMC_breakouts")

    def test_btc_final_gate_rejects_opposite_latest_15m_smc_breakout(self):
        result = self._run_btc_final_gate(
            direction="bullish", smc_direction="bullish", smc_15m_direction="bearish"
        )
        self.assertFalse(result["allowed"])
        self.assertEqual(result["reason"], "btc_15m_smc_direction_mismatch")

    def test_btc_final_gate_rejects_new_opposite_30m_smc_breakout(self):
        result = self._run_btc_final_gate(direction="bullish", smc_direction="bearish")
        self.assertFalse(result["allowed"])
        self.assertEqual(result["reason"], "btc_30m_smc_direction_mismatch")
        self.assertEqual(result["btc_direction"], "bearish")

    def test_btc_final_gate_rejects_wrong_color_for_live_smc_direction(self):
        from unittest.mock import Mock
        client = Mock()
        now_ms = int(datetime.now(timezone.utc).timestamp() * 1000)
        closed_1h = [
            {"time": now_ms - (89-i) * 3600000, "open": 100.0, "close": 100.1,
             "high": 100.2, "low": 99.9, "volume": 1000.0}
            for i in range(90)
        ]
        closed_30m = [
            {"time": now_ms - (89-i) * 1800000, "open": 100.0, "close": 100.1,
             "high": 100.2, "low": 99.9, "volume": 1000.0}
            for i in range(90)
        ]
        client.get_candles.side_effect = lambda symbol, timeframe, lookback_hours: (
            closed_30m if timeframe == "30m" else closed_1h
        )
        breakout = {"direction": "bullish", "color": "red", "event_id": "wrong-color"}
        with patch("nexus.independent_runner._closed_candles", side_effect=lambda raw, interval, now: raw):
            with patch("nexus.smc_breakout.latest_smc_breakout", return_value=breakout):
                result = _btc_final_signal_gate(client, "bullish")
        self.assertFalse(result["allowed"])
        self.assertEqual(result["reason"], "btc_30m_smc_color_mismatch")

    def test_btc_final_gate_fails_closed_without_a_live_30m_smc_breakout(self):
        result = self._run_btc_final_gate(direction="bullish", smc_event=False)
        self.assertFalse(result["allowed"])
        self.assertEqual(result["reason"], "btc_30m_smc_breakout_unavailable")

    def test_btc_final_gate_uses_live_smc_direction_not_hourly_classifier(self):
        result = self._run_btc_final_gate(
            profile={"status": "ok", "direction": "bearish", "stage": "middle"},
            direction="bullish", smc_direction="bullish",
        )
        self.assertTrue(result["allowed"])
        self.assertEqual(result["btc_direction"], "bullish")

    def test_btc_final_gate_requires_rsi_below_or_above_50_at_breakout(self):
        for direction in ("bullish", "bearish"):
            allowed = self._run_btc_final_gate(direction=direction, rsi_aligned=True)
            blocked = self._run_btc_final_gate(direction=direction, rsi_aligned=False)
            self.assertTrue(allowed["allowed"], allowed)
            self.assertFalse(blocked["allowed"], blocked)
            self.assertEqual(blocked["reason"], "btc_hourly_rsi_not_on_required_side_of_50_at_breakout")

    def test_btc_final_gate_rejects_blocked_unknown_and_stale_1h_fatigue(self):
        blocked = self._run_btc_final_gate(fatigue_result={
            "status": "blocked", "score": 70, "blocked": True,
            "evidence_group_count": 3,
        })
        unknown = self._run_btc_final_gate(fatigue_result={
            "status": "unknown", "score": None, "blocked": False,
        })
        stale = self._run_btc_final_gate(stale_hours=72)
        self.assertFalse(blocked["allowed"])
        self.assertEqual(blocked["reason"], "btc_hourly_fatigue_blocked")
        self.assertFalse(unknown["allowed"])
        self.assertEqual(unknown["reason"], "btc_hourly_fatigue_data_unavailable")
        self.assertFalse(stale["allowed"])
        self.assertEqual(stale["reason"], "btc_hourly_fatigue_data_stale")


    def test_candidate_swing_box_departure_uses_box_center_atr(self):
        candidate = {
            "direction": "bullish",
            "swing_setup": {
                "price_box_atr_timeframe": "15m",
                "allowed_price_box_low": 99.0,
                "allowed_price_box_high": 101.0,
                "atr": 1.0,
                "level_position": {
                    "state": "initial_directional_move",
                    "moving_toward_signal": True,
                },
            },
        }
        self.assertTrue(runner._candidate_swing_box_status(candidate, 100.8))
        # 101.2 is only 0.2 ATR beyond the upper edge, but 1.2 ATR from
        # the box center, so it must be rejected by the agreed center rule.
        self.assertFalse(runner._candidate_swing_box_status(candidate, 101.2))

    @patch("nexus.independent_runner._load_ticker_prices", return_value={"PF_EXITUSD": 102.0})
    @patch("nexus.independent_runner.EntryTradePlanner")
    @patch("nexus.independent_runner.save_json")
    @patch("nexus.independent_runner.send_telegram", return_value=True)
    def test_engine2_signal_does_not_invalidate_candidate_only_for_leaving_15m_swing_box(
        self, send, save, planner_class, prices
    ):
        now = datetime.now(timezone.utc).isoformat()
        candidate = {
            "candidate_id": "exit-live-1", "symbol": "PF_EXITUSD",
            "direction": "bullish", "score": 80.0,
            "swing_setup": {
                "pivot_timeframe": "1h", "price_box_atr_timeframe": "15m",
                "allowed_price_box_low": 99.0, "allowed_price_box_high": 101.0,
                "supply_demand_zone_low": 99.5, "supply_demand_zone_high": 100.5,
            },
        }
        planner_class.return_value.run.return_value = {"plans": [{
            "symbol": "PF_EXITUSD", "direction": "bullish",
            "status": "waiting_confirmation", "signal_gate_status": "waiting_for_15m_trigger",
            "15m_trigger": {"confirmed": True, "checks": {}},
            "5m_alignment": {"confirmed": False, "checks": {}},
            "1m_macd_alignment": {"confirmed": False},
            "entry_setup_confirmed": False, "swing_setup": {"price_box_atr_timeframe": "15m", "allowed_price_box_low": 99.0, "allowed_price_box_high": 101.0, "atr": 1.0, "level_position": {"state": "overextended", "moving_toward_signal": False}}, "entry": 100.0, "stop_loss": 98.0,
            "targets": {"tp1": 105.0},
        }]}
        old_signature = runner._LAST_ENGINE2_SIGNAL_STATUS_SIGNATURE
        old_published = runner._LAST_ENGINE2_SIGNAL_STATUS_PUBLISHED_AT
        runner._LAST_ENGINE2_SIGNAL_STATUS_SIGNATURE = None
        runner._LAST_ENGINE2_SIGNAL_STATUS_PUBLISHED_AT = 0.0
        try:
            with patch("nexus.independent_runner.load_json", side_effect=[
                ({"generated_at": now, "source_engine1_generated_at": now,
                  "source_engine1_fresh": True, "selected_top_10": [candidate],
                  "btc_gate": {"active": True, "direction": "bullish", "stage": "persistent"}},
                 "engine2-sha"),
                ({"events": []}, "archive-sha"),
                ({"events": []}, "pending-sha"),
                ({"resolved_candidates": {}, "candidate_windows": {}}, "state-sha"),
            ]):
                run_engine2_signal_cycle("token", "owner/repo")
        finally:
            runner._LAST_ENGINE2_SIGNAL_STATUS_SIGNATURE = old_signature
            runner._LAST_ENGINE2_SIGNAL_STATUS_PUBLISHED_AT = old_published
        state_docs = [call.args[1] for call in save.call_args_list
                      if call.args[0] == "data/engine3_state.json"]
        status_docs = [call.args[1] for call in save.call_args_list
                       if call.args[0] == "data/engine3_status.json"]
        self.assertTrue(state_docs)
        self.assertIn("exit-live-1", state_docs[-1]["candidate_windows"])
        self.assertNotIn("exit-live-1", state_docs[-1]["resolved_candidates"])
        self.assertTrue(status_docs)
        self.assertNotEqual(status_docs[-1]["plans"][0]["status"], "invalidated")
        send.assert_not_called()

    @patch("nexus.independent_runner._load_ticker_prices", return_value={"PF_TESTUSD": 100.0})
    @patch("nexus.independent_runner.live_entry_confirmed", return_value=True)
    @patch("nexus.independent_runner.EntryTradePlanner")
    @patch("nexus.independent_runner.save_json")
    @patch("nexus.independent_runner.send_telegram", return_value=True)
    def test_engine2_signal_blocks_candidate_when_asset_fatigue_is_unknown(
        self, send, save, planner_class, confirmed, prices
    ):
        candidate = {"candidate_id": "fatigue-unknown-1", "symbol": "PF_TESTUSD", "direction": "bullish",
                     "hourly_fatigue_guard": {"status": "unknown", "blocked": False}}
        planner_class.return_value.run.return_value = {"plans": [{
            "symbol": "PF_TESTUSD", "direction": "bullish", "status": "setup_ready",
            "hourly_fatigue_guard": {"status": "unknown", "blocked": False},
            "15m_trigger": {"confirmed": True},
            "5m_alignment": {"confirmed": True},
            "1m_macd_alignment": {"confirmed": True},
        }]}
        with patch("nexus.independent_runner.load_json", side_effect=[
            ({"generated_at": datetime.now(timezone.utc).isoformat(),
              "source_engine1_generated_at": datetime.now(timezone.utc).isoformat(),
              "source_engine1_fresh": True, "selected_top_10": [candidate],
              "btc_gate": {"active": True, "direction": "bullish",
                           "hourly_fatigue_guard": {"status": "healthy", "blocked": False}}}, "engine2"),
            ({"events": []}, "archive"),
            ({"events": []}, "pending"),
            ({"resolved_candidates": {}, "candidate_windows": {}}, "state"),
        ]):
            with patch("nexus.independent_runner._live_asset_fatigue_gate", return_value={"allowed": True, "reason": "unit_test_live_asset_gate_passed"}):
                        run_engine2_signal_cycle("token", "owner/repo")
        send.assert_not_called()
        statuses = [call.args[1] for call in save.call_args_list
                    if call.args[0] == "data/engine3_status.json"]
        self.assertEqual(statuses[-1]["plans"][0]["status"], "blocked_fatigue")
        self.assertIn("fatigue", statuses[-1]["plans"][0]["signal_gate_status"])

    @patch("nexus.independent_runner._load_ticker_prices", return_value={"PF_BLOCKEDUSD": 100.0})
    @patch("nexus.independent_runner.live_entry_confirmed", return_value=True)
    @patch("nexus.independent_runner.EntryTradePlanner")
    @patch("nexus.independent_runner.save_json")
    @patch("nexus.independent_runner.send_telegram", return_value=True)
    def test_engine2_signal_blocks_candidate_when_asset_fatigue_is_blocked(
        self, send, save, planner_class, confirmed, prices
    ):
        candidate = {"candidate_id": "fatigue-blocked-1", "symbol": "PF_BLOCKEDUSD",
                     "direction": "bullish",
                     "hourly_fatigue_guard": {"status": "blocked", "blocked": True}}
        planner_class.return_value.run.return_value = {"plans": [{
            "symbol": "PF_BLOCKEDUSD", "direction": "bullish", "status": "setup_ready",
            "hourly_fatigue_guard": {"status": "blocked", "blocked": True},
            "15m_trigger": {"confirmed": True},
            "5m_alignment": {"confirmed": True},
            "1m_macd_alignment": {"confirmed": True},
        }]}
        with patch("nexus.independent_runner.load_json", side_effect=[
            ({"generated_at": datetime.now(timezone.utc).isoformat(),
              "source_engine1_generated_at": datetime.now(timezone.utc).isoformat(),
              "source_engine1_fresh": True, "selected_top_10": [candidate],
              "btc_gate": {"active": True, "direction": "bullish",
                           "hourly_fatigue_guard": {"status": "healthy", "blocked": False}}}, "engine2"),
            ({"events": []}, "archive"),
            ({"events": []}, "pending"),
            ({"resolved_candidates": {}, "candidate_windows": {}}, "state"),
        ]):
            with patch("nexus.independent_runner._live_asset_fatigue_gate",
                       return_value={"allowed": True, "reason": "unit_test_live_asset_gate_passed"}):
                run_engine2_signal_cycle("token", "owner/repo")
        send.assert_not_called()
        statuses = [call.args[1] for call in save.call_args_list
                    if call.args[0] == "data/engine3_status.json"]
        self.assertEqual(statuses[-1]["plans"][0]["status"], "blocked_fatigue")
        self.assertIn("fatigue", statuses[-1]["plans"][0]["signal_gate_status"])

    @patch("nexus.independent_runner._load_ticker_prices", return_value={})
    @patch("nexus.independent_runner.EntryTradePlanner")
    @patch("nexus.independent_runner.save_json")
    @patch("nexus.independent_runner.send_telegram", return_value=True)
    def test_engine2_signal_blocks_all_candidates_when_btc_gate_is_closed(self, send, save, planner_class, prices):
        candidate = {"candidate_id": "paused-1", "symbol": "PF_TESTUSD", "direction": "bearish"}
        planner_class.return_value.run.return_value = {"plans": [{
            "symbol": "PF_TESTUSD", "direction": "bearish",
            "status": "waiting_confirmation",
            "signal_gate_status": "waiting_for_15m_trigger",
            "15m_trigger": {"confirmed": False},
            "5m_alignment": {"confirmed": False},
            "1m_macd_alignment": {"confirmed": False},
        }]}
        with patch(
            "nexus.independent_runner.load_json",
            side_effect=[
                ({"generated_at": datetime.now(timezone.utc).isoformat(),
                  "source_engine1_generated_at": datetime.now(timezone.utc).isoformat(),
                  "source_engine1_fresh": True, "selected_top_10": [candidate],
                  "btc_gate": {"active": False, "direction": None, "stage": "range"}},
                 "engine2-sha"),
                ({"events": []}, "archive-sha"),
                ({"events": []}, "pending-sha"),
                ({"resolved_candidates": {}}, "state-sha"),
            ],
        ):
            run_engine2_signal_cycle("token", "owner/repo")
        planner_class.return_value.run.assert_not_called()
        saved_status = [
            call.args[1] for call in save.call_args_list
            if call.args[0] == "data/engine3_status.json"
        ]
        self.assertEqual(len(saved_status), 1)
        self.assertEqual(saved_status[0]["candidate_count"], 0)
        self.assertEqual(saved_status[0]["plans"], [])

    def test_live_15m_swing_box_status_uses_immutable_candidate_bounds(self):
        candidate = {"direction": "bullish", "swing_setup": {
            "qualified": True, "timeframe": "15m", "location": "15m_support",
            "pivot_timeframe": "engine2_signal", "price_box_atr_timeframe": "15m",
            "allowed_price_box_low": 99.0, "allowed_price_box_high": 101.0,
        }}
        self.assertTrue(_candidate_swing_box_status(candidate, 100.0))
        self.assertFalse(_candidate_swing_box_status(candidate, 102.0))
        self.assertIsNone(_candidate_swing_box_status(candidate, None))
        self.assertIsNone(_candidate_swing_box_status({"swing_setup": {
            "pivot_timeframe": "15m",
            "price_box_atr_timeframe": "1h",
            "allowed_price_box_low": 99.0, "allowed_price_box_high": 101.0,
        }}, 100.0))

    @patch("nexus.independent_runner._load_ticker_prices", return_value={"PF_TESTUSD": 102.0})
    @patch("nexus.independent_runner.EntryTradePlanner")
    @patch("nexus.independent_runner.save_json")
    @patch("nexus.independent_runner.send_telegram", return_value=True)
    def test_archived_signal_keeps_final_entry_and_confirmation_facts_in_latest_report(
        self, send, save, planner_class, prices
    ):
        now = datetime.now(timezone.utc)
        candidate = {
            "candidate_id": "archived-signal-1", "symbol": "PF_TESTUSD",
            "direction": "bullish", "expires_at": now.timestamp() + 3600,
        }
        planner_class.return_value.run.return_value = {"plans": [{
            "symbol": "PF_TESTUSD", "direction": "bullish", "side": "long",
            "status": "waiting_confirmation",
            "signal_gate_status": "waiting_for_15m_trigger",
            "entry_basis": "live_market_price_when_all_conditions_confirmed",
            "entry": 99.0, "planned_entry": 99.0,
            "entry_zone": {"low": 98.8, "high": 99.2},
            "stop_loss": 97.0, "targets": {"tp1": 101.0},
            "15m_trigger": {"confirmed": False},
            "5m_alignment": {"confirmed": False},
            "1m_macd_alignment": {"confirmed": False},
        }]}
        archived = {
            "candidate_id": "archived-signal-1",
            "symbol": "PF_TESTUSD", "direction": "bullish",
            "signal_at": (now - timedelta(minutes=5)).isoformat(),
            "delivery_status": "delivered",
            "entry_basis": "live_market_price_when_all_conditions_confirmed",
            "entry_price": 100.0, "live_price": 100.0,
            "stop_loss": 98.0, "targets": {"tp1": 104.0},
            "risk_pct_price": 2.0, "recommended_leverage": 10.0,
            "margin_loss_pct_at_recommended_leverage": 20.0,
            "15m_trigger": {"confirmed": True},
            "5m_alignment": {"confirmed": True},
            "1m_macd_alignment": {"confirmed": True},
            "btc_gate": {"active": True, "direction": "bullish"},
            "btc_final_check": {"allowed": True},
        }
        snapshots = []
        def capture_save(path, document, *args, **kwargs):
            snapshots.append((path, copy.deepcopy(document)))
        with patch("nexus.independent_runner.load_json", side_effect=[
            ({"generated_at": now.isoformat(),
              "source_engine1_generated_at": now.isoformat(),
              "source_engine1_fresh": True, "selected_top_10": [candidate],
              "btc_gate": {"active": True, "direction": "bullish"}}, "engine2"),
            ({"events": [archived]}, "archive"),
            ({"events": []}, "pending"),
            ({"resolved_candidates": {"archived-signal-1": {
                "symbol": "PF_TESTUSD", "direction": "bullish",
                "reason": "signal_issued", "resolved_at": now.isoformat(),
            }}}, "state"),
            {"generated_at": now.isoformat(), "source_engine1_generated_at": now.isoformat(),
             "source_engine1_fresh": True, "selected_top_10": [candidate],
             "btc_gate": {"active": True, "direction": "bullish"}},
        ]):
            with patch("nexus.independent_runner.save_json", side_effect=capture_save):
                run_engine2_signal_cycle("token", "owner/repo")
        send.assert_not_called()
        prices.assert_called_once()
        status_docs = [doc for path, doc in snapshots if path == "data/engine3_status.json"]
        plan = status_docs[-1]["plans"][0]
        # A delivered final signal five minutes ago must remain in the
        # per-symbol one-hour cooldown even while its archived facts are shown.
        self.assertEqual(plan["status"], "cooldown")
        self.assertEqual(plan["entry"], 100.0)
        self.assertEqual(plan["live_entry_price"], 100.0)
        self.assertEqual(plan["stop_loss"], 98.0)
        self.assertEqual(plan["targets"], {"tp1": 104.0})
        self.assertTrue(plan["condition_status"]["5m_alignment"])
        self.assertTrue(plan["condition_status"]["1m_macd_alignment"])
        self.assertTrue(plan["condition_status"]["btc_direction_matches"])
        self.assertFalse(plan["condition_status"]["live_market_entry_validated"])
        self.assertTrue(plan["condition_status"]["technical_confirmations_complete"])
        self.assertEqual(plan["signal_delivery_status"], "delivered")
        self.assertEqual(status_docs[-1]["signal_count"], 1)
        self.assertEqual(status_docs[-1]["new_signal_count"], 0)

    @patch("nexus.independent_runner.save_json")
    def test_engine2_signal_does_not_fall_back_to_noncanonical_active_candidates(self, save):
        candidate = {"candidate_id": "legacy-only", "symbol": "PF_TESTUSD", "direction": "bullish"}
        with patch("nexus.independent_runner.load_json", side_effect=[
            ({"active_candidates": [candidate], "btc_gate": {"active": True, "direction": "bullish"}}, "engine2"),
            ({"events": []}, "archive"),
            ({"events": []}, "pending"),
            ({}, "window-history"),
            ({"resolved_candidates": {}, "candidate_windows": {}}, "engine2_signal_state"),
        ]):
            with patch("nexus.independent_runner.EntryTradePlanner") as planner:
                run_engine2_signal_cycle("token", "owner/repo")
        planner.assert_not_called()
        status = [call.args[1] for call in save.call_args_list if call.args[0] == "data/engine3_status.json"]
        self.assertEqual(status[-1]["candidate_count"], 0)

    @patch("nexus.independent_runner._load_ticker_prices", return_value={})
    @patch("nexus.independent_runner.EntryTradePlanner")
    @patch("nexus.independent_runner.save_json")
    def test_latest_engine2_handoff_removes_old_candidate_and_trigger_baskets(
        self, save, planner_class, prices
    ):
        now = datetime.now(timezone.utc)
        current = {
            "candidate_id": "still-selected", "symbol": "PF_CURRENTUSD",
            "direction": "bearish", "expires_at": now.timestamp() - 60,
        }
        old_id = "removed-from-latest-list"
        old_window = {
            "symbol": "PF_OLDUSD", "direction": "bearish",
            "first_seen_at": (now - timedelta(minutes=30)).isoformat(),
            "expires_at": now.timestamp() + 4 * 60 * 60,
            "candidate_snapshot": {
                "candidate_id": old_id, "symbol": "PF_OLDUSD", "direction": "bearish",
                "score": 71.0,
            },
            "pending_15m_trigger": {
                "started_at": (now - timedelta(minutes=5)).isoformat(),
                "expires_at": now.timestamp() + 55 * 60,
                "direction": "bearish",
            },
        }
        planner_class.return_value.run.return_value = {"plans": []}
        snapshots = []

        def capture_save(path, document, *args, **kwargs):
            snapshots.append((path, copy.deepcopy(document)))

        with patch("nexus.independent_runner.load_json", side_effect=[
            ({"generated_at": now.isoformat(),
              "source_engine1_generated_at": now.isoformat(),
              "source_engine1_fresh": True,
              "selected_top_10": [current],
              "btc_gate": {"active": True, "direction": "bearish"}}, "engine2"),
            ({"events": []}, "archive"),
            ({"events": []}, "pending"),
            ({"resolved_candidates": {}, "candidate_windows": {
                old_id: old_window,
                "still-selected": {"first_seen_at": now.isoformat(),
                                   "expires_at": current["expires_at"]},
            }}, "state"),
        ]):
            with patch("nexus.independent_runner.save_json", side_effect=capture_save):
                run_engine2_signal_cycle("token", "owner/repo")

        planned = planner_class.return_value.run.call_args.args[0]["selected_top_10"]
        self.assertEqual([item["candidate_id"] for item in planned], ["still-selected"])
        state_docs = [doc for path, doc in snapshots if path == "data/engine3_state.json"]
        self.assertTrue(state_docs)
        self.assertNotIn(old_id, state_docs[-1]["candidate_windows"])
        self.assertIn("still-selected", state_docs[-1]["candidate_windows"])

    @patch("nexus.independent_runner._load_ticker_prices", return_value={})
    @patch("nexus.independent_runner.EntryTradePlanner")
    @patch("nexus.independent_runner.save_json")
    def test_reused_candidate_id_cannot_keep_old_symbol_or_trigger_basket(
        self, save, planner_class, prices
    ):
        now = datetime.now(timezone.utc)
        current = {
            "candidate_id": "reused-id", "symbol": "PF_NEWUSD",
            "direction": "bearish", "expires_at": now.timestamp() + 4 * 60 * 60,
        }
        old_window = {
            "symbol": "PF_OLDUSD", "direction": "bearish",
            "first_seen_at": (now - timedelta(minutes=30)).isoformat(),
            "expires_at": now.timestamp() + 4 * 60 * 60,
            "pending_15m_trigger": {
                "started_at": (now - timedelta(minutes=5)).isoformat(),
                "expires_at": now.timestamp() + 55 * 60,
                "direction": "bearish",
            },
        }
        planner_class.return_value.run.return_value = {"plans": []}
        snapshots = []

        def capture_save(path, document, *args, **kwargs):
            snapshots.append((path, copy.deepcopy(document)))

        with patch("nexus.independent_runner.load_json", side_effect=[
            ({"generated_at": now.isoformat(),
              "source_engine1_generated_at": now.isoformat(),
              "source_engine1_fresh": True,
              "selected_top_10": [current],
              "btc_gate": {"active": True, "direction": "bearish"}}, "engine2"),
            ({"events": []}, "archive"),
            ({"events": []}, "pending"),
            ({"resolved_candidates": {}, "candidate_windows": {
                "reused-id": old_window,
            }}, "state"),
        ]):
            with patch("nexus.independent_runner.save_json", side_effect=capture_save):
                run_engine2_signal_cycle("token", "owner/repo")

        planned = planner_class.return_value.run.call_args.args[0]["selected_top_10"]
        self.assertEqual([item["symbol"] for item in planned], ["PF_NEWUSD"])
        state_docs = [doc for path, doc in snapshots if path == "data/engine3_state.json"]
        self.assertTrue(state_docs)
        fresh_window = state_docs[-1]["candidate_windows"]["reused-id"]
        self.assertEqual(fresh_window["symbol"], "PF_NEWUSD")
        self.assertNotIn("pending_15m_trigger", fresh_window)
        self.assertNotIn("expires_at", fresh_window)

    @patch("nexus.independent_runner._load_ticker_prices", return_value={})
    @patch("nexus.independent_runner.EntryTradePlanner")
    @patch("nexus.independent_runner.save_json")
    def test_empty_new_engine2_list_prunes_previous_engine2_signal_candidate(
        self, save, planner_class, prices
    ):
        now = datetime.now(timezone.utc)
        first_seen = now - timedelta(hours=2)
        candidate = {
            "candidate_id": "retained-window", "symbol": "PF_RETAINUSD",
            "direction": "bullish", "score": 82.0,
        }
        window = {
            "symbol": "PF_RETAINUSD", "direction": "bullish",
            "first_seen_at": first_seen.isoformat(),
            "expires_at": first_seen.timestamp() + 5 * 60 * 60,
            "candidate_snapshot": candidate,
        }
        planner_class.return_value.run.return_value = {"plans": []}
        snapshots = []

        def capture_save(path, document, *args, **kwargs):
            snapshots.append((path, copy.deepcopy(document)))

        with patch("nexus.independent_runner.load_json", side_effect=[
            ({"generated_at": now.isoformat(),
              "source_engine1_generated_at": now.isoformat(),
              "source_engine1_fresh": True,
              "selected_top_10": [],
              "btc_gate": {"active": True, "direction": "bullish"}}, "engine2"),
            ({"events": []}, "archive"),
            ({"events": []}, "pending"),
            ({"resolved_candidates": {}, "candidate_windows": {
                "retained-window": window,
            }}, "state"),
        ]):
            with patch("nexus.independent_runner.save_json", side_effect=capture_save):
                run_engine2_signal_cycle("token", "owner/repo")

        planner_class.return_value.run.assert_not_called()
        state_docs = [doc for path, doc in snapshots if path == "data/engine3_state.json"]
        self.assertTrue(state_docs)
        self.assertEqual(state_docs[-1]["candidate_windows"], {})

    @patch("nexus.independent_runner.save_json")
    @patch("nexus.independent_runner.send_telegram", return_value=True)
    def test_pending_signal_is_not_delivered_when_current_btc_market_window_is_closed(self, send, save):
        pending = {
            "delivery_status": "pending",
            "symbol": "PF_TESTUSD",
            "direction": "bullish",
            "signal_at": "2026-12-15T12:00:00+00:00",
        }
        with patch(
            "nexus.independent_runner.load_json",
            side_effect=[
                ({"selected_top_10": [], "generated_at": datetime.now(timezone.utc).isoformat(),
                  "source_engine1_generated_at": datetime.now(timezone.utc).isoformat(),
                  "source_engine1_fresh": True}, "engine2-sha"),
                ({"events": []}, "archive-sha"),
                ({"events": [pending]}, "pending-sha"),
                ({"resolved_candidates": {}, "candidate_windows": {
                    "old-window": {"expires_at": datetime.now(timezone.utc).timestamp() + 3600,
                                   "pending_15m_trigger": {"direction": "bullish"}}
                }}, "state-sha"),
            ],
        ):
            run_engine2_signal_cycle("token", "owner/repo")
        send.assert_not_called()
        self.assertEqual(pending["delivery_status"], "pending")
        self.assertTrue(any(call.args[0] == "data/engine3_signal_archive.json" for call in save.call_args_list))
        self.assertFalse(any(call.args[0] == runner.ENGINE2_SIGNAL_PENDING_DELIVERY_PATH for call in save.call_args_list))

    @patch("nexus.independent_runner.save_json")
    @patch("nexus.independent_runner.send_telegram", return_value=True)
    @patch("nexus.independent_runner.live_entry_confirmed", return_value=True)
    @patch("nexus.independent_runner.EntryTradePlanner")
    def test_new_signal_is_sent_in_the_same_engine2_signal_cycle(self, planner_class, confirmed, send, save):
        now = datetime.now(timezone.utc)
        candidate = {
            "candidate_id": "candidate-1",
            "symbol": "PF_TESTUSD",
            "direction": "bullish",
            "hourly_fatigue_guard": {"status": "healthy", "blocked": False},
            "technical_rating": {"5m": "BULLISH", "15m": "BEARISH", "30m": "NEUTRAL",
                                 "1h": "BULLISH", "4h": "BULLISH", "1d": "BEARISH"},
            "last_selected_at": (now - timedelta(minutes=25)).isoformat(),
        }
        planner = planner_class.return_value
        planner.run.return_value = {"plans": [{
            "symbol": "PF_TESTUSD",
            "direction": "bullish",
            "status": "setup_ready",
            "hourly_fatigue_guard": {"status": "healthy", "blocked": False},
            "entry_status": "entry_zone_reached_waiting_live_confirmation",
            "side": "long",
            "entry": 100.0,
            "entry_zone": {"low": 99.5, "high": 100.5},
            "stop_loss": 98.0, "swing_low_15m": 98.5,
            "stop_atr_buffer_15m": 0.5,
            "targets": {"tp1": 102.0},
            "risk_pct_price": 2.0,
            "recommended_leverage": 10.0,
            "margin_loss_pct_at_recommended_leverage": 20.0,
            "trigger": "breakout",
            "volume_ratio_5m": 1.2,
            "entry_basis": "test",
            "15m_trigger": {"confirmed": True},
            "5m_alignment": {"confirmed": True},
            "1m_macd_alignment": {"confirmed": True},
        }]}
        planner.client.get_perpetual_tickers.return_value = [
            {"symbol": "PF_TESTUSD", "last": 100.0}
        ]
        with patch("nexus.independent_runner._btc_final_signal_gate", return_value={"allowed": True, "btc_direction": "bullish"}):
            with patch(
                "nexus.independent_runner.load_json",
                side_effect=[
                    ({"generated_at": datetime.now(timezone.utc).isoformat(),
                  "source_engine1_generated_at": datetime.now(timezone.utc).isoformat(),
                  "source_engine1_fresh": True, "selected_top_10": [candidate],
                      "btc_gate": {"active": True, "direction": "bullish", "stage": "middle"}}, "engine2-sha"),
                    ({"events": []}, "archive-sha"),
                    ({"events": []}, "pending-sha"),
                    ({"resolved_candidates": {}, "candidate_windows": {
                        "candidate-1": {
                            "pending_15m_trigger": {
                                "started_at": (now - timedelta(minutes=5)).isoformat(),
                                "expires_at": (now + timedelta(minutes=55)).timestamp(),
                                "direction": "bullish",
                            }
                        }
                    }}, "state-sha"),
                ({"generated_at": now.isoformat(), "source_engine1_generated_at": now.isoformat(),
                  "source_engine1_fresh": True, "selected_top_10": [candidate],
                  "btc_gate": {"active": True, "direction": "bullish"}}, "latest-engine2"),
                    ({"events": []}, "archive-current"),
                ],
            ):
                snapshots = []
                save_options = []
                def capture_save(path, document, *args, **kwargs):
                    snapshots.append((path, copy.deepcopy(document)))
                    save_options.append((path, kwargs))
                with patch("nexus.independent_runner.save_json", side_effect=capture_save):
                    with patch("nexus.independent_runner._live_asset_fatigue_gate", return_value={"allowed": True, "reason": "unit_test_live_asset_gate_passed"}):
                        run_engine2_signal_cycle("token", "owner/repo")
        confirmed.assert_called_once()
        send.assert_called_once()
        initial_states = [doc for path, doc in snapshots if path == "data/engine3_state.json"]
        self.assertGreaterEqual(len(initial_states), 1)
        self.assertIn("candidate-1", initial_states[0]["candidate_windows"])
        self.assertNotIn("expires_at", initial_states[0]["candidate_windows"]["candidate-1"])
        self.assertNotIn("expires_at", candidate)
        status_docs = [doc for path, doc in snapshots if path == "data/engine3_status.json"]
        self.assertEqual(status_docs[-1]["plans"][0]["technical_rating"], candidate["technical_rating"])
        self.assertTrue(status_docs[-1]["plans"][0]["live_price_inside_entry_zone"])
        self.assertEqual(status_docs[-1]["plans"][0]["signal_gate_status"], "signal_issued")
        self.assertEqual(status_docs[-1]["setup_ready_count"], status_docs[-1]["signal_count"])
        self.assertEqual(status_docs[-1]["signal_count"], 1)
        self.assertTrue(status_docs[-1]["plans"][0]["condition_status"]["btc_direction_matches"])
        self.assertFalse(status_docs[-1]["plans"][0]["condition_status"]["live_market_entry_validated"])
        self.assertTrue(status_docs[-1]["plans"][0]["condition_status"]["technical_confirmations_complete"])
        self.assertIn("سیگنال در آرشیو ثبت شده", status_docs[-1]["plans"][0]["signal_gate_reason"])
        archived_calls = [doc for path, doc in snapshots if path == "data/engine3_signal_archive.json"]
        self.assertEqual(len(archived_calls), 1)
        archived_event = archived_calls[0]["events"][0]
        self.assertEqual(archived_event["candidate_id"], "candidate-1")
        self.assertEqual(archived_event["entry_price"], 100.0)
        self.assertEqual(archived_event["signal_price"], 100.0)
        self.assertTrue(all(archived_event[key] is None for key in ("price_after_1h", "price_after_6h", "price_after_12h", "price_after_24h")))
        archive_writes = [kwargs for path, kwargs in save_options if path == "data/engine3_signal_archive.json"]
        self.assertEqual(len(archive_writes), 1)
        self.assertTrue(all(kwargs.get("compress") is True for kwargs in archive_writes))
        self.assertTrue(any(path == runner.ENGINE2_SIGNAL_PENDING_DELIVERY_PATH for path, _ in snapshots))

    @patch("nexus.independent_runner.send_telegram", return_value=True)
    @patch("nexus.independent_runner.live_entry_confirmed", return_value=True)
    @patch("nexus.independent_runner.EntryTradePlanner")
    def test_latest_btc_smc_permission_is_preserved_with_btc_fatigue_gate(self, planner_class, confirmed, send):
        now_ms = int(datetime.now(timezone.utc).timestamp() * 1000)
        candidate = {"candidate_id": "candidate-btc-mismatch", "hourly_fatigue_guard": {"status": "healthy", "blocked": False}, "symbol": "PF_TESTUSD", "direction": "bullish"}
        planner = planner_class.return_value
        planner.run.return_value = {"plans": [{
            "symbol": "PF_TESTUSD", "direction": "bullish", "status": "setup_ready",
            "hourly_fatigue_guard": {"status": "healthy", "blocked": False},
            "entry_status": "entry_zone_reached_waiting_live_confirmation", "side": "long",
            "entry": 100.0, "entry_zone": {"low": 99.5, "high": 100.5},
            "stop_loss": 98.0, "swing_low_15m": 98.5,
            "stop_atr_buffer_15m": 0.5, "targets": {"tp1": 102.0},
            "15m_trigger": {"confirmed": True, "trigger_candle_time_ms": now_ms - 15 * 60 * 1000},
            "5m_alignment": {"confirmed": True, "trigger_candle_time_ms": now_ms - 5 * 60 * 1000},
            "1m_macd_alignment": {"confirmed": True, "trigger_candle_time_ms": now_ms - 60 * 1000},
            "legacy_setup_ready": True,
        }]}
        planner.client.get_perpetual_tickers.return_value = [{"symbol": "PF_TESTUSD", "last": 100.0}]
        snapshots = []
        def capture_save(path, document, *args, **kwargs):
            snapshots.append((path, copy.deepcopy(document)))
        with patch("nexus.independent_runner._btc_final_signal_gate", return_value={"allowed": True, "btc_direction": "bullish", "reason": "btc_15m_30m_smc_fatigue_and_rsi_confirmed"}) as btc_permission_check:
            with patch("nexus.independent_runner.load_json", side_effect=[
                ({"generated_at": datetime.now(timezone.utc).isoformat(),
                  "source_engine1_generated_at": datetime.now(timezone.utc).isoformat(),
                  "source_engine1_fresh": True, "selected_top_10": [candidate],
                  "btc_gate": {"active": True, "direction": "bullish", "stage": "smc_breakout"}}, "engine2"),
                ({"events": []}, "archive"),
                ({"events": []}, "pending"),
                ({"resolved_candidates": {}}, "state"),
                ({"generated_at": datetime.now(timezone.utc).isoformat(), "source_engine1_generated_at": datetime.now(timezone.utc).isoformat(),
                  "source_engine1_fresh": True, "selected_top_10": [candidate],
                  "btc_gate": {"active": True, "direction": "bullish"}}, "latest-engine2"),
                ({"events": []}, "archive-current"),
            ]):
                with patch("nexus.independent_runner.save_json", side_effect=capture_save):
                    with patch("nexus.independent_runner._live_asset_fatigue_gate", return_value={"allowed": True, "reason": "unit_test_live_asset_gate_passed"}):
                        run_engine2_signal_cycle("token", "owner/repo")
        confirmed.assert_called_once()
        self.assertEqual(btc_permission_check.call_count, 2)
        send.assert_called_once()
        final_states = [doc for path, doc in snapshots if path == "data/engine3_state.json"]
        self.assertEqual(final_states[-1]["resolved_candidates"]["candidate-btc-mismatch"]["reason"], "signal_issued")
        status_docs = [doc for path, doc in snapshots if path == "data/engine3_status.json"]
        self.assertEqual(status_docs[-1]["signal_count"], 1)

    @patch("nexus.independent_runner.requests.post")
    @patch("nexus.telegram_charts.fetch_asset_charts")
    def test_signal_delivery_publishes_asset_buttons_without_automatic_photos(self, fetch_charts, post):
        from nexus.independent_runner import _send_signal_chart_images, _telegram_inline_keyboard
        event = {"symbol": "PF_TESTUSD", "chart_delivered_symbols": ["PF_XBTUSD"]}
        post.return_value.raise_for_status.return_value = None
        post.return_value.json.return_value = {"ok": True, "result": {"message_id": 321}}
        with patch.dict("os.environ", {"TELEGRAM_BOT_TOKEN": "token", "TELEGRAM_CHAT_ID": "123"}), \
             patch("nexus.independent_runner.archive_telegram_delivery"), \
             patch("nexus.independent_runner.save_json") as save_state:
            self.assertTrue(_send_signal_chart_images(event))
        # Signal-message keyboards are self-contained in Telegram and must
        # never replace the menu/report message ID used by Engine 2 refresh.
        save_state.assert_not_called()
        fetch_charts.assert_not_called()
        self.assertEqual(event["chart_delivered_symbols"], ["PF_XBTUSD", "PF_XAUTUSD", "PF_TESTUSD"])
        self.assertEqual(post.call_count, 1)
        payload = post.call_args.kwargs["json"]
        callbacks = [row[0]["callback_data"] for row in payload["reply_markup"]["inline_keyboard"]]
        self.assertEqual(callbacks[:3], [
            "asset_detail|PF_XBTUSD", "asset_detail|PF_XAUTUSD", "asset_detail|PF_TESTUSD",
        ])
        self.assertEqual(payload["reply_markup"]["inline_keyboard"][3:], _telegram_inline_keyboard()["inline_keyboard"])
        self.assertIn("هیچ تصویری به‌صورت خودکار ارسال نمی‌شود", payload["text"])

    @patch("nexus.independent_runner.save_json")
    @patch("nexus.independent_runner.send_telegram", return_value=True)
    def test_pending_signal_helper_persists_delivery_confirmation(self, send, save):
        events = [{
            "delivery_status": "pending",
            "symbol": "PF_TESTUSD",
            "direction": "bearish",
            "signal_at": "2026-12-15T12:00:00+00:00",
        }]
        delivered = _deliver_pending_signal_events(
            events, "token", "owner/repo", "archive-cleared-marker"
        )
        self.assertEqual(delivered, 1)
        self.assertEqual(events, [])
        self.assertFalse(send.call_args.kwargs["include_menu"])
        self.assertGreaterEqual(save.call_count, 2)
        self.assertEqual(save.call_args_list[0].args[0], runner.ENGINE2_SIGNAL_PENDING_DELIVERY_PATH)
        self.assertIn("Claim NEXUS signal delivery before Telegram send", save.call_args_list[0].args[4])
        self.assertTrue(all(call.kwargs["compress"] for call in save.call_args_list))


    @patch("nexus.independent_runner.save_json")
    @patch("nexus.independent_runner.send_telegram", side_effect=TimeoutError("response timed out"))
    def test_uncertain_telegram_send_is_not_retried(self, send, save):
        events = [{
            "delivery_status": "pending",
            "signal_id": "signal-uncertain",
            "symbol": "PF_TESTUSD",
            "direction": "bullish",
            "signal_at": "2026-12-24T12:00:00+00:00",
        }]
        _deliver_pending_signal_events(events, "token", "owner/repo")
        self.assertEqual(events[0]["delivery_status"], "delivery_unknown")
        _deliver_pending_signal_events(events, "token", "owner/repo")
        send.assert_called_once()

    def test_signal_gate_uses_5m_filter_not_entry_zone_touch(self):
        plan = {
            "status": "setup_ready",
            "entry_basis": "live_market_price_when_all_conditions_confirmed",
            "side": "long",
            "entry": 99.0,
            "planned_entry": 99.0,
            "entry_zone": {"low": 98.8, "high": 99.2},
            "planned_entry_zone": {"low": 98.8, "high": 99.2},
            "stop_loss": 98.0,
            "targets": {},
            "15m_trigger": {"confirmed": True},
            "5m_alignment": {"confirmed": True},
            "1m_macd_alignment": {"confirmed": True},
            "legacy_setup_ready": True,
        }
        self.assertTrue(live_entry_confirmed(plan, 99.0))
        self.assertTrue(live_entry_confirmed(plan, 110.0))
        self.assertFalse(live_entry_confirmed(plan, None))
        plan["15m_trigger"]["sequence_passed"] = False
        self.assertTrue(live_entry_confirmed(plan, 99.0))
        plan["5m_alignment"]["sequence_passed"] = False
        self.assertFalse(live_entry_confirmed(plan, 99.0))
        plan["5m_alignment"]["sequence_passed"] = True
        plan["1m_macd_alignment"]["sequence_passed"] = False
        self.assertTrue(live_entry_confirmed(plan, 99.0))
        self.assertIn("entry_zone", plan)
        self.assertEqual(plan["planned_entry"], 99.0)

    def test_signal_gate_does_not_reject_nearest_target_below_one_risk_unit(self):
        plan = {
            "status": "setup_ready",
            "entry_basis": "live_market_price_when_all_conditions_confirmed",
            "side": "long",
            "entry": 99.0,
            "stop_loss": 98.0,
            "targets": {"tp1": 100.5, "tp2": 104.0},
            "15m_trigger": {"confirmed": True},
            "5m_alignment": {"confirmed": True},
            "1m_macd_alignment": {"confirmed": True},
            "legacy_setup_ready": True,
            "entry_zone": {"low": 98.5, "high": 100.5},
        }
        self.assertTrue(live_entry_confirmed(plan, 100.0))

    def test_final_signal_geometry_reports_but_does_not_gate_rr_or_margin_loss(self):
        from nexus.independent_runner import _final_signal_geometry
        low_rr = {
            "stop_loss": 90.0, "swing_low_15m": 95.0,
            "stop_atr_buffer_15m": 1.0, "targets": {"tp1": 100.5},
            "recommended_leverage": 10.0,
        }
        low_rr_result = _final_signal_geometry(low_rr, 100.0, "bullish")
        self.assertTrue(low_rr_result["valid"], low_rr_result)
        self.assertLess(low_rr_result["nearest_target_reward_risk"], 1.0)

        wide_stop = {
            "stop_loss": 50.0, "swing_low_15m": 60.0,
            "stop_atr_buffer_15m": 1.0, "targets": {"tp1": 101.0},
            "recommended_leverage": 10.0,
        }
        wide_stop_result = _final_signal_geometry(wide_stop, 100.0, "bullish")
        self.assertTrue(wide_stop_result["valid"], wide_stop_result)
        self.assertGreater(wide_stop_result["margin_loss_pct_at_recommended_leverage"], 30.0)

    def test_final_signal_geometry_never_accepts_stop_inside_15m_swing(self):
        from nexus.independent_runner import _final_signal_geometry
        plan = {
            "stop_loss": 99.5, "swing_low_15m": 98.0,
            "stop_atr_buffer_15m": 0.5,
            "targets": {"tp1": 104.0},
        }
        geometry = _final_signal_geometry(plan, 100.0, "bullish")
        self.assertTrue(geometry["valid"], geometry)
        self.assertEqual(geometry["stop_loss"], 97.5)

    def test_final_signal_geometry_reanchors_stop_and_filters_targets_at_live_price(self):
        from nexus.independent_runner import _final_signal_geometry
        plan = {
            "stop_loss": 99.0,
            "swing_high_15m": 102.0,
            "stop_atr_buffer_15m": 0.5,
            "targets": {"tp1": 101.0, "tp2": 98.0, "tp3": 95.0},
        }
        geometry = _final_signal_geometry(plan, 100.0, "bearish")
        self.assertTrue(geometry["valid"], geometry)
        self.assertEqual(geometry["entry_price"], 100.0)
        self.assertEqual(geometry["stop_loss"], 102.5)
        self.assertEqual(geometry["targets"], {"tp1": 98.0, "tp2": 95.0})

    def test_signal_gate_does_not_apply_live_price_or_risk_cap_as_extra_conditions(self):
        beyond_target = {
            "status": "setup_ready", "entry_basis": "live_market_price_when_all_conditions_confirmed",
            "side": "long", "entry": 99.0, "stop_loss": 97.0, "targets": {"tp1": 100.0},
            "15m_trigger": {"confirmed": True},
            "5m_alignment": {"confirmed": True},
            "1m_macd_alignment": {"confirmed": True},
            "legacy_setup_ready": True,
            "entry_zone": {"low": 98.5, "high": 101.5},
        }
        self.assertTrue(live_entry_confirmed(beyond_target, 101.0))
        too_wide = {
            "status": "setup_ready", "entry_basis": "live_market_price_when_all_conditions_confirmed",
            "side": "long", "entry": 99.0, "stop_loss": 95.0, "targets": {"tp1": 110.0},
            "15m_trigger": {"confirmed": True},
            "5m_alignment": {"confirmed": True},
            "1m_macd_alignment": {"confirmed": True},
            "legacy_setup_ready": True,
            "entry_zone": {"low": 99.0, "high": 100.5},
        }
        self.assertTrue(live_entry_confirmed(too_wide, 100.0))



    @patch("nexus.independent_runner._btc_final_signal_gate", return_value={"allowed": True, "btc_direction": "bearish", "btc_1h_direction": "bearish"})
    @patch("nexus.independent_runner._load_ticker_prices", return_value={"PF_TESTUSD": 100.0})
    @patch("nexus.independent_runner.EntryTradePlanner")
    @patch("nexus.independent_runner.save_json")
    def test_completed_three_confirmations_issue_without_target_and_reanchor_live_levels(
        self, save, planner_class, prices, btc_gate
    ):
        now = datetime.now(timezone.utc)
        candidate = {
            "candidate_id": "target-not-yet-valid", "hourly_fatigue_guard": {"status": "healthy", "blocked": False},
            "symbol": "PF_TESTUSD",
            "direction": "bearish",
            "expires_at": now.timestamp() + 4 * 60 * 60,
        }
        planner_class.return_value.run.return_value = {"plans": [{
            "symbol": "PF_TESTUSD", "direction": "bearish", "side": "short",
            "status": "waiting_confirmation",
            "hourly_fatigue_guard": {"status": "healthy", "blocked": False},
            "signal_gate_status": "waiting_for_final_btc_gate",
            "entry_setup_confirmed": True,
            "entry_basis": "live_market_price_when_all_conditions_confirmed",
            "entry": 101.0, "stop_loss": 99.0, "targets": {},
            "swing_high_15m": 102.0, "stop_atr_buffer_15m": 0.5,
            "15m_trigger": {"confirmed": True, "trigger_candle_time_ms": int((now - timedelta(minutes=20)).timestamp() * 1000)},
            "5m_alignment": {"confirmed": True, "trigger_candle_time_ms": int((now - timedelta(minutes=5)).timestamp() * 1000)},
            "1m_macd_alignment": {"confirmed": True, "trigger_candle_time_ms": int((now - timedelta(minutes=1)).timestamp() * 1000)},
            "legacy_setup_ready": True,
            "entry_zone": {"low": 99.5, "high": 100.5},
        }]}
        snapshots = []
        def capture_save(path, document, *args, **kwargs):
            snapshots.append((path, copy.deepcopy(document)))
        with patch("nexus.independent_runner.load_json", side_effect=[
            ({"generated_at": now.isoformat(),
              "source_engine1_generated_at": now.isoformat(),
              "source_engine1_fresh": True, "selected_top_10": [candidate],
              "btc_gate": {"active": True, "direction": "bearish"}}, "engine2"),
            ({"events": []}, "archive"),
            ({"events": []}, "pending"),
            ({"resolved_candidates": {}}, "state"),
            ({"generated_at": now.isoformat(), "source_engine1_generated_at": now.isoformat(),
              "source_engine1_fresh": True, "selected_top_10": [candidate],
              "btc_gate": {"active": True, "direction": "bearish"}}, "latest-engine2"),
            ({"events": []}, "archive-current"),
        ]):
            with patch("nexus.independent_runner.save_json", side_effect=capture_save):
                with patch("nexus.independent_runner._live_asset_fatigue_gate", return_value={"allowed": True, "reason": "unit_test_live_asset_gate_passed"}):
                        run_engine2_signal_cycle("token", "owner/repo")
        statuses = [doc for path, doc in snapshots if path == "data/engine3_status.json"]
        plan = statuses[-1]["plans"][0]
        self.assertTrue(plan["condition_status"]["15m_trigger_informational"])
        self.assertTrue(plan["condition_status"]["5m_alignment"])
        self.assertTrue(plan["condition_status"]["1m_macd_alignment"])
        self.assertTrue(plan["condition_status"]["btc_direction_matches"])
        self.assertFalse(plan["condition_status"]["structural_target_available"])
        self.assertFalse(plan["condition_status"]["live_market_entry_validated"])
        self.assertTrue(plan["condition_status"]["technical_confirmations_complete"])
        self.assertEqual(plan["signal_gate_status"], "mandatory_stop_or_structural_target_unavailable")
        self.assertEqual(plan["status"], "waiting_confirmation")
        self.assertEqual(statuses[-1]["signal_count"], 0)
        self.assertEqual(plan["targets"], {})
        self.assertTrue(btc_gate.called)

    @patch("nexus.independent_runner.requests.post")
    @patch("nexus.telegram_charts.fetch_asset_charts")
    def test_signal_asset_buttons_require_a_resolvable_signal_symbol(self, fetch_charts, post):
        from nexus.independent_runner import _send_signal_chart_images
        with patch.dict("os.environ", {"TELEGRAM_BOT_TOKEN": "token", "TELEGRAM_CHAT_ID": "123"}):
            self.assertFalse(_send_signal_chart_images({"direction": "bullish"}))
        fetch_charts.assert_not_called()
        post.assert_not_called()

    @patch("nexus.independent_runner.requests.post")
    @patch("nexus.telegram_charts.fetch_asset_charts")
    def test_signal_asset_buttons_are_idempotent_after_all_symbols_are_published(self, fetch_charts, post):
        from nexus.independent_runner import _send_signal_chart_images
        event = {
            "symbol": "PF_TESTUSD",
            "chart_delivered_symbols": ["PF_XBTUSD", "PF_XAUTUSD", "PF_TESTUSD"],
        }
        with patch.dict("os.environ", {"TELEGRAM_BOT_TOKEN": "token", "TELEGRAM_CHAT_ID": "123"}):
            self.assertTrue(_send_signal_chart_images(event))
        fetch_charts.assert_not_called()
        post.assert_not_called()


    def test_compact_signal_archive_record_contains_only_requested_fields(self):
        record = runner._signal_archive_record({
            "symbol": "pf_testusd", "direction": "bullish",
            "signal_at": "2026-12-17T16:00:00+00:00", "live_price": 100.25,
            "entry_price": 100.0, "stop_loss": 98.0, "targets": {"tp1": 104.0},
            "technical_rating": {"1h": "BULLISH"}, "hourly": {"1h": {"rsi": 55}},
            "candidate_id": "persist-for-rehydration",
        })
        self.assertTrue({
            "symbol", "direction", "signal_at", "signal_price",
            "candidate_id", "entry_price", "stop_loss", "targets",
            "technical_rating", "hourly",
            "price_after_1h", "price_after_1h_at", "price_after_1h_status",
            "price_after_6h", "price_after_6h_at", "price_after_6h_status",
            "price_after_12h", "price_after_12h_at", "price_after_12h_status",
            "price_after_24h", "price_after_24h_at", "price_after_24h_status",
        }.issubset(record))
        self.assertEqual(record["symbol"], "PF_TESTUSD")
        self.assertEqual(record["direction"], "bullish")
        self.assertEqual(record["signal_price"], 100.25)
        self.assertEqual(record["candidate_id"], "persist-for-rehydration")
        self.assertTrue(all(record[key] is None for key in (
            "price_after_1h", "price_after_6h", "price_after_12h", "price_after_24h",
        )))

    def test_live_asset_final_gate_checks_only_fresh_1h_fatigue(self):
        from nexus.independent_runner import _live_asset_fatigue_gate

        client = MagicMock()
        client.get_candles.return_value = [
            {"time": int(datetime.now(timezone.utc).timestamp()) - (100 - i) * 3600,
             "open": 100.0, "high": 100.5, "low": 99.5, "close": 100.0 + i * 0.01,
             "volume": 1000.0}
            for i in range(100)
        ]
        with patch("nexus.independent_runner._hourly_candles_fresh", return_value=True), \
             patch("nexus.independent_runner._rsi_signal_pair", return_value=(40.0, 60.0)) as rsi, \
             patch("nexus.independent_runner._hourly_trend_direction", return_value="bearish") as trend, \
             patch("nexus.independent_runner.evaluate_hourly_fatigue",
                   return_value={"status": "healthy", "blocked": False}) as fatigue:
            result = _live_asset_fatigue_gate(client, {"symbol": "PF_TESTUSD"}, "bullish")
        self.assertTrue(result["allowed"], result)
        self.assertEqual(result["reason"], "asset_1h_fatigue_clear")
        rsi.assert_not_called()
        trend.assert_not_called()
        fatigue.assert_called_once()

    def test_live_asset_final_gate_blocks_unknown_or_exhausted_1h_fatigue(self):
        from nexus.independent_runner import _live_asset_fatigue_gate

        client = MagicMock()
        client.get_candles.return_value = [
            {"time": int(datetime.now(timezone.utc).timestamp()) - (100 - i) * 3600,
             "open": 100.0, "high": 100.5, "low": 99.5, "close": 100.0,
             "volume": 1000.0}
            for i in range(100)
        ]
        for fatigue in (
            {"status": "blocked", "blocked": True},
            {"status": "caution", "blocked": False},
            {"status": "unknown", "blocked": False},
        ):
            with self.subTest(status=fatigue["status"]):
                with patch("nexus.independent_runner._hourly_candles_fresh", return_value=True), \
                     patch("nexus.independent_runner.evaluate_hourly_fatigue", return_value=fatigue):
                    result = _live_asset_fatigue_gate(client, {"symbol": "PF_TESTUSD"}, "bullish")
                self.assertFalse(result["allowed"])
                self.assertEqual(result["reason"], "asset_1h_fatigue_blocked_or_unknown")

    def test_signal_archive_records_first_closed_minute_price_at_each_checkpoint(self):
        now = datetime(2026, 12, 18, 17, 0, tzinfo=timezone.utc)
        signal_at = now - timedelta(hours=1, minutes=2)
        event = runner._signal_archive_record({
            "symbol": "PF_TESTUSD", "direction": "bearish",
            "signal_at": signal_at.isoformat(), "live_price": 100.0,
        })
        target = signal_at + timedelta(hours=1)
        candles = [{"time": int(target.timestamp()), "close": 101.0}]

        class FakeKrakenClient:
            def get_candles(self, symbol, resolution, lookback_hours):
                self.args = (symbol, resolution, lookback_hours)
                return candles

        client = FakeKrakenClient()
        with patch.object(runner, "utc_now", return_value=now), patch.object(runner, "save_json") as save:
            changed = runner._update_signal_archive_price_checkpoints(
                [event], client, "token", "owner/repo"
            )
        self.assertTrue(changed)
        self.assertEqual(client.args, ("PF_TESTUSD", "1m", 2))
        self.assertEqual(event["price_after_1h"], 101.0)
        self.assertEqual(event["price_after_1h_status"], "recorded")
        self.assertTrue(all(event[f"price_after_{hours}h_status"] == "pending"
                            for hours in (6, 12, 24)))
        save.assert_called_once()
        self.assertEqual(save.call_args.args[0], runner.ENGINE2_SIGNAL_ARCHIVE_PATH)
        self.assertEqual(save.call_args.args[1]["events"][0], event)

    def test_automatic_signal_message_uses_double_and_purple_direction_markers(self):
        buy_message = _signal_message({
            "symbol": "PF_BUYUSD", "direction": "bullish",
            "asset_1h_log_regression_midline": {"candle_position": "below"},
            "daily_directional_top_10": True,
            "signal_at": datetime.now(timezone.utc).isoformat(),
        })
        sell_message = _signal_message({
            "symbol": "PF_SELLUSD", "direction": "bearish",
            "asset_1h_log_regression_midline": {"candle_position": "above"},
            "daily_directional_top_10": True,
            "signal_at": datetime.now(timezone.utc).isoformat(),
        })
        self.assertIn("🟢🟢🟣 PF_BUYUSD", buy_message)
        self.assertIn("🔴🔴🟣 PF_SELLUSD", sell_message)

    def test_signal_report_formats_asset_and_btc_hourly_rsi(self):
        from nexus.independent_runner import _signal_message
        message = _signal_message({
            "symbol": "PF_ETCUSD", "direction": "bullish",
            "daily_mover_top10_aligned": True,
            "six_hour_mover_top10_aligned": True,
            "signal_at": datetime.now(timezone.utc).isoformat(),
            "asset_market": {"timeframes": {"1h": {"rsi14": 64.25}}},
            "btc_market": {"timeframes": {"1h": {"rsi14": 72.0}}},
            "btc_final_check": {"allowed": True, "btc_direction": "bullish",
                                "hourly_fatigue_guard": {"status": "healthy"}},
        })
        self.assertIn("RSI(14) یک‌ساعته ارز PF_ETCUSD: 64.2", message)
        self.assertIn("RSI(14) یک‌ساعته بیت‌کوین: 72.0 (اشباع خرید)", message)
        self.assertIn("🟢 PF_ETCUSD", message)
        self.assertNotIn("🟡🟣 PF_ETCUSD", message)

if __name__ == "__main__":
    unittest.main()


class Engine2LiveWindowGuardTests(unittest.TestCase):
    def test_inactive_window_clears_stale_list_and_grays_button_without_market_scan(self):
        now = datetime.now(timezone.utc).isoformat()
        document = {
            "schema_version": "nexus.engine2.candidates.v3",
            "generated_at": now, "source_engine1_generated_at": now,
            "source_engine1_fresh": True,
            "btc_gate": {"active": False, "direction": None,
                         "rejection_reasons": ["btc_30m_smc_breakout_missing"]},
            "selected_top_10": [{"symbol": "PF_STALEUSD"}],
            "active_candidates": [{"symbol": "PF_STALEUSD"}],
        }
        with patch.object(runner, "load_json", return_value=(document, None)), \
             patch.object(runner, "KrakenPublicClient") as market, \
             patch.object(runner, "save_json") as save, \
             patch.object(runner, "_refresh_telegram_market_window_button") as refresh, \
             patch.object(runner, "_set_engine2_workflow_output") as output:
            runner.run_engine2_live_gate_cycle("token", "owner/repo")
        market.assert_not_called()
        closed = save.call_args.args[1]
        self.assertEqual(closed["selected_top_10"], [])
        self.assertEqual(closed["active_candidates"], [])
        self.assertFalse(closed["btc_gate"]["active"])
        refresh.assert_called_once_with(closed, "token", "owner/repo")
        output.assert_called_once_with(False)

    def test_live_monitor_keeps_candidate_past_old_one_hour_expiry_when_box_is_valid(self):
        now = datetime.now(timezone.utc)
        now_ms = int(now.timestamp() * 1000)
        candidate = {
            "candidate_id": "persistent-box", "symbol": "PF_LIVEUSD",
            "direction": "bullish", "selected_at": (now - timedelta(hours=5)).isoformat(),
            "selection_expires_at_ms": now_ms - 1000,
        }
        document = {
            "schema_version": "nexus.engine2.candidates.v3",
            "selection_policy_version": runner.SELECTION_POLICY_VERSION,
            "generated_at": now.isoformat(),
            "source_engine1_generated_at": now.isoformat(),
            "source_engine1_fresh": True,
            "btc_gate": {"active": True, "direction": "bullish"},
            "selected_top_10": [candidate],
            "active_candidates": [candidate],
        }
        context = {"generated_at": now.isoformat(), "assets": {}}
        with patch.object(runner, "load_json", side_effect=[(document, None), (context, None)]), \
             patch.object(runner, "engine1_snapshot_is_fresh", return_value=True), \
             patch.object(runner, "KrakenPublicClient"), \
             patch.object(runner, "_btc_final_signal_gate",
                          return_value={"allowed": True, "btc_direction": "bullish"}), \
             patch.object(runner, "_merge_level_box_candidate_retention", return_value=[candidate]) as merge, \
             patch.object(runner, "save_json") as save, \
             patch.object(runner, "_refresh_telegram_market_window_button") as refresh, \
             patch.object(runner, "_set_engine2_workflow_output") as output:
            runner.run_engine2_live_gate_cycle("token", "owner/repo")
        merge.assert_called_once()
        save.assert_not_called()
        refresh.assert_called_once()
        output.assert_called_once_with(True)

    def test_live_monitor_removes_candidate_when_original_box_revalidation_fails(self):
        now = datetime.now(timezone.utc)
        candidate = {
            "candidate_id": "left-box", "symbol": "PF_LEFTUSD",
            "direction": "bullish", "selected_at": now.isoformat(),
        }
        document = {
            "schema_version": "nexus.engine2.candidates.v3",
            "selection_policy_version": runner.SELECTION_POLICY_VERSION,
            "generated_at": now.isoformat(),
            "source_engine1_generated_at": now.isoformat(),
            "source_engine1_fresh": True,
            "btc_gate": {"active": True, "direction": "bullish"},
            "selected_top_10": [candidate],
            "active_candidates": [candidate],
        }
        context = {"generated_at": now.isoformat(), "assets": {}}
        with patch.object(runner, "load_json", side_effect=[(document, None), (context, None)]), \
             patch.object(runner, "engine1_snapshot_is_fresh", return_value=True), \
             patch.object(runner, "KrakenPublicClient"), \
             patch.object(runner, "_btc_final_signal_gate",
                          return_value={"allowed": True, "btc_direction": "bullish"}), \
             patch.object(runner, "_merge_level_box_candidate_retention", return_value=[]) as merge, \
             patch.object(runner, "save_json") as save, \
             patch.object(runner, "_refresh_telegram_market_window_button"), \
             patch.object(runner, "_set_engine2_workflow_output") as output:
            runner.run_engine2_live_gate_cycle("token", "owner/repo")
        merge.assert_called_once()
        updated = save.call_args.args[1]
        self.assertEqual(updated["selected_top_10"], [])
        self.assertEqual(updated["live_asset_revalidation"]["removed_symbols"], ["PF_LEFTUSD"])
        output.assert_called_once_with(False)

    def test_stale_engine1_snapshot_fails_closed_during_box_revalidation(self):
        now = datetime.now(timezone.utc).isoformat()
        candidate = {"candidate_id": "old", "symbol": "PF_OLDUSD", "direction": "bullish"}
        document = {
            "generated_at": now, "btc_gate": {"active": True, "direction": "bullish"},
            "selected_top_10": [candidate],
            "active_candidates": [candidate],
        }
        context = {"generated_at": now, "assets": {}}
        with patch.object(runner, "load_json", side_effect=[(document, None), (context, None)]), \
             patch.object(runner, "engine1_snapshot_is_fresh", return_value=False), \
             patch.object(runner, "KrakenPublicClient"), \
             patch.object(runner, "_btc_final_signal_gate",
                          return_value={"allowed": True, "btc_direction": "bullish"}), \
             patch.object(runner, "_close_engine2_handoff") as close, \
             patch.object(runner, "_set_engine2_workflow_output") as output:
            runner.run_engine2_live_gate_cycle("token", "owner/repo")
        close.assert_called_once()
        output.assert_called_once_with(False)

    def test_live_btc_gate_closure_clears_list_and_refreshes_gray_button(self):
        now = datetime.now(timezone.utc).isoformat()
        document = {
            "schema_version": "nexus.engine2.candidates.v3",
            "generated_at": now, "source_engine1_generated_at": now,
            "source_engine1_fresh": True,
            "btc_gate": {"active": True, "direction": "bullish"},
            "selected_top_10": [{"symbol": "PF_OLDUSD"}],
            "active_candidates": [{"symbol": "PF_OLDUSD"}],
        }
        live = {"allowed": False, "reason": "btc_hourly_rsi_signal_misaligned",
                "btc_direction": "bullish"}
        with patch.object(runner, "load_json", return_value=(document, None)), \
             patch.object(runner, "KrakenPublicClient"), \
             patch.object(runner, "_btc_final_signal_gate", return_value=live), \
             patch.object(runner, "_close_engine2_handoff") as close, \
             patch.object(runner, "_set_engine2_workflow_output") as output:
            runner.run_engine2_live_gate_cycle("token", "owner/repo")
        close.assert_called_once()
        output.assert_called_once_with(False)




class Engine2MarketWindowPublicationTests(unittest.TestCase):
    @patch.object(runner.requests, "post")
    @patch.object(runner, "load_json")
    def test_live_market_window_refresh_edits_existing_menu_and_retries_transient_error(self, load, post):
        load.return_value = ({
            "chat_id": "12345", "message_id": 987,
            "asset_buttons": [{"text": "📈 ارز | PF_TESTUSD",
                               "callback_data": "asset_detail|PF_TESTUSD"}],
        }, "state-sha")
        unavailable = MagicMock(status_code=503, ok=False, text="temporary unavailable")
        success = MagicMock(status_code=200, ok=True, text="", json=MagicMock(return_value={"ok": True, "result": True}))
        post.side_effect = [unavailable, success]
        snapshot = {
            "schema_version": "nexus.engine2.candidates.v3",
            "generated_at": datetime.now(timezone.utc).isoformat(),
            "source_engine1_fresh": True,
            "btc_gate": {"active": True, "direction": "bullish"},
        }
        with patch.dict("os.environ", {"TELEGRAM_BOT_TOKEN": "test-token"}), \
             patch.object(runner.time, "sleep"):
            runner._refresh_telegram_market_window_button(snapshot, "github-token", "owner/repo")
        self.assertEqual(post.call_count, 2)
        self.assertTrue(post.call_args.args[0].endswith("/editMessageReplyMarkup"))
        payload = post.call_args.kwargs["json"]
        self.assertEqual(payload["chat_id"], "12345")
        self.assertEqual(payload["message_id"], 987)
        rows = payload["reply_markup"]["inline_keyboard"]
        self.assertEqual(rows[0][0]["callback_data"], "asset_detail|PF_TESTUSD")
        self.assertIn("🟢 پنجره باز | BUY مجاز", rows[-1][0]["text"])

    def test_closed_btc_gate_clears_retained_candidates_and_refreshes_menu(self):
        context = {"generated_at": datetime.now(timezone.utc).isoformat(), "assets": {}}
        raw_result = {
            "btc_gate": {"active": False, "direction": "bullish",
                         "rejection_reasons": ["btc_hourly_rsi_signal_misaligned_or_unknown"]},
            "selected_top_10": [{"symbol": "PF_SHOULD_NOT_RETAIN"}],
            "all_asset_evaluations": [], "universe_count": 0, "eligible_count": 0,
            "selection_diagnostics": {},
        }
        with patch.object(runner, "load_json", side_effect=[(context, None), ({}, None)]), \
             patch.object(runner, "engine1_snapshot_is_fresh", return_value=True), \
             patch.object(runner.TrendIntelligenceEngine, "_btc_gate", return_value=raw_result["btc_gate"]), \
             patch.object(runner.TrendIntelligenceEngine, "run") as scan, \
             patch.object(runner, "save_json") as save, \
             patch.object(runner, "_merge_level_box_candidate_retention") as retain, \
             patch.object(runner, "_refresh_telegram_market_window_button") as refresh:
            run_engine2_cycle("token", "owner/repo")
        scan.assert_not_called()
        retain.assert_not_called()
        engine2_saves = [call.args[1] for call in save.call_args_list
                         if call.args[0] == runner.ENGINE2_PATH]
        self.assertEqual(len(engine2_saves), 1)
        published = engine2_saves[0]
        self.assertEqual(published["selected_top_10"], [])
        self.assertEqual(published["active_candidates"], [])
        self.assertFalse(published["btc_gate"]["active"])
        refresh.assert_called_once()

    def test_telegram_menu_color_comes_from_fresh_engine2_snapshot_only(self):
        fresh = {
            "schema_version": "nexus.engine2.candidates.v3",
            "generated_at": datetime.now(timezone.utc).isoformat(),
            "source_engine1_fresh": True,
            "btc_gate": {"active": True, "direction": "bearish"},
        }
        with patch.object(runner, "utc_now", return_value=datetime.now(timezone.utc)):
            rows = _telegram_inline_keyboard(fresh)["inline_keyboard"]
        self.assertIn("🔴 پنجره باز | SELL مجاز", rows[-1][0]["text"])
        fresh["btc_gate"]["active"] = False
        with patch.object(runner, "utc_now", return_value=datetime.now(timezone.utc)):
            rows = _telegram_inline_keyboard(fresh)["inline_keyboard"]
        self.assertIn("⚪ پنجره بسته", rows[-1][0]["text"])

    def test_closed_window_menu_lists_every_gate_failure_within_telegram_limit(self):
        fresh = {
            "schema_version": "nexus.engine2.candidates.v3",
            "generated_at": datetime.now(timezone.utc).isoformat(),
            "source_engine1_fresh": True,
            "btc_gate": {
                "active": False,
                "rejection_reasons": [
                    "btc_30m_smc_breakout_unavailable",
                    "btc_hourly_fatigue_blocked_or_unknown",
                    "btc_hourly_rsi_signal_misaligned_or_unknown",
                ],
            },
        }
        with patch.object(runner, "utc_now", return_value=datetime.now(timezone.utc)):
            text = _telegram_inline_keyboard(fresh)["inline_keyboard"][-1][0]["text"]
        self.assertLessEqual(len(text), 64)
        self.assertIn("پنجره بسته", text)
        self.assertIn("شکست 30m", text)
        self.assertIn("خستگی 1h", text)
        self.assertIn("RSI 1h", text)

    def test_missing_engine1_snapshot_publishes_closed_engine2_state_and_refreshes_menu(self):
        with patch.object(runner, "load_json", return_value=(None, None)), \
             patch.object(runner, "save_json") as save, \
             patch.object(runner, "_refresh_telegram_market_window_button") as refresh:
            run_engine2_cycle("token", "owner/repo")
        save.assert_called_once()
        published = save.call_args.args[1]
        self.assertFalse(published["source_engine1_fresh"])
        self.assertFalse(published["btc_gate"]["active"])
        self.assertEqual(published["btc_gate"]["rejection_reasons"], ["engine1_snapshot_missing"])
        self.assertEqual(published["selected_top_10"], [])
        refresh.assert_called_once_with(published, "token", "owner/repo")


    def test_engine2_signal_live_btc_gate_closure_clears_handoff_and_stops_before_planning(self):
        now = datetime.now(timezone.utc).isoformat()
        document = {
            "schema_version": "nexus.engine2.candidates.v3",
            "generated_at": now,
            "source_engine1_generated_at": now,
            "source_engine1_fresh": True,
            "btc_gate": {"active": True, "direction": "bullish"},
            "selected_top_10": [{
                "symbol": "PF_TESTUSD", "direction": "bullish",
                "candidate_id": "test-candidate",
            }],
            "market_context": {},
        }
        live = {
            "allowed": False, "reason": "btc_hourly_rsi_signal_misaligned",
            "btc_direction": "bullish",
        }
        state = {"resolved_candidates": {}, "candidate_windows": {"old": {}}}
        with patch.object(runner, "load_json", side_effect=[
                (document, None), ({"events": []}, None),
                ({"events": []}, None), ({}, None), (state, None)]), \
             patch.object(runner, "engine2_handoff_is_fresh", return_value=True), \
             patch.object(runner, "KrakenPublicClient"), \
             patch.object(runner, "_engine2_signal_live_market_window", return_value=live), \
             patch.object(runner, "save_json") as save, \
             patch.object(runner, "_refresh_telegram_market_window_button") as refresh, \
             patch.object(runner, "_save_engine2_signal_state_if_changed") as save_state, \
             patch.object(runner, "_save_engine2_signal_status_if_due") as status, \
             patch.object(runner, "EntryTradePlanner") as planner:
            runner.run_engine2_signal_cycle("token", "owner/repo")
        closed = save.call_args.args[1]
        self.assertFalse(closed["btc_gate"]["active"])
        self.assertEqual(closed["selected_top_10"], [])
        self.assertFalse(closed["source_engine1_fresh"])
        refresh.assert_called_once_with(closed, "token", "owner/repo")
        save_state.assert_called_once()
        self.assertEqual(save_state.call_args.args[0]["candidate_windows"], {})
        status.assert_called_once()
        self.assertEqual(status.call_args.args[0]["reason"], live["reason"])
        planner.assert_not_called()


    def test_engine2_signal_does_not_start_market_or_entry_scan_when_engine2_list_is_empty(self):
        document = {
            "generated_at": datetime.now(timezone.utc).isoformat(),
            "source_engine1_generated_at": datetime.now(timezone.utc).isoformat(),
            "btc_gate": {"active": False, "direction": None},
            "selected_top_10": [],
        }
        state = {"resolved_candidates": {}, "candidate_windows": {"old": {"symbol": "PF_OLDUSD"}}}
        with patch.object(runner, "load_json", side_effect=[(document, None), ({"events": []}, None), ({"events": []}, None), (state, None)]), \
             patch.object(runner, "save_json") as save, \
             patch.object(runner, "_save_engine2_signal_status_if_due") as status, \
             patch.object(runner, "KrakenPublicClient") as market, \
             patch.object(runner, "EntryTradePlanner") as planner:
            runner.run_engine2_signal_cycle("token", "owner/repo")
        market.assert_not_called()
        planner.assert_not_called()
        status.assert_called_once()
        persisted_state = save.call_args.args[1]
        self.assertEqual(persisted_state["candidate_windows"], {})
