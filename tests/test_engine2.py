import unittest
from datetime import datetime, timezone
from unittest.mock import patch

from nexus.engine2 import TrendIntelligenceEngine


def hourly_candles(direction):
    rows = []
    close = 100.0
    start_ms = int(datetime.now(timezone.utc).timestamp() * 1000) - 89 * 3600000
    for i in range(90):
        if i >= 81:
            change = 0.22 if direction == "bullish" else -0.22
        else:
            change = (0.16 if i % 2 == 0 else -0.06)
            if direction == "bearish":
                change = -change
        open_price = close
        close = close + change
        rows.append({
            "time": start_ms + i * 3600000, "open": open_price, "close": close,
            "high": max(open_price, close) + 0.05,
            "low": min(open_price, close) - 0.05, "volume": 1000.0,
        })
    return rows


def asset(symbol, daily, six_hour, direction="bullish", event_time=1):
    return {
        "symbol": symbol,
        "daily_trend": {"return_24h_pct": daily},
        "timeframes": {"1h": {"momentum_pct": {"6bar": six_hour}}},
        "smc_15m_breakout": {
            "status": "ok", "timeframe": "15m", "lookback_closed_candles": 3,
            "event": {
                "direction": direction,
                "color": "green" if direction == "bullish" else "red",
                "event_id": f"{symbol}:{event_time}", "candle_time": event_time,
            },
        },
        "last_price": 100.0,
        "discovery_1h_candles": hourly_candles(direction),
    }

def context(direction="bullish", assets=None):
    btc_start_ms = int(datetime.now(timezone.utc).timestamp() * 1000) - 89 * 3600000
    return {
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "btc": {
            "smc_30m_latest_breakout": {
                "status": "ok", "timeframe": "30m", "direction": direction,
                "color": "green" if direction == "bullish" else "red",
                "event": {"direction": direction, "color": "green" if direction == "bullish" else "red",
                          "event_id": "btc-latest", "candle_time": 1000},
            },
            "discovery_1h_candles": [
                {"time": btc_start_ms + i * 3600000,
                 "open": 100.0 if i <= 84 else 100.0 + (i - 85) * (0.1 if direction == "bullish" else -0.1),
                 "close": 100.0 if i <= 84 else 100.0 + (i - 84) * (0.1 if direction == "bullish" else -0.1),
                 "high": max(100.0 if i <= 84 else 100.0 + (i - 84) * (0.1 if direction == "bullish" else -0.1),
                             100.0 if i <= 84 else 100.0 + (i - 85) * (0.1 if direction == "bullish" else -0.1)) + 0.1,
                 "low": min(100.0 if i <= 84 else 100.0 + (i - 84) * (0.1 if direction == "bullish" else -0.1),
                            100.0 if i <= 84 else 100.0 + (i - 85) * (0.1 if direction == "bullish" else -0.1)) - 0.1,
                 "volume": 1000.0}
                for i in range(90)
            ],
        },
        "assets": assets or {},
    }


class Engine2SMCSelectionTests(unittest.TestCase):
    """Regression coverage for BTC SMC, directional fatigue and RSI signal gates."""
    def test_latest_btc_smc_breakout_is_the_only_direction_permission(self):
        for direction, color in (("bullish", "green"), ("bearish", "red")):
            gate = TrendIntelligenceEngine._btc_gate(context(direction))
            self.assertTrue(gate["active"])
            self.assertEqual(gate["direction"], direction)
            self.assertEqual(gate["timeframe"], "30m")
            self.assertEqual(gate["breakout_color"], color)

    def test_btc_smc_color_must_match_breakout_direction(self):
        data = context("bullish")
        data["btc"]["smc_30m_latest_breakout"]["color"] = "red"
        data["btc"]["smc_30m_latest_breakout"]["event"]["color"] = "red"
        gate = TrendIntelligenceEngine._btc_gate(data)
        self.assertFalse(gate["active"])
        self.assertIsNone(gate["direction"])
        self.assertIn("btc_30m_smc_breakout_unavailable", gate["rejection_reasons"])

    def test_btc_rsi_signal_line_is_a_directional_market_gate(self):
        for direction, pair, expected in (
            ("bullish", (60.0, 50.0), True),
            ("bullish", (49.0, 50.0), False),
            ("bearish", (40.0, 50.0), True),
            ("bearish", (51.0, 50.0), False),
        ):
            data = context(direction)
            with patch("nexus.engine2._rsi_signal_pair", return_value=pair):
                gate = TrendIntelligenceEngine._btc_gate(data)
            self.assertEqual(gate["active"], expected)
            self.assertEqual(gate["rsi_1h"]["allowed"], expected)
            self.assertEqual(gate["direction"], direction)
            if not expected:
                self.assertIn("btc_hourly_rsi_signal_misaligned_or_unknown", gate["rejection_reasons"])

    def test_rsi_misalignment_prevents_the_entire_twenty_coin_list(self):
        data = context("bullish", {"PF_BUY": asset("PF_BUY", 1.0, 0.5)})
        with patch("nexus.engine2._rsi_signal_pair", return_value=(45.0, 55.0)):
            result = TrendIntelligenceEngine().run(data)
        self.assertFalse(result["btc_gate"]["active"])
        self.assertEqual(result["selected_top_20"], [])
        self.assertEqual(result["eligible_count"], 0)

    def test_missing_btc_rsi_signal_data_closes_market_window(self):
        data = context()
        with patch("nexus.engine2._rsi_signal_pair", return_value=(None, None)):
            gate = TrendIntelligenceEngine._btc_gate(data)
        self.assertFalse(gate["active"])
        self.assertEqual(gate["rsi_1h"]["status"], "unknown")

    def test_missing_btc_smc_breakout_closes_permission(self):
        data = context()
        data["btc"]["smc_30m_latest_breakout"] = {"status": "no_valid_breakout"}
        gate = TrendIntelligenceEngine._btc_gate(data)
        self.assertFalse(gate["active"])
        self.assertIsNone(gate["direction"])

    def test_btc_hourly_fatigue_is_a_hard_engine2_permission_gate(self):
        data = context("bullish", {"PF_BUY": asset("PF_BUY", 1.0, 0.5)})
        with patch("nexus.engine2.evaluate_hourly_fatigue", return_value={
            "status": "blocked", "blocked": True, "score": 70,
        }):
            gate = TrendIntelligenceEngine._btc_gate(data)
            result = TrendIntelligenceEngine().run(data)
        self.assertFalse(gate["active"])
        self.assertEqual(gate["rejection_reasons"], ["btc_hourly_fatigue_blocked_or_unknown"])
        self.assertEqual(result["selected_top_20"], [])

    def test_missing_btc_hourly_fatigue_data_closes_engine2_permission(self):
        data = context()
        data["btc"]["discovery_1h_candles"] = []
        gate = TrendIntelligenceEngine._btc_gate(data)
        self.assertFalse(gate["active"])
        self.assertEqual(gate["hourly_fatigue_guard"]["status"], "unknown")

    def test_stale_btc_hourly_candles_close_market_window(self):
        data = context()
        stale = int(datetime.now(timezone.utc).timestamp() * 1000) - 5 * 3600000
        data["btc"]["discovery_1h_candles"] = [
            {**row, "time": stale - (89-i) * 3600000}
            for i, row in enumerate(data["btc"]["discovery_1h_candles"])
        ]
        gate = TrendIntelligenceEngine._btc_gate(data)
        self.assertFalse(gate["active"])
        self.assertFalse(gate["hourly_data_fresh"])
        self.assertEqual(gate["hourly_fatigue_guard"]["status"], "unknown")

    def test_stale_asset_hourly_candles_reject_asset_after_valid_smc(self):
        data = context("bullish", {"PF_STALE": asset("PF_STALE", 1.0, 0.5)})
        stale = int(datetime.now(timezone.utc).timestamp() * 1000) - 5 * 3600000
        data["assets"]["PF_STALE"]["discovery_1h_candles"] = [
            {**row, "time": stale - (89-i) * 3600000}
            for i, row in enumerate(data["assets"]["PF_STALE"]["discovery_1h_candles"])
        ]
        result = TrendIntelligenceEngine().run(data)
        self.assertEqual(result["selected_top_20"], [])
        self.assertFalse(result["all_asset_evaluations"][0]["asset_gate"]["hourly_data_fresh"])

    def test_only_same_direction_15m_smc_breakouts_enter_candidates(self):
        assets = {
            "PF_BUY": asset("PF_BUY", 1.0, 0.5, "bullish"),
            "PF_SELL": asset("PF_SELL", -1.0, -0.5, "bearish"),
            "PF_NOBOX": asset("PF_NOBOX", 50.0, 50.0, "bullish"),
        }
        assets["PF_NOBOX"]["smc_15m_breakout"] = {"status": "no_recent_breakout", "event": None}
        result = TrendIntelligenceEngine().run(context("bullish", assets))
        self.assertEqual([x["symbol"] for x in result["selected_top_20"]], ["PF_BUY"])
        self.assertEqual(result["eligible_count"], 1)

    def test_asset_smc_direction_and_color_must_match_btc_permission(self):
        wrong_direction = asset("PF_WRONG_DIRECTION", 1.0, 0.5, "bearish")
        wrong_color = asset("PF_WRONG_COLOR", 1.0, 0.5, "bullish")
        wrong_color["smc_15m_breakout"]["event"]["color"] = "red"
        data = context("bullish", {
            "PF_WRONG_DIRECTION": wrong_direction,
            "PF_WRONG_COLOR": wrong_color,
        })
        with patch("nexus.engine2._rsi_signal_pair", return_value=(60.0, 50.0)), \
             patch("nexus.engine2.evaluate_hourly_fatigue", return_value={
                 "status": "clear", "blocked": False, "score": 0,
             }):
            result = TrendIntelligenceEngine().run(data)
        self.assertEqual(result["selected_top_20"], [])
        self.assertTrue(all(not row["asset_gate"]["smc_15m"]
                            for row in result["all_asset_evaluations"]))

    def test_asset_requires_own_hourly_rsi_and_fatigue_after_15m_smc(self):
        data = context("bullish", {"PF_TEST": asset("PF_TEST", 1.0, 0.5)})
        # Keep the asset's SMC valid while independently failing each mandatory 1H gate.
        with patch("nexus.engine2._rsi_signal_pair", side_effect=[(60.0, 50.0), (45.0, 55.0)]):
            result = TrendIntelligenceEngine().run(data)
        self.assertEqual(result["selected_top_20"], [])
        rejected = result["all_asset_evaluations"][0]
        self.assertIn("asset_hourly_rsi_signal_misaligned_or_unknown", rejected["rejection_reasons"])
        self.assertFalse(rejected["asset_gate"]["passed"])

    def test_asset_hourly_fatigue_blocks_admission_even_when_smc_and_rsi_pass(self):
        data = context("bullish", {"PF_TEST": asset("PF_TEST", 1.0, 0.5)})
        with patch("nexus.engine2._rsi_signal_pair", side_effect=[(60.0, 50.0), (60.0, 50.0)]), \
             patch("nexus.engine2.evaluate_hourly_fatigue", side_effect=[
                 {"status": "clear", "blocked": False, "score": 0},
                 {"status": "blocked", "blocked": True, "score": 80},
             ]):
            result = TrendIntelligenceEngine().run(data)
        self.assertEqual(result["selected_top_20"], [])
        self.assertIn("asset_hourly_fatigue_blocked_or_unknown",
                      result["all_asset_evaluations"][0]["rejection_reasons"])

    def test_asset_rsi_and_fatigue_are_both_required_for_selection(self):
        data = context("bullish", {"PF_TEST": asset("PF_TEST", 1.0, 0.5)})
        with patch("nexus.engine2._rsi_signal_pair", side_effect=[(60.0, 50.0), (60.0, 50.0)]), \
             patch("nexus.engine2.evaluate_hourly_fatigue", return_value={
                 "status": "clear", "blocked": False, "score": 0,
             }):
            result = TrendIntelligenceEngine().run(data)
        self.assertEqual([x["symbol"] for x in result["selected_top_20"]], ["PF_TEST"])
        self.assertTrue(result["selected_top_20"][0]["asset_gate"]["passed"])

    def test_selected_candidates_preserve_all_six_timeframe_technical_ratings(self):
        ratings = {
            "ratings": {
                "5m": "BULLISH", "15m": "BEARISH", "30m": "NEUTRAL",
                "1h": "BULLISH", "4h": "BEARISH", "1d": "BULLISH",
            },
            "status": "ok", "source": "TradingView Recommend.All",
        }
        candidate = asset("PF_RATED", 2.0, 1.0, "bullish")
        candidate["technical_rating"] = ratings
        result = TrendIntelligenceEngine().run(context("bullish", {"PF_RATED": candidate}))
        selected = result["selected_top_20"][0]
        self.assertEqual(selected["technical_rating"], ratings)

        from main import format_asset_summary
        line = format_asset_summary(selected)
        self.assertIn("Technical Rating ALL [5m,15m,30m,1h,4h,1d]: 🟢🔴🟡🟢🔴🟢", line)

    def test_daily_top_ten_then_six_hour_top_ten_are_selected(self):
        assets = {}
        for i in range(25):
            symbol = f"PF_A{i:02d}"
            assets[symbol] = asset(symbol, float(i + 1), float(25 - i), "bullish", event_time=i + 10)
        result = TrendIntelligenceEngine().run(context("bullish", assets))
        selected = result["selected_top_20"]
        self.assertEqual(len(selected), 20)
        self.assertEqual([x["symbol"] for x in selected[:10]], [f"PF_A{i:02d}" for i in range(24, 14, -1)])
        self.assertEqual([x["symbol"] for x in selected[10:]], [f"PF_A{i:02d}" for i in range(10)])
        self.assertEqual(result["selection_diagnostics"]["daily_priority_count"], 10)
        self.assertEqual(result["selection_diagnostics"]["six_hour_priority_count"], 10)
        self.assertTrue(all(x["daily_mover_top10_aligned"] for x in selected[:10]))
        self.assertTrue(all(not x["six_hour_mover_top10_aligned"] for x in selected[:10]))
        self.assertTrue(all(x["six_hour_mover_top10_aligned"] for x in selected[10:]))
        self.assertTrue(all(not x["daily_mover_top10_aligned"] for x in selected[10:]))
        from main import format_asset_summary
        self.assertIn("🟢🟡 PF_A24", format_asset_summary(selected[0]))
        self.assertIn("🟢🟣 PF_A00", format_asset_summary(selected[10]))

    def test_coin_can_show_both_daily_gold_and_six_hour_purple_markers(self):
        assets = {}
        for i in range(12):
            symbol = f"PF_B{i:02d}"
            assets[symbol] = asset(symbol, float(i + 1), float(i + 1), "bullish", event_time=i + 100)
        result = TrendIntelligenceEngine().run(context("bullish", assets))
        selected = result["selected_top_20"]
        marked = [x for x in selected if x["daily_mover_top10_aligned"] and x["six_hour_mover_top10_aligned"]]
        self.assertEqual(len(marked), 10)
        from main import format_asset_summary
        line = format_asset_summary(marked[-1])
        self.assertIn("🟢🟡🟣 ", line)

    def test_daily_and_six_hour_movement_are_ranking_only_not_admission_filters(self):
        result = TrendIntelligenceEngine().run(context("bullish", {
            "PF_COUNTER": asset("PF_COUNTER", -4.0, -2.0, "bullish")
        }))
        self.assertEqual([x["symbol"] for x in result["selected_top_20"]], ["PF_COUNTER"])
        self.assertTrue(result["selected_top_20"][0]["eligible"])

    def test_counter_daily_but_aligned_six_hour_breakout_uses_second_priority(self):
        result = TrendIntelligenceEngine().run(context("bearish", {
            "PF_6H": asset("PF_6H", 2.0, -6.0, "bearish")
        }))
        selected = result["selected_top_20"][0]
        self.assertEqual(selected["symbol"], "PF_6H")
        self.assertEqual(selected["selection_priority"], "six_hour_top10")

    def test_asset_smc_breakout_outside_latest_three_candles_is_not_admitted(self):
        assets = {"PF_OLD": asset("PF_OLD", 9.0, 3.0, "bullish")}
        assets["PF_OLD"]["smc_15m_breakout"] = {
            "status": "no_recent_breakout", "event": None, "lookback_closed_candles": 3,
        }
        result = TrendIntelligenceEngine().run(context("bullish", assets))
        self.assertEqual(result["selected_top_20"], [])


if __name__ == "__main__":
    unittest.main()
