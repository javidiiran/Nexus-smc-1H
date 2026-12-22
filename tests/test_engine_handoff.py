import unittest
from datetime import datetime, timedelta, timezone
from unittest.mock import patch

from nexus import independent_runner as runner


def candidate(candidate_id="candidate-1"):
    return {
        "candidate_id": candidate_id, "symbol": "PF_TESTUSD",
        "direction": "bullish", "score": 48.5, "phase": "early_trend",
        "rank": 1, "retained": False,
        "swing_setup": {
            "qualified": True, "allowed_price_box_low": 100.0,
            "allowed_price_box_high": 103.0, "current_price": 101.0,
            "pivot_timeframe": "1h", "price_box_atr_timeframe": "1h",
            "price_box_rule": "fixed_admission_multi_day_1h_swing_box_until_live_price_exit",
        },
    }


def closed_gate():
    return {
        "active": False, "direction": "neutral", "stage": "range_or_choppy",
        "stage_fa": "رنج", "confidence": 0,
        "rejection_reasons": ["btc_1h_is_neutral_or_range"],
    }


class EngineHandoffTests(unittest.TestCase):
    def _run_engine2(self, previous, engine3_state, raw_result, price=101.0, atr=2.0, swing_low_age=2):
        previous.setdefault("btc_hourly_direction", "bullish")
        btc_direction = (raw_result.get("btc_gate") or {}).get("direction") or "neutral"
        btc_stage = (raw_result.get("btc_gate") or {}).get("stage") or "persistent"
        context = {
            "generated_at": datetime.now(timezone.utc).isoformat(),
            "btc_direction_window": ({
                "direction": btc_direction,
                "started_at": (datetime.now(timezone.utc) - timedelta(hours=1)).isoformat(),
                "expires_at": (datetime.now(timezone.utc) + timedelta(hours=2)).isoformat(),
            } if btc_direction in ("bullish", "bearish") else None),
            "btc": {"daily_trend": {
                "status": "ok", "direction": btc_direction, "trend_stage": btc_stage,
                "last_closed_candle_time": int(datetime.now(timezone.utc).timestamp() * 1000) - 24 * 3600 * 1000,
                "late_or_extended": btc_stage == "late_or_extended",
                "range_like": btc_stage in ("range_or_choppy", "range", "neutral"),
            }, "regime_analysis": {"status": "ok", "timeframes": {"1h": {
                "status": "ok", "direction": btc_direction,
                "stage": "middle" if btc_stage == "persistent" else btc_stage,
                "last_closed_candle_time": int(datetime.now(timezone.utc).timestamp() * 1000) - 60 * 60 * 1000,
            }}}},
            "assets": {"PF_TESTUSD": {
                "symbol": "PF_TESTUSD", "data_status": "ok", "last_price": price,
                "daily_trend": {"direction": "bullish"},
                "timeframes": {
                    "1h": {"status": "ok", "atr14": atr, "direction": "bullish",
                        "structure": {"swing": {
                            "trend_state": "higher_highs_higher_lows",
                            "latest_swing_low": 100.0, "latest_swing_high": 104.0,
                            "swing_low_age_bars": swing_low_age, "swing_high_age_bars": 1,
                        }},
                    },
                    "4h": {"status": "ok", "direction": "bullish"},
                },
                "technical_rating": {
                    "ratings": {"5m": "BULLISH", "15m": "BEARISH", "30m": "NEUTRAL",
                                "1h": "BULLISH", "4h": "BEARISH", "1d": "NEUTRAL"},
                },
            }},
        }
        def fake_load(path, token, repository, default=None):
            if path == runner.ENGINE1_PATH:
                return context, None
            if path == runner.ENGINE2_PATH:
                return previous, None
            if path == runner.ENGINE3_STATE_PATH:
                return engine3_state, None
            return default, None
        saved = []
        with patch.object(runner, "load_json", side_effect=fake_load), \
             patch.object(runner, "save_json", side_effect=lambda *a, **k: saved.append(a)), \
             patch.object(runner.TrendIntelligenceEngine, "run", return_value=raw_result), \
             patch.object(runner, "send_telegram", return_value=True):
            runner.run_engine2_cycle("token", "owner/repo")
        return next(args[1] for args in saved if args[0] == runner.ENGINE2_PATH)

    def test_previous_unresolved_candidates_are_cleared_when_btc_gate_closes(self):
        old = candidate()
        previous = {
            "candidate_set_hash": "old-hash",
            "active_candidates": [old],
            "resolved_blocks": {},
        }
        document = self._run_engine2(
            previous, {"resolved_candidates": {}},
            {"btc_gate": closed_gate(), "selected_top_20": [], "universe_count": 1},
        )
        self.assertEqual(document["active_candidates"], [])
        self.assertFalse(document["btc_gate"]["active"])

    def test_fresh_engine2_output_does_not_keep_candidates_when_btc_gate_is_closed(self):
        now = datetime.now(timezone.utc)
        old = candidate()
        first_seen = now - timedelta(minutes=20)
        old_deadline = now.timestamp() + 90
        state = {"resolved_candidates": {}, "candidate_windows": {
            "candidate-1": {
                "first_seen_at": first_seen.isoformat(),
                "expires_at": old_deadline,
            }
        }}
        document = self._run_engine2(
            {"active_candidates": [old], "resolved_blocks": {}}, state,
            {"btc_gate": closed_gate(), "selected_top_20": [], "universe_count": 1},
        )
        self.assertEqual(document["active_candidates"], [])

    def test_btc_direction_change_removes_all_old_direction_candidates(self):
        old = candidate("candidate-old-bear")
        old.update({"symbol": "PF_OLDUSD", "direction": "bearish"})
        previous = {
            "candidate_set_hash": "old-hash",
            "btc_hourly_direction": "bearish",
            "active_candidates": [old],
            "resolved_blocks": {},
        }
        document = self._run_engine2(
            previous, {"resolved_candidates": {}},
            {
                "btc_gate": {
                    "active": True, "direction": "bullish", "stage": "early",
                    "stage_fa": "ابتدای روند", "confidence": 58,
                    "rejection_reasons": [],
                },
                "selected_top_20": [{
                    "symbol": "PF_NEWUSD", "direction": "bullish",
                    "score": 55.0, "phase": "early_trend",
                }],
                "universe_count": 2, "eligible_count": 1,
            },
        )
        self.assertEqual(
            [(x["symbol"], x["direction"]) for x in document["active_candidates"]],
            [("PF_NEWUSD", "bullish")],
        )
        self.assertIn("btc", document["market_context"])
        self.assertIn("PF_XAUTUSD", document["market_context"]["assets"])
        self.assertEqual(
            document["resolved_blocks"]["PF_OLDUSD|bearish"]["reason"],
            "btc_direction_changed",
        )

    def test_final_signal_candidate_can_reenter_watchlist_without_permanent_block(self):
        old = candidate()
        previous = {
            "candidate_set_hash": "old-hash",
            "active_candidates": [old],
            "resolved_blocks": {},
        }
        document = self._run_engine2(
            previous,
            {"resolved_candidates": {"candidate-1": {"reason": "signal_issued"}}},
            {
                "btc_gate": {
                    "active": True, "direction": "bullish", "stage": "early",
                    "stage_fa": "ابتدای روند", "confidence": 90,
                    "rejection_reasons": [],
                },
                "selected_top_20": [{"symbol": "PF_TESTUSD", "direction": "bullish",
                                     "score": 50.0, "phase": "early_trend"}],
                "universe_count": 1, "eligible_count": 1,
            },
        )
        self.assertEqual(len(document["active_candidates"]), 1)
        self.assertEqual(document["active_candidates"][0]["symbol"], "PF_TESTUSD")
        self.assertNotIn("PF_TESTUSD|bullish", document["resolved_blocks"])

    def test_retained_candidate_window_is_cleared_when_btc_gate_is_closed(self):
        now = datetime.now(timezone.utc)
        old = candidate()
        old["selected_at"] = (now - timedelta(minutes=25)).isoformat()
        old["last_selected_at"] = old["selected_at"]
        old["expires_at"] = now.timestamp() + 5 * 60
        previous = {
            "generated_at": now.isoformat(),
            "candidate_set_hash": "old-hash",
            "active_candidates": [old],
            "resolved_blocks": {},
        }
        document = self._run_engine2(
            previous, {"resolved_candidates": {}},
            {"btc_gate": closed_gate(), "selected_top_20": [], "universe_count": 1},
        )
        self.assertEqual(document["active_candidates"], [])
        self.assertFalse(document["btc_gate"]["active"])

    def test_signalled_candidate_remains_in_unrestricted_candidate_watchlist(self):
        old = candidate("already-signalled")
        previous = {"active_candidates": [old], "resolved_blocks": {}}
        pool = [
            {"symbol": "PF_TESTUSD", "direction": "bullish", "score": 99.0,
             "eligible": True, "quote_volume_24h": 100.0},
        ] + [
            {"symbol": f"PF_NEXT{i}USD", "direction": "bullish", "score": 90.0-i,
             "eligible": True, "quote_volume_24h": 100.0-i}
            for i in range(25)
        ]
        document = self._run_engine2(
            previous,
            {"resolved_candidates": {"already-signalled": {
                "symbol": "PF_TESTUSD", "direction": "bullish",
                "reason": "signal_issued", "resolved_at": datetime.now(timezone.utc).isoformat(),
            }}},
            {
                "btc_gate": {"active": True, "direction": "bullish", "stage": "early",
                             "stage_fa": "ابتدای روند", "rejection_reasons": []},
                "selected_top_20": pool[:1], "all_asset_evaluations": pool,
                "universe_count": 11, "eligible_count": 11,
            },
        )
        self.assertEqual(len(document["selected_top_20"]), 10)
        self.assertEqual(len(document["selected_top_20"]), 10)
        self.assertEqual(len(document["active_candidates"]), 10)
        self.assertEqual(
            [x["symbol"] for x in document["selected_top_20"]],
            [x["symbol"] for x in document["active_candidates"]],
        )
        self.assertIn("PF_TESTUSD", [x["symbol"] for x in document["active_candidates"]])
        self.assertEqual(document["selected_top_20"][0]["symbol"], "PF_TESTUSD")

    def test_engine3_invalidated_candidate_is_replaced_until_a_new_engine1_snapshot_arrives(self):
        old = candidate("invalidated-1")
        pool = [
            {"symbol": "PF_TESTUSD", "direction": "bullish", "score": 99.0,
             "eligible": True, "quote_volume_24h": 100.0},
        ] + [
            {"symbol": f"PF_NEXT{i}USD", "direction": "bullish", "score": 90.0-i,
             "eligible": True, "quote_volume_24h": 100.0-i}
            for i in range(10)
        ]
        document = self._run_engine2(
            {"active_candidates": [old], "resolved_blocks": {}},
            {"resolved_candidates": {"invalidated-1": {
                "symbol": "PF_TESTUSD", "direction": "bullish",
                "reason": "engine3_invalidated",
                "resolved_at": (datetime.now(timezone.utc) + timedelta(hours=1)).isoformat(),
            }}},
            {
                "btc_gate": {"active": True, "direction": "bullish", "stage": "early",
                             "stage_fa": "ابتدای روند", "rejection_reasons": []},
                "selected_top_20": pool[:1], "all_asset_evaluations": pool,
                "universe_count": 11, "eligible_count": 11,
            },
        )
        self.assertEqual(len(document["selected_top_20"]), 10)
        self.assertEqual(len(document["active_candidates"]), 10)
        # A non-signalled invalidated candidate is eligible for a fresh candidate ID.
        self.assertIn("PF_TESTUSD", [x["symbol"] for x in document["active_candidates"]])

    def test_candidate_outside_daily_top_ten_is_not_retained(self):
        now = datetime.now(timezone.utc)
        old = candidate()
        old["first_seen_at"] = (now - timedelta(minutes=31)).isoformat()
        previous = {
            "generated_at": now.isoformat(),
            "candidate_set_hash": "old-hash",
            "active_candidates": [old],
            "resolved_blocks": {},
        }
        document = self._run_engine2(
            previous, {"resolved_candidates": {}},
            {
                "btc_gate": {
                    "active": True, "direction": "bullish", "stage": "early",
                    "stage_fa": "ابتدای روند", "confidence": 90, "rejection_reasons": [],
                },
                "selected_top_20": [],
                "universe_count": 1, "eligible_count": 1,
            },
            price=101.0, atr=0.1, swing_low_age=30,
        )
        self.assertEqual(len(document["active_candidates"]), 0)
        self.assertEqual(document["selected_top_20"], [])

    def test_candidate_is_removed_immediately_when_live_price_exits_original_swing_box(self):
        now = datetime.now(timezone.utc)
        old = candidate()
        previous = {
            "generated_at": now.isoformat(),
            "candidate_set_hash": "old-hash",
            "active_candidates": [old],
            "resolved_blocks": {},
        }
        document = self._run_engine2(
            previous, {"resolved_candidates": {}},
            {
                "btc_gate": {
                    "active": True, "direction": "bullish", "stage": "early",
                    "stage_fa": "ابتدای روند", "confidence": 90, "rejection_reasons": [],
                },
                "selected_top_20": [],
                "universe_count": 1, "eligible_count": 1,
            },
            price=103.01, atr=0.1, swing_low_age=30,
        )
        self.assertEqual(document["active_candidates"], [])
        self.assertNotIn("PF_TESTUSD|bullish", document["resolved_blocks"])

    def test_reselection_keeps_candidate_without_any_five_hour_deadline(self):
        now = datetime.now(timezone.utc)
        first_seen = now - timedelta(minutes=25)
        old = candidate()
        old["first_seen_at"] = first_seen.isoformat()
        old["expires_at"] = first_seen.timestamp() + 30 * 60
        previous = {
            "generated_at": now.isoformat(),
            "candidate_set_hash": "old-hash",
            "active_candidates": [old],
            "resolved_blocks": {},
        }
        document = self._run_engine2(
            previous, {"resolved_candidates": {}},
            {
                "btc_gate": {
                    "active": True, "direction": "bullish", "stage": "early",
                    "stage_fa": "ابتدای روند", "confidence": 90, "rejection_reasons": [],
                },
                "selected_top_20": [{"symbol": "PF_TESTUSD", "direction": "bullish",
                                     "score": 58.0, "phase": "early_trend"}],
                "universe_count": 1, "eligible_count": 1,
            },
        )
        kept = document["active_candidates"][0]
        self.assertEqual(kept["candidate_id"], old["candidate_id"])
        self.assertEqual(kept["first_seen_at"], first_seen.isoformat())
        self.assertNotIn("expires_at", kept)
        self.assertIn("last_selected_at", kept)

    def test_candidate_remains_active_without_five_hour_deadline_when_swing_is_valid(self):
        now = datetime.now(timezone.utc)
        old = candidate()
        old["selected_at"] = (now - timedelta(minutes=31)).isoformat()
        old["last_selected_at"] = old["selected_at"]
        old["expires_at"] = now.timestamp() - 60
        previous = {
            "generated_at": now.isoformat(),
            "candidate_set_hash": "old-hash",
            "active_candidates": [old],
            "resolved_blocks": {},
        }
        document = self._run_engine2(
            previous, {"resolved_candidates": {}},
            {
                "btc_gate": {"active": True, "direction": "bullish", "stage": "early",
                             "stage_fa": "ابتدای روند", "confidence": 90, "rejection_reasons": []},
                "selected_top_20": [{"symbol": "PF_TESTUSD", "direction": "bullish",
                                     "score": 84.0, "phase": "early_trend"}],
                "universe_count": 1, "eligible_count": 1,
            },
        )
        self.assertEqual(len(document["active_candidates"]), 1)
        kept = document["active_candidates"][0]
        self.assertEqual(kept["candidate_id"], old["candidate_id"])
        self.assertNotIn("expires_at", kept)

    def test_legacy_retained_candidate_is_cleared_when_btc_gate_is_closed(self):
        now = datetime.now(timezone.utc)
        first_seen = now - timedelta(minutes=25)
        old = candidate()
        old["first_seen_at"] = first_seen.isoformat()
        old["expires_at"] = first_seen.timestamp() + 3 * 60 * 60
        previous = {
            "generated_at": now.isoformat(),
            "candidate_set_hash": "old-hash",
            "active_candidates": [old],
            "resolved_blocks": {},
        }
        document = self._run_engine2(
            previous, {"resolved_candidates": {}},
            {"btc_gate": closed_gate(), "selected_top_20": [], "universe_count": 1},
        )
        self.assertEqual(document["active_candidates"], [])

    def test_new_candidate_gets_stable_handoff_identity(self):
        previous = {"candidate_set_hash": None, "active_candidates": [], "resolved_blocks": {}}
        document = self._run_engine2(
            previous, {"resolved_candidates": {}},
            {
                "btc_gate": {
                    "active": True, "direction": "bullish", "stage": "early",
                    "stage_fa": "ابتدای روند", "confidence": 90,
                    "rejection_reasons": [],
                },
                "selected_top_20": [{"symbol": "PF_NEWUSD", "direction": "bullish",
                                     "score": 51.0, "phase": "early_trend"}],
                "universe_count": 1, "eligible_count": 1,
            },
        )
        selected = document["active_candidates"]
        self.assertEqual(len(selected), 1)
        self.assertTrue(selected[0]["candidate_id"])
        self.assertEqual(selected[0]["symbol"], "PF_NEWUSD")
        self.assertEqual(selected[0]["btc_direction"], "bullish")
        self.assertNotIn("first_seen_at", selected[0])
        self.assertTrue(selected[0]["selected_at"])
        self.assertNotIn("expires_at", selected[0])


class FinalSignalGeometryTests(unittest.TestCase):
    def test_short_signal_discards_crossed_target_and_recalculates_from_live_entry(self):
        geometry = runner._final_signal_geometry(
            {
                "stop_loss": 102.0,
                "targets": {"tp1": 101.0, "tp2": 97.0},
                "recommended_leverage": 10.0,
            },
            100.0,
            "bearish",
        )
        self.assertTrue(geometry["valid"], geometry)
        self.assertEqual(geometry["entry_price"], 100.0)
        self.assertEqual(geometry["targets"], {"tp1": 97.0})
        self.assertAlmostEqual(geometry["risk_pct_price"], 2.0)
        self.assertAlmostEqual(geometry["risk_reward"]["tp1"], 1.5)
        self.assertAlmostEqual(geometry["nearest_target_reward_risk"], 1.5)

    def test_signal_is_allowed_when_nearest_remaining_target_is_below_one_r(self):
        geometry = runner._final_signal_geometry(
            {"stop_loss": 102.0, "targets": {"tp1": 99.0}},
            100.0,
            "bearish",
        )
        self.assertTrue(geometry["valid"], geometry)
        self.assertLess(geometry["nearest_target_reward_risk"], 1.0)

    def test_signal_geometry_rejects_crossed_stop(self):
        geometry = runner._final_signal_geometry(
            {"stop_loss": 98.0, "targets": {"tp1": 105.0}},
            100.0,
            "bearish",
        )
        self.assertFalse(geometry["valid"], geometry)
        self.assertIn("حد ضرر معتبر", geometry["reason"])

    def test_signal_geometry_rejects_missing_target(self):
        geometry = runner._final_signal_geometry(
            {"stop_loss": 98.0, "targets": {}}, 100.0, "bullish"
        )
        self.assertFalse(geometry["valid"], geometry)
        self.assertIn("هدف ساختاری معتبر", geometry["reason"])
        no_levels = runner._final_signal_geometry(
            {"stop_loss": None, "targets": {}}, 100.0, "bullish"
        )
        self.assertFalse(no_levels["valid"], no_levels)
        self.assertIn("حد ضرر معتبر", no_levels["reason"])

    def test_signal_is_allowed_when_leveraged_stop_risk_exceeds_thirty_percent(self):
        geometry = runner._final_signal_geometry(
            {
                "stop_loss": 96.0,
                "targets": {"tp1": 110.0},
                "recommended_leverage": 10.0,
            },
            100.0,
            "bullish",
        )
        self.assertTrue(geometry["valid"], geometry)
        self.assertGreater(geometry["margin_loss_pct_at_recommended_leverage"], 30.0)


if __name__ == "__main__":
    unittest.main()
