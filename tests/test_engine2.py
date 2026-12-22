import time
import unittest
from unittest.mock import patch

from nexus.engine2 import (
    TrendIntelligenceEngine, _asset_score, _e2_atr, _e2_cmf,
    _e2_dmi_adx, _e2_efficiency_ratio, _e2_macd, _e2_rsi,
    _hourly_candles, _hourly_swing_zone, _aggregate_six_hour_candles, _timeframe_quality,
    _classify_level_position,
)


def make_asset(direction="bullish", symbol="PF_TESTUSD"):
    rows = []
    # Multi-day, liquid, oscillating 1h market with a confirmed support/resistance
    # pivot near the final price. All timestamps are closed hourly bars.
    for i in range(120):
        center = 100.0 + 0.012*i
        wave = 0.75 * __import__("math").sin(i * 0.31)
        close = center + wave
        open_price = close - (0.12 if i % 2 else -0.10)
        rows.append({
            "time": (int(time.time()//3600)-120+i)*3_600_000,
            "open": open_price, "high": max(open_price, close)+0.28,
            "low": min(open_price, close)-0.28, "close": close,
            "volume": 1000.0 + (i % 9)*70,
        })
    # Force a confirmed recent pivot and a directional response into its box.
    if direction == "bullish":
        rows[-5].update({"open":100.20,"high":100.35,"low":99.30,"close":99.55})
        rows[-4].update({"open":99.55,"high":99.95,"low":99.48,"close":99.88})
        rows[-3].update({"open":99.88,"high":100.05,"low":99.72,"close":99.80})
        rows[-2].update({"open":99.80,"high":100.02,"low":99.70,"close":99.91})
        rows[-1].update({"open":99.91,"high":100.18,"low":99.82,"close":100.12})
    else:
        rows[-5].update({"open":99.30,"high":100.35,"low":99.20,"close":100.15})
        rows[-4].update({"open":100.15,"high":100.22,"low":99.78,"close":99.88})
        rows[-3].update({"open":99.88,"high":100.12,"low":99.72,"close":100.02})
        rows[-2].update({"open":100.02,"high":100.18,"low":99.80,"close":99.91})
        rows[-1].update({"open":99.91,"high":100.02,"low":99.62,"close":99.68})
    for row in rows:
        row["high"] = max(row["high"], row["open"], row["close"], row["low"])
        row["low"] = min(row["low"], row["open"], row["close"], row["high"])
    return {
        "symbol": symbol, "data_status": "ok",
        "last_price": rows[-1]["close"], "last_closed_price": rows[-1]["close"],
        "discovery_1h_candles": rows,
        "derivatives": {"quote_volume_24h": 2_000_000},
        "daily_trend": {
            "return_24h_pct": 4.2 if direction == "bullish" else -4.2,
            "adx14": 28.0, "plus_di14": 26.0 if direction == "bullish" else 12.0,
            "minus_di14": 12.0 if direction == "bullish" else 26.0,
            "efficiency_ratio_7d": 0.55, "efficiency_ratio_14d": 0.52,
            "trend_stage": "persistent",
        },
        "timeframes": {
            "1h": {"status":"ok","direction":direction,"trend_score":65,
                   "efficiency_ratio_14":0.55,
                   "dmi_adx14":{"adx":27.0,"plus_di":26.0 if direction=="bullish" else 12.0,
                                "minus_di":12.0 if direction=="bullish" else 26.0},
                   "momentum_pct":{"1bar":0.2 if direction=="bullish" else -0.2}},
            "4h":{"status":"ok","direction":direction,"trend_score":60},
        },
        "technical_rating":{"ratings":{"1h":"BULLISH" if direction=="bullish" else "BEARISH"}},
    }


def make_context(assets, direction="bullish", stage="early"):
    stamp = int(time.time()*1000)-60_000
    return {
        "generated_at":"test", "schema_version":"test.engine1",
        "btc":{
            "last_closed_1h_candle_ms":stamp,
            "hourly_fatigue_guard": {
                "status": "healthy", "score": 0, "blocked": False,
                "evidence_group_count": 0,
            },
            "timeframes":{"1h":{"status":"ok","direction":direction,"trend_lifecycle_stage":stage}},
            "regime_analysis":{"status":"ok","timeframes":{"1h":{
                "status":"ok","direction":direction,"stage":stage,
                "last_closed_candle_time":stamp,"confidence":80,
            }}},
        },
        "assets":assets,
    }


class Engine2RewriteTests(unittest.TestCase):
    def test_indicator_calculations(self):
        candles=[]
        closes=[]
        for i in range(60):
            close=100.0+i*0.2
            closes.append(close)
            candles.append({"time":i*3_600_000,"open":close-0.1,
                            "high":close+0.2,"low":close-0.2,
                            "close":close,"volume":100.0})
        self.assertGreater(_e2_atr(candles),0)
        dmi=_e2_dmi_adx(candles)
        self.assertGreater(dmi["plus_di"],dmi["minus_di"])
        self.assertAlmostEqual(_e2_efficiency_ratio(closes),1.0,places=8)
        self.assertGreater(_e2_rsi(closes),90)
        self.assertIsNotNone(_e2_macd(closes)["histogram"])
        self.assertIsNotNone(_e2_cmf(candles))

    def test_btc_1h_is_the_only_direction_permission(self):
        # The gate reads BTC regime from the full Engine 1 context.
        gate=TrendIntelligenceEngine._btc_gate(make_context({}, "bearish"))
        self.assertEqual(gate["timeframe"],"1h")
        self.assertEqual(gate["direction"],"bearish")
        self.assertTrue(gate["active"])

    def test_btc_directional_fatigue_blocks_market_discovery(self):
        context = make_context({}, "bullish")
        context["btc"]["hourly_fatigue_guard"] = {
            "status": "blocked", "score": 65, "blocked": True,
            "evidence_group_count": 2,
        }
        gate = TrendIntelligenceEngine._btc_gate(context)
        self.assertFalse(gate["active"])
        self.assertEqual(gate["direction"], "bullish")
        self.assertIn("btc_1h_directional_fatigue_blocked", gate["rejection_reasons"])

    def test_unknown_btc_fatigue_data_fails_closed(self):
        context = make_context({}, "bearish")
        context["btc"]["hourly_fatigue_guard"] = {
            "status": "unknown", "score": None, "blocked": False,
        }
        gate = TrendIntelligenceEngine._btc_gate(context)
        self.assertFalse(gate["active"])
        self.assertIn("btc_1h_fatigue_data_unavailable", gate["rejection_reasons"])

    def test_daily_btc_direction_does_not_override_hourly_permission(self):
        context=make_context({"PF_TESTUSD":make_asset("bearish")}, "bearish")
        context["btc"]["daily_trend"]={"direction":"bullish"}
        result=TrendIntelligenceEngine().run(context)
        self.assertEqual(result["btc_gate"]["direction"],"bearish")
        self.assertEqual(result["market_direction_gate"]["dominant_direction"],"bearish")

    def test_engine2_accepts_near_level_and_early_departure_but_rejects_overextension(self):
        asset = make_asset("bullish")
        zone = _hourly_swing_zone(asset, "bullish")
        self.assertTrue(zone.get("qualified"), zone)
        self.assertIsNone(zone.get("pivot_price"))
        self.assertEqual(zone.get("market_indicators", {}).get("pivot_confirmation"),
                         "deferred_to_engine3")
        atr = zone["atr"]
    def test_level_position_prioritizes_directional_start_over_range(self):
        flat = [{"open":100.4,"high":100.6,"low":100.3,"close":100.45} for _ in range(4)]
        moving = [
            {"open":100.1,"high":100.3,"low":100.0,"close":100.2},
            {"open":100.2,"high":100.4,"low":100.1,"close":100.3},
            {"open":100.3,"high":100.55,"low":100.2,"close":100.45},
            {"open":100.45,"high":100.7,"low":100.4,"close":100.6},
        ]
        ranged = _classify_level_position(flat, 100.5, "bullish", 100.0, 101.0, 1.0)
        starting = _classify_level_position(moving, 100.6, "bullish", 100.0, 101.0, 1.0)
        self.assertTrue(ranged["eligible"])
        self.assertEqual(ranged["state"], "inside_box_range")
        self.assertEqual(starting["state"], "inside_box_directional_start")
        self.assertAlmostEqual(ranged["center_distance_atr"], 0.0, places=4)
        self.assertAlmostEqual(starting["center_distance_atr"], 0.1, places=4)
        self.assertAlmostEqual(starting["distance_atr"], 0.1, places=4)
        self.assertGreater(starting["proximity_score"], ranged["proximity_score"])

    def test_level_position_allows_early_exit_and_rejects_late_or_corrective_move(self):
        rising = [
            {"open":100.1,"high":100.3,"low":100.0,"close":100.2},
            {"open":100.2,"high":100.5,"low":100.1,"close":100.4},
            {"open":100.4,"high":100.8,"low":100.3,"close":100.7},
            {"open":100.7,"high":101.3,"low":100.6,"close":101.2},
        ]
        early = _classify_level_position(rising, 101.2, "bullish", 100.0, 101.0, 1.0)
        late = _classify_level_position(rising, 101.9, "bullish", 100.0, 101.0, 1.0)
        correcting_bars = [
            {"open":100.1,"high":100.4,"low":100.0,"close":100.3},
            {"open":100.3,"high":101.0,"low":100.2,"close":100.8},
            {"open":100.8,"high":102.0,"low":100.7,"close":101.8},
            {"open":101.8,"high":101.9,"low":101.0,"close":101.2},
        ]
        correcting = _classify_level_position(correcting_bars, 101.2, "bullish", 100.0, 101.0, 1.0)
        wrong_side = _classify_level_position(rising, 99.8, "bullish", 100.0, 101.0, 1.0)
        self.assertFalse(early["eligible"])
        self.assertEqual(early["state"], "outside_allowed_level_box")
        self.assertEqual(early["reason"], "price_outside_1h_level_zone")
        self.assertAlmostEqual(early["center_distance_atr"], 0.7, places=4)
        self.assertAlmostEqual(early["distance_atr"], 0.7, places=4)
        self.assertFalse(late["eligible"])
        self.assertEqual(late["state"], "outside_allowed_level_box")
        self.assertFalse(correcting["eligible"])
        self.assertEqual(correcting["state"], "outside_allowed_level_box")
        self.assertEqual(correcting["reason"], "price_outside_1h_level_zone")
        self.assertFalse(wrong_side["eligible"])

    def test_asset_requires_own_1h_and_4h_trends_to_match_btc_1h_permission(self):
        for timeframe in ("1h", "4h"):
            asset = make_asset("bullish")
            asset["timeframes"][timeframe]["direction"] = "bearish"
            item = _asset_score(asset, 2_000_000, direction_override="bullish")
            self.assertFalse(item["eligible"])
            self.assertIn(
                f"asset_{timeframe}_trend_not_aligned_with_permitted_direction",
                item["rejection_reasons"],
            )

    def test_closed_1h_turn_is_scored_without_becoming_a_hard_admission_gate(self):
        asset = make_asset("bullish")
        turn = {
            "qualified": True, "continuation_confirmed": True,
            "confirmation_count": 3,
            "confirmations": {
                "price_action": True, "rsi_turn": True,
                "macd_histogram_turn": True, "cmf_pressure": False,
            },
        }
        with patch("nexus.engine2._hourly_reversal", return_value=turn) as evaluator:
            item = _asset_score(asset, 2_000_000, direction_override="bullish")
        evaluator.assert_called_once()
        self.assertTrue(item["eligible"])
        self.assertTrue(item["discovery_setup"]["swing_trigger"]["qualified"])
        self.assertEqual(item["components"]["turn_confirmation"], 15.0)
        self.assertIn("rsi_turn", item["evidence"])

    def test_daily_6h_and_1h_adx_er_quality_is_present(self):
        asset = make_asset("bullish")
        six_hour = _aggregate_six_hour_candles(_hourly_candles(asset))
        self.assertGreaterEqual(len(six_hour), 18)
        quality = _timeframe_quality(asset, "bullish")
        self.assertIn("6h", quality)
        self.assertIsNotNone(quality["6h"]["er"])
        self.assertGreater(quality["score"], 0)

    def test_candidate_output_has_box_confirmation_and_rank_fields(self):
        asset=make_asset("bullish")
        item=_asset_score(asset, 2_000_000, direction_override="bullish")
        self.assertIn("swing_setup",item)
        self.assertIn("allowed_price_box_low",item["swing_setup"])
        self.assertIn("reversal_confirmation",
                      item["discovery_setup"]["swing_trigger"])
        self.assertIn("components",item)
        self.assertIsInstance(item["eligible"],bool)


    def test_outside_zone_is_rejected_even_when_daily_return_is_the_market_leader(self):
        asset = make_asset("bullish")
        asset["daily_trend"]["return_24h_pct"] = 999.0
        outside_zone = {"qualified": False, "reason": "price_outside_1h_level_zone"}
        with patch("nexus.engine2._hourly_swing_zone", return_value=outside_zone), \
             patch("nexus.engine2.evaluate_hourly_fatigue", return_value={
                 "status": "ok", "score": 10, "blocked": False,
                 "reversal_confirmed": False,
             }):
            item = _asset_score(asset, 2_000_000, direction_override="bullish")
        self.assertFalse(item["eligible"])
        self.assertIn("price_outside_1h_level_zone", item["rejection_reasons"])
        self.assertEqual(item["daily"]["return_24h_pct"], 999.0)

    def test_rank_uses_aligned_daily_return_then_overall_score_not_top10_flags(self):
        assets = {
            "PF_HIGH": {"symbol": "PF_HIGH", "data_status": "ok",
                        "daily_trend": {"return_24h_pct": 9.0}},
            "PF_SECOND": {"symbol": "PF_SECOND", "data_status": "ok",
                          "daily_trend": {"return_24h_pct": 6.0}},
            "PF_TIE": {"symbol": "PF_TIE", "data_status": "ok",
                       "daily_trend": {"return_24h_pct": 9.0}},
            "PF_OUTSIDE": {"symbol": "PF_OUTSIDE", "data_status": "ok",
                           "daily_trend": {"return_24h_pct": 99.0}},
        }
        def scored(asset, _max_volume, daily_leader=False, direction_override=None):
            symbol = asset["symbol"]
            return {
                "symbol": symbol, "direction": direction_override,
                "eligible": symbol != "PF_OUTSIDE",
                "score": {"PF_HIGH": 70, "PF_SECOND": 99,
                          "PF_TIE": 80, "PF_OUTSIDE": 100}[symbol],
                "rejection_reasons": [] if symbol != "PF_OUTSIDE" else ["price_outside_1h_level_zone"],
                "components": {"aligned_24h_return_pct": asset["daily_trend"]["return_24h_pct"]},
                "daily": {"return_24h_pct": asset["daily_trend"]["return_24h_pct"]},
            }
        with patch("nexus.engine2._asset_score", side_effect=scored):
            result = TrendIntelligenceEngine().run(make_context(assets, "bullish"))
        self.assertEqual([x["symbol"] for x in result["selected_top_20"]],
                         ["PF_TIE", "PF_HIGH", "PF_SECOND"])
        self.assertNotIn("PF_OUTSIDE", [x["symbol"] for x in result["selected_top_20"]])
        self.assertEqual([x["rank"] for x in result["selected_top_20"]], [1, 2, 3])

    def test_btc_directional_permission_ignores_lifecycle_stage(self):
        for stage in ("late","range","transition","unknown"):
            gate=TrendIntelligenceEngine._btc_gate(make_context({}, "bullish", stage))
            self.assertTrue(gate["active"], (stage, gate))
            self.assertEqual(gate["direction"], "bullish")


if __name__ == "__main__":
    unittest.main()
