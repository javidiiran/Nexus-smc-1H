import unittest
from datetime import datetime, timezone
from unittest.mock import patch

from nexus import independent_runner as runner


FIXED_EVENT_TIME_MS = int(datetime.now(timezone.utc).timestamp() * 1000) // 900_000 * 900_000 - 900_000


def candidate(symbol="PF_TESTUSD", direction="bullish", event_id="evt-1"):
    return {
        "symbol": symbol, "source_key": symbol, "direction": direction, "score": 5.0,
        "eligible": True, "daily_return_24h_pct": 1.0, "change_6h_pct": 0.5,
        "asset_1h_rsi": {"status": "ok", "allowed": True, "value": 60.0, "signal": 50.0},
        "asset_1h_fatigue_guard": {"status": "healthy", "blocked": False},
        "asset_1h_fatigue_allowed": True,
        "asset_gate": {"daily_trend_healthy": True, "rsi_1h": True, "fatigue_1h": True},
        "discovery_setup": {"timeframe": "1h", "continuation_structure": {
            "qualified": True, "timeframe": "1h", "direction": direction,
        }, "zone": {
            "qualified": True, "timeframe": "1h",
            "location": "1h_support" if direction == "bullish" else "1h_resistance",
            "zone_low": 99.5, "zone_high": 100.5, "atr": 1.0,
        }, "trigger_15m": {
            "qualified": True, "direction": direction, "event_id": f"sqzmom15:{event_id}",
            "pivot_candle_time": FIXED_EVENT_TIME_MS,
        }},
        "swing_setup": {
            "qualified": True, "timeframe": "1h",
            "location": "1h_support" if direction == "bullish" else "1h_resistance",
            "allowed_price_box_low": 99.5, "allowed_price_box_high": 100.5,
            "current_price": 100.1, "atr": 1.0,
            "level_position": {"eligible": True, "state": "inside_box"},
        },
    }


class EngineHandoffTests(unittest.TestCase):
    def _run_engine2(self, raw_result, previous=None):
        now_ms = int(datetime.now(timezone.utc).timestamp() * 1000)
        candle_rows = [
            {"time": now_ms - 89 * 3600000 + i * 3600000, "open": 100.0,
             "high": 100.2, "low": 99.8, "close": 100.1, "volume": 1000.0}
            for i in range(90)
        ]
        symbols = {
            str(item.get("symbol")): item
            for item in (raw_result.get("selected_top_10") or [])
        }
        context = {
            "generated_at": datetime.now(timezone.utc).isoformat(), "btc": {},
            "assets": {
                symbol: {
                    "symbol": symbol, "data_status": "ok", "last_price": 100.1,
                    "daily_trend": {"return_24h_pct": item.get("daily_return_24h_pct", 1.0),
                                    "direction": "bullish", "trend_stage": "persistent",
                                    "range_like": False, "late_or_extended": False},
                    "timeframes": {
                        "1h": {"status": "ok", "direction": "bullish",
                               "momentum_pct": {"6bar": item.get("change_6h_pct", 0.5)}},
                        "4h": {"status": "ok", "direction": "bullish",
                               "trend_score": 70.0, "trend_stage": "strong_trend"},
                    },
                    "discovery_1h_candles": candle_rows,
                    "discovery_15m_candles": [
                        {"time": now_ms - 89 * 15 * 60_000 + i * 15 * 60_000,
                         "open": 100.0, "high": 100.2, "low": 99.8,
                         "close": 100.1, "volume": 1000.0}
                        for i in range(90)
                    ],
                    "smc_15m_latest_breakout": {
                        "status": "ok",
                        "event": {"direction": item.get("direction", "bullish"), "event_id": "test-15m"},
                    },
                    "smc_30m_latest_breakout": {
                        "status": "ok",
                        "event": {"direction": item.get("direction", "bullish"), "event_id": "test-30m"},
                    },
                }
                for symbol, item in symbols.items()
            },
        }
        previous = previous or {}
        saved = []
        def fake_load(path, token, repository, default=None):
            if path == runner.ENGINE1_PATH:
                return context, None
            if path == runner.ENGINE2_PATH:
                return previous, None
            if path == runner.ENGINE2_SIGNAL_STATE_PATH:
                return {"resolved_candidates": {}, "candidate_windows": {}}, None
            return default, None
        with patch.object(runner, "load_json", side_effect=fake_load), \
             patch.object(runner, "save_json", side_effect=lambda *a, **k: saved.append(a)), \
             patch.object(runner, "evaluate_hourly_fatigue", return_value={"status": "healthy", "blocked": False}), \
             patch.object(runner, "_hourly_candles", return_value=[
                 {"time": i * 3600000, "open": 100.0, "high": 100.2,
                  "low": 99.8, "close": 100.1, "volume": 1000.0}
                 for i in range(90)
             ]), \
             patch.object(runner, "_hourly_candles_fresh", return_value=True), \
             patch.object(runner, "_hourly_trend_direction", return_value="bullish"), \
             patch.object(runner, "_rsi_signal_pair", return_value=(60.0, 50.0)), \
             patch.object(runner.TrendIntelligenceEngine, "_btc_gate",
                          return_value=raw_result["btc_gate"]), \
             patch.object(runner.TrendIntelligenceEngine, "run", return_value=raw_result), \
             patch.object(runner, "_btc_final_signal_gate", return_value={
                 "allowed": True, "btc_direction": "bullish",
             }), \
             patch.object(runner, "_ensure_engine2_signal_monitor", return_value=True):
            runner.run_engine2_cycle("token", "owner/repo")
        return next(args[1] for args in saved if args[0] == runner.ENGINE2_PATH)

    def test_runner_passes_candidates_selected_by_sqzmom_and_other_asset_gates(self):
        item = candidate()
        raw = {"btc_gate": {"active": True, "direction": "bullish", "timeframe": "30m"},
               "selected_top_10": [item], "eligible_count": 1, "universe_count": 1}
        document = self._run_engine2(raw, previous={"active_candidates": [
            {"symbol": "PF_OLD", "direction": "bearish", "swing_setup": {"invalid": True}}
        ]})
        self.assertEqual([x["symbol"] for x in document["selected_top_10"]], ["PF_TESTUSD"])
        self.assertEqual(document["resolved_blocks"], {})
        self.assertEqual(document["btc_gate"]["timeframe"], "30m")

    def test_runner_hands_off_up_to_ten_candidates(self):
        items = [candidate(f"PF_{i:02d}", "bullish", f"evt-{i}") for i in range(25)]
        raw = {"btc_gate": {"active": True, "direction": "bullish", "timeframe": "30m"},
               "selected_top_10": items, "eligible_count": 25, "universe_count": 25}
        document = self._run_engine2(raw)
        self.assertEqual(len(document["active_candidates"]), 10)
        self.assertEqual(document["selected_count"], 10)

    def test_candidate_id_is_stable_for_the_same_sqzmom_event(self):
        raw = {"btc_gate": {"active": True, "direction": "bullish", "timeframe": "30m"},
               "selected_top_10": [candidate()], "eligible_count": 1, "universe_count": 1}
        first = self._run_engine2(raw)
        second = self._run_engine2(raw, previous=first)
        self.assertEqual(first["active_candidates"][0]["candidate_id"],
                         second["active_candidates"][0]["candidate_id"])

    def test_empty_new_smc_selection_clears_previous_candidates(self):
        raw = {"btc_gate": {"active": False, "direction": None, "timeframe": "30m"},
               "selected_top_10": [], "eligible_count": 0, "universe_count": 1}
        previous = {"active_candidates": [candidate()], "resolved_blocks": {"old": {"reason": "legacy"}}}
        document = self._run_engine2(raw, previous=previous)
        self.assertEqual(document["active_candidates"], [])
        self.assertEqual(document["selected_top_10"], [])


class FinalSignalGeometryTests(unittest.TestCase):
    def test_short_signal_discards_crossed_target_and_recalculates_from_live_entry(self):
        geometry = runner._final_signal_geometry(
            {
                "stop_loss": 102.0,
                "swing_high_15m": 101.5, "stop_atr_buffer_15m": 0.5,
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
            {"stop_loss": 102.0, "swing_high_15m": 101.5,
             "stop_atr_buffer_15m": 0.5, "targets": {"tp1": 99.0}},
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
            {"stop_loss": 98.0, "swing_low_15m": 98.5,
             "stop_atr_buffer_15m": 0.5, "targets": {}}, 100.0, "bullish"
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
                "swing_low_15m": 96.5, "stop_atr_buffer_15m": 0.5,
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
