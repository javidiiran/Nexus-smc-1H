import unittest
from unittest.mock import patch

from nexus.engine2 import TrendIntelligenceEngine


def asset(symbol, daily, six_hour, direction="bullish", event_time=1):
    return {
        "symbol": symbol,
        "daily_trend": {"return_24h_pct": daily},
        "timeframes": {"1h": {"momentum_pct": {"6bar": six_hour}}},
        "smc_15m_breakout": {
            "status": "ok",
            "timeframe": "15m",
            "lookback_closed_candles": 3,
            "event": {
                "direction": direction,
                "color": "green" if direction == "bullish" else "red",
                "event_id": f"{symbol}:{event_time}",
                "candle_time": event_time,
            },
        },
        "last_price": 100.0,
        "discovery_1h_candles": [],
    }


def context(direction="bullish", assets=None):
    return {
        "generated_at": "2026-12-22T10:00:00+00:00",
        "btc": {
            "smc_30m_latest_breakout": {
                "status": "ok",
                "timeframe": "30m",
                "direction": direction,
                "color": "green" if direction == "bullish" else "red",
                "event": {"direction": direction, "color": "green" if direction == "bullish" else "red",
                          "event_id": "btc-latest", "candle_time": 1000},
            },
            "hourly_fatigue_guard": {"status": "healthy", "blocked": False},
        },
        "assets": assets or {},
    }


class Engine2SMCSelectionTests(unittest.TestCase):
    def setUp(self):
        patcher = patch("nexus.engine2.evaluate_hourly_fatigue", return_value={
            "status": "healthy", "blocked": False, "score": 0,
        })
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_latest_btc_smc_breakout_is_the_only_direction_permission(self):
        for direction, color in (("bullish", "green"), ("bearish", "red")):
            data = context(direction)
            gate = TrendIntelligenceEngine._btc_gate(data)
            self.assertTrue(gate["active"])
            self.assertEqual(gate["direction"], direction)
            self.assertEqual(gate["timeframe"], "30m")
            self.assertEqual(gate["breakout_color"], color)

    def test_missing_btc_smc_breakout_closes_permission(self):
        data = context()
        data["btc"]["smc_30m_latest_breakout"] = {"status": "no_valid_breakout"}
        gate = TrendIntelligenceEngine._btc_gate(data)
        self.assertFalse(gate["active"])
        self.assertIsNone(gate["direction"])

    def test_only_same_direction_15m_smc_breakouts_enter_candidates(self):
        assets = {
            "PF_BUY": asset("PF_BUY", 1.0, 0.5, "bullish"),
            "PF_SELL": asset("PF_SELL", -1.0, -0.5, "bearish"),
            "PF_NOBOX": asset("PF_NOBOX", 50.0, 50.0, "bullish"),
        }
        assets["PF_NOBOX"]["smc_15m_breakout"] = {"status": "no_recent_breakout", "event": None}
        result = TrendIntelligenceEngine().run(context("bullish", assets))
        symbols = [item["symbol"] for item in result["selected_top_20"]]
        self.assertEqual(symbols, ["PF_BUY"])
        self.assertEqual(result["eligible_count"], 1)

    def test_btc_and_asset_directional_fatigue_are_hard_gates(self):
        blocked_btc = context("bullish", {"PF_BUY": asset("PF_BUY", 1.0, 0.5)})
        blocked_btc["btc"]["hourly_fatigue_guard"] = {"status": "blocked", "blocked": True}
        self.assertFalse(TrendIntelligenceEngine._btc_gate(blocked_btc)["active"])
        with patch("nexus.engine2.evaluate_hourly_fatigue", return_value={"status": "blocked", "blocked": True}):
            blocked_asset = TrendIntelligenceEngine().run(context("bullish", {"PF_BUY": asset("PF_BUY", 1.0, 0.5)}))
        self.assertEqual(blocked_asset["selected_top_20"], [])

    def test_daily_top_ten_then_six_hour_top_ten_are_selected(self):
        assets = {}
        for i in range(25):
            symbol = f"PF_A{i:02d}"
            daily = float(i + 1)
            six_hour = float(25 - i)
            assets[symbol] = asset(symbol, daily, six_hour, "bullish", event_time=i + 10)
        result = TrendIntelligenceEngine().run(context("bullish", assets))
        selected = result["selected_top_20"]
        self.assertEqual(len(selected), 20)
        self.assertEqual([x["symbol"] for x in selected[:10]], [f"PF_A{i:02d}" for i in range(24, 14, -1)])
        self.assertEqual([x["symbol"] for x in selected[10:]], [f"PF_A{i:02d}" for i in range(10)])
        self.assertEqual(result["selection_diagnostics"]["daily_priority_count"], 10)
        self.assertEqual(result["selection_diagnostics"]["six_hour_priority_count"], 10)

    def test_daily_and_six_hour_movement_are_ranking_only_not_admission_filters(self):
        assets = {"PF_COUNTER": asset("PF_COUNTER", -4.0, -2.0, "bullish")}
        result = TrendIntelligenceEngine().run(context("bullish", assets))
        self.assertEqual([x["symbol"] for x in result["selected_top_20"]], ["PF_COUNTER"])
        self.assertTrue(result["selected_top_20"][0]["eligible"])

    def test_counter_daily_but_aligned_six_hour_breakout_uses_second_priority(self):
        assets = {"PF_6H": asset("PF_6H", 2.0, -6.0, "bearish")}
        result = TrendIntelligenceEngine().run(context("bearish", assets))
        selected = result["selected_top_20"][0]
        self.assertEqual(selected["symbol"], "PF_6H")
        self.assertEqual(selected["selection_priority"], "six_hour_top10")

    def test_asset_smc_breakout_outside_latest_three_candles_is_not_admitted(self):
        assets = {"PF_OLD": asset("PF_OLD", 9.0, 3.0, "bullish")}
        assets["PF_OLD"]["smc_15m_breakout"] = {"status": "no_recent_breakout", "event": None,
                                                "lookback_closed_candles": 3}
        result = TrendIntelligenceEngine().run(context("bullish", assets))
        self.assertEqual(result["selected_top_20"], [])


if __name__ == "__main__":
    unittest.main()

# OLD_REPLACED_BLOCK
            },
            "assets": assets or {},
        }


class Engine2SMCSelectionTests(unittest.TestCase):
    def test_latest_btc_smc_breakout_is_the_only_direction_permission(self):
        for direction, color in (("bullish", "green"), ("bearish", "red")):
            data = context(direction)
            gate = TrendIntelligenceEngine._btc_gate(data)
            self.assertTrue(gate["active"])
            self.assertEqual(gate["direction"], direction)
            self.assertEqual(gate["timeframe"], "30m")
            self.assertEqual(gate["breakout_color"], color)

    def test_missing_btc_smc_breakout_closes_permission(self):
        data = context()
        data["btc"]["smc_30m_latest_breakout"] = {"status": "no_valid_breakout"}
        gate = TrendIntelligenceEngine._btc_gate(data)
        self.assertFalse(gate["active"])
        self.assertIsNone(gate["direction"])

    def test_only_same_direction_15m_smc_breakouts_enter_candidates(self):
        assets = {
            "PF_BUY": asset("PF_BUY", 1.0, 0.5, "bullish"),
            "PF_SELL": asset("PF_SELL", -1.0, -0.5, "bearish"),
            "PF_NOBOX": asset("PF_NOBOX", 50.0, 50.0, "bullish"),
        }
        assets["PF_NOBOX"]["smc_15m_breakout"] = {"status": "no_recent_breakout", "event": None}
        result = TrendIntelligenceEngine().run(context("bullish", assets))
        symbols = [item["symbol"] for item in result["selected_top_20"]]
        self.assertEqual(symbols, ["PF_BUY"])
        self.assertEqual(result["eligible_count"], 1)

    def test_daily_top_ten_then_six_hour_top_ten_are_selected(self):
        assets = {}
        # Twenty-five same-direction SMC breakouts. Daily rank selects A00-A09;
        # the second wave fills with the ten highest 6h movers not already selected.
        for i in range(25):
            symbol = f"PF_A{i:02d}"
            daily = float(i + 1)
            six_hour = float(25 - i)
            assets[symbol] = asset(symbol, daily, six_hour, "bullish", event_time=i + 10)
        result = TrendIntelligenceEngine().run(context("bullish", assets))
        selected = result["selected_top_20"]
        self.assertEqual(len(selected), 20)
        self.assertEqual(
            [x["symbol"] for x in selected[:10]],
            [f"PF_A{i:02d}" for i in range(24, 14, -1)],
        )
        self.assertEqual(
            [x["symbol"] for x in selected[10:]],
            [f"PF_A{i:02d}" for i in range(10)],
        )
        self.assertEqual(result["selection_diagnostics"]["daily_priority_count"], 10)
        self.assertEqual(result["selection_diagnostics"]["six_hour_priority_count"], 10)

    def test_daily_and_six_hour_movement_are_ranking_only_not_admission_filters(self):
        # Even a counter-moving daily/6h asset is eligible when its 15m SMC
        # breakout is in the BTC-permitted direction.
        assets = {"PF_COUNTER": asset("PF_COUNTER", -4.0, -2.0, "bullish")}
        result = TrendIntelligenceEngine().run(context("bullish", assets))
        self.assertEqual([x["symbol"] for x in result["selected_top_20"]], ["PF_COUNTER"])
        self.assertTrue(result["selected_top_20"][0]["eligible"])

    def test_counter_daily_but_aligned_six_hour_breakout_uses_second_priority(self):
        assets = {"PF_6H": asset("PF_6H", 2.0, -6.0, "bearish")}
        result = TrendIntelligenceEngine().run(context("bearish", assets))
        selected = result["selected_top_20"][0]
        self.assertEqual(selected["symbol"], "PF_6H")
        self.assertEqual(selected["selection_priority"], "six_hour_top10")

    def test_asset_smc_breakout_outside_latest_three_candles_is_not_admitted(self):
        assets = {"PF_OLD": asset("PF_OLD", 9.0, 3.0, "bullish")}
        assets["PF_OLD"]["smc_15m_breakout"] = {
            "status": "no_recent_breakout", "event": None,
            "lookback_closed_candles": 3,
        }
        result = TrendIntelligenceEngine().run(context("bullish", assets))
        self.assertEqual(result["selected_top_20"], [])


if __name__ == "__main__":
    unittest.main()

            }
        },
        "assets": assets or {},
    }


class Engine2SMCSelectionTests(unittest.TestCase):
    def test_latest_btc_smc_breakout_is_the_only_direction_permission(self):
        for direction, color in (("bullish", "green"), ("bearish", "red")):
            data = context(direction)
            gate = TrendIntelligenceEngine._btc_gate(data)
            self.assertTrue(gate["active"])
            self.assertEqual(gate["direction"], direction)
            self.assertEqual(gate["timeframe"], "30m")
            self.assertEqual(gate["breakout_color"], color)

    def test_missing_btc_smc_breakout_closes_permission(self):
        data = context()
        data["btc"]["smc_30m_latest_breakout"] = {"status": "no_valid_breakout"}
        gate = TrendIntelligenceEngine._btc_gate(data)
        self.assertFalse(gate["active"])
        self.assertIsNone(gate["direction"])

    def test_only_same_direction_15m_smc_breakouts_enter_candidates(self):
        assets = {
            "PF_BUY": asset("PF_BUY", 1.0, 0.5, "bullish"),
            "PF_SELL": asset("PF_SELL", -1.0, -0.5, "bearish"),
            "PF_NOBOX": asset("PF_NOBOX", 50.0, 50.0, "bullish"),
        }
        assets["PF_NOBOX"]["smc_15m_breakout"] = {"status": "no_recent_breakout", "event": None}
        result = TrendIntelligenceEngine().run(context("bullish", assets))
        symbols = [item["symbol"] for item in result["selected_top_20"]]
        self.assertEqual(symbols, ["PF_BUY"])
        self.assertEqual(result["eligible_count"], 1)

    def test_daily_top_ten_then_six_hour_top_ten_are_selected(self):
        assets = {}
        # Twenty-five same-direction SMC breakouts. Daily rank selects A00-A09;
        # the second wave fills with the ten highest 6h movers not already selected.
        for i in range(25):
            symbol = f"PF_A{i:02d}"
            daily = float(i + 1)
            six_hour = float(25 - i)
            assets[symbol] = asset(symbol, daily, six_hour, "bullish", event_time=i + 10)
        result = TrendIntelligenceEngine().run(context("bullish", assets))
        selected = result["selected_top_20"]
        self.assertEqual(len(selected), 20)
        self.assertEqual(
            [x["symbol"] for x in selected[:10]],
            [f"PF_A{i:02d}" for i in range(24, 14, -1)],
        )
        self.assertEqual(
            [x["symbol"] for x in selected[10:]],
            [f"PF_A{i:02d}" for i in range(10)],
        )
        self.assertEqual(result["selection_diagnostics"]["daily_priority_count"], 10)
        self.assertEqual(result["selection_diagnostics"]["six_hour_priority_count"], 10)

    def test_daily_and_six_hour_movement_are_ranking_only_not_admission_filters(self):
        # Even a counter-moving daily/6h asset is eligible when its 15m SMC
        # breakout is in the BTC-permitted direction.
        assets = {"PF_COUNTER": asset("PF_COUNTER", -4.0, -2.0, "bullish")}
        result = TrendIntelligenceEngine().run(context("bullish", assets))
        self.assertEqual([x["symbol"] for x in result["selected_top_20"]], ["PF_COUNTER"])
        self.assertTrue(result["selected_top_20"][0]["eligible"])

    def test_counter_daily_but_aligned_six_hour_breakout_uses_second_priority(self):
        assets = {"PF_6H": asset("PF_6H", 2.0, -6.0, "bearish")}
        result = TrendIntelligenceEngine().run(context("bearish", assets))
        selected = result["selected_top_20"][0]
        self.assertEqual(selected["symbol"], "PF_6H")
        self.assertEqual(selected["selection_priority"], "six_hour_top10")

    def test_asset_smc_breakout_outside_latest_three_candles_is_not_admitted(self):
        assets = {"PF_OLD": asset("PF_OLD", 9.0, 3.0, "bullish")}
        assets["PF_OLD"]["smc_15m_breakout"] = {
            "status": "no_recent_breakout", "event": None,
            "lookback_closed_candles": 3,
        }
        result = TrendIntelligenceEngine().run(context("bullish", assets))
        self.assertEqual(result["selected_top_20"], [])


if __name__ == "__main__":
    unittest.main()
