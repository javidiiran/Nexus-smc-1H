import unittest

from PIL import Image
from io import BytesIO
from unittest.mock import patch

from nexus.telegram_charts import (
    render_asset_chart, _impulse_pair, _rsi_pair, _macd_histogram,
    _macd_histogram_color, GREEN, RED, LIGHT_GREEN, LIGHT_RED,
)
from nexus.smc_breakout import OrderBlock


def candles(count, base=100.0):
    rows = []
    for i in range(count):
        close = base + i * 0.35 + (i % 5 - 2) * 0.12
        rows.append({
            "time": i * 3600, "open": close - 0.18, "high": close + 0.55,
            "low": close - 0.62, "close": close, "volume": 1000 + i,
        })
    return rows


class TelegramChartTests(unittest.TestCase):
    def test_renders_one_combined_png_with_all_requested_timeframes(self):
        image_bytes = render_asset_chart(
            "PF_TESTUSD", candles(60), candles(80, 98.0),
            candles(80, 99.0), candles(80, 97.0),
        )
        self.assertTrue(image_bytes.startswith(b"\x89PNG\r\n\x1a\n"))
        image = Image.open(BytesIO(image_bytes))
        self.assertEqual(image.size, (1200, 1660))
        self.assertEqual(image.format, "PNG")

    def test_impulse_macd_and_rsi_each_produce_two_lines(self):
        sample = candles(60)
        impulse, impulse_signal = _impulse_pair(sample)
        rsi, rsi_signal = _rsi_pair(sample)
        self.assertEqual(len(impulse), 60)
        self.assertEqual(len(impulse_signal), 60)
        self.assertEqual(len(rsi), 60)
        self.assertEqual(len(rsi_signal), 60)

    @patch("nexus.telegram_charts.build_all_smc_boxes")
    def test_renders_five_latest_15m_smc_boxes_from_full_history(self, detector):
        detector.return_value = [
            ("internal" if i % 2 else "swing", OrderBlock(
                bar_high=96.0 + i, bar_low=95.0 + i,
                bias=1 if i % 2 else -1, source_index=10 + i, created_index=20 + i,
            ))
            for i in range(5, 0, -1)
        ]
        image_bytes = render_asset_chart(
            "PF_TESTUSD", candles(60), candles(320, 98.0),
            candles(80, 99.0), candles(80, 97.0),
        )
        self.assertTrue(image_bytes.startswith(b"\x89PNG\r\n\x1a\n"))
        detector.assert_called_once()
        args, kwargs = detector.call_args
        self.assertEqual(len(args[0]), 320)
        self.assertEqual(kwargs, {"history_blocks": []})
        image = Image.open(BytesIO(image_bytes))
        self.assertEqual(image.size, (1200, 1660))

    def test_macd_histogram_uses_closed_candles_and_returns_expected_length(self):
        values = _macd_histogram(candles(80))
        self.assertEqual(len(values), 80)

    def test_macd_histogram_uses_engine3_four_color_semantics(self):
        self.assertEqual(_macd_histogram_color(2.0, 1.0), GREEN)
        self.assertEqual(_macd_histogram_color(1.0, 2.0), LIGHT_GREEN)
        self.assertEqual(_macd_histogram_color(-2.0, -1.0), RED)
        self.assertEqual(_macd_histogram_color(-1.0, -2.0), LIGHT_RED)

    def test_rejects_insufficient_candle_history_instead_of_fabricating_chart(self):
        with self.assertRaises(ValueError):
            render_asset_chart("PF_TESTUSD", candles(10), candles(10), candles(10), candles(10))


if __name__ == "__main__":
    unittest.main()
