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
        "daily_trend": {"return_24h_pct": 1.0},
        "timeframes": {"1h": {"momentum_pct": {"6bar": 0.5}}},
        "discovery_1h_candles": [
            {"time": now_ms - 89 * 3600000 + i * 3600000, "open": 100.0,
             "high": 100.2, "low": 99.8, "close": 100.1, "volume": 1000.0}
            for i in range(90)
        ],
    }

from nexus.independent_runner import (
    MAX_ACTIVE_CANDIDATES,
    MAX_ENGINE1_AGE_SECONDS,
    INTERVALS,
    _candidate_key,
    _candidate_swing_box_status,
    _signal_key,
    _signal_cooldown_active,
    _symbol_cooldown_active,
    _pending_event_is_current_candidate,
    _is_final_signal_resolution,
    _dispatch_engine2_refill,
    _btc_final_signal_gate,
    _engine3_live_market_window,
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
    run_engine3_cycle,
    supplement_missing_engine1_futures_data,
)



class SMCSupportResistancePersistenceTests(unittest.TestCase):
    def setUp(self):
        self.now = datetime.now(timezone.utc)
        self.now_ms = int(self.now.timestamp() * 1000)
        self.candidate = {
            "symbol": "PF_KEEPUSD", "direction": "bullish",
            "daily_return_24h_pct": 1.0, "change_6h_pct": 0.5,
            "swing_setup": {
                "qualified": True, "timeframe": "1h", "location": "1h_support",
                "allowed_price_box_low": 99.5, "allowed_price_box_high": 100.5,
                "current_price": 100.1, "atr": 1.0,
                "level_position": {"eligible": True, "state": "inside_box"},
            },
        }
        self.context = {"assets": {"PF_KEEPUSD": {
            "symbol": "PF_KEEPUSD", "data_status": "ok", "last_price": 100.1,
            "daily_trend": {"return_24h_pct": 2.0},
            "timeframes": {"1h": {"momentum_pct": {"6bar": 1.0}}},
            "discovery_1h_candles": [
                {"time": self.now_ms - 89 * 3600000 + i * 3600000, "open": 100.0,
                 "high": 100.2, "low": 99.8, "close": 100.1, "volume": 1000.0}
                for i in range(90)
            ],
        }}}
        self.fatigue = patch(
            "nexus.independent_runner.evaluate_hourly_fatigue",
            return_value={"status": "healthy", "blocked": False, "score": 0},
        )
        self.fatigue.start()
        self.addCleanup(self.fatigue.stop)
        self.rsi = patch("nexus.independent_runner._rsi_signal_pair", return_value=(60.0, 50.0))
        self.rsi.start()
        self.addCleanup(self.rsi.stop)

    def test_candidate_persists_beyond_two_hours_while_inside_original_box(self):
        later = self.now + timedelta(hours=2, minutes=30)
        later_ms = int(later.timestamp() * 1000)
        with patch.object(runner, "utc_now", return_value=later):
            selected = _merge_level_box_candidate_retention(
                [], [self.candidate], self.context, "bullish", later_ms
            )
        self.assertEqual(len(selected), 1)
        self.assertTrue(selected[0]["retained"])
        self.assertEqual(
            selected[0]["retention_policy"],
            "while_original_1h_box_contains_live_price_and_asset_1h_rsi_is_aligned_and_fatigue_is_healthy",
        )
        self.assertNotIn("retention_expires_at_ms", selected[0])

    def test_candidate_is_removed_immediately_when_price_exits_original_box(self):
        self.context["assets"]["PF_KEEPUSD"]["last_price"] = 101.0
        with patch.object(runner, "utc_now", return_value=self.now):
            selected = _merge_level_box_candidate_retention(
                [], [self.candidate], self.context, "bullish", self.now_ms
            )
        self.assertEqual(selected, [])

    def test_valid_retained_candidates_cannot_be_displaced_by_new_high_rank_coin(self):
        previous = []
        assets = {}
        for index in range(20):
            symbol = f"PF_OLD{index:02d}USD"
            row = copy.deepcopy(self.candidate)
            row["symbol"] = symbol
            row["daily_return_24h_pct"] = 1.0
            previous.append(row)
            asset_row = copy.deepcopy(self.context["assets"]["PF_KEEPUSD"])
            asset_row.update({
                "symbol": symbol,
                "daily_trend": {"return_24h_pct": 1.0},
            })
            assets[symbol] = asset_row
        fresh = copy.deepcopy(self.candidate)
        fresh["symbol"] = "PF_NEWUSD"
        fresh["daily_return_24h_pct"] = 100.0
        new_asset = copy.deepcopy(self.context["assets"]["PF_KEEPUSD"])
        new_asset.update({
            "symbol": "PF_NEWUSD",
            "daily_trend": {"return_24h_pct": 100.0},
        })
        assets["PF_NEWUSD"] = new_asset
        with patch.object(runner, "utc_now", return_value=self.now):
            selected = _merge_level_box_candidate_retention(
                [fresh], previous, {"assets": assets}, "bullish", self.now_ms
            )
        self.assertEqual(len(selected), 20)
        self.assertEqual(
            {item["symbol"] for item in selected},
            {item["symbol"] for item in previous},
        )
        self.assertTrue(all(item["retained"] for item in selected))

    def test_retained_candidate_ties_use_12h_opportunity_quality_score(self):
        candidates = []
        assets = {}
        for symbol, adx, er, plus, minus in (
            ("PF_WEAKUSD", 10.0, 0.2, 10.0, 30.0),
            ("PF_STRONGUSD", 40.0, 1.0, 30.0, 10.0),
        ):
            row = copy.deepcopy(self.candidate)
            row["symbol"] = symbol
            row["daily_return_24h_pct"] = 1.0
            row["swing_setup"]["zone_score"] = 50.0
            candidates.append(row)
            asset_row = copy.deepcopy(self.context["assets"]["PF_KEEPUSD"])
            asset_row.update({
                "symbol": symbol,
                "daily_trend": {
                    "return_24h_pct": 1.0, "adx14": adx,
                    "efficiency_ratio_14d": er,
                    "plus_di14": plus, "minus_di14": minus,
                },
                "timeframes": {
                    "1h": {
                        "momentum_pct": {"6bar": 0.5},
                        "dmi_adx14": {"adx": adx, "plus_di": plus, "minus_di": minus},
                        "efficiency_ratio_14": er,
                    },
                    "4h": {"direction": "bullish", "trend_score": 50.0},
                },
            })
            assets[symbol] = asset_row
        context = {"assets": assets}
        with patch.object(runner, "utc_now", return_value=self.now):
            selected = _merge_level_box_candidate_retention(
                candidates, [], context, "bullish", self.now_ms
            )
        self.assertEqual(
            [item["symbol"] for item in selected],
            ["PF_STRONGUSD", "PF_WEAKUSD"],
        )
        self.assertGreater(
            selected[0]["opportunity"]["components"]["adx"],
            selected[1]["opportunity"]["components"]["adx"],
        )

    def test_retained_candidates_use_12h_opportunity_score_not_daily_or_six_hour_returns(self):
        candidates = []
        assets = {}
        for symbol, daily, six_hour, zone_score in (
            ("PF_AUSD", 1.0, 90.0, 95.0),
            ("PF_BUSD", 3.0, 1.0, 10.0),
            ("PF_CUSD", 2.0, 50.0, 40.0),
        ):
            row = copy.deepcopy(self.candidate)
            row["symbol"] = symbol
            row["swing_setup"]["zone_score"] = zone_score
            row["daily_return_24h_pct"] = daily
            row["change_6h_pct"] = six_hour
            candidates.append(row)
            asset_row = copy.deepcopy(self.context["assets"]["PF_KEEPUSD"])
            asset_row.update({
                "symbol": symbol, "daily_trend": {"return_24h_pct": daily},
                "timeframes": {"1h": {"momentum_pct": {"6bar": six_hour}}},
            })
            assets[symbol] = asset_row
        context = {"assets": assets}
        def score_by_box(asset, direction, zone, max_volume, median_range):
            score = float(zone.get("zone_score") or 0.0)
            return {
                "score": score, "score_type": "uncalibrated_12h_opportunity_score",
                "forward_opportunity_score": score,
                "components": {"structural_room": score / 2},
            }
        with patch.object(runner, "utc_now", return_value=self.now), \
             patch("nexus.independent_runner._nexus_12h_opportunity_score",
                   side_effect=score_by_box):
            selected = _merge_level_box_candidate_retention(
                candidates, [], context, "bullish", self.now_ms
            )
        self.assertEqual([item["symbol"] for item in selected],
                         ["PF_AUSD", "PF_CUSD", "PF_BUSD"])
        self.assertTrue(all(
            item["selection_priority"] == "12h_forward_opportunity_score"
            for item in selected
        ))

    def test_asset_rsi_alignment_remains_required_during_persistence(self):
        with patch.object(runner, "utc_now", return_value=self.now), \
             patch("nexus.independent_runner._rsi_signal_pair", return_value=(45.0, 55.0)):
            selected = _merge_level_box_candidate_retention(
                [], [self.candidate], self.context, "bullish", self.now_ms
            )
        self.assertEqual(selected, [])

    def test_asset_fatigue_remains_required_during_persistence(self):
        with patch.object(runner, "utc_now", return_value=self.now), \
             patch("nexus.independent_runner.evaluate_hourly_fatigue",
                   return_value={"status": "blocked", "blocked": True, "score": 90}):
            selected = _merge_level_box_candidate_retention(
                [], [self.candidate], self.context, "bullish", self.now_ms
            )
        self.assertEqual(selected, [])

    def test_retained_candidate_refreshes_technical_rating_from_latest_snapshot(self):
        current_rating = {"status": "ok", "ratings": {"1h": "BULLISH"}}
        self.context["assets"]["PF_KEEPUSD"]["technical_rating"] = current_rating
        stale = copy.deepcopy(self.candidate)
        stale["technical_rating"] = {}
        with patch.object(runner, "utc_now", return_value=self.now):
            selected = _merge_level_box_candidate_retention(
                [], [stale], self.context, "bullish", self.now_ms
            )
        self.assertEqual(len(selected), 1)
        self.assertEqual(selected[0]["technical_rating"], current_rating)

    def test_fresh_recalculated_box_does_not_move_a_retained_candidate_boundary(self):
        fresh = copy.deepcopy(self.candidate)
        fresh["swing_setup"]["allowed_price_box_low"] = 99.0
        fresh["swing_setup"]["allowed_price_box_high"] = 101.0
        with patch.object(runner, "utc_now", return_value=self.now):
            selected = _merge_level_box_candidate_retention(
                [fresh], [self.candidate], self.context, "bullish", self.now_ms
            )
        self.assertEqual(len(selected), 1)
        self.assertTrue(selected[0]["retained"])
        self.assertEqual(selected[0]["swing_setup"]["allowed_price_box_low"], 99.5)
        self.assertEqual(selected[0]["swing_setup"]["allowed_price_box_high"], 100.5)

    def test_new_and_existing_same_zone_share_the_persistent_candidate(self):
        fresh = copy.deepcopy(self.candidate)
        with patch.object(runner, "utc_now", return_value=self.now):
            selected = _merge_level_box_candidate_retention(
                [fresh], [self.candidate], self.context, "bullish", self.now_ms
            )
        self.assertEqual(len(selected), 1)
        self.assertTrue(selected[0]["retained"])
        self.assertNotIn("smc_15m_breakout", selected[0])


class AutomaticSignalGateTests(unittest.TestCase):
    def test_engine3_requires_live_btc_market_window_to_match_engine2_handoff(self):
        client = object()
        handoff = {"active": True, "direction": "bullish"}
        with patch("nexus.independent_runner._btc_final_signal_gate",
                   return_value={"allowed": True, "btc_direction": "bullish"}):
            self.assertTrue(_engine3_live_market_window(client, handoff)["allowed"])
        with patch("nexus.independent_runner._btc_final_signal_gate",
                   return_value={"allowed": False, "reason": "btc_hourly_rsi_signal_misaligned",
                                 "btc_direction": "bullish"}):
            closed = _engine3_live_market_window(client, handoff)
        self.assertFalse(closed["allowed"])
        self.assertEqual(closed["reason"], "btc_hourly_rsi_signal_misaligned")
        with patch("nexus.independent_runner._btc_final_signal_gate",
                   return_value={"allowed": True, "btc_direction": "bearish"}):
            changed = _engine3_live_market_window(client, handoff)
        self.assertFalse(changed["allowed"])
        self.assertEqual(changed["reason"], "btc_live_direction_changed_since_engine2_handoff")

    def test_engine3_rejects_a_closed_engine2_market_window_without_live_data(self):
        with patch("nexus.independent_runner._btc_final_signal_gate") as live_check:
            result = _engine3_live_market_window(object(), {"active": False, "direction": "bullish"})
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
        self.assertIn("جهت شکست و جهت مجاز بازار: صعودی / BUY", report)
        self.assertIn("زمان کندل شکست:", report)
        self.assertIn("Technical Rating ALL [5m,15m,30m,1h,4h,1d]", report)
        self.assertIn("MACD [5m,15m,30m,1h,4h,1d]", report)
        self.assertIn("90000 تا 91000", report)

    def test_btc_summary_uses_the_same_authoritative_regime_as_the_scan_gate(self):
        context = {"btc": {
            "daily_trend": {"trend_stage": "developing"},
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
        self.assertEqual(summary["smc_15m_status"], "no_valid_breakout")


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

    def test_engine3_status_writer_skips_clock_and_price_only_changes(self):
        old_signature = runner._LAST_ENGINE3_STATUS_SIGNATURE
        old_published_at = runner._LAST_ENGINE3_STATUS_PUBLISHED_AT
        try:
            runner._LAST_ENGINE3_STATUS_SIGNATURE = None
            runner._LAST_ENGINE3_STATUS_PUBLISHED_AT = 0.0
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
                self.assertTrue(runner._save_engine3_status_if_due(
                    status, "token", "owner/repo", "status"
                ))
                clock_and_price_only = json.loads(json.dumps(status))
                clock_and_price_only["checked_at"] = "t2"
                clock_and_price_only["plans"][0]["live_price"] = 101.0
                self.assertFalse(runner._save_engine3_status_if_due(
                    clock_and_price_only, "token", "owner/repo", "status"
                ))
                actionable_change = json.loads(json.dumps(clock_and_price_only))
                actionable_change["plans"][0]["status"] = "setup_ready"
                self.assertTrue(runner._save_engine3_status_if_due(
                    actionable_change, "token", "owner/repo", "status"
                ))
                runner._LAST_ENGINE3_STATUS_PUBLISHED_AT = 0.0
                self.assertTrue(runner._save_engine3_status_if_due(
                    actionable_change, "token", "owner/repo", "status"
                ))
                self.assertEqual(save.call_count, 3)
        finally:
            runner._LAST_ENGINE3_STATUS_SIGNATURE = old_signature
            runner._LAST_ENGINE3_STATUS_PUBLISHED_AT = old_published_at

    def test_engine3_state_writer_skips_updated_at_only_changes(self):
        previous = {
            "schema_version": "nexus.engine3.state.v1",
            "updated_at": "t1", "resolved_candidates": {},
            "candidate_windows": {},
        }
        changed_clock = dict(previous, updated_at="t2")
        with patch.object(runner, "save_json") as save:
            self.assertFalse(runner._save_engine3_state_if_changed(
                changed_clock, previous, "token", "owner/repo", "state"
            ))
            changed_state = dict(changed_clock, candidate_windows={"candidate-1": {"symbol": "PF_TESTUSD"}})
            self.assertTrue(runner._save_engine3_state_if_changed(
                changed_state, previous, "token", "owner/repo", "state"
            ))
            save.assert_called_once()

    def test_candidate_level_window_allows_early_departure_but_not_overextension(self):
        candidate = {
            "direction": "bullish",
            "swing_setup": {
                "price_box_atr_timeframe": "1h",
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
                "price_box_atr_timeframe": "1h",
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

    def test_engine3_refresh_interval_matches_full_twenty_candidate_cycle(self):
        self.assertEqual(INTERVALS["engine3"], 30)

    def test_candidate_rows_use_source_key_and_allow_duplicate_symbols(self):
        first = {"symbol": "PF_DUPUSD", "source_key": "daily_basket", "direction": "bullish"}
        second = {"symbol": "PF_DUPUSD", "source_key": "weekly_basket", "direction": "bullish"}
        self.assertNotEqual(_candidate_key(first), _candidate_key(second))
        self.assertEqual(_signal_key(first), _signal_key(second))

    def test_duplicate_signal_cooldown_is_symbol_wide_for_exactly_one_hour(self):
        now = datetime(2026, 12, 16, 12, 0, tzinfo=timezone.utc)
        events = [{
            "symbol": "PF_DUPUSD", "direction": "bullish",
            "signal_at": (now - timedelta(minutes=59)).isoformat(),
        }]
        self.assertTrue(_signal_cooldown_active(events, "PF_DUPUSD", "bullish", now))
        self.assertTrue(_signal_cooldown_active(events, "PF_DUPUSD", "bearish", now))
        self.assertFalse(_signal_cooldown_active(events, "PF_OTHERUSD", "bearish", now))
        events[0]["signal_at"] = (now - timedelta(hours=1)).isoformat()
        self.assertFalse(_signal_cooldown_active(events, "PF_DUPUSD", "bullish", now))
        self.assertFalse(_signal_cooldown_active(events, "PF_DUPUSD", "bearish", now))

    def test_symbol_cooldown_survives_archive_clear_and_expires_after_one_hour(self):
        now = datetime(2026, 12, 16, 12, 0, tzinfo=timezone.utc)
        cooldowns = {"PF_DUPUSD": (now - timedelta(minutes=59)).isoformat()}
        self.assertTrue(_symbol_cooldown_active(cooldowns, "PF_DUPUSD", now))
        self.assertFalse(_symbol_cooldown_active(cooldowns, "PF_OTHERUSD", now))
        cooldowns["PF_DUPUSD"] = (now - timedelta(hours=1)).isoformat()
        self.assertFalse(_symbol_cooldown_active(cooldowns, "PF_DUPUSD", now))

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
            "engine3_invalidated", "five_hour_engine3_entry_window_expired",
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
    def test_engine3_can_dispatch_engine2_to_refill_invalidated_candidates(self, post):
        response = post.return_value
        response.status_code = 204
        self.assertTrue(_dispatch_engine2_refill("token", "owner/repo"))
        post.assert_called_once()
        args, kwargs = post.call_args
        self.assertEqual(args[0], "https://api.github.com/repos/owner/repo/actions/workflows/nexus-engine2.yml/dispatches")
        self.assertEqual(kwargs["json"], {"ref": "main"})
        self.assertEqual(kwargs["timeout"], 30)

    @patch("nexus.independent_runner.requests.post")
    def test_engine1_package_dispatches_engine2_with_force_reselect_only_when_requested(self, post):
        post.return_value.status_code = 204
        self.assertTrue(_dispatch_engine2_refill("token", "owner/repo", force_reselect=True))
        self.assertEqual(
            post.call_args.kwargs["json"],
            {"ref": "main", "inputs": {"force_reselect": "true"}},
        )

    def test_engine3_receives_at_most_the_final_twenty_engine2_candidates(self):
        self.assertEqual(MAX_ACTIVE_CANDIDATES, 20)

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
                "pivot_timeframe": "1h", "price_box_atr_timeframe": "1h",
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
            "selected_top_20": [], "all_asset_evaluations": [],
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
            ({"resolved_candidates": {}, "candidate_windows": {}}, "engine3-state-sha"),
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
        self.assertEqual(documents[-1]["selected_top_20"], [])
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
                "pivot_timeframe": "1h", "price_box_atr_timeframe": "1h",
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
            "selected_top_20": [], "all_asset_evaluations": [evaluation],
            "eligible_count": 0, "universe_count": 1,
        }
        engine_class._btc_gate.return_value = raw_result["btc_gate"]
        engine_class.return_value.run.return_value = raw_result
        previous = {"btc_hourly_direction": "bullish", "active_candidates": [old_candidate],
                    "resolved_blocks": {}}
        with patch("nexus.independent_runner.load_json", side_effect=[
            (context, "engine1-sha"), (previous, "engine2-sha"),
            ({"resolved_candidates": {}, "candidate_windows": {}}, "engine3-state-sha"),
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
            "qualified": True, "timeframe": "1h", "location": "1h_support",
            "pivot_timeframe": "engine3", "price_box_atr_timeframe": "1h",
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
            "selected_top_20": [eligible_again],
            "all_asset_evaluations": [eligible_again],
            "eligible_count": 1, "universe_count": 1,
        }
        engine_class._btc_gate.return_value = raw_result["btc_gate"]
        engine_class.return_value.run.return_value = raw_result
        previous = {"btc_hourly_direction": "bullish", "active_candidates": [old_candidate],
                    "resolved_blocks": {}}
        with patch("nexus.independent_runner.load_json", side_effect=[
            (context, "engine1-sha"), (previous, "engine2-sha"),
            ({"resolved_candidates": {}, "candidate_windows": {}}, "engine3-state-sha"),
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
    def test_engine2_propagates_engine3_live_swing_box_exit_block(
        self, fresh_check, supplement, engine_class, save, send
    ):
        now = datetime.now(timezone.utc)
        old_box = {
            "qualified": True, "timeframe": "1h", "location": "1h_support",
            "pivot_timeframe": "engine3", "price_box_atr_timeframe": "1h",
            "allowed_price_box_low": 99.0, "allowed_price_box_high": 101.0,
            "supply_demand_zone_low": 99.5, "supply_demand_zone_high": 100.5,
        }
        candidate = {
            "candidate_id": "exit-from-engine3", "source_key": "PF_EXITUSD",
            "symbol": "PF_EXITUSD", "direction": "bullish", "score": 80.0,
            "swing_setup": dict(old_box),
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
            "selected_top_20": [candidate],
            "all_asset_evaluations": [{
                key: value for key, value in candidate.items() if key != "candidate_id"
            } | {"eligible": True}],
            "eligible_count": 1, "universe_count": 1,
        }
        engine_class._btc_gate.return_value = raw_result["btc_gate"]
        engine_class.return_value.run.return_value = raw_result
        previous = {"btc_hourly_direction": "bullish", "active_candidates": [candidate],
                    "resolved_blocks": {}}
        engine3_state = {"resolved_candidates": {
            "exit-from-engine3": {
                "symbol": "PF_EXITUSD", "direction": "bullish",
                "reason": "swing_box_exit",
                "resolved_at": (now - timedelta(minutes=2)).isoformat(),
                "swing_setup": dict(old_box),
            },
        }, "candidate_windows": {}}
        with patch("nexus.independent_runner.load_json", side_effect=[
            (context, "engine1-sha"), (previous, "engine2-sha"),
            (engine3_state, "engine3-state-sha"),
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
    def test_engine2_allows_reentry_after_a_new_1h_pivot_forms(
        self, fresh_check, supplement, engine_class, save, send
    ):
        now = datetime.now(timezone.utc)
        old_box = {
            "qualified": True, "timeframe": "1h", "location": "1h_support",
            "pivot_timeframe": "engine3", "price_box_atr_timeframe": "1h",
            "allowed_price_box_low": 99.0, "allowed_price_box_high": 101.0,
            "supply_demand_zone_low": 99.5, "supply_demand_zone_high": 100.5,
            "pivot_price": 100.0, "pivot_age_bars": 7,
        }
        new_box = dict(old_box, pivot_age_bars=2)
        evaluation = {
            "source_key": "PF_EXITUSD", "symbol": "PF_EXITUSD", "direction": "bullish",
            "eligible": True, "score": 90.0, "swing_setup": new_box,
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
            "selected_top_20": [evaluation], "all_asset_evaluations": [evaluation],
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
            ({"resolved_candidates": {}, "candidate_windows": {}}, "engine3-state-sha"),
        ]):
            run_engine2_cycle("token", "owner/repo")
        documents = [call.args[1] for call in save.call_args_list
                     if call.args[0] == "data/engine2_candidates.json"]
        self.assertTrue(documents)
        self.assertEqual(documents[-1]["selected_count"], 1)
        self.assertEqual(documents[-1]["selected_top_20"][0]["swing_setup"]["pivot_age_bars"], 2)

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
                "pivot_timeframe": "1h", "price_box_atr_timeframe": "1h",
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
            "selected_top_20": [], "all_asset_evaluations": [],
            "eligible_count": 0, "universe_count": 1,
        }
        engine_class._btc_gate.return_value = raw_result["btc_gate"]
        engine_class.return_value.run.return_value = raw_result
        previous = {"btc_hourly_direction": "bullish", "active_candidates": [old_candidate],
                    "resolved_blocks": {}}
        with patch("nexus.independent_runner.load_json", side_effect=[
            (context, "engine1-sha"), (previous, "engine2-sha"),
            ({"resolved_candidates": {}, "candidate_windows": {}}, "engine3-state-sha"),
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
    def test_engine2_drops_triggered_candidate_when_it_falls_outside_latest_top20(
        self, fresh_check, supplement, engine_class, save, send
    ):
        now = datetime.now(timezone.utc)
        candidate = {
            "candidate_id": "triggered-outside-top20",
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
            "selected_top_20": [],
            "all_asset_evaluations": [],
            "eligible_count": 0, "universe_count": 1,
        }
        engine_class._btc_gate.return_value = raw_result["btc_gate"]
        engine_class.return_value.run.return_value = raw_result
        previous = {"active_candidates": [candidate], "resolved_blocks": {}}
        engine3_state = {"resolved_candidates": {}, "candidate_windows": {
            candidate["candidate_id"]: {"first_seen_at": candidate["first_seen_at"],
                "expires_at": candidate["expires_at"], "pending_15m_trigger": pending}
        }}
        with patch("nexus.independent_runner.load_json", side_effect=[
            (context, "engine1-sha"), (previous, "engine2-sha"),
            (engine3_state, "engine3-state-sha"),
        ]):
            run_engine2_cycle("token", "owner/repo")
        documents = [call.args[1] for call in save.call_args_list
                     if call.args[0] == "data/engine2_candidates.json"]
        self.assertTrue(documents)
        self.assertEqual(documents[-1]["selected_count"], 0)
        self.assertEqual(documents[-1]["selected_top_20"], [])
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

    def test_signal_requires_three_triggers_and_live_market_price(self):
        self.assertTrue(live_entry_confirmed(self.plan(), 100.0))
        self.assertFalse(live_entry_confirmed(self.plan(), None))
        self.assertTrue(live_entry_confirmed(self.plan(), 101.0))

    def test_no_signal_when_any_one_of_three_technical_confirmations_is_missing(self):
        for key in ("15m_trigger", "5m_alignment", "1m_macd_alignment"):
            plan = self.plan()
            plan[key] = {"confirmed": False}
            self.assertFalse(live_entry_confirmed(plan, 100.0), key)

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
            ["current_assets", "market_report", "show_top20", "entry_points", "full_scan", "signal_archive", "clear_signal_archive", "market_window_status"],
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
            "volume_ratio_5m": 1.35, "volume_confirmation_floor": 0.75,
            "volume_ratio_15m": 1.60, "volume_participation_15m_confirmed": True,
            "risk_reward": {"tp1": 1.8}, "nearest_target_reward_risk": 1.8,
            "minimum_signal_reward_risk": 1.0,
            "planned_entry": 99.0, "planned_entry_zone": {"low": 98.8, "high": 99.2},
            "five_minute_trend_confirmed": True, "five_minute_volume_confirmed": True,
            "entry_confluence_checks": {"macd": True, "sqzmom": True},
            "macd_confirmation": "momentum_rising", "sqzmom_confirmation": "histogram_rising",
            "btc_final_check": {"allowed": True, "reason": "btc_30m_smc_fatigue_and_rsi_confirmed",
                                "btc_direction": "bullish", "direction_source": "latest_BTC_30m_SMC_breakout",
                                "hourly_fatigue_guard": {"status": "healthy", "blocked": False},
                                "rsi_1h": {"status": "ok", "value": 60.0, "signal": 55.0, "allowed": True}},
            "technical_rating": {"5m": "BULLISH", "15m": "NEUTRAL", "30m": "BEARISH",
                                 "1h": "BULLISH", "4h": "BULLISH", "1d": "BEARISH"},
            "btc_market": snapshot,
            "gold_market": {**snapshot, "symbol": "PF_XAUTUSD"},
            "asset_market": {**snapshot, "symbol": "PF_TESTUSD"},
        }
        message = _signal_message(event)
        self.assertIn("🟢 PF_TESTUSD | خستگی ۱H: نامشخص | رشد روزانه: ناموجود | رشد ساعتی: ناموجود", message)
        self.assertNotIn("امتیاز:", message)
        self.assertNotIn("81.5/100", message)
        self.assertIn("🟢🟡🔴", message)
        self.assertIn("بیت‌کوین", message)
        self.assertIn("طلا / XAUT", message)
        self.assertNotIn("ارز سیگنال", message)
        self.assertIn("مجوز نهایی BTC (شکست SMC ۳۰دقیقه + خستگی جهت‌دار ۱H + RSI/سیگنال ۱H): تأیید شد", message)
        self.assertIn("RSI: 60.0 | سیگنال: 55.0", message)
        self.assertIn("RSI(14) یک‌ساعته ارز PF_TESTUSD: 56.0", message)
        self.assertIn("RSI(14) یک‌ساعته بیت‌کوین: 56.0", message)
        self.assertIn("شیب دو نوک هیستوگرام MACD 15M: two_bar_tip_slope_up", message)
        self.assertIn("شیب دو نوک هیستوگرام MACD 5M: two_bar_tip_slope_up", message)
        self.assertIn("شیب دو نوک هیستوگرام MACD 1M: two_bar_tip_slope_up", message)
        self.assertNotIn("حجم تریگر 15M:", message)
        self.assertIn("نسبت سود به ریسک هدف‌ها: TP1 1.80R", message)
        self.assertIn("محدوده مرجع اولیه: 98.8 تا 99.2", message)
        self.assertIn("وضعیت تأیید ستاپ موتور سوم: تکمیل شده", message)
        self.assertNotIn("SQZMOM", message)
        self.assertIn("MACD", message)
        self.assertIn("RSI(14)", message)
        self.assertNotIn("ADX", message)
        self.assertNotIn("ATR", message)
        self.assertNotIn("محرک ورود:", message)

    def _run_btc_final_gate(self, profile=None, direction="bullish", stale_hours=1,
                            fatigue_result=None, smc_direction=None, smc_event=True,
                            rsi_aligned=True):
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
        client.get_candles.side_effect = lambda symbol, timeframe, lookback_hours: (
            closed_30m if timeframe == "30m" else closed_1h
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
        if rsi_aligned:
            rsi_pair = (60.0, 50.0) if direction == "bullish" else (40.0, 50.0)
        else:
            rsi_pair = (40.0, 50.0) if direction == "bullish" else (60.0, 50.0)
        with patch("nexus.independent_runner._closed_candles", side_effect=lambda raw, interval, now: raw):
            with patch("nexus.smc_breakout.latest_smc_breakout", return_value=breakout):
                with patch("nexus.independent_runner.evaluate_hourly_fatigue", return_value=fatigue_result):
                    with patch("nexus.independent_runner._rsi_signal_pair", return_value=rsi_pair):
                        return _btc_final_signal_gate(client, direction)

    def test_btc_final_gate_revalidates_live_30m_smc_and_1h_fatigue(self):
        result = self._run_btc_final_gate(direction="bullish", smc_direction="bullish")
        self.assertTrue(result["allowed"])
        self.assertEqual(result["btc_direction"], "bullish")
        self.assertEqual(result["direction_source"], "latest_BTC_30m_SMC_breakout")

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

    def test_btc_final_gate_requires_directional_1h_rsi_signal_alignment(self):
        for direction in ("bullish", "bearish"):
            allowed = self._run_btc_final_gate(direction=direction, rsi_aligned=True)
            blocked = self._run_btc_final_gate(direction=direction, rsi_aligned=False)
            self.assertTrue(allowed["allowed"], allowed)
            self.assertFalse(blocked["allowed"], blocked)
            self.assertEqual(blocked["reason"], "btc_hourly_rsi_signal_misaligned")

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


    @patch("nexus.independent_runner.EntryTradePlanner")
    @patch("nexus.independent_runner.save_json")
    @patch("nexus.independent_runner.send_telegram", return_value=True)
    def test_engine3_never_plans_from_a_stale_engine2_handoff(self, send, save, planner_class):
        candidate = {"candidate_id": "stale-1", "symbol": "PF_TESTUSD", "direction": "bearish"}
        stale = (datetime.now(timezone.utc) - timedelta(minutes=31)).isoformat()
        with patch("nexus.independent_runner.load_json", side_effect=[
            ({
                "selected_top_20": [candidate],
                "generated_at": stale,
                "source_engine1_generated_at": stale,
                "source_engine1_fresh": True,
                "btc_gate": {"active": True, "direction": "bearish", "stage": "early"},
            }, "engine2-sha"),
            ({"events": []}, "archive-sha"),
            ({"events": []}, "pending-sha"),
            ({}, "window-history-sha"),
            ({"resolved_candidates": {}, "candidate_windows": {}}, "engine3-state-sha"),
        ]):
            run_engine3_cycle("token", "owner/repo")
        planner_class.assert_not_called()
        send.assert_not_called()
        statuses = [call.args[1] for call in save.call_args_list
                    if call.args[0] == "data/engine3_status.json"]
        self.assertEqual(statuses[-1]["reason"], "engine2_handoff_stale")
        self.assertEqual(statuses[-1]["candidate_count"], 0)
        self.assertEqual(statuses[-1]["paused_candidate_count"], 0)
        self.assertEqual(statuses[-1]["plans"], [])

    def test_candidate_swing_box_departure_uses_box_center_atr(self):
        candidate = {
            "direction": "bullish",
            "swing_setup": {
                "price_box_atr_timeframe": "1h",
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
    def test_engine3_does_not_invalidate_candidate_only_for_leaving_1h_swing_box(
        self, send, save, planner_class, prices
    ):
        now = datetime.now(timezone.utc).isoformat()
        candidate = {
            "candidate_id": "exit-live-1", "symbol": "PF_EXITUSD",
            "direction": "bullish", "score": 80.0,
            "swing_setup": {
                "pivot_timeframe": "1h", "price_box_atr_timeframe": "1h",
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
            "entry_setup_confirmed": False, "swing_setup": {"price_box_atr_timeframe": "1h", "allowed_price_box_low": 99.0, "allowed_price_box_high": 101.0, "atr": 1.0, "level_position": {"state": "overextended", "moving_toward_signal": False}}, "entry": 100.0, "stop_loss": 98.0,
            "targets": {"tp1": 105.0},
        }]}
        old_signature = runner._LAST_ENGINE3_STATUS_SIGNATURE
        old_published = runner._LAST_ENGINE3_STATUS_PUBLISHED_AT
        runner._LAST_ENGINE3_STATUS_SIGNATURE = None
        runner._LAST_ENGINE3_STATUS_PUBLISHED_AT = 0.0
        try:
            with patch("nexus.independent_runner.load_json", side_effect=[
                ({"generated_at": now, "source_engine1_generated_at": now,
                  "source_engine1_fresh": True, "selected_top_20": [candidate],
                  "btc_gate": {"active": True, "direction": "bullish", "stage": "persistent"}},
                 "engine2-sha"),
                ({"events": []}, "archive-sha"),
                ({"events": []}, "pending-sha"),
                ({"resolved_candidates": {}, "candidate_windows": {}}, "state-sha"),
            ]):
                run_engine3_cycle("token", "owner/repo")
        finally:
            runner._LAST_ENGINE3_STATUS_SIGNATURE = old_signature
            runner._LAST_ENGINE3_STATUS_PUBLISHED_AT = old_published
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
    def test_engine3_blocks_candidate_when_asset_fatigue_is_unknown(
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
              "source_engine1_fresh": True, "selected_top_20": [candidate],
              "btc_gate": {"active": True, "direction": "bullish",
                           "hourly_fatigue_guard": {"status": "healthy", "blocked": False}}}, "engine2"),
            ({"events": []}, "archive"),
            ({"events": []}, "pending"),
            ({"resolved_candidates": {}, "candidate_windows": {}}, "state"),
        ]):
            with patch("nexus.independent_runner._live_asset_level_rsi_gate", return_value={"allowed": True, "reason": "unit_test_live_asset_gate_passed"}):
                        run_engine3_cycle("token", "owner/repo")
        send.assert_not_called()
        statuses = [call.args[1] for call in save.call_args_list
                    if call.args[0] == "data/engine3_status.json"]
        self.assertEqual(statuses[-1]["plans"][0]["status"], "blocked_fatigue")
        self.assertIn("fatigue", statuses[-1]["plans"][0]["signal_gate_status"])

    @patch("nexus.independent_runner._load_ticker_prices", return_value={})
    @patch("nexus.independent_runner.EntryTradePlanner")
    @patch("nexus.independent_runner.save_json")
    @patch("nexus.independent_runner.send_telegram", return_value=True)
    def test_engine3_blocks_all_candidates_when_btc_gate_is_closed(self, send, save, planner_class, prices):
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
                  "source_engine1_fresh": True, "selected_top_20": [candidate],
                  "btc_gate": {"active": False, "direction": None, "stage": "range"}},
                 "engine2-sha"),
                ({"events": []}, "archive-sha"),
                ({"events": []}, "pending-sha"),
                ({"resolved_candidates": {}}, "state-sha"),
            ],
        ):
            run_engine3_cycle("token", "owner/repo")
        planner_class.return_value.run.assert_not_called()
        saved_status = [
            call.args[1] for call in save.call_args_list
            if call.args[0] == "data/engine3_status.json"
        ]
        self.assertEqual(len(saved_status), 1)
        self.assertEqual(saved_status[0]["candidate_count"], 0)
        self.assertEqual(saved_status[0]["plans"], [])

    def test_live_1h_swing_box_status_uses_immutable_candidate_bounds(self):
        candidate = {"direction": "bullish", "swing_setup": {
            "qualified": True, "timeframe": "1h", "location": "1h_support",
            "pivot_timeframe": "engine3", "price_box_atr_timeframe": "1h",
            "allowed_price_box_low": 99.0, "allowed_price_box_high": 101.0,
        }}
        self.assertTrue(_candidate_swing_box_status(candidate, 100.0))
        self.assertFalse(_candidate_swing_box_status(candidate, 102.0))
        self.assertIsNone(_candidate_swing_box_status(candidate, None))
        self.assertIsNone(_candidate_swing_box_status({"swing_setup": {
            "pivot_timeframe": "15m",
            "price_box_atr_timeframe": "15m",
            "allowed_price_box_low": 99.0, "allowed_price_box_high": 101.0,
        }}, 100.0))

    @patch("nexus.independent_runner.EntryTradePlanner")
    @patch("nexus.independent_runner.save_json")
    @patch("nexus.independent_runner.send_telegram", return_value=True)
    def test_engine3_does_not_reprocess_candidates_already_resolved(self, send, save, planner_class):
        candidate = {"candidate_id": "resolved-1", "symbol": "PF_TESTUSD", "direction": "bullish"}
        planner_class.return_value.run.return_value = {"plans": [{
            "symbol": "PF_TESTUSD", "direction": "bullish", "status": "setup_ready",
        }]}
        with patch(
            "nexus.independent_runner.load_json",
            side_effect=[
                ({"generated_at": datetime.now(timezone.utc).isoformat(),
                  "source_engine1_generated_at": datetime.now(timezone.utc).isoformat(),
                  "source_engine1_fresh": True, "selected_top_20": [candidate], "btc_gate": {"active": True, "direction": "bullish"}}, "engine2-sha"),
                ({"events": []}, "archive-sha"),
                ({"events": []}, "pending-sha"),
                ({"resolved_candidates": {"resolved-1": {
                    "symbol": "PF_TESTUSD", "direction": "bullish",
                    "reason": "signal_issued", "resolved_at": datetime.now(timezone.utc).isoformat(),
                }}, "candidate_windows": {"resolved-1": {"expires_at": datetime.now(timezone.utc).timestamp()+60}},
                 }, "state-sha"),
            ],
        ):
            run_engine3_cycle("token", "owner/repo")
        planner_class.return_value.run.assert_called_once()
        send.assert_not_called()
        statuses = [call.args[1] for call in save.call_args_list
                    if call.args[0] == "data/engine3_status.json"]
        self.assertEqual(statuses[-1]["candidate_count"], 1)
        self.assertEqual(statuses[-1]["plans"][0]["status"], "signal_issued")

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
              "source_engine1_fresh": True, "selected_top_20": [candidate],
              "btc_gate": {"active": True, "direction": "bullish"}}, "engine2"),
            ({"events": [archived]}, "archive"),
            ({"events": []}, "pending"),
            ({"resolved_candidates": {"archived-signal-1": {
                "symbol": "PF_TESTUSD", "direction": "bullish",
                "reason": "signal_issued", "resolved_at": now.isoformat(),
            }}}, "state"),
        ]):
            with patch("nexus.independent_runner.save_json", side_effect=capture_save):
                run_engine3_cycle("token", "owner/repo")
        send.assert_not_called()
        prices.assert_called_once()
        status_docs = [doc for path, doc in snapshots if path == "data/engine3_status.json"]
        plan = status_docs[-1]["plans"][0]
        self.assertEqual(plan["status"], "signal_issued")
        self.assertEqual(plan["entry"], 100.0)
        self.assertEqual(plan["live_entry_price"], 100.0)
        self.assertEqual(plan["stop_loss"], 98.0)
        self.assertEqual(plan["targets"], {"tp1": 104.0})
        self.assertTrue(plan["condition_status"]["15m_trigger"])
        self.assertTrue(plan["condition_status"]["5m_alignment"])
        self.assertTrue(plan["condition_status"]["1m_macd_alignment"])
        self.assertTrue(plan["condition_status"]["btc_direction_matches"])
        self.assertFalse(plan["condition_status"]["live_market_entry_validated"])
        self.assertTrue(plan["condition_status"]["technical_confirmations_complete"])
        self.assertEqual(plan["signal_delivery_status"], "delivered")
        self.assertEqual(status_docs[-1]["signal_count"], 1)
        self.assertEqual(status_docs[-1]["new_signal_count"], 0)

    @patch("nexus.independent_runner.save_json")
    def test_engine3_does_not_fall_back_to_noncanonical_active_candidates(self, save):
        candidate = {"candidate_id": "legacy-only", "symbol": "PF_TESTUSD", "direction": "bullish"}
        with patch("nexus.independent_runner.load_json", side_effect=[
            ({"active_candidates": [candidate], "btc_gate": {"active": True, "direction": "bullish"}}, "engine2"),
            ({"events": []}, "archive"),
            ({"events": []}, "pending"),
            ({}, "window-history"),
            ({"resolved_candidates": {}, "candidate_windows": {}}, "engine3_state"),
        ]):
            with patch("nexus.independent_runner.EntryTradePlanner") as planner:
                run_engine3_cycle("token", "owner/repo")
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
              "selected_top_20": [current],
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
                run_engine3_cycle("token", "owner/repo")

        planned = planner_class.return_value.run.call_args.args[0]["selected_top_20"]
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
              "selected_top_20": [current],
              "btc_gate": {"active": True, "direction": "bearish"}}, "engine2"),
            ({"events": []}, "archive"),
            ({"events": []}, "pending"),
            ({"resolved_candidates": {}, "candidate_windows": {
                "reused-id": old_window,
            }}, "state"),
        ]):
            with patch("nexus.independent_runner.save_json", side_effect=capture_save):
                run_engine3_cycle("token", "owner/repo")

        planned = planner_class.return_value.run.call_args.args[0]["selected_top_20"]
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
    def test_empty_new_engine2_list_prunes_previous_engine3_candidate(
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
              "selected_top_20": [],
              "btc_gate": {"active": True, "direction": "bullish"}}, "engine2"),
            ({"events": []}, "archive"),
            ({"events": []}, "pending"),
            ({"resolved_candidates": {}, "candidate_windows": {
                "retained-window": window,
            }}, "state"),
        ]):
            with patch("nexus.independent_runner.save_json", side_effect=capture_save):
                run_engine3_cycle("token", "owner/repo")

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
                ({"selected_top_20": [], "generated_at": datetime.now(timezone.utc).isoformat(),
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
            run_engine3_cycle("token", "owner/repo")
        send.assert_not_called()
        self.assertEqual(pending["delivery_status"], "pending")
        self.assertTrue(any(call.args[0] == "data/engine3_signal_archive.json" for call in save.call_args_list))
        self.assertFalse(any(call.args[0] == runner.ENGINE3_PENDING_DELIVERY_PATH for call in save.call_args_list))

    @patch("nexus.independent_runner.save_json")
    @patch("nexus.independent_runner.send_telegram", return_value=True)
    @patch("nexus.independent_runner.live_entry_confirmed", return_value=True)
    @patch("nexus.independent_runner._load_ticker_prices", return_value={"PF_TESTUSD": 100.0})
    @patch("nexus.independent_runner.EntryTradePlanner")
    def test_three_confirmations_issue_signal_despite_recent_duplicate_when_btc_hourly_direction_matches(
        self, planner_class, prices, confirmed, send, save
    ):
        now = datetime.now(timezone.utc)
        candidate = {
            "candidate_id": "cooldown-candidate", "hourly_fatigue_guard": {"status": "healthy", "blocked": False}, "symbol": "PF_TESTUSD",
            "direction": "bullish", "expires_at": now.timestamp() + 3600,
        }
        planner_class.return_value.run.return_value = {"plans": [{
            "symbol": "PF_TESTUSD", "direction": "bullish", "side": "long",
            "status": "waiting_confirmation", "entry_setup_confirmed": True,
            "signal_gate_status": "waiting_for_final_btc_gate",
            "entry": 100.0, "stop_loss": 98.0, "targets": {"tp1": 104.0},
            "15m_trigger": {"confirmed": True},
            "5m_alignment": {"confirmed": True},
            "1m_macd_alignment": {"confirmed": True},
        }]}
        recent_event = {
            "symbol": "PF_TESTUSD", "direction": "bullish",
            "signal_at": (now - timedelta(minutes=30)).isoformat(),
            "delivery_status": "delivered",
        }
        snapshots = []
        def capture_save(path, document, *args, **kwargs):
            snapshots.append((path, copy.deepcopy(document)))
        with patch("nexus.independent_runner._btc_final_signal_gate", return_value={"allowed": True, "btc_direction": "bullish", "btc_1h_direction": "bullish"}) as btc_gate:
            with patch("nexus.independent_runner.load_json", side_effect=[
                ({"generated_at": now.isoformat(),
                  "source_engine1_generated_at": now.isoformat(),
                  "source_engine1_fresh": True, "selected_top_20": [candidate],
                  "btc_gate": {"active": True, "direction": "bullish"}}, "engine2"),
                ({"events": [recent_event]}, "archive"),
                ({"events": []}, "pending"),
                ({"events": [recent_event]}, "archive-current"),
                ({"resolved_candidates": {}}, "state"),
            ]):
                with patch("nexus.independent_runner.save_json", side_effect=capture_save):
                    with patch("nexus.independent_runner._live_asset_level_rsi_gate", return_value={"allowed": True, "reason": "unit_test_live_asset_gate_passed"}):
                        run_engine3_cycle("token", "owner/repo")
        confirmed.assert_called_once()
        prices.assert_called_once()
        btc_gate.assert_called_once()
        send.assert_not_called()
        status_docs = [doc for path, doc in snapshots if path == "data/engine3_status.json"]
        self.assertEqual(status_docs[-1]["signal_count"], 0)
        plan = status_docs[-1]["plans"][0]
        self.assertEqual(plan["signal_gate_status"], "one_hour_duplicate_signal_cooldown")
        self.assertEqual(plan["status"], "waiting_confirmation")

    @patch("nexus.independent_runner.save_json")
    @patch("nexus.independent_runner.send_telegram", return_value=True)
    @patch("nexus.independent_runner.live_entry_confirmed", return_value=True)
    @patch("nexus.independent_runner._load_ticker_prices", return_value={"PF_TESTUSD": 100.0})
    @patch("nexus.independent_runner.EntryTradePlanner")
    def test_duplicate_cooldown_blocks_opposite_direction_for_same_symbol_for_one_hour(
        self, planner_class, prices, confirmed, send, save
    ):
        now = datetime.now(timezone.utc)
        candidate = {
            "candidate_id": "cooldown-candidate", "symbol": "PF_TESTUSD",
            "direction": "bearish", "expires_at": now.timestamp() + 3600,
        }
        planner_class.return_value.run.return_value = {"plans": [{
            "symbol": "PF_TESTUSD", "direction": "bearish", "side": "short",
            "status": "waiting_confirmation", "entry_setup_confirmed": True,
            "signal_gate_status": "waiting_for_final_btc_gate",
            "entry_basis": "live_market_price_when_all_conditions_confirmed",
            "entry": 100.0, "stop_loss": 102.0, "targets": {"tp1": 97.0},
            "15m_trigger": {"confirmed": True},
            "5m_alignment": {"confirmed": True},
            "1m_macd_alignment": {"confirmed": True},
        }]}
        recent_event = {
            "symbol": "PF_TESTUSD", "direction": "bullish",
            "signal_at": (now - timedelta(minutes=30)).isoformat(),
            "delivery_status": "delivered",
        }
        snapshots = []
        def capture_save(path, document, *args, **kwargs):
            snapshots.append((path, copy.deepcopy(document)))
        with patch("nexus.independent_runner._btc_final_signal_gate", return_value={"allowed": True, "btc_direction": "bearish"}) as btc_gate:
            with patch("nexus.independent_runner.load_json", side_effect=[
                ({"generated_at": now.isoformat(),
                  "source_engine1_generated_at": now.isoformat(),
                  "source_engine1_fresh": True, "selected_top_20": [candidate],
                  "btc_gate": {"active": True, "direction": "bearish"}}, "engine2"),
                ({"events": [recent_event]}, "archive"),
                ({"events": []}, "pending"),
                ({"events": [recent_event]}, "archive-current"),
                ({"resolved_candidates": {}}, "state"),
            ]):
                with patch("nexus.independent_runner.save_json", side_effect=capture_save):
                    with patch("nexus.independent_runner._live_asset_level_rsi_gate", return_value={"allowed": True, "reason": "unit_test_live_asset_gate_passed"}):
                        run_engine3_cycle("token", "owner/repo")
        confirmed.assert_called_once()
        prices.assert_called_once()
        btc_gate.assert_called_once()
        send.assert_not_called()
        status_docs = [doc for path, doc in snapshots if path == "data/engine3_status.json"]
        self.assertEqual(status_docs[-1]["signal_count"], 0)
        plan = status_docs[-1]["plans"][0]
        self.assertEqual(plan["signal_gate_status"], "one_hour_duplicate_signal_cooldown")
        self.assertEqual(plan["status"], "waiting_confirmation")

    @patch("nexus.independent_runner.save_json")
    @patch("nexus.independent_runner.send_telegram", return_value=True)
    @patch("nexus.independent_runner.live_entry_confirmed", return_value=True)
    @patch("nexus.independent_runner.EntryTradePlanner")
    def test_new_signal_is_sent_in_the_same_engine3_cycle(self, planner_class, confirmed, send, save):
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
                  "source_engine1_fresh": True, "selected_top_20": [candidate],
                      "btc_gate": {"active": True, "direction": "bullish", "stage": "middle"}}, "engine2-sha"),
                    ({"events": []}, "archive-sha"),
                    ({"events": []}, "pending-sha"),
                    ({"events": []}, "archive-current"),
                    ({"resolved_candidates": {}, "candidate_windows": {
                        "candidate-1": {
                            "pending_15m_trigger": {
                                "started_at": (now - timedelta(minutes=5)).isoformat(),
                                "expires_at": (now + timedelta(minutes=55)).timestamp(),
                                "direction": "bullish",
                            }
                        }
                    }}, "state-sha"),
                ],
            ):
                snapshots = []
                save_options = []
                def capture_save(path, document, *args, **kwargs):
                    snapshots.append((path, copy.deepcopy(document)))
                    save_options.append((path, kwargs))
                with patch("nexus.independent_runner.save_json", side_effect=capture_save):
                    with patch("nexus.independent_runner._live_asset_level_rsi_gate", return_value={"allowed": True, "reason": "unit_test_live_asset_gate_passed"}):
                        run_engine3_cycle("token", "owner/repo")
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
        self.assertTrue(any(path == runner.ENGINE3_PENDING_DELIVERY_PATH for path, _ in snapshots))

    @patch("nexus.independent_runner.save_json")
    @patch("nexus.independent_runner.send_telegram", return_value=True)
    @patch("nexus.independent_runner._load_ticker_prices", return_value={"PF_TESTUSD": 100.0})
    @patch("nexus.independent_runner.EntryTradePlanner")
    def test_old_expired_trigger_latch_does_not_override_simultaneous_macd_gate(
        self, planner_class, prices, send, save
    ):
        now = datetime.now(timezone.utc)
        candidate = {
            "candidate_id": "rolling-seven-bars", "hourly_fatigue_guard": {"status": "healthy", "blocked": False}, "symbol": "PF_TESTUSD",
            "direction": "bearish", "expires_at": now.timestamp() + 4 * 60 * 60,
        }
        planner_class.return_value.run.return_value = {"plans": [{
            "symbol": "PF_TESTUSD", "direction": "bearish", "status": "waiting_confirmation",
            "15m_trigger": {"confirmed": False},
            "5m_alignment": {"confirmed": True},
            "1m_macd_alignment": {"confirmed": True},
            "legacy_setup_ready": True,
            "entry_zone": {"low": 99.5, "high": 100.5},
        }]}
        snapshots = []
        def capture_save(path, document, *args, **kwargs):
            snapshots.append((path, copy.deepcopy(document)))
        with patch("nexus.independent_runner.load_json", side_effect=[
            ({"generated_at": now.isoformat(),
              "source_engine1_generated_at": now.isoformat(),
              "source_engine1_fresh": True, "selected_top_20": [candidate],
              "btc_hourly_direction": "bearish",
              "btc_gate": {"active": True, "direction": "bearish"}}, "engine2"),
            ({"events": []}, "archive"),
            ({"events": []}, "pending"),
            ({"resolved_candidates": {}, "candidate_windows": {
                "rolling-seven-bars": {
                    "first_seen_at": (now - timedelta(hours=3)).isoformat(),
                    "expires_at": candidate["expires_at"],
                    "pending_15m_trigger": {
                        "started_at": (now - timedelta(minutes=61)).isoformat(),
                        "expires_at": (now - timedelta(minutes=1)).timestamp(),
                        "direction": "bearish",
                    },
                }
            }}, "state"),
        ]):
            with patch("nexus.independent_runner.save_json", side_effect=capture_save):
                run_engine3_cycle("token", "owner/repo")
        send.assert_not_called()
        status_docs = [doc for path, doc in snapshots if path == "data/engine3_status.json"]
        plan = status_docs[-1]["plans"][0]
        self.assertEqual(plan["signal_gate_status"], "waiting_for_simultaneous_macd_slope")
        self.assertEqual(plan["status"], "waiting_confirmation")
        self.assertEqual(
            plan["trigger_window_policy"]["candidate_lifetime"],
            "while_present_in_engine2_persistent_list",
        )
        self.assertTrue(plan["trigger_window_policy"]["simultaneous"])
        self.assertTrue(plan["trigger_window_policy"]["no_lookback_pair_search"])
        self.assertTrue(plan["trigger_window_policy"]["no_zero_line_condition"])
        self.assertEqual(
            plan["trigger_window_policy"]["policy_version"],
            "macd_latest_two_tips_slope_simultaneous_v3",
        )
        state_docs = [doc for path, doc in snapshots if path == "data/engine3_state.json"]
        self.assertNotIn("pending_15m_trigger",
                         state_docs[-1]["candidate_windows"]["rolling-seven-bars"])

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
        with patch("nexus.independent_runner._btc_final_signal_gate", return_value={"allowed": True, "btc_direction": "bullish", "reason": "btc_30m_smc_fatigue_and_rsi_confirmed"}) as btc_permission_check:
            with patch("nexus.independent_runner.load_json", side_effect=[
                ({"generated_at": datetime.now(timezone.utc).isoformat(),
                  "source_engine1_generated_at": datetime.now(timezone.utc).isoformat(),
                  "source_engine1_fresh": True, "selected_top_20": [candidate],
                  "btc_gate": {"active": True, "direction": "bullish", "stage": "smc_breakout"}}, "engine2"),
                ({"events": []}, "archive"),
                ({"events": []}, "pending"),
                ({"events": []}, "archive-current"),
                ({"resolved_candidates": {}}, "state"),
            ]):
                with patch("nexus.independent_runner.save_json", side_effect=capture_save):
                    with patch("nexus.independent_runner._live_asset_level_rsi_gate", return_value={"allowed": True, "reason": "unit_test_live_asset_gate_passed"}):
                        run_engine3_cycle("token", "owner/repo")
        confirmed.assert_called_once()
        self.assertEqual(btc_permission_check.call_count, 2)
        send.assert_called_once()
        final_states = [doc for path, doc in snapshots if path == "data/engine3_state.json"]
        self.assertEqual(final_states[-1]["resolved_candidates"]["candidate-btc-mismatch"]["reason"], "signal_issued")
        status_docs = [doc for path, doc in snapshots if path == "data/engine3_status.json"]
        self.assertEqual(status_docs[-1]["signal_count"], 1)

    @patch("nexus.independent_runner.requests.post")
    @patch("nexus.telegram_charts.fetch_asset_charts")
    def test_signal_chart_retry_skips_photos_already_delivered(self, fetch_charts, post):
        from nexus.independent_runner import _send_signal_chart_images
        event = {"symbol": "PF_TESTUSD", "chart_delivered_symbols": ["PF_XBTUSD"]}
        fetch_charts.return_value = (
            {"PF_XAUTUSD": b"xaut", "PF_TESTUSD": b"asset"}, {}
        )
        post.return_value.raise_for_status.return_value = None
        post.return_value.json.return_value = {"ok": True}
        with patch.dict("os.environ", {"TELEGRAM_BOT_TOKEN": "token", "TELEGRAM_CHAT_ID": "123"}):
            self.assertTrue(_send_signal_chart_images(event))
        self.assertEqual(fetch_charts.call_args.args[0], ["PF_XAUTUSD", "PF_TESTUSD"])
        self.assertEqual(event["chart_delivered_symbols"], ["PF_XBTUSD", "PF_XAUTUSD", "PF_TESTUSD"])
        self.assertEqual(post.call_count, 2)
        self.assertNotIn("reply_markup", post.call_args_list[0].kwargs["data"])
        self.assertEqual(
            json.loads(post.call_args_list[-1].kwargs["data"]["reply_markup"]),
            _telegram_inline_keyboard(),
        )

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
        save.assert_called_once()
        self.assertEqual(save.call_args.args[0], runner.ENGINE3_PENDING_DELIVERY_PATH)
        self.assertTrue(save.call_args.kwargs["compress"])


    def test_signal_gate_requires_all_three_filters_and_live_price_not_entry_zone_touch(self):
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
        for key in ("15m_trigger", "5m_alignment", "1m_macd_alignment"):
            plan[key]["sequence_passed"] = False
        self.assertFalse(live_entry_confirmed(plan, 99.0))
        for key in ("15m_trigger", "5m_alignment", "1m_macd_alignment"):
            plan[key]["sequence_passed"] = True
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
              "source_engine1_fresh": True, "selected_top_20": [candidate],
              "btc_gate": {"active": True, "direction": "bearish"}}, "engine2"),
            ({"events": []}, "archive"),
            ({"events": []}, "pending"),
            ({"events": []}, "archive-current"),
            ({"resolved_candidates": {}}, "state"),
        ]):
            with patch("nexus.independent_runner.save_json", side_effect=capture_save):
                with patch("nexus.independent_runner._live_asset_level_rsi_gate", return_value={"allowed": True, "reason": "unit_test_live_asset_gate_passed"}):
                        run_engine3_cycle("token", "owner/repo")
        statuses = [doc for path, doc in snapshots if path == "data/engine3_status.json"]
        plan = statuses[-1]["plans"][0]
        self.assertTrue(plan["condition_status"]["15m_trigger"])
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

    @patch("nexus.independent_runner.send_telegram", return_value=True)
    @patch("nexus.telegram_charts.fetch_asset_charts")
    def test_signal_chart_does_not_finish_without_the_signal_asset_photo(self, fetch_charts, send):
        from nexus.independent_runner import _send_signal_chart_images
        event = {"symbol": "PF_TESTUSD"}
        fetch_charts.return_value = (
            {"PF_XBTUSD": b"btc", "PF_XAUTUSD": b"xaut"},
            {"PF_TESTUSD": "ValueError: insufficient candles"},
        )
        with patch("nexus.independent_runner.requests.post") as post:
            post.return_value.raise_for_status.return_value = None
            post.return_value.json.return_value = {"ok": True}
            with patch.dict("os.environ", {"TELEGRAM_BOT_TOKEN": "token", "TELEGRAM_CHAT_ID": "123"}):
                self.assertFalse(_send_signal_chart_images(event))
        self.assertEqual(event["chart_delivered_symbols"], ["PF_XBTUSD", "PF_XAUTUSD"])
        self.assertEqual(post.call_count, 2)
        send.assert_called_once()
        self.assertTrue(send.call_args.kwargs.get("include_menu"))
        self.assertIn("تصاویر سیگنال", send.call_args.args[0])

    @patch("nexus.independent_runner.send_telegram", return_value=True)
    @patch("nexus.telegram_charts.fetch_asset_charts")
    def test_signal_chart_requires_a_resolvable_signal_symbol(self, fetch_charts, send):
        from nexus.independent_runner import _send_signal_chart_images
        with patch.dict("os.environ", {"TELEGRAM_BOT_TOKEN": "token", "TELEGRAM_CHAT_ID": "123"}):
            self.assertFalse(_send_signal_chart_images({"direction": "bullish"}))
        fetch_charts.assert_not_called()
        send.assert_not_called()

    @patch("nexus.independent_runner.send_telegram", return_value=True)
    @patch("nexus.telegram_charts.fetch_asset_charts")
    def test_signal_chart_retry_accepts_already_delivered_signal_asset(self, fetch_charts, send):
        from nexus.independent_runner import _send_signal_chart_images
        event = {
            "symbol": "PF_TESTUSD",
            "chart_delivered_symbols": ["PF_XAUTUSD", "PF_TESTUSD"],
        }
        fetch_charts.return_value = ({"PF_XBTUSD": b"btc"}, {})
        with patch("nexus.independent_runner.requests.post") as post:
            post.return_value.raise_for_status.return_value = None
            post.return_value.json.return_value = {"ok": True}
            with patch.dict("os.environ", {"TELEGRAM_BOT_TOKEN": "token", "TELEGRAM_CHAT_ID": "123"}):
                self.assertTrue(_send_signal_chart_images(event))
        self.assertEqual(event["chart_delivered_symbols"], ["PF_XBTUSD", "PF_XAUTUSD", "PF_TESTUSD"])
        self.assertEqual(post.call_count, 1)
        self.assertEqual(json.loads(post.call_args.kwargs["data"]["reply_markup"]), _telegram_inline_keyboard())
        send.assert_not_called()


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

    def test_live_asset_final_gate_requires_original_box_and_fresh_aligned_rsi(self):
        from nexus.independent_runner import _live_asset_level_rsi_gate

        candidate = {
            "symbol": "PF_TESTUSD",
            "swing_setup": {"allowed_price_box_low": 99.0, "allowed_price_box_high": 101.0},
        }
        client = MagicMock()
        outside = _live_asset_level_rsi_gate(client, candidate, 102.0, "bullish")
        self.assertFalse(outside["allowed"])
        self.assertEqual(outside["reason"], "live_price_outside_original_1h_level_box")
        client.get_candles.assert_not_called()

        client.get_candles.return_value = [
            {"time": int(datetime.now(timezone.utc).timestamp()) - (100 - i) * 3600,
             "open": 100.0, "high": 100.5, "low": 99.5, "close": 100.0 + i * 0.01,
             "volume": 1000.0}
            for i in range(100)
        ]
        with patch("nexus.independent_runner._hourly_candles_fresh", return_value=True), \
             patch("nexus.independent_runner._rsi_signal_pair", return_value=(60.0, 50.0)), \
             patch("nexus.independent_runner.evaluate_hourly_fatigue",
                   return_value={"status": "healthy", "blocked": False}):
            inside = _live_asset_level_rsi_gate(client, candidate, 100.0, "bullish")
        self.assertTrue(inside["allowed"], inside)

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
        self.assertEqual(save.call_args.args[0], runner.ENGINE3_ARCHIVE_PATH)
        self.assertEqual(save.call_args.args[1]["events"][0], event)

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
            "selected_top_20": [{"symbol": "PF_STALEUSD"}],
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
        self.assertEqual(closed["selected_top_20"], [])
        self.assertEqual(closed["active_candidates"], [])
        self.assertFalse(closed["btc_gate"]["active"])
        refresh.assert_called_once_with(closed, "token", "owner/repo")
        output.assert_called_once_with(False)

    def test_live_monitor_prunes_candidate_without_a_valid_level_box(self):
        now = datetime.now(timezone.utc)
        now_ms = int(now.timestamp() * 1000)
        candidate = {
            "candidate_id": "expired-box",
            "symbol": "PF_EXPIREDUSD",
            "direction": "bullish",
            "list_entered_at_ms": now_ms - 2 * 60 * 60 * 1000 - 1000,
            "retention_expires_at_ms": now_ms - 1000,
        }
        document = {
            "schema_version": "nexus.engine2.candidates.v3",
            "generated_at": now.isoformat(),
            "source_engine1_generated_at": now.isoformat(),
            "source_engine1_fresh": True,
            "btc_gate": {"active": True, "direction": "bullish"},
            "selected_top_20": [candidate],
            "active_candidates": [candidate],
            "filter_report_summary": {"selected_count": 1, "ranked_candidate_count": 1},
        }
        live = {"allowed": True, "btc_direction": "bullish"}
        with patch.object(runner, "load_json", return_value=(document, None)), \
             patch.object(runner, "engine2_handoff_is_fresh", return_value=True), \
             patch.object(runner, "KrakenPublicClient"), \
             patch.object(runner, "_btc_final_signal_gate", return_value=live), \
             patch.object(runner, "save_json") as save, \
             patch.object(runner, "_set_engine2_workflow_output") as output, \
             patch.object(runner, "_ensure_engine3_monitor") as ensure:
            runner.run_engine2_live_gate_cycle("token", "owner/repo")
        updated = save.call_args.args[1]
        self.assertEqual(updated["selected_top_20"], [])
        self.assertEqual(updated["active_candidates"], [])
        self.assertEqual(updated["selected_count"], 0)
        self.assertEqual(updated["removed_outside_level_box_or_asset_gate_count"], 1)
        self.assertTrue(updated["live_asset_revalidation"]["market_fetch_skipped"])
        output.assert_called_once_with(False)
        ensure.assert_not_called()

    def test_live_monitor_revalidates_with_current_kraken_price_and_hourly_candles(self):
        now = datetime.now(timezone.utc)
        now_ms = int(now.timestamp() * 1000)
        symbol = "PF_LIVEUSD"
        candidate = {
            "candidate_id": "old-candidate-id",
            "selection_origin": "persistent_incumbent",
            "opportunity": {"quality_passed": False},
            "symbol": symbol,
            "direction": "bullish",
            "daily_return_24h_pct": 1.5,
            "change_6h_pct": 0.8,
            "quote_volume_24h": 2_000_000,
            "swing_setup": {
                "qualified": True, "timeframe": "1h", "location": "1h_support",
                "allowed_price_box_low": 99.5, "allowed_price_box_high": 100.5,
                "atr": 1.0, "current_price": 100.0,
                "level_position": {"eligible": True, "state": "inside_box"},
            },
        }
        candles = [
            {"time": now_ms - (100 - i) * 3600000, "open": 100.0,
             "high": 100.2, "low": 99.8, "close": 100.1, "volume": 1000.0}
            for i in range(100)
        ]
        document = {
            "schema_version": "nexus.engine2.candidates.v3",
            "generated_at": now.isoformat(),
            "source_engine1_generated_at": (now - timedelta(hours=2)).isoformat(),
            "source_engine1_fresh": False,
            "btc_gate": {"active": True, "direction": "bullish"},
            "selected_top_20": [candidate],
            "active_candidates": [candidate],
        }
        market = MagicMock()
        market.get_many_1h.return_value = ({symbol: candles}, [])
        live = {"allowed": True, "btc_direction": "bullish"}
        with patch.object(runner, "load_json", return_value=(document, None)) as load, \
             patch.object(runner, "engine2_handoff_is_fresh", return_value=True), \
             patch.object(runner, "KrakenPublicClient", return_value=market), \
             patch.object(runner, "_btc_final_signal_gate", return_value=live), \
             patch.object(runner, "_load_ticker_prices", return_value={symbol: 100.1}), \
             patch.object(runner, "_rsi_signal_pair", return_value=(60.0, 50.0)), \
             patch.object(runner, "evaluate_hourly_fatigue",
                           return_value={"status": "healthy", "blocked": False}), \
             patch.object(runner, "save_json") as save, \
             patch.object(runner, "_set_engine2_workflow_output") as output, \
             patch.object(runner, "_ensure_engine3_monitor") as ensure:
            runner.run_engine2_live_gate_cycle("token", "owner/repo")
        load.assert_called_once_with(runner.ENGINE2_PATH, "token", "owner/repo", default={})
        market.get_many_1h.assert_called_once_with([symbol], lookback_hours=240)
        updated = save.call_args.args[1]
        self.assertEqual(len(updated["selected_top_20"]), 1)
        self.assertEqual(updated["selected_top_20"][0]["last_price"], 100.1)
        self.assertEqual(updated["live_asset_revalidation"]["status"], "ok")
        self.assertEqual(updated["live_asset_revalidation"]["retained"], 1)
        self.assertEqual(
            updated["live_asset_revalidation"]["retained_by_persistence_below_new_quality_floor"], 1
        )
        self.assertEqual(updated["selection_diagnostics"]["live_retained_count"], 1)
        self.assertEqual(updated["newly_selected_count"], 0)
        self.assertEqual(updated["retained_count"], 1)
        self.assertEqual(updated["persistent_quality_override_count"], 1)
        self.assertEqual(updated["filter_report_summary"]["selected_count"], 1)
        self.assertEqual(updated["filter_report_summary"]["persistent_quality_override_count"], 1)
        output.assert_not_called()
        ensure.assert_called_once_with("token", "owner/repo")

    def test_live_btc_gate_closure_clears_list_and_refreshes_gray_button(self):
        now = datetime.now(timezone.utc).isoformat()
        document = {
            "schema_version": "nexus.engine2.candidates.v3",
            "generated_at": now,
            "source_engine1_generated_at": now,
            "source_engine1_fresh": True,
            "btc_gate": {"active": True, "direction": "bullish"},
            "selected_top_20": [{"symbol": "PF_OLDUSD"}],
            "active_candidates": [{"symbol": "PF_OLDUSD"}],
        }
        live = {
            "allowed": False, "reason": "btc_hourly_rsi_signal_misaligned",
            "btc_direction": "bullish",
        }
        with patch.object(runner, "load_json", return_value=(document, None)), \
             patch.object(runner, "engine2_handoff_is_fresh", return_value=True), \
             patch.object(runner, "KrakenPublicClient"), \
             patch.object(runner, "_btc_final_signal_gate", return_value=live), \
             patch.object(runner, "save_json") as save, \
             patch.object(runner, "_refresh_telegram_market_window_button") as refresh, \
             patch.object(runner, "_set_engine2_workflow_output") as output:
            runner.run_engine2_live_gate_cycle("token", "owner/repo")
        closed = save.call_args.args[1]
        self.assertFalse(closed["btc_gate"]["active"])
        self.assertFalse(closed["source_engine1_fresh"])
        self.assertEqual(closed["selected_top_20"], [])
        self.assertEqual(closed["active_candidates"], [])
        self.assertEqual(closed["btc_gate"]["rejection_reasons"], [live["reason"]])
        refresh.assert_called_once_with(closed, "token", "owner/repo")
        output.assert_called_once_with(False)

    def test_stale_live_handoff_fails_closed_without_market_scan(self):
        now = datetime.now(timezone.utc).isoformat()
        document = {
            "schema_version": "nexus.engine2.candidates.v3",
            "generated_at": now, "source_engine1_fresh": True,
            "btc_gate": {"active": True, "direction": "bearish"},
            "selected_top_20": [{"symbol": "PF_OLDUSD"}],
        }
        with patch.object(runner, "load_json", return_value=(document, None)), \
             patch.object(runner, "engine2_handoff_is_fresh", return_value=False), \
             patch.object(runner, "KrakenPublicClient") as market, \
             patch.object(runner, "save_json") as save, \
             patch.object(runner, "_refresh_telegram_market_window_button") as refresh, \
             patch.object(runner, "_set_engine2_workflow_output") as output:
            runner.run_engine2_live_gate_cycle("token", "owner/repo")
        market.assert_not_called()
        closed = save.call_args.args[1]
        self.assertEqual(closed["btc_gate"]["rejection_reasons"], ["engine2_handoff_stale"])
        self.assertEqual(closed["selected_top_20"], [])
        refresh.assert_called_once()
        output.assert_called_once_with(False)


class Engine2MarketWindowPublicationTests(unittest.TestCase):
    def test_closed_btc_gate_clears_retained_candidates_and_refreshes_menu(self):
        context = {"generated_at": datetime.now(timezone.utc).isoformat(), "assets": {}}
        raw_result = {
            "btc_gate": {"active": False, "direction": "bullish",
                         "rejection_reasons": ["btc_hourly_rsi_signal_misaligned_or_unknown"]},
            "selected_top_20": [{"symbol": "PF_SHOULD_NOT_RETAIN"}],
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
        self.assertEqual(published["selected_top_20"], [])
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
        self.assertEqual(published["selected_top_20"], [])
        refresh.assert_called_once_with(published, "token", "owner/repo")


    def test_engine3_live_btc_gate_closure_clears_handoff_and_stops_before_planning(self):
        now = datetime.now(timezone.utc).isoformat()
        document = {
            "schema_version": "nexus.engine2.candidates.v3",
            "generated_at": now,
            "source_engine1_generated_at": now,
            "source_engine1_fresh": True,
            "btc_gate": {"active": True, "direction": "bullish"},
            "selected_top_20": [{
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
             patch.object(runner, "_engine3_live_market_window", return_value=live), \
             patch.object(runner, "save_json") as save, \
             patch.object(runner, "_refresh_telegram_market_window_button") as refresh, \
             patch.object(runner, "_save_engine3_state_if_changed") as save_state, \
             patch.object(runner, "_save_engine3_status_if_due") as status, \
             patch.object(runner, "EntryTradePlanner") as planner:
            runner.run_engine3_cycle("token", "owner/repo")
        closed = save.call_args.args[1]
        self.assertFalse(closed["btc_gate"]["active"])
        self.assertEqual(closed["selected_top_20"], [])
        self.assertFalse(closed["source_engine1_fresh"])
        refresh.assert_called_once_with(closed, "token", "owner/repo")
        save_state.assert_called_once()
        self.assertEqual(save_state.call_args.args[0]["candidate_windows"], {})
        status.assert_called_once()
        self.assertEqual(status.call_args.args[0]["reason"], live["reason"])
        planner.assert_not_called()


    def test_engine3_does_not_start_market_or_entry_scan_when_engine2_list_is_empty(self):
        document = {
            "generated_at": datetime.now(timezone.utc).isoformat(),
            "source_engine1_generated_at": datetime.now(timezone.utc).isoformat(),
            "btc_gate": {"active": False, "direction": None},
            "selected_top_20": [],
        }
        state = {"resolved_candidates": {}, "candidate_windows": {"old": {"symbol": "PF_OLDUSD"}}}
        with patch.object(runner, "load_json", side_effect=[(document, None), ({"events": []}, None), ({"events": []}, None), (state, None)]), \
             patch.object(runner, "save_json") as save, \
             patch.object(runner, "_save_engine3_status_if_due") as status, \
             patch.object(runner, "KrakenPublicClient") as market, \
             patch.object(runner, "EntryTradePlanner") as planner:
            runner.run_engine3_cycle("token", "owner/repo")
        market.assert_not_called()
        planner.assert_not_called()
        status.assert_called_once()
        persisted_state = save.call_args.args[1]
        self.assertEqual(persisted_state["candidate_windows"], {})
