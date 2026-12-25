import unittest
from datetime import datetime, timedelta, timezone
from unittest.mock import patch

from nexus.independent_runner import _calculate_signal_setup_levels, _update_signal_archive_first_touch


class FakeClient:
    def __init__(self, candles):
        self.candles = candles
        self.calls = []

    def get_candles(self, symbol, resolution, lookback_hours):
        self.calls.append((symbol, resolution, lookback_hours))
        if resolution == "1h":
            return self.candles["1h"]
        return self.candles["1m"]


class SignalSetupTests(unittest.TestCase):
    def test_six_hour_buy_stop_and_24h_logreg_target_and_leverage(self):
        issued = datetime(2026, 1, 1, 12, 0, tzinfo=timezone.utc)
        hourly = []
        for i in range(6):
            start = issued - timedelta(hours=6-i)
            hourly.append({
                "time": int(start.timestamp()), "high": 105 + i,
                "low": 98 - i * 0.1, "close": 102,
            })
        client = FakeClient({"1h": hourly})
        result = _calculate_signal_setup_levels(
            "PF_TESTUSD", "bullish", 110.0, issued,
            {"previous_midline": 100.0, "current_midline": 101.0, "slope_pct": 1.0},
            client,
        )
        self.assertEqual(result["setup_stop_loss_6h"], 97.5)
        self.assertAlmostEqual(result["setup_stop_distance_pct"], (12.5 / 110) * 100)
        self.assertAlmostEqual(
            result["setup_recommended_leverage"],
            30.0 / result["setup_stop_distance_pct"],
        )
        self.assertGreater(result["setup_take_profit_24h"], 101.0)

    def test_first_touch_tp_is_persisted_from_closed_minute_candle(self):
        now = datetime(2026, 1, 1, 12, 3, tzinfo=timezone.utc)
        signal = now - timedelta(minutes=3)
        candles = [
            {"time": int((now - timedelta(minutes=2)).timestamp()), "high": 112, "low": 105},
            {"time": int((now - timedelta(minutes=1)).timestamp()), "high": 111, "low": 106},
        ]
        event = {
            "symbol": "PF_TESTUSD", "direction": "bullish",
            "signal_at": signal.isoformat(), "setup_stop_loss_6h": 95.0,
            "setup_take_profit_24h": 110.0,
        }
        client = FakeClient({"1m": candles})
        with patch("nexus.independent_runner.utc_now", return_value=now), \
             patch("nexus.independent_runner.save_json") as save:
            changed = _update_signal_archive_first_touch(
                [event], client, "token", "owner/repo",
            )
        self.assertTrue(changed)
        self.assertEqual(event["setup_first_touch"], "tp")
        self.assertIsNotNone(event["setup_first_touch_at"])
        save.assert_called_once()


if __name__ == "__main__":
    unittest.main()
