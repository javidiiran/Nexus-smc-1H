import unittest

from PIL import Image
from io import BytesIO

from nexus.telegram_charts import render_asset_chart, _impulse_pair, _rsi_pair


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
            "PF_TESTUSD", candles(60), candles(60, 99.0), candles(80, 98.0)
        )
        self.assertTrue(image_bytes.startswith(b"\x89PNG\r\n\x1a\n"))
        image = Image.open(BytesIO(image_bytes))
        self.assertEqual(image.size, (1200, 1540))
        self.assertEqual(image.format, "PNG")

    def test_impulse_macd_and_rsi_each_produce_two_lines(self):
        sample = candles(60)
        impulse, impulse_signal = _impulse_pair(sample)
        rsi, rsi_signal = _rsi_pair(sample)
        self.assertEqual(len(impulse), 60)
        self.assertEqual(len(impulse_signal), 60)
        self.assertEqual(len(rsi), 60)
        self.assertEqual(len(rsi_signal), 60)

    def test_renders_allowed_level_range_without_changing_chart_dimensions(self):
        image_bytes = render_asset_chart(
            "PF_TESTUSD", candles(60), candles(60, 99.0), candles(80, 98.0),
            level_range={"low": 108.0, "high": 114.0, "direction": "bearish"},
        )
        image = Image.open(BytesIO(image_bytes))
        self.assertEqual(image.size, (1200, 1540))
        self.assertEqual(image.format, "PNG")

    def test_rejects_insufficient_candle_history_instead_of_fabricating_chart(self):
        with self.assertRaises(ValueError):
            render_asset_chart("PF_TESTUSD", candles(10), candles(10), candles(10))


if __name__ == "__main__":
    unittest.main()
