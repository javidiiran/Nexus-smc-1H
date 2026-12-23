import unittest

from PIL import Image
from io import BytesIO

from nexus.telegram_charts import render_asset_chart, _impulse_pair, _rsi_pair, _wavetrend_pair, _chart_candle_windows


def candles(count, base=100.0, step=3600):
    rows = []
    for i in range(count):
        close = base + i * 0.35 + (i % 5 - 2) * 0.12
        rows.append({
            "time": i * step, "open": close - 0.18, "high": close + 0.55,
            "low": close - 0.62, "close": close, "volume": 1000 + i,
        })
    return rows


class TelegramChartTests(unittest.TestCase):
    def test_chart_uses_doubled_1h_30m_and_15m_candle_windows(self):
        h1, m30, m15 = _chart_candle_windows(
            candles(480), candles(480, 98.0, 1800), candles(120, 99.0, 900),
        )
        self.assertEqual(len(h1), 300)
        self.assertEqual(len(m30), 240)
        self.assertEqual(len(m15), 50)

    def test_renders_nexus_1h_style_combined_png(self):
        image_bytes = render_asset_chart(
            "PF_TESTUSD", candles(60), candles(40, 98.0, 1800),
            candles(40, 99.0, 900),
            level_range={"low": 99.0, "high": 101.0, "direction": "BUY"},
            btc_candles_1h=candles(120, 65000.0),
        )
        self.assertTrue(image_bytes.startswith(b"\x89PNG\r\n\x1a\n"))
        image = Image.open(BytesIO(image_bytes))
        self.assertEqual(image.size, (1200, 1740))
        self.assertEqual(image.format, "PNG")

    def test_impulse_macd_and_rsi_each_produce_two_lines(self):
        sample = candles(60)
        impulse, impulse_signal = _impulse_pair(sample)
        rsi, rsi_signal = _rsi_pair(sample)
        self.assertEqual(len(impulse), 60)
        self.assertEqual(len(impulse_signal), 60)
        self.assertEqual(len(rsi), 60)
        self.assertEqual(len(rsi_signal), 60)
        wt1, wt2 = _wavetrend_pair(sample)
        self.assertEqual(len(wt1), 60)
        self.assertEqual(len(wt2), 60)

    def test_btc_chart_has_rsi_gate_panel_and_matches_asset_dimensions(self):
        image_bytes = render_asset_chart(
            "PF_XBTUSD", candles(60, 65000.0),
            candles(40, 65000.0, 1800), candles(40, 65000.0, 900),
        )
        image = Image.open(BytesIO(image_bytes))
        self.assertEqual(image.size, (1200, 1740))

    def test_rejects_insufficient_candle_history(self):
        with self.assertRaises(ValueError):
            render_asset_chart("PF_TESTUSD", candles(10), candles(10), candles(10))


if __name__ == "__main__":
    unittest.main()
