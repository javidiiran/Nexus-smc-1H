import unittest
from unittest.mock import patch
from nexus.engine3 import (EntryTradePlanner, LEVERAGE, _directional_momentum_state, _hourly_swing_levels, _limit_entry_zone, _plan_one, _plan_one_triggered, _recent_volume_ratio, _sqzmom_series, _smc_order_block, _valid_entry_zone, _15m_trigger_confirmation, _five_minute_alignment, _trigger_in_recent_seven_with_followthrough, _macd_line_aligned, _macd_color_transition_filter)


def candle(ts, value, volume=1000):
    return {"time": ts, "open": value - 0.2, "high": value + 0.5,
            "low": value - 0.5, "close": value, "volume": volume}


class EngineThreeTests(unittest.TestCase):
    def test_entry_planner_preserves_technical_rating_when_structural_fetch_fails(self):
        symbol = "PF_RATINGUSD"
        ratings = {"ratings": {
            "5m": "BULLISH", "15m": "BEARISH", "30m": "NEUTRAL",
            "1h": "BULLISH", "4h": "BEARISH", "1d": "NEUTRAL",
        }, "status": "ok"}

        class FailedCandleClient:
            def get_many_sequential(self, symbols, lookbacks, spacing_seconds):
                return (
                    {"1h": {}, "15m": {}, "5m": {}, "1m": {}},
                    {"1h": [symbol], "15m": [symbol], "5m": [symbol], "1m": [symbol]},
                )

        result = EntryTradePlanner(FailedCandleClient()).run({
            "selected_top_20": [{
                "symbol": symbol, "direction": "bullish",
                "technical_rating": ratings,
            }]
        })
        self.assertEqual(result["plans"][0]["technical_rating"], ratings)

    def test_15m_macd_accepts_transition_earlier_in_five_bars_when_latest_is_dark(self):
        bars = [candle(i * 900000, 100+i*0.1) for i in range(60)]
        # Older light-red -> dark-red transition, with the newest closed bar still dark-red.
        histogram = [0.0] * 55 + [-0.50, -0.40, -0.45, -0.46, -0.48]
        with patch("nexus.engine3._macd_histogram_series", return_value=histogram):
            result = _macd_color_transition_filter(
                bars, "bullish", "15m", lookback_bars=5, require_latest_dark=True
            )
        self.assertTrue(result["confirmed"], result)
        self.assertTrue(result["checks"]["last_closed_bar_is_dark_in_signal_direction"])

    def test_15m_macd_rejects_if_latest_closed_bar_is_not_dark(self):
        bars = [candle(i * 900000, 100+i*0.1) for i in range(60)]
        # A valid light-red -> dark-red pair exists, but the newest bar turns light again.
        histogram = [0.0] * 55 + [-0.50, -0.40, -0.45, -0.46, -0.44]
        with patch("nexus.engine3._macd_histogram_series", return_value=histogram):
            result = _macd_color_transition_filter(
                bars, "bullish", "15m", lookback_bars=5, require_latest_dark=True
            )
        self.assertFalse(result["confirmed"])

    def test_15m_macd_sell_accepts_light_green_anywhere_plus_latest_dark_green_with_latest_dark(self):
        bars = [candle(i * 900000, 100-i*0.1) for i in range(60)]
        histogram = [0.0] * 55 + [0.50, 0.40, 0.45, 0.46, 0.48]
        with patch("nexus.engine3._macd_histogram_series", return_value=histogram):
            result = _macd_color_transition_filter(
                bars, "bearish", "15m", lookback_bars=5, require_latest_dark=True
            )
        self.assertTrue(result["confirmed"], result)
        self.assertEqual(result["color_transition"], "light_green_anywhere_plus_latest_dark_green")

    def test_5m_macd_requires_transition_in_five_bars_and_latest_dark_bar(self):
        bars = [candle(i * 300000, 100+i*0.1) for i in range(60)]
        histogram = [0.0] * 55 + [-0.50, -0.40, -0.45, -0.46, -0.48]
        with patch("nexus.engine3._macd_histogram_series", return_value=histogram):
            result = _macd_color_transition_filter(
                bars, "bullish", "5m", lookback_bars=5, require_latest_dark=True
            )
        self.assertTrue(result["confirmed"], result)
        self.assertTrue(result["checks"]["last_closed_bar_is_dark_in_signal_direction"])

    def test_1m_macd_requires_transition_in_five_bars_and_latest_dark_bar(self):
        bars = [candle(i * 60000, 100-i*0.1) for i in range(60)]
        histogram = [0.0] * 55 + [0.50, 0.40, 0.45, 0.46, 0.48]
        with patch("nexus.engine3._macd_histogram_series", return_value=histogram):
            result = _macd_color_transition_filter(
                bars, "bearish", "1m", lookback_bars=5, require_latest_dark=True
            )
        self.assertTrue(result["confirmed"], result)
        self.assertEqual(result["color_transition"], "light_green_anywhere_plus_latest_dark_green")
        self.assertTrue(result["checks"]["last_closed_bar_is_dark_in_signal_direction"])


    def test_latest_dark_bar_without_five_bar_transition_is_rejected_on_all_timeframes(self):
        for timeframe, step in (("15m", 900000), ("5m", 300000), ("1m", 60000)):
            with self.subTest(timeframe=timeframe, direction="bullish"):
                bars = [candle(i * step, 100+i*0.1) for i in range(60)]
                histogram = [0.0] * 55 + [-0.50, -0.60, -0.70, -0.80, -0.90]
                with patch("nexus.engine3._macd_histogram_series", return_value=histogram):
                    result = _macd_color_transition_filter(
                        bars, "bullish", timeframe, lookback_bars=5, require_latest_dark=True
                    )
                self.assertFalse(result["confirmed"])
                self.assertFalse(result["checks"]["matching_light_bar_found_in_last_n_closed_candles"])

            with self.subTest(timeframe=timeframe, direction="bearish"):
                bars = [candle(i * step, 100-i*0.1) for i in range(60)]
                histogram = [0.0] * 55 + [0.50, 0.60, 0.70, 0.80, 0.90]
                with patch("nexus.engine3._macd_histogram_series", return_value=histogram):
                    result = _macd_color_transition_filter(
                        bars, "bearish", timeframe, lookback_bars=5, require_latest_dark=True
                    )
                self.assertFalse(result["confirmed"])
                self.assertFalse(result["checks"]["matching_light_bar_found_in_last_n_closed_candles"])

    def setUp(self):
        self.now = 2_000_000_000_000
        self.candidate = {
            "symbol": "PF_TESTUSD", "direction": "bullish",
            "hourly": {"asset_1h_trend_direction": "bullish", "four_hour_direction": "bullish"},
        }

    def test_production_planner_calls_staged_path_not_legacy_planner(self):
        class FakeClient:
            def get_many_1h(self, symbols, lookback_hours):
                return ({symbol: [] for symbol in symbols}, set())
            def get_many_15m(self, symbols, lookback_hours):
                return ({symbol: [] for symbol in symbols}, set())
            def get_many_5m(self, symbols, lookback_hours):
                return ({symbol: [] for symbol in symbols}, set())
            def get_many_1m(self, symbols, lookback_hours):
                return ({symbol: [] for symbol in symbols}, set())
        candidate = {"symbol": "PF_TESTUSD", "direction": "bullish"}
        with patch("nexus.engine3._plan_one_triggered", return_value={
            "symbol": "PF_TESTUSD", "direction": "bullish",
            "status": "waiting_confirmation", "entry": 100.0,
            "stop_loss": 99.0, "signal_gate_status": "waiting_for_15m_trigger",
        }) as staged, patch("nexus.engine3._plan_one", side_effect=AssertionError(
            "legacy planner must not be used by production"
        )):
            result = EntryTradePlanner(client=FakeClient()).run({"selected_top_20": [candidate]})
        staged.assert_called_once()
        self.assertEqual(result["plans"][0]["signal_gate_status"], "waiting_for_15m_trigger")

    def test_planner_builds_a_separate_entry_plan_for_all_twenty_engine2_candidates(self):
        lookbacks = {}
        class FakeClient:
            def get_many_1h(self, symbols, lookback_hours):
                lookbacks["1h"] = lookback_hours
                return ({symbol: [] for symbol in symbols}, set())

            def get_many_15m(self, symbols, lookback_hours):
                return ({symbol: [] for symbol in symbols}, set())

            def get_many_5m(self, symbols, lookback_hours):
                return ({symbol: [] for symbol in symbols}, set())

            def get_many_1m(self, symbols, lookback_hours):
                lookbacks["1m"] = lookback_hours
                return ({symbol: [] for symbol in symbols}, set())

        candidates = [
            {"symbol": f"PF_COIN{i}USD", "direction": "bullish",
             "score": 90-i, "rank": i+1,
             "hourly": {"four_hour_direction": "bullish"},
             "technical_rating": {"5m": "BULLISH", "15m": "BULLISH", "30m": "NEUTRAL",
                                  "1h": "BULLISH", "4h": "BULLISH", "1d": "BULLISH"}}
            for i in range(20)
        ]
        with patch("nexus.engine3._plan_one_triggered", side_effect=lambda item, *_: {
            "symbol": item["symbol"], "direction": item["direction"],
            "status": "waiting_confirmation", "reason": "simulated provisional plan",
        }):
            result = EntryTradePlanner(client=FakeClient()).run({"selected_top_20": candidates})
        self.assertEqual(result["candidate_count"], 20)
        self.assertEqual(lookbacks["1h"], 600)
        self.assertEqual(lookbacks["1m"], 10)
        self.assertEqual(len(result["plans"]), 20)
        self.assertEqual([item["symbol"] for item in result["plans"]],
                         [item["symbol"] for item in candidates])
        self.assertTrue(all(item["status"] == "waiting_confirmation" for item in result["plans"]))

    def test_sequential_planner_fetches_twenty_days_of_hourly_structure(self):
        captured = {}
        class FakeClient:
            def get_many_sequential(self, symbols, lookbacks, spacing_seconds):
                captured["lookbacks"] = dict(lookbacks)
                captured["spacing_seconds"] = spacing_seconds
                return (
                    {tf: {symbol: [] for symbol in symbols} for tf in lookbacks},
                    {tf: [] for tf in lookbacks},
                )
        candidate = {"symbol": "PF_TESTUSD", "direction": "bullish"}
        with patch("nexus.engine3._plan_one_triggered", return_value={
            "symbol": "PF_TESTUSD", "direction": "bullish",
            "status": "waiting_confirmation", "reason": "provisional",
        }):
            EntryTradePlanner(client=FakeClient()).run({"selected_top_20": [candidate]})
        self.assertEqual(captured["lookbacks"]["1h"], 600)
        self.assertEqual(captured["lookbacks"]["15m"], 72)
        self.assertEqual(captured["lookbacks"]["5m"], 24)
        self.assertEqual(captured["lookbacks"]["1m"], 10)
        self.assertEqual(captured["spacing_seconds"], 5.0)

    def test_inverted_or_nonpositive_entry_zone_is_rejected(self):
        self.assertFalse(_valid_entry_zone({"low": 0.933, "high": 0.932}))
        self.assertFalse(_valid_entry_zone({"low": 0.0, "high": 0.1}))
        self.assertTrue(_valid_entry_zone({"low": 0.9, "high": 0.9}))
        self.assertTrue(_valid_entry_zone({"low": 0.9, "high": 1.0}))

    def test_volume_confirmation_smooths_a_single_zero_volume_closed_bar(self):
        bars = [candle(i * 300000, 100 + i * 0.01, 1000) for i in range(23)]
        bars[-3]["volume"] = 1500
        bars[-2]["volume"] = 1500
        bars[-1]["volume"] = 0
        self.assertAlmostEqual(_recent_volume_ratio(bars), 1.0)

    def test_short_limit_zone_waits_when_there_is_not_enough_room(self):
        self.assertIsNone(_limit_entry_zone(100.0, 100.15, 1.0, "short", 101.0))
        plan = _limit_entry_zone(100.0, 102.0, 1.0, "short", 101.0)
        self.assertIsNotNone(plan)
        entry, zone = plan
        self.assertGreater(zone["low"], 100.0)
        self.assertLess(zone["high"], 102.0)
        self.assertLessEqual(zone["low"], entry)
        self.assertGreaterEqual(zone["high"], entry)

    def test_refuses_when_hourly_trend_is_invalidated(self):
        h1 = [candle(self.now - (100-i)*3600000, 200-i) for i in range(90)]
        m5 = [candle(self.now - (100-i)*300000, 100+i*0.1) for i in range(90)]
        result = _plan_one(self.candidate, h1, m5, self.now)
        self.assertEqual(result["status"], "invalidated")

    def test_asset_4h_is_context_not_a_hard_engine3_gate(self):
        h1 = [candle(self.now - (100-i)*3600000, 100+i*0.08) for i in range(90)]
        m5 = [candle(self.now - (100-i)*300000, 100+i*0.08) for i in range(90)]
        for h4_direction in ("neutral", "unknown", None):
            candidate = {
                "symbol": "PF_TESTUSD", "direction": "bullish",
                "hourly": {"four_hour_direction": h4_direction},
            }
            result = _plan_one(candidate, h1, m5, self.now)
            self.assertNotEqual(result["status"], "invalidated", h4_direction)
            self.assertEqual(result["four_hour_context_direction"], h4_direction)
            self.assertFalse(result["four_hour_context_supports_direction"])

    def test_no_setup_is_not_fabricated_when_trigger_missing(self):
        h1 = [candle(self.now - (100-i)*3600000, 100+i*0.01) for i in range(90)]
        m5 = [candle(self.now - (100-i)*300000, 100+i*0.01) for i in range(90)]
        result = _plan_one(self.candidate, h1, m5, self.now)
        self.assertIn(result["status"], ("waiting_confirmation", "setup_ready"))
        self.assertIsNotNone(result.get("entry"))
        self.assertIsNotNone(result.get("stop_loss"))
        self.assertLess(result["stop_loss"], result["entry"])
        self.assertEqual(result["stop_structure_timeframe"], "1h")
        self.assertEqual(result["target_timeframe"], "1h")
        self.assertNotIn("risk_reward", result)


    def test_detects_healthy_midtrend_pullback_continuation(self):
        # Strong rising hourly context.
        h1 = [candle(self.now - (100-i)*3600000, 100+i*0.08) for i in range(90)]
        # 5M uptrend, a shallow pullback toward EMA20, then bullish resumption.
        values = [100 + i*0.08 for i in range(90)]
        m5 = [candle(self.now - (100-i)*300000, value, 1000) for i, value in enumerate(values)]
        # Shape a multi-candle controlled retracement while preserving EMA50.
        for j, value in zip(range(84, 89), [106.70, 106.66, 106.62, 106.68, 106.76]):
            m5[j] = {"time": self.now - (100-j)*300000, "open": value+0.03,
                     "high": value+0.12, "low": value-0.18,
                     "close": value, "volume": 900}
        # Resume upward, but stay below the prior 12-bar high so this is
        # specifically a continuation-pullback entry, not a breakout.
        m5[-1] = {"time": self.now - 300000, "open": 106.76, "high": 106.90,
                  "low": 106.68, "close": 106.85, "volume": 900}
        with patch("nexus.engine3._hourly_swing_levels", return_value=(106.0, {"tp1": 108.0})):
            result = _plan_one(self.candidate, h1, m5, self.now)
        self.assertEqual(result["status"], "setup_ready", result.get("reason"))
        self.assertEqual(result["trigger"], "healthy_pullback_continuation")
        self.assertLess(result["entry"], result["current_reference_price"])
        self.assertEqual(result["entry_basis"], "calculated_structural_pullback_limit")
        self.assertEqual(LEVERAGE, 10.0)
        self.assertEqual(result["leverage_assumption"], 10.0)
        self.assertEqual(result["recommended_leverage"], 10.0)
        self.assertAlmostEqual(result["estimated_margin_loss_pct_at_10x"], result["risk_pct_price"] * 10.0)
        self.assertGreater(result["stop_loss"], 0)
        self.assertLess(result["stop_loss"], result["entry"])
        self.assertEqual(result["stop_reference"], "below_1h_structural_floor")
        self.assertEqual(result["target_method"], "intact_1h_supply_demand_zone_first_touch_edges_after_breakout_validation_no_fixed_multiple")
        target_values = list(result["targets"].values())
        self.assertLessEqual(len(target_values), 4)
        self.assertTrue(all(x > result["entry"] for x in target_values))
        self.assertEqual(target_values, sorted(target_values))
        self.assertEqual(set(result["target_distances_pct"]), set(result["targets"]))
        self.assertTrue(all(value > 0 for value in result["target_distances_pct"].values()))
        self.assertAlmostEqual(result["stop_structure_level_1h"] - result["stop_loss"],
                               result["stop_atr_buffer_1h"])

    def test_setup_waits_instead_of_ready_when_no_intact_hourly_target_exists(self):
        h1 = [candle(self.now - (100-i)*3600000, 100+i*0.08) for i in range(90)]
        values = [100 + i*0.08 for i in range(90)]
        m5 = [candle(self.now - (100-i)*300000, value, 1000) for i, value in enumerate(values)]
        for j, value in zip(range(84, 89), [106.70, 106.66, 106.62, 106.68, 106.76]):
            m5[j] = {"time": self.now - (100-j)*300000, "open": value+0.03,
                     "high": value+0.12, "low": value-0.18,
                     "close": value, "volume": 900}
        m5[-1] = {"time": self.now - 300000, "open": 106.76, "high": 106.90,
                  "low": 106.68, "close": 106.85, "volume": 900}
        with patch("nexus.engine3._hourly_swing_levels", return_value=(106.0, {})):
            result = _plan_one(self.candidate, h1, m5, self.now)
        self.assertEqual(result["status"], "waiting_confirmation")
        self.assertEqual(result["plan_status"], "waiting_for_structural_target")
        self.assertEqual(result["targets"], {})
        self.assertEqual(result["trigger"], "healthy_pullback_continuation")

    def test_confirmed_smc_order_block_retest_is_an_entry_trigger(self):
        h1 = [candle(self.now - (100-i)*3600000, 100+i*0.08) for i in range(90)]
        values = [100 + i*0.08 for i in range(90)]
        m5 = [candle(self.now - (100-i)*300000, value, 1000) for i, value in enumerate(values)]
        for j, value in zip(range(84, 89), [106.70, 106.66, 106.62, 106.68, 106.76]):
            m5[j] = {"time": self.now - (100-j)*300000, "open": value+0.03,
                     "high": value+0.12, "low": value-0.18,
                     "close": value, "volume": 900}
        m5[-1] = {"time": self.now - 300000, "open": 106.76, "high": 106.90,
                  "low": 106.68, "close": 106.85, "volume": 900}
        confluence = {
            "score": 3, "checks": {"macd": True, "sqzmom": True, "rsi_recovery": True,
                "smc_order_block": True, "volume": False, "bollinger_pullback": False,
                "dmi_adx": False, "market_structure": False},
            "macd_confirmation": "momentum_rising", "macd_histogram": 0.1,
            "macd_histogram_previous": 0.0, "sqzmom_confirmation": "histogram_rising",
            "sqzmom_value": 1.0, "sqzmom_previous": 0.5, "rsi14": 50.0,
            "rsi_recovery": True,
            "smc_order_block": {"status": "valid", "side": "bullish", "low": 106.60, "high": 106.80},
            "smc_zone_status": "near_or_inside_valid_order_block",
            "volume_ratio": 0.9, "volume_ok": True, "bollinger": {},
            "dmi_adx": {}, "structure": {},
        }
        with patch("nexus.engine3._entry_confluence", return_value=confluence):
            with patch("nexus.engine3._hourly_swing_levels", return_value=(106.0, {"tp1": 108.0})):
                result = _plan_one(self.candidate, h1, m5, self.now)
        self.assertEqual(result["status"], "setup_ready", result.get("reason"))
        self.assertEqual(result["trigger"], "smc_order_block_retest")
        self.assertEqual(result["entry_basis"], "smc_order_block_retest")

    def test_limit_entry_is_not_current_market_price(self):
        h1 = [candle(self.now - (100-i)*3600000, 100+i*0.5) for i in range(90)]
        values = [100 + i*0.08 for i in range(90)]
        m5 = [candle(self.now - (100-i)*300000, value, 1500) for i, value in enumerate(values)]
        # Keep a controlled retracement and a confirmed resumption.
        for j, value in zip(range(84, 89), [106.70, 106.66, 106.62, 106.68, 106.76]):
            m5[j] = {"time": self.now - (100-j)*300000, "open": value+0.03,
                     "high": value+0.12, "low": value-0.18,
                     "close": value, "volume": 1500}
        m5[-1] = {"time": self.now - 300000, "open": 106.76, "high": 106.90,
                  "low": 106.68, "close": 106.85, "volume": 1500}
        result = _plan_one(self.candidate, h1, m5, self.now)
        if result["status"] == "setup_ready":
            self.assertLess(result["limit_entry"], result["current_reference_price"])
            self.assertEqual(result["entry_basis"], "preserved_existing_setup_formula")


    def test_short_candidate_gets_limit_above_market_stop_above_swing_and_targets(self):
        candidate = {
            "symbol": "PF_TESTUSD", "direction": "bearish",
            "hourly": {"four_hour_direction": "bearish"},
        }
        h1 = [candle(self.now - (100-i)*3600000, 120-i*0.08) for i in range(90)]
        m5 = [candle(self.now - (100-i)*300000, 120-i*0.08, 1000) for i in range(90)]
        result = _plan_one(candidate, h1, m5, self.now)
        self.assertEqual(result["status"], "waiting_confirmation")
        self.assertGreater(result["entry"], result["current_reference_price"])
        self.assertGreater(result["stop_loss"], result["swing_reference"])
        self.assertEqual(result["stop_reference"], "above_1h_structural_ceiling")
        target_values = list(result["targets"].values())
        self.assertLessEqual(len(target_values), 4)
        self.assertTrue(all(x < result["entry"] for x in target_values))
        self.assertEqual(target_values, sorted(target_values, reverse=True))

    def test_long_stop_uses_latest_intact_hourly_swing_not_a_broken_pivot(self):
        lows = [98, 97, 96, 90, 96, 88, 92, 86, 94, 96, 93, 97, 98, 99, 100, 101]
        h1 = []
        for i, low in enumerate(lows):
            close = low + 0.5
            if i in (5, 7):
                close = low + 0.2
            h1.append({
                "time": self.now - (len(lows)-i)*3600000,
                "open": close - 0.1, "high": close + 1.0,
                "low": low, "close": close, "volume": 1000,
            })
        stop, _ = _hourly_swing_levels(h1, "long", 105.0, 1.0)
        # The 90 and 88 swing lows were subsequently closed through.
        # The later 93 swing is intact, so the 0.25 ATR buffer belongs below 93.
        self.assertIsNotNone(stop)
        self.assertGreater(stop, 90.0)
        self.assertAlmostEqual(stop, 92.75)

    def test_targets_use_intact_hourly_resistance_zone_edges_and_ignore_broken_zones(self):
        values = [100, 110, 105, 100, 108, 104, 99, 106, 102, 98,
                  104, 100, 97, 102, 99, 96, 100, 98, 95, 99]
        h1 = [
            {"time": self.now-(len(values)-i)*3600000, "open": value-0.2,
             "high": value+0.5, "low": value-0.5, "close": value, "volume": 1000}
            for i, value in enumerate(values)
        ]
        stop, targets = _hourly_swing_levels(h1, "long", 101.0, 1.0)
        self.assertLess(stop, 101.0)
        self.assertEqual(list(targets), ["tp1", "tp2", "tp3", "tp4"])
        self.assertEqual(list(targets.values()), [102.0, 104.0, 106.0, 108.0])
        self.assertTrue(all(x > 101.0 for x in targets.values()))

        broken = list(h1)
        broken[-1] = {**broken[-1], "open": 111.0, "high": 112.0,
                      "low": 110.5, "close": 111.5}
        _, remaining = _hourly_swing_levels(broken, "long", 101.0, 1.0)
        self.assertNotIn(110.0, remaining.values())


    def test_squeeze_momentum_and_smc_order_block_are_calculated(self):
        values = [100 + i * 0.05 for i in range(70)]
        candles = [candle(self.now - (70-i)*300000, value, 1000) for i, value in enumerate(values)]
        candles[-8] = {"time": candles[-8]["time"], "open": 103.0, "high": 103.2,
                       "low": 102.0, "close": 102.2, "volume": 900}
        candles[-1] = {"time": candles[-1]["time"], "open": 104.0, "high": 105.5,
                       "low": 103.9, "close": 105.2, "volume": 1800}
        sqz = _sqzmom_series(candles)
        self.assertGreaterEqual(len(sqz), 2)
        box = _smc_order_block(candles, "long", 0.5)
        self.assertIn(box["status"], ("valid", "no_recent_displacement"))


    def test_momentum_turn_requires_counter_move_then_directional_pivot(self):
        from nexus.engine3 import _momentum_turn
        self.assertTrue(_momentum_turn([-1.0, -1.5, -2.0, -1.8, -1.7], "long"))
        self.assertTrue(_momentum_turn([-1.0, -1.5, -2.0, -2.2, -2.1], "long"))
        self.assertFalse(_momentum_turn([-1.0, -1.5, -2.0, -2.2, -2.3], "long"))
        self.assertTrue(_momentum_turn([1.0, 1.5, 2.0, 1.8, 1.7], "short"))
        self.assertFalse(_momentum_turn([1.0, 1.5, 2.0, 2.2, 2.3], "short"))

    def test_macd_cross_fails_safe_without_enough_closed_candles(self):
        from nexus.engine3 import _macd_directional_cross
        self.assertFalse(_macd_directional_cross([], "long"))
        self.assertFalse(_macd_directional_cross([], "short"))

    def test_insufficient_data_is_reported(self):
        result = _plan_one(self.candidate, [], [], self.now)
        self.assertEqual(result["status"], "insufficient_data")


    def test_trigger_can_occur_on_any_of_last_seven_closed_candles(self):
        bars = [candle(i * 300000, 100 + i, 1000) for i in range(12)]
        def evaluator(prefix, side):
            return {"confirmed": len(prefix) == 6, "score": 1, "checks": {}}
        result = _trigger_in_recent_seven_with_followthrough(bars, "long", evaluator, "test")
        self.assertTrue(result["confirmed"])
        self.assertEqual(result["trigger_candle_index"], 5)
        self.assertTrue(result["directional_followthrough"])
        self.assertEqual(result["trigger_lookback_bars"], 7)

    def test_trigger_older_than_seven_closed_candles_is_rejected(self):
        bars = [candle(i * 300000, 100 + i, 1000) for i in range(12)]
        def evaluator(prefix, side):
            return {"confirmed": len(prefix) == 5, "score": 1, "checks": {}}
        result = _trigger_in_recent_seven_with_followthrough(bars, "long", evaluator, "test")
        self.assertFalse(result["confirmed"])

    def test_trigger_without_later_directional_price_movement_is_rejected(self):
        bars = [candle(i * 300000, 100 + i, 1000) for i in range(11)]
        for index, value in zip(range(6, 11), [104, 103, 102, 101, 90]):
            bars[index] = candle(index * 300000, value, 1000)
        def evaluator(prefix, side):
            return {"confirmed": len(prefix) == 6, "score": 1, "checks": {}}
        result = _trigger_in_recent_seven_with_followthrough(bars, "long", evaluator, "test")
        self.assertFalse(result["confirmed"])
        self.assertFalse(result["directional_followthrough"])

    def test_one_minute_filter_uses_directional_ema_trend_not_macd_cross(self):
        bars = [candle(i * 60000, 100 + i * 0.1) for i in range(50)]
        with patch("nexus.engine3._ema_series", return_value=[100.0, 100.1]):
            aligned = _macd_line_aligned(bars, "long")
        self.assertTrue(aligned["confirmed"])
        self.assertEqual(aligned["trend"], "bullish")

    def test_15m_trigger_requires_modest_volume_and_accepts_momentum_reversal(self):
        bars = [candle(i * 900000, 100+i*0.1, 1000) for i in range(60)]
        momentum = {"confirmed": True, "momentum_count": 1, "checks": {}}
        support = {"score": 1, "checks": {"rsi_recovery": True, "ema9_direction": False,
                              "dmi_adx_direction": False, "volume_participation": False}}
        with patch("nexus.engine3._directional_momentum_state", return_value=momentum), \
             patch("nexus.engine3._timeframe_support", return_value=support), \
             patch("nexus.engine3._smc_15m_breakout", return_value={"confirmed": False}), \
             patch("nexus.engine3._macd_directional_cross", return_value=False), \
             patch("nexus.engine3._recent_volume_ratio", return_value=0.66):
            trigger = _15m_trigger_confirmation(bars, "long")
        self.assertTrue(trigger["confirmed"])
        self.assertEqual(trigger["trigger_type"], "15m_momentum_reversal")
        self.assertTrue(trigger["checks"]["volume_participation_0_65x"])

        with patch("nexus.engine3._directional_momentum_state", return_value=momentum), \
             patch("nexus.engine3._timeframe_support", return_value=support), \
             patch("nexus.engine3._smc_15m_breakout", return_value={"confirmed": False}), \
             patch("nexus.engine3._macd_directional_cross", return_value=False), \
             patch("nexus.engine3._recent_volume_ratio", return_value=0.64):
            rejected = _15m_trigger_confirmation(bars, "long")
        self.assertFalse(rejected["confirmed"])

    def test_15m_smc_breakout_is_an_independent_volume_confirmed_trigger(self):
        bars = [candle(i * 900000, 100+i*0.1, 1000) for i in range(60)]
        with patch("nexus.engine3._directional_momentum_state", return_value={
                "confirmed": False, "momentum_count": 0, "checks": {}}), \
             patch("nexus.engine3._timeframe_support", return_value={"checks": {}}), \
             patch("nexus.engine3._smc_15m_breakout", return_value={
                "confirmed": True, "box": {"status": "valid", "low": 100.0, "high": 101.0}}), \
             patch("nexus.engine3._macd_directional_cross", return_value=False), \
             patch("nexus.engine3._recent_volume_ratio", return_value=0.70):
            trigger = _15m_trigger_confirmation(bars, "long")
        self.assertTrue(trigger["confirmed"])
        self.assertEqual(trigger["trigger_type"], "smc_15m_order_block_breakout")

    def test_5m_macd_cross_can_confirm_after_the_15m_trigger(self):
        bars = [candle(i * 300000, 100+i*0.1, 1000) for i in range(60)]
        with patch("nexus.engine3._directional_momentum_state", return_value={
                "confirmed": False, "momentum_count": 0, "checks": {}}), \
             patch("nexus.engine3._timeframe_support", return_value={
                "checks": {"rsi_recovery": False, "ema9_direction": True,
                           "dmi_adx_direction": False}}), \
             patch("nexus.engine3._macd_directional_cross", return_value=True):
            aligned = _five_minute_alignment(bars, "long")
        self.assertTrue(aligned["confirmed"])
        self.assertTrue(aligned["checks"]["macd_line_signal_cross"])

    def test_15m_trigger_requires_counter_move_then_directional_turn(self):
        candles = [candle(i * 900000, 100+i*0.1, 1200) for i in range(60)]
        with patch("nexus.engine3._macd_histogram_series", return_value=[0.1, 0.2, 0.3, 0.4, 0.5]), patch("nexus.engine3._sqzmom_series", return_value=[0.1, 0.2, 0.3, 0.4, 0.5]):
            no_reversal = _directional_momentum_state(candles, "long", require_counter_move=True)
        self.assertFalse(no_reversal["confirmed"])
        self.assertEqual(no_reversal["momentum_count"], 0)

        with patch("nexus.engine3._macd_histogram_series", return_value=[0.6, 0.5, 0.4, 0.3, 0.31]), patch("nexus.engine3._sqzmom_series", return_value=[0.7, 0.6, 0.5, 0.4, 0.41]):
            reversal = _directional_momentum_state(candles, "long", require_counter_move=True)
        self.assertTrue(reversal["confirmed"])
        self.assertEqual(reversal["momentum_count"], 2)

    def test_new_staged_entry_requires_15m_trigger_then_5m_alignment_and_1m_macd(self):
        h1 = [candle(self.now - (100-i)*3600000, 100+i*0.1) for i in range(90)]
        m15 = [candle(self.now - (90-i)*900000, 100+i*0.12, 1200) for i in range(80)]
        m5 = [candle(self.now - (90-i)*300000, 100+i*0.05, 1200) for i in range(80)]
        m1 = [candle(self.now - (90-i)*60000, 109+i*0.01, 1200) for i in range(80)]
        momentum = {"confirmed": True, "momentum_count": 1, "checks": {}}
        support = {"score": 1, "checks": {"rsi_recovery": True, "ema9_direction": False,
                              "dmi_adx_direction": False, "volume_participation": False}}
        with patch("nexus.engine3._recent_15m_protective_stop", return_value=(106.0, 106.5)), \
             patch("nexus.engine3._hourly_swing_levels", return_value=(95.0, {"tp1": 120.0})), \
             patch("nexus.engine3._directional_momentum_state", return_value=momentum), \
             patch("nexus.engine3._timeframe_support", return_value=support), \
             patch("nexus.engine3._smc_15m_breakout", return_value={"confirmed": False}), \
             patch("nexus.engine3._recent_volume_ratio", return_value=0.8), \
             patch("nexus.engine3._macd_directional_cross", return_value=False), \
             patch("nexus.engine3._macd_color_transition_filter", side_effect=lambda candles, direction, timeframe, lookback_bars=5, require_latest_dark=False: ({"confirmed": True, "timeframe": timeframe, "color_transition": "light_red_to_dark_red" if direction == "bullish" else "light_green_anywhere_plus_latest_dark_green", "trigger_candle_time_ms": 1000} if require_latest_dark else {"confirmed": False, "timeframe": timeframe})), \
             patch("nexus.engine3._macd_line_aligned", return_value={"confirmed": True}), \
             patch("nexus.engine3._plan_one", return_value={"status": "setup_ready", "entry_status": "entry_zone_reached_waiting_live_confirmation", "entry": 99.0, "entry_zone": {"low": 98.5, "high": 99.5}, "entry_basis": "calculated_structural_pullback_limit", "reason": "legacy setup ready"}):
            result = _plan_one_triggered(self.candidate, h1, m15, m5, m1, self.now)
        self.assertEqual(result["status"], "waiting_confirmation", result.get("reason"))
        self.assertEqual(result["signal_gate_status"], "waiting_for_final_btc_gate")
        self.assertTrue(result["entry_setup_confirmed"])
        self.assertEqual(result["stop_structure_timeframe"], "15m")
        self.assertEqual(result["stop_loss"], 106.0)
        self.assertEqual(result["entry_basis"], "preserved_existing_setup_formula")
        self.assertGreater(result["planned_entry"], 0)
        self.assertEqual(result["entry"], result["planned_entry"])
        self.assertLessEqual(result["planned_entry_zone"]["low"], result["planned_entry"])
        self.assertGreaterEqual(result["planned_entry_zone"]["high"], result["planned_entry"])
        self.assertEqual(result["stop_structure_timeframe"], "15m")
        self.assertEqual(result["target_timeframe"], "1h")
        self.assertIn("risk_reward", result)
        self.assertTrue(result["15m_trigger"]["confirmed"])
        self.assertTrue(result["5m_alignment"]["confirmed"])
        self.assertTrue(result["1m_macd_alignment"]["confirmed"])

    def test_provisional_plan_survives_missing_5m_and_1m_confirmation_feeds(self):
        h1 = [candle(self.now - (100-i)*3600000, 100+i*0.1) for i in range(90)]
        m15 = [candle(self.now - (90-i)*900000, 100+i*0.12, 1200) for i in range(80)]
        with patch("nexus.engine3._recent_15m_protective_stop", return_value=(106.0, 106.5)), \
             patch("nexus.engine3._hourly_swing_levels", return_value=(95.0, {"tp1": 120.0})), \
             patch("nexus.engine3._macd_color_transition_filter", side_effect=lambda candles, direction, timeframe, lookback_bars=5, require_latest_dark=False: {"confirmed": timeframe == "15m", "timeframe": timeframe, "color_transition": "light_red_to_dark_red" if direction == "bullish" else "light_green_anywhere_plus_latest_dark_green", "trigger_candle_time_ms": 1000}), \
             patch("nexus.engine3._macd_line_aligned", return_value={"confirmed": False, "line": None, "signal": None, "histogram": None}), \
             patch("nexus.engine3._plan_one", return_value={"status": "waiting_confirmation", "entry_status": "waiting_for_limit_entry", "entry": 99.0, "entry_zone": {"low": 98.5, "high": 99.5}, "reason": "waiting for price"}):
            result = _plan_one_triggered(self.candidate, h1, m15, [], [], self.now)
        self.assertEqual(result["status"], "waiting_confirmation")
        self.assertEqual(result["signal_gate_status"], "waiting_for_5m_macd_color_transition")
        self.assertGreater(result["planned_entry"], 0)
        self.assertIsNotNone(result["stop_loss"])
        self.assertIn("tp1", result["targets"])
        self.assertFalse(result["5m_alignment"]["confirmed"])
        self.assertFalse(result["1m_macd_alignment"]["confirmed"])

    def test_new_staged_entry_waits_for_5m_after_15m_trigger(self):
        h1 = [candle(self.now - (100-i)*3600000, 100+i*0.1) for i in range(90)]
        m15 = [candle(self.now - (90-i)*900000, 100+i*0.12, 1200) for i in range(80)]
        m5 = [candle(self.now - (90-i)*300000, 100-i*0.01, 100) for i in range(80)]
        m1 = [candle(self.now - (90-i)*60000, 100+i*0.01, 1200) for i in range(80)]
        with patch("nexus.engine3._recent_15m_protective_stop", return_value=(98.0, 99.0)), \
             patch("nexus.engine3._hourly_swing_levels", return_value=(95.0, {"tp1": 120.0})), \
             patch("nexus.engine3._macd_color_transition_filter", side_effect=lambda candles, direction, timeframe, lookback_bars=5, require_latest_dark=False: {"confirmed": timeframe != "5m", "timeframe": timeframe, "color_transition": "light_red_to_dark_red" if direction == "bullish" else "light_green_anywhere_plus_latest_dark_green", "trigger_candle_time_ms": 1000}), \
             patch("nexus.engine3._macd_line_aligned", return_value={"confirmed": True, "line": 1.0, "signal": 0.5, "histogram": 0.5}), \
             patch("nexus.engine3._plan_one", return_value={"status": "waiting_confirmation", "entry_status": "waiting_for_limit_entry", "entry": 99.0, "entry_zone": {"low": 98.5, "high": 99.5}, "reason": "waiting for price"}):
            result = _plan_one_triggered(self.candidate, h1, m15, m5, m1, self.now)
        self.assertEqual(result["status"], "waiting_confirmation")
        self.assertEqual(result["signal_gate_status"], "waiting_for_5m_macd_color_transition")



    def test_staged_planner_records_missing_stop_target_after_live_1h_alignment(self):
        candles = [candle(self.now - (70-i)*60000, 110-i*1.0) for i in range(70)]
        confirmed = {"confirmed": True, "score": 1, "checks": {}, "volume_ratio": None}
        candidate = {
            **self.candidate,
            "direction": "bearish",
            "hourly": {
                "asset_1h_trend_direction": "bearish",
                "four_hour_direction": "bearish",
            },
        }
        with (
            patch("nexus.engine3._closed_candles", return_value=candles),
            patch("nexus.engine3.evaluate_hourly_fatigue", return_value={"blocked": False, "score": 0}),
            patch("nexus.engine3._ema", side_effect=lambda values, period: 50.0 if period == 20 else 100.0),
            patch("nexus.engine3._ema_series", return_value=[100.0] * 70),
            patch("nexus.engine3._atr", return_value=1.0),
            patch("nexus.engine3._recent_15m_protective_stop", return_value=(None, None)),
            patch("nexus.engine3._smc_order_block", return_value={"status": "none"}),
            patch("nexus.engine3._limit_entry_zone", return_value=None),
            patch("nexus.engine3._hourly_swing_levels", return_value=(None, {})),
            patch("nexus.engine3._directional_momentum_state", return_value=confirmed),
            patch("nexus.engine3._macd_color_transition_filter", side_effect=lambda candles, direction, timeframe, lookback_bars=5, require_latest_dark=False: {"confirmed": True, "timeframe": timeframe, "color_transition": "light_red_to_dark_red" if direction == "bullish" else "light_green_anywhere_plus_latest_dark_green", "trigger_candle_time_ms": 1000}),
            patch("nexus.engine3._timeframe_support", return_value={
                "score": 1, "checks": {"rsi_recovery": True, "ema9_direction": False,
                                       "dmi_adx_direction": False},
            }),
            patch("nexus.engine3._recent_volume_ratio", return_value=0.8),
            patch("nexus.engine3._macd_line_aligned", return_value=confirmed),
            patch("nexus.engine3._plan_one", return_value={
                "status": "setup_ready",
                "entry_status": "entry_zone_reached_waiting_live_confirmation",
                "entry": 99.0, "entry_zone": {"low": 98.5, "high": 99.5},
                "reason": "legacy setup ready",
            }),
        ):
            result = _plan_one_triggered(
                candidate, candles, candles, candles, candles, self.now
            )
        self.assertEqual(result["signal_gate_status"], "waiting_for_final_btc_gate")
        self.assertTrue(result["15m_trigger"]["confirmed"])
        self.assertTrue(result["5m_alignment"]["confirmed"])
        self.assertTrue(result["1m_macd_alignment"]["confirmed"])
        self.assertFalse(result["structural_diagnostics"]["protective_stop_available"])
        self.assertFalse(result["structural_diagnostics"]["hourly_target_available"])
        self.assertTrue(result["structural_diagnostics"]["one_hour_trend_supports_direction"])
        self.assertTrue(result["asset_1h_trend_aligned"])


    def test_live_asset_1h_trend_is_diagnostic_not_an_entry_hard_gate(self):
        candles = [candle(self.now - (70-i)*60000, 100+i*0.1) for i in range(70)]
        confirmed = {"confirmed": True, "score": 1, "checks": {}, "volume_ratio": 0.8}
        with patch("nexus.engine3._closed_candles", return_value=candles), \
             patch("nexus.engine3.evaluate_hourly_fatigue", return_value={"blocked": False, "score": 0}), \
             patch("nexus.engine3._ema", side_effect=lambda values, period: 110.0 if period == 20 else 100.0), \
             patch("nexus.engine3._ema_series", return_value=[100.0] * 70), \
             patch("nexus.engine3._atr", return_value=1.0), \
             patch("nexus.engine3._recent_15m_protective_stop", return_value=(99.0, 99.25)), \
             patch("nexus.engine3._smc_order_block", return_value={"status": "none"}), \
             patch("nexus.engine3._limit_entry_zone", return_value=None), \
             patch("nexus.engine3._hourly_swing_levels", return_value=(None, {"tp1": 105.0})), \
             patch("nexus.engine3._directional_momentum_state", return_value=confirmed), \
             patch("nexus.engine3._15m_trigger_confirmation", return_value=confirmed), \
             patch("nexus.engine3._five_minute_alignment", return_value=confirmed), \
             patch("nexus.engine3._timeframe_support", return_value={"score": 1, "checks": {"rsi_recovery": True}}), \
             patch("nexus.engine3._recent_volume_ratio", return_value=0.8), \
             patch("nexus.engine3._macd_line_aligned", return_value=confirmed), \
             patch("nexus.engine3._plan_one", return_value={"status": "setup_ready", "entry": 99.0, "entry_zone": {"low": 98.5, "high": 99.5}}):
            result = _plan_one_triggered(
                {**self.candidate, "direction": "bearish", "hourly": {
                    "asset_1h_trend_direction": "bearish", "four_hour_direction": "bearish",
                }},
                candles, candles, candles, candles, self.now
            )
        self.assertFalse(result["asset_1h_trend_aligned"])
        self.assertNotEqual(result["signal_gate_status"], "waiting_for_asset_1h_trend_alignment")


    def test_asset_4h_confirmation_is_diagnostic_not_an_entry_hard_gate(self):
        candles = [candle(self.now - (70-i)*60000, 100+i*0.1) for i in range(70)]
        confirmed = {"confirmed": True, "score": 1, "checks": {}, "volume_ratio": 0.8}
        with patch("nexus.engine3._closed_candles", return_value=candles), \
             patch("nexus.engine3.evaluate_hourly_fatigue", return_value={"blocked": False, "score": 0}), \
             patch("nexus.engine3._ema", side_effect=lambda values, period: 110.0 if period == 20 else 100.0), \
             patch("nexus.engine3._ema_series", return_value=[100.0] * 70), \
             patch("nexus.engine3._atr", return_value=1.0), \
             patch("nexus.engine3._recent_15m_protective_stop", return_value=(99.0, 99.25)), \
             patch("nexus.engine3._smc_order_block", return_value={"status": "none"}), \
             patch("nexus.engine3._limit_entry_zone", return_value=None), \
             patch("nexus.engine3._hourly_swing_levels", return_value=(None, {"tp1": 110.0})), \
             patch("nexus.engine3._directional_momentum_state", return_value=confirmed), \
             patch("nexus.engine3._15m_trigger_confirmation", return_value=confirmed), \
             patch("nexus.engine3._five_minute_alignment", return_value=confirmed), \
             patch("nexus.engine3._timeframe_support", return_value={"score": 1, "checks": {"rsi_recovery": True}}), \
             patch("nexus.engine3._recent_volume_ratio", return_value=0.8), \
             patch("nexus.engine3._macd_line_aligned", return_value=confirmed), \
             patch("nexus.engine3._plan_one", return_value={"status": "setup_ready", "entry": 99.0, "entry_zone": {"low": 98.5, "high": 99.5}}):
            result = _plan_one_triggered(
                {**self.candidate, "direction": "bullish", "hourly": {
                    "asset_1h_trend_direction": "bullish", "four_hour_direction": "bearish",
                }},
                candles, candles, candles, candles, self.now
            )
        self.assertTrue(result["asset_1h_trend_aligned"])
        self.assertFalse(result["asset_4h_trend_aligned"])
        self.assertNotEqual(result["signal_gate_status"], "waiting_for_asset_4h_trend_alignment")


    def test_planner_keeps_provisional_plan_when_5m_and_1m_fetches_fail(self):
        now_ms = int(__import__("time").time() * 1000)
        h1 = [candle(now_ms - (100-i)*3600000, 100+i*0.1) for i in range(90)]
        m15 = [candle(now_ms - (90-i)*900000, 100+i*0.12, 1200) for i in range(80)]

        class FakeClient:
            def get_many_1h(self, symbols, lookback_hours):
                return ({symbol: h1 for symbol in symbols}, [])

            def get_many_15m(self, symbols, lookback_hours):
                return ({symbol: m15 for symbol in symbols}, [])

            def get_many_5m(self, symbols, lookback_hours):
                return ({}, list(symbols))

            def get_many_1m(self, symbols, lookback_hours):
                return ({}, list(symbols))

        with patch("nexus.engine3._recent_15m_protective_stop", return_value=(106.0, 106.5)), \
             patch("nexus.engine3._hourly_swing_levels", return_value=(95.0, {"tp1": 120.0})):
            result = EntryTradePlanner(client=FakeClient()).run({
                "selected_top_20": [self.candidate],
            })

        self.assertEqual(result["candidate_count"], 1)
        self.assertEqual(len(result["plans"]), 1)
        plan = result["plans"][0]
        self.assertEqual(plan["status"], "waiting_confirmation")
        self.assertGreater(plan["planned_entry"], 0)
        self.assertEqual(plan["stop_loss"], 106.0)
        self.assertIn("tp1", plan["targets"])
        self.assertEqual(plan["lower_timeframe_data_fetch_failed"], {"5m": True, "1m": True})
        self.assertFalse(plan["5m_alignment"]["confirmed"])
        self.assertFalse(plan["1m_macd_alignment"]["confirmed"])



    def test_bullish_macd_transition_requires_below_zero_light_red_to_dark_red(self):
        candles = [candle(self.now - (40-i)*900000, 100.0) for i in range(40)]
        histogram = [-3.0] * 35 + [-3.0, -3.0, -2.0, -2.5, -2.7]
        with patch("nexus.engine3._macd_histogram_series", return_value=histogram):
            result = _macd_color_transition_filter(candles, "bullish", "15m", 5)
        self.assertTrue(result["confirmed"])
        self.assertEqual(result["zero_line_side"], "below_zero")
        self.assertEqual(result["color_transition"], "light_red_to_dark_red")

    def test_bearish_macd_transition_requires_above_zero_light_green_anywhere_plus_latest_dark_green(self):
        candles = [candle(self.now - (40-i)*300000, 100.0) for i in range(40)]
        histogram = [3.0] * 35 + [3.0, 3.0, 2.0, 2.5, 2.7]
        with patch("nexus.engine3._macd_histogram_series", return_value=histogram):
            result = _macd_color_transition_filter(candles, "bearish", "5m", 5)
        self.assertTrue(result["confirmed"])
        self.assertEqual(result["zero_line_side"], "above_zero")
        self.assertEqual(result["color_transition"], "light_green_anywhere_plus_latest_dark_green")

    def test_macd_transition_accepts_directional_color_changes_below_and_above_zero(self):
        candles = [candle(self.now - (40-i)*60000, 100.0) for i in range(40)]
        bullish_histogram = [-3.0] * 37 + [-2.0, -2.5, -2.7]
        bearish_histogram = [3.0] * 37 + [2.0, 2.5, 2.7]
        with patch("nexus.engine3._macd_histogram_series", return_value=bullish_histogram):
            bullish = _macd_color_transition_filter(candles, "bullish", "15m", 5)
        with patch("nexus.engine3._macd_histogram_series", return_value=bearish_histogram):
            bearish = _macd_color_transition_filter(candles, "bearish", "5m", 5)
        self.assertTrue(bullish["confirmed"])
        self.assertEqual(bullish["zero_line_side"], "below_zero")
        self.assertEqual(bullish["color_transition"], "light_red_to_dark_red")
        self.assertTrue(bearish["confirmed"])
        self.assertEqual(bearish["zero_line_side"], "above_zero")
        self.assertEqual(bearish["color_transition"], "light_green_anywhere_plus_latest_dark_green")

    def test_macd_transition_rejects_wrong_zero_line_side_and_reverse_color(self):
        candles = [candle(self.now - (40-i)*60000, 100.0) for i in range(40)]
        with patch("nexus.engine3._macd_histogram_series", return_value=[3.0] * 40):
            self.assertFalse(_macd_color_transition_filter(candles, "bullish", "1m", 5)["confirmed"])
        reverse_color = [-3.0] * 37 + [-2.0, -1.5, -1.2]
        with patch("nexus.engine3._macd_histogram_series", return_value=reverse_color):
            self.assertFalse(_macd_color_transition_filter(candles, "bullish", "1m", 5)["confirmed"])


    def test_staged_macd_rule_accepts_light_bar_anywhere_in_last_five_on_all_timeframes(self):
        for timeframe, step in (("15m", 900000), ("5m", 300000), ("1m", 60000)):
            for direction, values in (
                ("bullish", [-0.40, -0.50, -0.60, -0.70, -0.80]),
                ("bearish", [0.40, 0.50, 0.60, 0.70, 0.80]),
            ):
                with self.subTest(timeframe=timeframe, direction=direction):
                    bars = [candle(i * step, 100.0) for i in range(60)]
                    histogram = [0.0] * 54 + ([-0.50] if direction == "bullish" else [0.50]) + values
                    with patch("nexus.engine3._macd_histogram_series", return_value=histogram):
                        result = _macd_color_transition_filter(
                            bars, direction, timeframe, lookback_bars=5, require_latest_dark=True
                        )
                    self.assertTrue(result["confirmed"], result)
                    self.assertTrue(result["checks"]["last_closed_bar_is_dark_in_signal_direction"])
                    self.assertTrue(result["checks"]["matching_light_bar_found_in_last_n_closed_candles"])
                    self.assertEqual(result["light_bar_time_ms"], bars[55]["time"] * 1000)
                    self.assertEqual(result["trigger_candle_time_ms"], bars[-1]["time"] * 1000)

    def test_staged_macd_rule_rejects_when_no_light_bar_exists_in_last_five(self):
        bars = [candle(i * 60000, 100.0) for i in range(60)]
        for direction, tail in (
            ("bullish", [-0.50, -0.60, -0.70, -0.80, -0.90]),
            ("bearish", [0.50, 0.60, 0.70, 0.80, 0.90]),
        ):
            with self.subTest(direction=direction):
                with patch("nexus.engine3._macd_histogram_series", return_value=[0.0] * 55 + tail):
                    result = _macd_color_transition_filter(
                        bars, direction, "1m", lookback_bars=5, require_latest_dark=True
                    )
                self.assertFalse(result["confirmed"])
                self.assertFalse(result["checks"]["matching_light_bar_found_in_last_n_closed_candles"])

    def test_staged_macd_rule_rejects_latest_bar_not_dark_even_if_light_bar_exists(self):
        bars = [candle(i * 300000, 100.0) for i in range(60)]
        cases = (
            ("bullish", [-0.50, -0.60, -0.70, -0.80, -0.75]),
            ("bearish", [0.50, 0.60, 0.70, 0.80, 0.75]),
        )
        for direction, tail in cases:
            with self.subTest(direction=direction):
                with patch("nexus.engine3._macd_histogram_series", return_value=[0.0] * 55 + tail):
                    result = _macd_color_transition_filter(
                        bars, direction, "5m", lookback_bars=5, require_latest_dark=True
                    )
                self.assertFalse(result["confirmed"])
                self.assertFalse(result["checks"]["last_closed_bar_is_dark_in_signal_direction"])

if __name__ == "__main__":
    unittest.main()
