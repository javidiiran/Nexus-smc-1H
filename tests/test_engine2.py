import unittest
from datetime import datetime, timezone
from unittest.mock import patch

from nexus.engine2 import TrendIntelligenceEngine, _hourly_swing_zone


def hourly_candles(direction="bullish"):
    rows = []
    start_ms = int(datetime.now(timezone.utc).timestamp() * 1000) - 89 * 3600000
    for i in range(90):
        if direction == "bullish":
            low, high, close = 99.5, 100.5, 100.0
        else:
            low, high, close = 99.5, 100.5, 100.0
        rows.append({
            "time": start_ms + i * 3600000, "open": close,
            "close": close, "high": high, "low": low, "volume": 1000.0,
        })
    return rows


def asset(symbol, daily=1.0, six_hour=0.5, price=100.0):
    return {
        "symbol": symbol, "data_status": "ok",
        "daily_trend": {"return_24h_pct": daily},
        "timeframes": {"1h": {"momentum_pct": {"6bar": six_hour}}},
        "last_price": price,
        "discovery_1h_candles": hourly_candles(),
        # Deliberately no asset SMC breakout: it is no longer a selection condition.
    }


def context(direction="bullish", assets=None):
    candles = hourly_candles()
    return {
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "btc": {
            "smc_30m_latest_breakout": {
                "status": "ok", "timeframe": "30m", "direction": direction,
                "color": "green" if direction == "bullish" else "red",
                "event": {"direction": direction, "color": "green" if direction == "bullish" else "red",
                          "event_id": "btc-latest", "candle_time": candles[-1]["time"]},
            },
            "discovery_1h_candles": candles,
        },
        "assets": assets or {},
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


class Engine2LevelSelectionTests(unittest.TestCase):
    def _run(self, data, zone=None, rsi=(60.0, 50.0), fatigue=None):
        direction = data["btc"]["smc_30m_latest_breakout"]["direction"]
        fatigue = fatigue or {"status": "healthy", "blocked": False, "score": 0}
        with patch.object(TrendIntelligenceEngine, "_btc_gate",
                          return_value={"active": True, "direction": direction}), \
             patch("nexus.engine2._hourly_swing_zone",
                   return_value=zone or valid_zone(direction)), \
             patch("nexus.engine2._rsi_signal_pair", return_value=rsi), \
             patch("nexus.engine2.evaluate_hourly_fatigue", return_value=fatigue):
            return TrendIntelligenceEngine().run(data)

    def test_asset_is_selected_without_any_15m_smc_breakout(self):
        result = self._run(context("bullish", {"PF_BUY": asset("PF_BUY")}))
        self.assertEqual([x["symbol"] for x in result["selected_top_20"]], ["PF_BUY"])
        self.assertTrue(result["selected_top_20"][0]["asset_gate"]["passed"])
        self.assertEqual(result["selected_top_20"][0]["swing_setup"]["timeframe"], "1h")

    def test_asset_must_be_inside_bullish_support_box(self):
        zone = valid_zone("bullish")
        zone["qualified"] = False
        zone["reason"] = "price_below_bullish_support"
        result = self._run(context("bullish", {"PF_OUT": asset("PF_OUT")}), zone=zone)
        self.assertEqual(result["selected_top_20"], [])
        self.assertIn("price_below_bullish_support",
                      result["all_asset_evaluations"][0]["rejection_reasons"])

    def test_sell_selection_uses_resistance_box_not_support_box(self):
        result = self._run(context("bearish", {"PF_SELL": asset("PF_SELL")}),
                           zone=valid_zone("bearish"), rsi=(40.0, 50.0))
        self.assertEqual([x["symbol"] for x in result["selected_top_20"]], ["PF_SELL"])
        self.assertEqual(result["selected_top_20"][0]["swing_setup"]["location"], "1h_resistance")

    def test_asset_rsi_signal_alignment_remains_mandatory(self):
        result = self._run(context("bullish", {"PF_RSI": asset("PF_RSI")}), rsi=(45.0, 55.0))
        self.assertEqual(result["selected_top_20"], [])
        self.assertIn("asset_hourly_rsi_signal_misaligned_or_unknown",
                      result["all_asset_evaluations"][0]["rejection_reasons"])

    def test_asset_hourly_fatigue_remains_mandatory(self):
        result = self._run(context("bullish", {"PF_TIRED": asset("PF_TIRED")}),
                           fatigue={"status": "blocked", "blocked": True, "score": 90})
        self.assertEqual(result["selected_top_20"], [])
        self.assertIn("asset_hourly_fatigue_blocked_or_unknown",
                      result["all_asset_evaluations"][0]["rejection_reasons"])

    def test_twenty_candidates_follow_nexus_1h_daily_return_priority(self):
        assets = {
            f"PF_A{i:02d}": asset(f"PF_A{i:02d}", float(i + 1), float(25 - i))
            for i in range(25)
        }
        result = self._run(context("bullish", assets))
        selected = result["selected_top_20"]
        self.assertEqual(len(selected), 20)
        self.assertEqual([x["symbol"] for x in selected],
                         [f"PF_A{i:02d}" for i in range(24, 4, -1)])
        self.assertTrue(all(
            x["selection_priority"] == "aligned_daily_return_then_overall_score"
            for x in selected
        ))

    def test_tie_break_uses_nexus_1h_composite_quality_score(self):
        strong = asset("PF_STRONG", daily=1.0)
        strong["daily_trend"].update({
            "adx14": 40.0, "efficiency_ratio_14d": 1.0,
            "plus_di14": 30.0, "minus_di14": 10.0,
        })
        weak = asset("PF_WEAK", daily=1.0)
        weak["daily_trend"].update({
            "adx14": 10.0, "efficiency_ratio_14d": 0.2,
            "plus_di14": 10.0, "minus_di14": 30.0,
        })
        result = self._run(context("bullish", {
            "PF_WEAK": weak, "PF_STRONG": strong,
        }))
        selected = result["selected_top_20"]
        self.assertEqual([x["symbol"] for x in selected], ["PF_STRONG", "PF_WEAK"])
        self.assertGreater(
            selected[0]["components"]["daily_adx_er"],
            selected[1]["components"]["daily_adx_er"],
        )
        self.assertEqual(
            selected[0]["selection_priority"],
            "aligned_daily_return_then_overall_score",
        )

    def test_real_support_zone_helper_returns_box_only_for_in_zone_price(self):
        candles = hourly_candles("bullish")
        row_asset = {"last_price": 99.7, "discovery_1h_candles": candles}
        zone = _hourly_swing_zone(row_asset, "bullish")
        self.assertTrue(zone["qualified"])
        self.assertLessEqual(zone["zone_low"], 99.7)
        self.assertGreaterEqual(zone["zone_high"], 99.7)
        row_asset["last_price"] = 110.0
        outside = _hourly_swing_zone(row_asset, "bullish")
        self.assertFalse(outside["qualified"])

    def test_btc_three_condition_gate_is_unchanged(self):
        data = context("bullish")
        with patch("nexus.engine2._rsi_signal_pair", return_value=(60.0, 50.0)), \
             patch("nexus.engine2.evaluate_hourly_fatigue",
                   return_value={"status": "healthy", "blocked": False}):
            gate = TrendIntelligenceEngine._btc_gate(data)
        self.assertTrue(gate["active"])
        self.assertEqual(gate["direction"], "bullish")
        data["btc"]["smc_30m_latest_breakout"]["color"] = "red"
        data["btc"]["smc_30m_latest_breakout"]["event"]["color"] = "red"
        with patch("nexus.engine2._rsi_signal_pair", return_value=(60.0, 50.0)), \
             patch("nexus.engine2.evaluate_hourly_fatigue",
                   return_value={"status": "healthy", "blocked": False}):
            closed = TrendIntelligenceEngine._btc_gate(data)
        self.assertFalse(closed["active"])

    def test_closed_btc_window_always_returns_empty_list(self):
        data = context("bullish", {"PF_BUY": asset("PF_BUY")})
        with patch.object(TrendIntelligenceEngine, "_btc_gate",
                          return_value={"active": False, "direction": "bullish"}):
            result = TrendIntelligenceEngine().run(data)
        self.assertEqual(result["selected_top_20"], [])
        self.assertEqual(result["eligible_count"], 0)


if __name__ == "__main__":
    unittest.main()
