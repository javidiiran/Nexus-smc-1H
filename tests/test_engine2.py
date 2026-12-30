import unittest
from datetime import datetime, timezone
from unittest.mock import patch

from nexus.engine2 import (TrendIntelligenceEngine, _hourly_candles, _hourly_candles_fresh, _hourly_swing_zone, _quarter_hour_swing_zone, _hourly_structural_room_and_risk, _hourly_continuation_structure, _continuation_opportunity_score, _directional_adx_er_priority, _directional_24h_price_position, _classify_level_position, _daily_directional_top_10_symbols)


def hourly_candles(direction="bullish"):
    rows = []
    start_ms = int(datetime.now(timezone.utc).timestamp() * 1000) - 89 * 3600000
    for i in range(90):
        if direction == "bullish":
            low, high = 99.5, 100.0
            close = 99.64 if i < 84 else 99.65 + (i - 84) * 0.01
            open_price = close - 0.005
        else:
            low, high = 100.0, 100.5
            close = 100.36 if i < 84 else 100.35 - (i - 84) * 0.01
            open_price = close + 0.005
        rows.append({
            "time": start_ms + i * 3600000, "open": open_price,
            "close": close, "high": high, "low": low, "volume": 1000.0,
        })
    return rows



def reversal_hourly_candles(direction="bullish"):
    """One sharp, single-touch 1H V / inverted-V pivot with a fast reaction."""
    rows = []
    start_ms = int(datetime.now(timezone.utc).timestamp() * 1000) - 89 * 3600000
    for i in range(90):
        if direction == "bullish":
            row = {"open": 100.25, "high": 100.5, "low": 100.0, "close": 100.25}
        else:
            row = {"open": 99.75, "high": 100.0, "low": 99.5, "close": 99.75}
        if i == 84 and direction == "bullish":
            row = {"open": 99.8, "high": 100.0, "low": 99.5, "close": 99.9}
        elif i == 84 and direction == "bearish":
            row = {"open": 100.2, "high": 100.5, "low": 100.0, "close": 100.1}
        elif direction == "bullish" and i in (85, 86, 87, 88, 89):
            rows_after = {
                85: {"open": 99.8, "high": 100.0, "low": 99.75, "close": 99.9},
                86: {"open": 99.9, "high": 100.4, "low": 99.85, "close": 100.3},
                87: {"open": 100.2, "high": 100.5, "low": 100.0, "close": 100.4},
                88: {"open": 100.0, "high": 100.3, "low": 99.9, "close": 100.1},
                89: {"open": 100.0, "high": 100.2, "low": 99.9, "close": 100.15},
            }
            row = rows_after[i]
        elif direction == "bearish" and i in (85, 86, 87, 88, 89):
            rows_after = {
                85: {"open": 100.2, "high": 100.25, "low": 100.0, "close": 100.1},
                86: {"open": 100.1, "high": 100.15, "low": 99.6, "close": 99.7},
                87: {"open": 99.8, "high": 100.0, "low": 99.5, "close": 99.6},
                88: {"open": 100.0, "high": 100.1, "low": 99.7, "close": 99.9},
                89: {"open": 100.0, "high": 100.1, "low": 99.8, "close": 99.85},
            }
            row = rows_after[i]
        rows.append({
            "time": start_ms + i * 3600000, **row, "volume": 1000.0,
        })
    return rows


def quarter_hour_candles(direction="bullish"):
    rows = hourly_candles(direction)
    start_ms = int(datetime.now(timezone.utc).timestamp() * 1000) - 89 * 15 * 60_000
    for i, row in enumerate(rows):
        row["time"] = start_ms + i * 15 * 60_000
    return rows


def asset(symbol, daily=1.0, six_hour=0.5, price=100.0):
    return {
        "symbol": symbol, "data_status": "ok",
        "daily_trend": {"return_24h_pct": daily, "direction": "bullish",
                        "trend_stage": "persistent", "range_like": False, "late_or_extended": False},
        "timeframes": {
            "1h": {
                "status": "ok", "direction": "bullish",
                "momentum_pct": {"6bar": six_hour},
                "ema": {"ema20": 100.0, "ema50": 98.0}, "atr14": 1.0,
            },
            "4h": {
                "status": "ok", "direction": "bullish",
                "trend_score": 70.0, "trend_stage": "strong_trend",
            },
        },
        "last_price": price,
        "technical_rating": {
            "status": "ok", "ratings": {"1h": "BULLISH"},
        },
        "discovery_1h_candles": hourly_candles(),
        "discovery_15m_candles": quarter_hour_candles(),
        "smc_15m_breakout": {"status": "ok", "timeframe": "15m",
                             "event": {"direction": "bullish", "event_id": "asset-15m-break"}},
        "smc_15m_latest_breakout": {"status": "ok", "timeframe": "15m",
                                    "event": {"direction": "bullish", "event_id": "asset-latest-15m"}},
        "smc_30m_latest_breakout": {"status": "ok", "timeframe": "30m",
                                    "event": {"direction": "bullish", "event_id": "asset-latest-30m"}},
    }


def context(direction="bullish", assets=None):
    candles = hourly_candles()
    asset_rows = assets or {}
    for row in asset_rows.values():
        row.setdefault("daily_trend", {}).update({
            "direction": direction, "trend_stage": "persistent",
        })
        row.setdefault("timeframes", {}).setdefault("1h", {})["direction"] = direction
        row["timeframes"]["1h"]["status"] = "ok"
        row["timeframes"]["1h"]["ema"] = (
            {"ema20": 100.0, "ema50": 98.0} if direction == "bullish"
            else {"ema20": 98.0, "ema50": 100.0}
        )
        row["timeframes"]["1h"]["atr14"] = 1.0
        row.setdefault("technical_rating", {"status": "ok", "ratings": {}})
        row["technical_rating"].setdefault("ratings", {})["1h"] = (
            "BULLISH" if direction == "bullish" else "BEARISH"
        )
        row["timeframes"]["4h"] = {
            "status": "ok", "direction": direction,
            "trend_score": 70.0 if direction == "bullish" else -70.0,
            "trend_stage": "strong_trend",
        }
        row["smc_15m_breakout"] = {
            "status": "ok", "event": {"direction": direction, "event_id": "test-15m-break"}
        }
        row["smc_15m_latest_breakout"] = {
            "status": "ok", "event": {"direction": direction, "event_id": "test-latest-15m"}
        }
        row["smc_30m_latest_breakout"] = {
            "status": "ok", "event": {"direction": direction, "event_id": "test-latest-30m"}
        }
    return {
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "btc": {
            "smc_30m_latest_breakout": {
                "status": "ok", "timeframe": "30m", "direction": direction,
                "color": "green" if direction == "bullish" else "red",
                "event": {"direction": direction, "color": "green" if direction == "bullish" else "red",
                          "event_id": "btc-latest", "candle_time": candles[-1]["time"]},
            },
            "smc_15m_latest_breakout": {
                "status": "ok", "timeframe": "15m",
                "event": {"direction": direction, "event_id": "btc-latest-15m"},
            },
            "discovery_1h_candles": candles,
        },
        "assets": asset_rows,
    }


def valid_zone(direction="bullish"):
    return {
        "qualified": True, "timeframe": "1h",
        "location": "1h_support" if direction == "bullish" else "1h_resistance",
        "zone_low": 99.5, "zone_high": 100.5, "atr": 1.0,
        "zone_score": 60.0, "distance_atr": 0.0,
        "level_position": {"eligible": True, "state": "inside_box"},
        "price_position": "inside_box",
    }


class HourlyCandleNormalizationTests(unittest.TestCase):
    def test_single_missing_hour_does_not_discard_older_valid_history(self):
        rows = hourly_candles()
        # Simulate one missing Kraken hourly bar in the middle of the history.
        del rows[35]
        normalized = _hourly_candles({"discovery_1h_candles": rows})
        self.assertEqual(len(normalized), 89)
        self.assertGreaterEqual(len(normalized), 60)
        self.assertEqual(normalized[35]["time"] - normalized[34]["time"], 2 * 3600000)
        self.assertTrue(_hourly_candles_fresh(
            normalized, int(datetime.now(timezone.utc).timestamp() * 1000)
        ))

    def test_hourly_history_is_sorted_and_duplicate_timestamps_are_deduplicated(self):
        rows = hourly_candles()
        rows.insert(10, dict(rows[9]))
        rows.reverse()
        normalized = _hourly_candles({"discovery_1h_candles": rows})
        self.assertEqual(len(normalized), 90)
        self.assertEqual(
            [row["time"] for row in normalized],
            sorted({row["time"] for row in normalized}),
        )


class DirectionalDailyTopTenTests(unittest.TestCase):
    def test_buy_marks_only_ten_largest_positive_daily_movers(self):
        assets = {
            f"PF_COIN{i}USD": {"daily_trend": {"return_24h_pct": float(20-i)}}
            for i in range(15)
        }
        assets["PF_NEGUSD"] = {"daily_trend": {"return_24h_pct": -30.0}}
        marked = _daily_directional_top_10_symbols(assets, "bullish")
        self.assertEqual(len(marked), 10)
        self.assertIn("PF_COIN0USD", marked)
        self.assertIn("PF_COIN9USD", marked)
        self.assertNotIn("PF_COIN10USD", marked)
        self.assertNotIn("PF_NEGUSD", marked)

    def test_sell_marks_only_ten_largest_negative_daily_movers(self):
        assets = {
            f"PF_COIN{i}USD": {"daily_trend": {"return_24h_pct": float(-i-1)}}
            for i in range(15)
        }
        assets["PF_POSUSD"] = {"daily_trend": {"return_24h_pct": 30.0}}
        marked = _daily_directional_top_10_symbols(assets, "bearish")
        self.assertEqual(len(marked), 10)
        self.assertIn("PF_COIN14USD", marked)
        self.assertIn("PF_COIN5USD", marked)
        self.assertNotIn("PF_COIN4USD", marked)
        self.assertNotIn("PF_POSUSD", marked)

    def test_missing_direction_or_daily_return_does_not_get_marked(self):
        self.assertEqual(_daily_directional_top_10_symbols({}, "unknown"), set())
        self.assertEqual(_daily_directional_top_10_symbols(
            {"PF_MISSING": {"daily_trend": {}}}, "bullish"
        ), set())


class HourlySupportResistanceBoxTests(unittest.TestCase):
    def test_hourly_box_helper_finds_single_fast_v_and_inverted_v_reversals(self):
        buy_asset = asset("PF_BUY", price=99.7)
        buy_asset["discovery_1h_candles"] = reversal_hourly_candles("bullish")
        sell_asset = asset("PF_SELL", price=100.3)
        sell_asset["discovery_1h_candles"] = reversal_hourly_candles("bearish")
        sell_asset["daily_trend"]["direction"] = "bearish"
        sell_asset["timeframes"]["1h"]["direction"] = "bearish"
        sell_asset["timeframes"]["4h"]["direction"] = "bearish"
        buy_zone = _hourly_swing_zone(buy_asset, "bullish")
        sell_zone = _hourly_swing_zone(sell_asset, "bearish")
        self.assertTrue(buy_zone["qualified"], buy_zone)
        self.assertTrue(sell_zone["qualified"], sell_zone)
        self.assertEqual(buy_zone["timeframe"], "1h")
        self.assertEqual(buy_zone["location"], "1h_support")
        self.assertEqual(sell_zone["timeframe"], "1h")
        self.assertEqual(sell_zone["location"], "1h_resistance")
        self.assertEqual(buy_zone["touch_count"], 1)
        self.assertEqual(sell_zone["touch_count"], 1)
        self.assertEqual(buy_zone["pivot_shape"], "reaction_area_reversal")
        self.assertEqual(sell_zone["pivot_shape"], "reaction_area_reversal")
        self.assertLessEqual(buy_zone["reversal_speed_bars"], 3)
        self.assertLessEqual(sell_zone["reversal_speed_bars"], 3)
        self.assertTrue(buy_zone["level_position"]["eligible"])
        self.assertTrue(sell_zone["level_position"]["eligible"])

    def test_hourly_box_helper_rejects_price_outside_the_original_zone(self):
        extended = asset("PF_EXTENDED", price=103.0)
        extended["discovery_1h_candles"] = reversal_hourly_candles("bullish")
        zone = _hourly_swing_zone(extended, "bullish")
        self.assertFalse(zone["qualified"])
        self.assertEqual(zone.get("reason"), "price_outside_allowed_level_box")


    def test_hourly_box_helper_rejects_weak_ordinary_fluctuation_pivots(self):
        weak = reversal_hourly_candles("bullish")
        # A truly flat sequence has no meaningful approach, reaction, or base.
        for row in weak:
            row["high"] = 100.05
            row["low"] = 99.95
            row["open"] = 100.0
            row["close"] = 100.01
        result = _hourly_swing_zone({
            **asset("PF_WEAK", price=99.9),
            "discovery_1h_candles": weak,
        }, "bullish", require_price_inside=False)
        self.assertFalse(result["qualified"])
        self.assertEqual(result["reason"], "no_recent_strong_rejection_pivot")

    def test_hourly_box_helper_fails_closed_when_hourly_candles_are_stale(self):
        stale = asset("PF_STALE", price=100.0)
        for candle in stale["discovery_1h_candles"]:
            candle["time"] -= 10 * 60 * 60 * 1000
        zone = _hourly_swing_zone(stale, "bullish")
        self.assertFalse(zone["qualified"])
        self.assertEqual(zone["reason"], "1h_candles_stale_or_missing")


class HourlyContinuationStructureTests(unittest.TestCase):
    def _rounded_base(self, direction):
        closes = (
            [100.0] * 24 + [102.0, 101.5, 101.0, 100.0, 99.0, 98.0, 97.0,
             96.0, 95.8, 95.9, 95.85, 96.0, 96.1, 96.2, 96.3, 96.4]
            if direction == "bullish" else
            [100.0] * 24 + [98.0, 98.5, 99.0, 100.0, 101.0, 102.0, 103.0,
             104.0, 104.2, 104.1, 104.15, 104.0, 103.9, 103.8, 103.7, 103.6]
        )
        rows = []
        start = int(datetime.now(timezone.utc).timestamp() * 1000) - len(closes) * 3600000
        for i, close in enumerate(closes):
            rows.append({
                "time": start + i * 3600000,
                "open": close - 0.08 if direction == "bullish" else close + 0.08,
                "high": close + 0.20, "low": close - 0.20,
                "close": close, "volume": 1000.0,
            })
        return rows

    def test_accepts_rounded_multi_candle_support_base_without_single_v_pivot(self):
        result = _hourly_continuation_structure(self._rounded_base("bullish"), "bullish", 1.0)
        self.assertTrue(result["qualified"], result)
        self.assertIn(result["stage"], ("early_continuation",))

    def test_accepts_rounded_multi_candle_resistance_base_for_sell(self):
        result = _hourly_continuation_structure(self._rounded_base("bearish"), "bearish", 1.0)
        self.assertTrue(result["qualified"], result)
        self.assertEqual(result["direction"], "bearish")

    def test_rejects_flat_market_without_a_real_pullback(self):
        rows = []
        start = int(datetime.now(timezone.utc).timestamp() * 1000) - 39 * 3600000
        for i in range(40):
            close = 100.0 + (0.01 if i % 2 else -0.01)
            rows.append({"time": start + i * 3600000, "open": close,
                         "high": close + 0.05, "low": close - 0.05,
                         "close": close, "volume": 1000.0})
        result = _hourly_continuation_structure(rows, "bullish", 1.0)
        self.assertFalse(result["qualified"])


class Engine2LevelSelectionTests(unittest.TestCase):
    def _run(self, data, zone=None, rsi=(60.0, 50.0), fatigue=None, score_fn=None, log_regression=None):
        direction = data["btc"]["smc_30m_latest_breakout"]["direction"]
        fatigue = fatigue or {"status": "healthy", "blocked": False, "score": 0}
        with patch.object(TrendIntelligenceEngine, "_btc_gate",
                          return_value={"active": True, "direction": direction}), \
             patch("nexus.engine2._hourly_swing_zone",
                   return_value=zone or valid_zone(direction)), \
             patch("nexus.engine2._hourly_continuation_structure", return_value={
                 "qualified": True, "timeframe": "1h", "direction": direction,
                 "shape": "higher_lows_after_pullback" if direction == "bullish" else "lower_highs_after_pullback",
             }), \
             patch("nexus.engine2._rsi_signal_pair", return_value=rsi), \
             patch("nexus.engine2.evaluate_hourly_fatigue", return_value=fatigue), \
             patch("nexus.engine2._hourly_log_regression_midline", return_value=log_regression or {
                 "status": "ok", "timeframe": "1h", "length": 150,
                 "direction": direction, "slope": 0.01 if direction == "bullish" else -0.01,
                 "slope_pct": 0.01 if direction == "bullish" else -0.01,
                 "previous_midline": 100.0, "current_midline": 100.01 if direction == "bullish" else 99.99,
                 "expected_direction": direction, "allowed": True, "reason": None,
             }), \
             patch("nexus.engine2._continuation_opportunity_score", side_effect=score_fn or (
                 lambda *args: {
                     "score": 55.0, "score_type": "uncalibrated_continuation_opportunity_score",
                     "forward_opportunity_score": 30.0, "quality_passed": True,
                     "components": {"structural_room": 5.0},
                 }
             )):
            return TrendIntelligenceEngine().run(data)

    def test_structural_opportunity_uses_confirmed_intact_swing_pivots(self):
        closes = [
            100, 99, 98, 97, 99, 102, 105, 108, 110, 108,
            105, 102, 100, 98, 96, 95, 97, 99, 101, 103,
            102, 101, 100, 100, 100, 100, 100, 100, 100, 100,
        ]
        rows = [{
            "open": close, "high": close + 0.5, "low": close - 0.5,
            "close": close, "volume": 1000.0,
        } for close in closes]
        buy = _hourly_structural_room_and_risk(rows, "bullish", 100.0, 0.5)
        sell = _hourly_structural_room_and_risk(rows, "bearish", 100.0, 0.5)
        self.assertIsNotNone(buy["target"])
        self.assertIsNotNone(buy["stop"])
        self.assertGreater(buy["target"], 100.0)
        self.assertLess(buy["stop"], 100.0)
        self.assertIsNotNone(sell["target"])
        self.assertIsNotNone(sell["stop"])
        self.assertLess(sell["target"], 100.0)
        self.assertGreater(sell["stop"], 100.0)

    def test_continuation_score_uses_closed_hourly_adx_er_and_equal_24h_position_weight(self):
        row = asset("PF_HOURLY_WEIGHT")
        row["discovery_1h_candles"] = hourly_candles("bullish")
        row["last_price"] = 99.65
        row["daily_trend"].update({
            "adx14": 1.0, "plus_di14": 1.0, "minus_di14": 99.0,
            "efficiency_ratio_14d": 0.0, "return_7d_pct": 4.0,
        })
        row["timeframes"]["6h"] = {
            "adx14": 99.0, "plus_di14": 1.0, "minus_di14": 99.0,
            "efficiency_ratio_14d": 1.0, "direction": "bearish",
        }
        priority = _directional_adx_er_priority(row, "bullish")
        self.assertIn("1h", priority)
        self.assertNotIn("1d", priority)
        self.assertNotIn("6h", priority)
        score = _continuation_opportunity_score(
            row, "bullish", {"qualified": False}, 1_000_000.0, 0.5,
        )
        self.assertEqual(score["score_type"], "uncalibrated_continuation_opportunity_score")
        self.assertIn("hourly_adx", score["components"])
        self.assertGreater(score["components"]["hourly_efficiency_ratio"], 0.0)
        self.assertAlmostEqual(score["components"]["price_24h_position"], 10.5, places=3)
        self.assertEqual(score["price_24h_position"]["lookback_closed_candles"], 24)
        self.assertNotIn("12h_range_capacity", score["components"])
        self.assertNotIn("expected_12h_range_pct", score)

    def test_continuation_quality_rejects_flat_history_without_structural_room(self):
        row = asset("PF_FLAT")
        result = _continuation_opportunity_score(
            row, "bullish", {"zone_score": 80.0}, 1000.0, 0.5
        )
        self.assertFalse(result["quality_passed"])
        self.assertIn("no_intact_structural_target", result["quality_rejection_reasons"])

    def test_continuation_quality_floor_is_diagnostic_and_does_not_override_required_gates(self):
        def low_quality(*args):
            return {
                "score": 99.0, "score_type": "uncalibrated_continuation_opportunity_score",
                "forward_opportunity_score": 65.0, "quality_passed": False,
                "quality_rejection_reasons": ["potential_reward_risk_below_1r"],
                "components": {"structural_room": 9.0},
            }
        result = self._run(
            context("bullish", {"PF_LOWQUALITY": asset("PF_LOWQUALITY")}),
            score_fn=low_quality,
        )
        self.assertEqual([x["symbol"] for x in result["selected_top_10"]], ["PF_LOWQUALITY"])
        self.assertEqual(result["selection_diagnostics"]["opportunity_quality_passed_count"], 0)
        self.assertEqual(result["selection_diagnostics"]["opportunity_quality_rejected_count"], 1)

    def test_asset_is_selected_inside_directional_1h_support_box(self):
        result = self._run(context("bullish", {"PF_BUY": asset("PF_BUY")}))
        self.assertEqual([x["symbol"] for x in result["selected_top_10"]], ["PF_BUY"])
        self.assertTrue(result["selected_top_10"][0]["asset_gate"]["passed"])
        self.assertEqual(result["selected_top_10"][0]["swing_setup"]["timeframe"], "1h")
        self.assertTrue(result["selected_top_10"][0]["asset_gate"]["continuation_structure_1h"])
        self.assertEqual(result["selected_top_10"][0]["asset_gate"]["entry_trigger"], "5m_signal_monitor_only")

    def test_support_resistance_zone_does_not_change_opportunity_score(self):
        sample = asset("PF_ZONEUSD")
        outside = _continuation_opportunity_score(
            sample, "bullish", {"qualified": False, "zone_score": 0.0}, 1_000_000.0, 0.5,
        )
        inside = _continuation_opportunity_score(
            sample, "bullish", {"qualified": True, "zone_score": 100.0}, 1_000_000.0, 0.5,
        )
        self.assertEqual(outside["score"], inside["score"])
        self.assertNotIn("1h_box_reaction", outside["components"])

    def test_support_resistance_box_is_diagnostic_not_an_admission_gate(self):
        zone = valid_zone("bullish")
        zone["qualified"] = False
        zone["reason"] = "price_below_bullish_support"
        result = self._run(context("bullish", {"PF_OUT": asset("PF_OUT")}), zone=zone)
        self.assertEqual([x["symbol"] for x in result["selected_top_10"]], ["PF_OUT"])
        self.assertTrue(result["all_asset_evaluations"][0]["asset_gate"]["passed"])
        self.assertNotIn("asset_price_outside_1h_support_resistance_box",
                         result["all_asset_evaluations"][0]["rejection_reasons"])

    def test_sell_selection_uses_resistance_box_not_support_box(self):
        result = self._run(context("bearish", {"PF_SELL": asset("PF_SELL")}),
                           zone=valid_zone("bearish"), rsi=(40.0, 50.0))
        self.assertEqual([x["symbol"] for x in result["selected_top_10"]], ["PF_SELL"])
        self.assertEqual(result["selected_top_10"][0]["swing_setup"]["location"], "1h_resistance")

    def test_legacy_15m_trigger_is_not_a_fifth_asset_admission_gate(self):
        data = context("bullish", {"PF_NO_LEGACY_TRIGGER": asset("PF_NO_LEGACY_TRIGGER")})
        data["assets"]["PF_NO_LEGACY_TRIGGER"]["smc_15m_breakout"] = {
            "status": "no_recent_breakout", "event": None,
        }
        result = self._run(data)
        self.assertEqual([x["symbol"] for x in result["selected_top_10"]], ["PF_NO_LEGACY_TRIGGER"])
        gate = result["selected_top_10"][0]["asset_gate"]
        self.assertEqual(set(gate), {
            "daily_trend_healthy", "continuation_structure_1h",
            "rsi_1h", "fatigue_1h", "technical_rating_1h",
            "log_regression_midline_1h",
            "entry_trigger", "hourly_adx_er", "passed",
        })

    def test_asset_1h_trend_alignment_is_informational_during_pullback(self):
        data = context("bullish", {"PF_WRONG_TREND": asset("PF_WRONG_TREND")})
        data["assets"]["PF_WRONG_TREND"]["timeframes"]["1h"]["direction"] = "bearish"
        result = self._run(data)
        self.assertEqual([x["symbol"] for x in result["selected_top_10"]], ["PF_WRONG_TREND"])
        self.assertTrue(result["all_asset_evaluations"][0]["asset_gate"]["passed"])
        self.assertTrue(result["all_asset_evaluations"][0]["asset_1h_trend"]["informational_only"])

    def test_stale_15m_sqzmom_candles_do_not_block_new_admission(self):
        data = context("bullish", {"PF_STALE_15M": asset("PF_STALE_15M")})
        for row in data["assets"]["PF_STALE_15M"]["discovery_15m_candles"]:
            row["time"] -= 2 * 60 * 60_000
        result = self._run(data)
        self.assertEqual([x["symbol"] for x in result["selected_top_10"]], ["PF_STALE_15M"])
        self.assertNotIn("asset_15m_candles_stale_or_missing",
                         result["all_asset_evaluations"][0]["rejection_reasons"])
        self.assertNotIn("asset_15m_sqzmom_trigger", result["all_asset_evaluations"][0])

    def test_asset_outside_1h_support_box_can_be_selected_when_structure_is_valid(self):
        zone = valid_zone("bullish")
        zone["qualified"] = False
        zone["reason"] = "price_outside_1h_support_resistance_box"
        result = self._run(
            context("bullish", {"PF_EXTENDED": asset("PF_EXTENDED")}), zone=zone,
        )
        self.assertEqual([x["symbol"] for x in result["selected_top_10"]], ["PF_EXTENDED"])
        self.assertTrue(result["all_asset_evaluations"][0]["asset_gate"]["passed"])

    def test_15m_asset_smc_break_is_not_an_admission_gate(self):
        data = context("bullish", {"PF_NO_SMC": asset("PF_NO_SMC")})
        data["assets"]["PF_NO_SMC"]["smc_15m_latest_breakout"] = {
            "status": "no_recent_breakout", "event": None,
        }
        result = self._run(data)
        self.assertEqual([x["symbol"] for x in result["selected_top_10"]], ["PF_NO_SMC"])

    def test_asset_without_aligned_4h_trend_is_still_selected(self):
        data = context("bullish", {"PF_NO_4H_TREND": asset("PF_NO_4H_TREND")})
        data["assets"]["PF_NO_4H_TREND"]["timeframes"]["4h"]["direction"] = "bearish"
        data["assets"]["PF_NO_4H_TREND"]["timeframes"]["4h"]["trend_score"] = -70.0
        result = self._run(data)
        self.assertEqual([x["symbol"] for x in result["selected_top_10"]], ["PF_NO_4H_TREND"])
        self.assertNotIn("asset_4h_trend_missing_or_misaligned",
                         result["all_asset_evaluations"][0]["rejection_reasons"])

    def test_asset_rsi_signal_alignment_is_a_mandatory_admission_gate(self):
        result = self._run(context("bullish", {"PF_RSI": asset("PF_RSI")}), rsi=(45.0, 55.0))
        self.assertEqual(result["selected_top_10"], [])
        self.assertIn("asset_hourly_rsi_signal_misaligned_or_unknown",
                      result["all_asset_evaluations"][0]["rejection_reasons"])

    def test_asset_hourly_technical_rating_must_align_with_market_direction(self):
        for direction, rating in (("bullish", "BEARISH"), ("bearish", "BULLISH")):
            row = asset("PF_RATING_MISMATCH")
            data = context(direction, {"PF_RATING_MISMATCH": row})
            data["assets"]["PF_RATING_MISMATCH"]["technical_rating"]["ratings"]["1h"] = rating
            result = self._run(data)
            self.assertEqual(result["selected_top_10"], [])
            evaluation = result["all_asset_evaluations"][0]
            self.assertFalse(evaluation["asset_gate"]["technical_rating_1h"])
            self.assertIn(
                "asset_hourly_technical_rating_misaligned_or_unknown",
                evaluation["rejection_reasons"],
            )

    def test_missing_hourly_technical_rating_fails_closed(self):
        row = asset("PF_NO_RATING")
        data = context("bullish", {"PF_NO_RATING": row})
        data["assets"]["PF_NO_RATING"]["technical_rating"] = {
            "status": "unavailable", "ratings": {"1h": None},
        }
        result = self._run(data)
        self.assertEqual(result["selected_top_10"], [])
        self.assertIn(
            "asset_hourly_technical_rating_misaligned_or_unknown",
            result["all_asset_evaluations"][0]["rejection_reasons"],
        )


    def test_log_regression_midline_slope_is_directional_and_flat_or_missing_fails_closed(self):
        from nexus.engine2 import _hourly_log_regression_midline
        def candles_for(multiplier):
            rows = []
            start = int(datetime.now(timezone.utc).timestamp() * 1000) - 320 * 3600000
            for index in range(320):
                close = 100.0 * (1.001 ** (index * multiplier))
                rows.append({
                    "time": start + index * 3600000, "open": close,
                    "high": close * 1.001, "low": close * 0.999,
                    "close": close, "volume": 1000.0,
                })
            if multiplier > 0:
                rows[-2]["close"] *= 0.97
                rows[-2]["high"] = max(rows[-2]["open"], rows[-2]["close"]) * 1.001
                rows[-2]["low"] = min(rows[-2]["open"], rows[-2]["close"]) * 0.999
            elif multiplier < 0:
                rows[-2]["close"] *= 1.03
                rows[-2]["high"] = max(rows[-2]["open"], rows[-2]["close"]) * 1.001
                rows[-2]["low"] = min(rows[-2]["open"], rows[-2]["close"]) * 0.999
            return rows

        bullish = _hourly_log_regression_midline({"discovery_1h_candles": candles_for(1)}, "bullish")
        bearish = _hourly_log_regression_midline({"discovery_1h_candles": candles_for(-1)}, "bearish")
        flat = _hourly_log_regression_midline({"discovery_1h_candles": candles_for(0)}, "bullish")
        missing = _hourly_log_regression_midline({"discovery_1h_candles": []}, "bullish")
        self.assertTrue(bullish["slope_allowed"], bullish)
        self.assertTrue(bearish["slope_allowed"], bearish)
        self.assertTrue(bullish["recent_candle_position_allowed"], bullish)
        self.assertTrue(bearish["recent_candle_position_allowed"], bearish)
        self.assertTrue(bullish["allowed"], bullish)
        self.assertTrue(bearish["allowed"], bearish)
        self.assertEqual(flat["direction"], "neutral")
        self.assertFalse(flat["allowed"])
        self.assertEqual(missing["status"], "unknown")
        self.assertFalse(missing["allowed"])

    def test_log_regression_midline_is_a_mandatory_admission_gate(self):
        wrong_slope = {
            "status": "ok", "timeframe": "1h", "length": 150,
            "direction": "bearish", "slope": -0.01, "slope_pct": -0.01,
            "previous_midline": 100.0, "current_midline": 99.99,
            "expected_direction": "bullish", "allowed": False,
            "reason": "log_regression_midline_slope_misaligned_or_flat",
        }
        result = self._run(
            context("bullish", {"PF_LOGREG_WRONG": asset("PF_LOGREG_WRONG")}),
            log_regression=wrong_slope,
        )
        self.assertEqual(result["selected_top_10"], [])
        evaluation = result["all_asset_evaluations"][0]
        self.assertFalse(evaluation["asset_gate"]["log_regression_midline_1h"])
        self.assertIn(
            "asset_hourly_log_regression_midline_slope_or_recent_candle_position_misaligned_or_unknown",
            evaluation["rejection_reasons"],
        )

    def test_asset_hourly_fatigue_is_a_mandatory_admission_gate(self):
        for fatigue in (
            {"status": "blocked", "blocked": True, "score": 90},
            {"status": "caution", "blocked": False, "score": 42},
            {"status": "unknown", "blocked": False, "score": None},
        ):
            with self.subTest(status=fatigue["status"]):
                result = self._run(
                    context("bullish", {"PF_TIRED": asset("PF_TIRED")}),
                    fatigue=fatigue,
                )
                self.assertEqual(result["selected_top_10"], [])
                self.assertIn(
                    "asset_hourly_fatigue_blocked_or_unknown",
                    result["all_asset_evaluations"][0]["rejection_reasons"],
                )

    def test_24h_price_position_ranking_rewards_buy_near_low_and_sell_near_high(self):
        candles = [
            {"high": 110.0, "low": 90.0, "close": 100.0}
            for _ in range(24)
        ]
        buy_low = _directional_24h_price_position(candles, 90.0, "bullish")
        buy_high = _directional_24h_price_position(candles, 110.0, "bullish")
        sell_high = _directional_24h_price_position(candles, 110.0, "bearish")
        sell_low = _directional_24h_price_position(candles, 90.0, "bearish")
        self.assertEqual(buy_low["score"], 1.0)
        self.assertEqual(buy_high["score"], 0.0)
        self.assertEqual(sell_high["score"], 1.0)
        self.assertEqual(sell_low["score"], 0.0)
        self.assertEqual(buy_low["candle_count"], 24)

    def test_24h_price_position_fails_closed_for_incomplete_or_flat_range(self):
        candles = [{"high": 100.0, "low": 100.0} for _ in range(24)]
        flat = _directional_24h_price_position(candles, 100.0, "bullish")
        short = _directional_24h_price_position(candles[:-1], 100.0, "bullish")
        self.assertIsNone(flat["score"])
        self.assertEqual(flat["reason"], "zero_24h_price_range")
        self.assertIsNone(short["score"])
        self.assertEqual(short["reason"], "insufficient_24h_closed_1h_candles")

    def test_top_ten_rank_by_continuation_score_with_equal_weight_hourly_adx_er_and_24h_position(self):
        assets = {
            f"PF_A{i:02d}": asset(f"PF_A{i:02d}", float(25 - i), float(i))
            for i in range(25)
        }
        for i, row in enumerate(assets.values()):
            row["test_opportunity_score"] = float(i)
        def scored(row_asset, direction, zone, max_volume, median_range):
            score = row_asset["test_opportunity_score"]
            return {
                "score": score, "score_type": "uncalibrated_continuation_opportunity_proxy",
                "adx_er_priority_score": 40.0,
                "forward_opportunity_score": score,
                "components": {"structural_room": score / 2},
                "quality_passed": True,
            }
        result = self._run(context("bullish", assets), score_fn=scored)
        selected = result["selected_top_10"]
        self.assertEqual(len(selected), 10)
        self.assertEqual([x["symbol"] for x in selected],
                         [f"PF_A{i:02d}" for i in range(24, 14, -1)])
        self.assertTrue(all(x["asset_gate"]["daily_trend_healthy"] for x in selected))
        self.assertTrue(all(x["selection_priority"] == "healthy_daily_trend_then_1h_pullback_base_continuation_then_equal_weight_hourly_adx_er_24h_price_position_and_continuation_score"
                            for x in selected))

    def test_market_aligned_trend_leader_in_directional_daily_top10_gets_first_priority(self):
        for direction, rsi, daily_return, trend_score in (
            ("bullish", (60.0, 50.0), 8.0, 70.0),
            ("bearish", (40.0, 50.0), -8.0, -70.0),
        ):
            trend_asset = asset("PF_TREND_LEADER", daily_return)
            trend_asset["daily_trend"].update({
                "direction": direction, "trend_stage": "persistent",
                "range_like": False, "late_or_extended": False,
            })
            trend_asset["timeframes"]["4h"] = {
                "status": "ok", "direction": direction,
                "trend_stage": "strong_trend", "trend_score": trend_score,
            }
            result = self._run(
                context(direction, {"PF_TREND_LEADER": trend_asset}), rsi=rsi,
            )
            selected = result["selected_top_10"]
            self.assertEqual(len(selected), 1)
            self.assertEqual(selected[0]["symbol"], "PF_TREND_LEADER")
            self.assertTrue(selected[0]["asset_gate"]["daily_trend_healthy"])
            self.assertEqual(
                selected[0]["selection_priority"],
                "healthy_daily_trend_then_1h_pullback_base_continuation_then_equal_weight_hourly_adx_er_24h_price_position_and_continuation_score",
            )

    def test_range_or_late_daily_trends_are_mandatory_rejections(self):
        row = asset("PF_NOT_TRENDING", 9.0)
        row["daily_trend"].update({
            "direction": "bullish", "trend_stage": "persistent",
            "range_like": True, "late_or_extended": False,
        })
        result = self._run(context("bullish", {"PF_NOT_TRENDING": row}))
        self.assertEqual(result["selected_top_10"], [])
        self.assertIn("daily_trend_not_healthy_or_not_aligned",
                      result["all_asset_evaluations"][0]["rejection_reasons"])

    def test_real_support_zone_helper_returns_box_only_for_in_zone_price(self):
        candles = hourly_candles("bullish")
        row_asset = {"last_price": 99.7, "discovery_15m_candles": quarter_hour_candles("bullish")}
        zone = _quarter_hour_swing_zone(row_asset, "bullish")
        self.assertTrue(zone["qualified"])
        self.assertLessEqual(zone["zone_low"], 99.7)
        self.assertGreaterEqual(zone["zone_high"], 99.7)
        row_asset["last_price"] = 110.0
        outside = _quarter_hour_swing_zone(row_asset, "bullish")
        self.assertFalse(outside["qualified"])

    def test_real_resistance_zone_helper_returns_box_only_for_in_zone_price(self):
        candles = hourly_candles("bearish")
        row_asset = {"last_price": 100.3, "discovery_15m_candles": quarter_hour_candles("bearish")}
        zone = _quarter_hour_swing_zone(row_asset, "bearish")
        self.assertTrue(zone["qualified"])
        self.assertEqual(zone["location"], "15m_resistance")
        self.assertLessEqual(zone["zone_low"], 100.3)
        self.assertGreaterEqual(zone["zone_high"], 100.3)
        row_asset["last_price"] = 90.0
        outside = _quarter_hour_swing_zone(row_asset, "bearish")
        self.assertFalse(outside["qualified"])

    def test_level_box_rejects_counter_correction_after_favorable_departure(self):
        bullish = [
            {"open": 100.4, "high": 101.3, "low": 100.2, "close": 100.8},
            {"open": 100.8, "high": 101.2, "low": 100.5, "close": 100.9},
            {"open": 100.9, "high": 101.1, "low": 100.4, "close": 100.8},
            {"open": 100.8, "high": 101.0, "low": 100.3, "close": 100.7},
            {"open": 100.7, "high": 101.0, "low": 100.2, "close": 100.8},
            {"open": 100.8, "high": 100.9, "low": 100.5, "close": 100.6},
        ]
        buy = _classify_level_position(bullish, 100.6, "bullish", 100.0, 101.0, 1.0)
        self.assertFalse(buy["eligible"])
        self.assertEqual(buy["state"], "counter_correction")
        self.assertEqual(buy["reason"], "directional_departure_already_correcting")

        bearish = [
            {"open": 99.6, "high": 99.8, "low": 98.7, "close": 99.2},
            {"open": 99.2, "high": 99.5, "low": 98.8, "close": 99.1},
            {"open": 99.1, "high": 99.6, "low": 98.9, "close": 99.2},
            {"open": 99.2, "high": 99.7, "low": 99.0, "close": 99.3},
            {"open": 99.3, "high": 99.8, "low": 99.0, "close": 99.2},
            {"open": 99.2, "high": 99.5, "low": 99.1, "close": 99.4},
        ]
        sell = _classify_level_position(bearish, 99.4, "bearish", 99.0, 100.0, 1.0)
        self.assertFalse(sell["eligible"])
        self.assertEqual(sell["state"], "counter_correction")
        self.assertEqual(sell["reason"], "directional_departure_already_correcting")

    def test_btc_seven_hour_gate_requires_rsi_below_50_for_buy_and_aligned_15m(self):
        data = context("bullish")
        with patch("nexus.engine2._rsi_signal_pair", return_value=(40.0, 50.0)), \
             patch("nexus.engine2.evaluate_hourly_fatigue",
                   return_value={"status": "healthy", "blocked": False}):
            gate = TrendIntelligenceEngine._btc_gate(data)
        self.assertTrue(gate["active"])
        self.assertEqual(gate["direction"], "bullish")
        self.assertEqual(gate["window"]["duration_hours"], 7)
        self.assertGreater(gate["window"]["remaining_seconds"], 0)

        with patch("nexus.engine2._rsi_signal_pair", return_value=(60.0, 50.0)), \
             patch("nexus.engine2.evaluate_hourly_fatigue",
                   return_value={"status": "healthy", "blocked": False}):
            wrong_buy_rsi = TrendIntelligenceEngine._btc_gate(data)
        self.assertFalse(wrong_buy_rsi["active"])
        self.assertIn("btc_hourly_rsi_not_on_required_side_of_50_at_breakout",
                      wrong_buy_rsi["rejection_reasons"])

        data["btc"]["smc_15m_latest_breakout"]["event"]["direction"] = "bearish"
        with patch("nexus.engine2._rsi_signal_pair", return_value=(40.0, 50.0)), \
             patch("nexus.engine2.evaluate_hourly_fatigue",
                   return_value={"status": "healthy", "blocked": False}):
            misaligned_15m = TrendIntelligenceEngine._btc_gate(data)
        self.assertFalse(misaligned_15m["active"])
        self.assertIn("btc_15m_smc_breakout_missing_or_misaligned_with_30m",
                      misaligned_15m["rejection_reasons"])

    def test_btc_sell_window_requires_rsi_above_50_at_breakout(self):
        data = context("bearish")
        with patch("nexus.engine2._rsi_signal_pair", return_value=(60.0, 50.0)), \
             patch("nexus.engine2.evaluate_hourly_fatigue",
                   return_value={"status": "healthy", "blocked": False}):
            gate = TrendIntelligenceEngine._btc_gate(data)
        self.assertTrue(gate["active"])
        self.assertEqual(gate["direction"], "bearish")

    def test_btc_window_expires_after_seven_hours(self):
        data = context("bullish")
        data["btc"]["smc_30m_latest_breakout"]["event"]["candle_time"] -= 8 * 3600000
        with patch("nexus.engine2._rsi_signal_pair", return_value=(40.0, 50.0)), \
             patch("nexus.engine2.evaluate_hourly_fatigue",
                   return_value={"status": "healthy", "blocked": False}):
            gate = TrendIntelligenceEngine._btc_gate(data)
        self.assertFalse(gate["active"])
        self.assertFalse(gate["window"]["active_by_time"])
        self.assertIn("btc_30m_smc_breakout_unavailable", gate["rejection_reasons"])

    def test_candidate_does_not_require_30m_asset_smc_alignment(self):
        data = context("bullish", {"PF_MISALIGNED_30M": asset("PF_MISALIGNED_30M")})
        data["assets"]["PF_MISALIGNED_30M"]["smc_30m_latest_breakout"]["event"]["direction"] = "bearish"
        result = self._run(data)
        evaluation = result["all_asset_evaluations"][0]
        self.assertTrue(evaluation["asset_gate"]["continuation_structure_1h"])
        self.assertEqual(evaluation["asset_gate"]["entry_trigger"], "5m_signal_monitor_only")
        self.assertTrue(evaluation["asset_gate"]["rsi_1h"])
        self.assertTrue(evaluation["asset_gate"]["fatigue_1h"])
        self.assertNotIn("support_resistance_box_1h", evaluation["asset_gate"])
        self.assertNotIn("smc_break_15m_aligned", evaluation["asset_gate"])
        self.assertNotIn("asset_latest_15m_smc_break_missing_or_misaligned",
                         evaluation["rejection_reasons"])

    def test_candidate_does_not_require_latest_15m_asset_breakout(self):
        data = context("bullish", {"PF_MISALIGNED_15M": asset("PF_MISALIGNED_15M")})
        data["assets"]["PF_MISALIGNED_15M"]["smc_15m_latest_breakout"]["event"]["direction"] = "bearish"
        result = self._run(data)
        self.assertEqual([x["symbol"] for x in result["selected_top_10"]], ["PF_MISALIGNED_15M"])
        self.assertNotIn("asset_latest_15m_smc_break_missing_or_misaligned",
                         result["all_asset_evaluations"][0]["rejection_reasons"])

    def test_closed_btc_window_always_returns_empty_list(self):
        data = context("bullish", {"PF_BUY": asset("PF_BUY")})
        with patch.object(TrendIntelligenceEngine, "_btc_gate",
                          return_value={"active": False, "direction": "bullish"}):
            result = TrendIntelligenceEngine().run(data)
        self.assertEqual(result["selected_top_10"], [])
        self.assertEqual(result["eligible_count"], 0)


if __name__ == "__main__":
    unittest.main()
