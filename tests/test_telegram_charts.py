import unittest
from io import BytesIO
from unittest.mock import patch

from PIL import Image

from nexus.telegram_charts import (
    render_asset_chart, _impulse_pair, _rsi_pair, _wavetrend_pair,
    _chart_candle_windows, _tradingview_chart_png,
)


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
    def test_analysis_helpers_remain_available(self):
        sample = candles(60)
        impulse, impulse_signal = _impulse_pair(sample)
        rsi, rsi_signal = _rsi_pair(sample)
        wt1, wt2 = _wavetrend_pair(sample)
        self.assertEqual((len(impulse), len(impulse_signal)), (60, 60))
        self.assertEqual((len(rsi), len(rsi_signal)), (60, 60))
        self.assertEqual((len(wt1), len(wt2)), (60, 60))

    def test_chart_candle_windows_helper_keeps_existing_independent_windows(self):
        h1, m30, m15 = _chart_candle_windows(
            candles(480), candles(480, 98.0, 1800), candles(120, 99.0, 900),
        )
        self.assertEqual((len(h1), len(m30), len(m15)), (120, 240, 50))

    def test_asset_image_uses_standard_layout_without_any_trend_view(self):
        with patch("nexus.telegram_charts._tradingview_chart_png",
                   side_effect=AssertionError("Trend View must not be rendered")), \
             patch("nexus.telegram_charts._recent_smc_breakouts", return_value=[]), \
             patch("nexus.telegram_charts._latest_calculated_level_range", return_value=None):
            image_bytes = render_asset_chart(
                "PF_TESTUSD", candles(480), candles(480, 98.0, 1800),
                candles(120, 99.0, 900),
            )
        image = Image.open(BytesIO(image_bytes))
        self.assertEqual(image.size, (1200, 1280))
        self.assertEqual(image.format, "PNG")
        self.assertGreater(len(set(image.convert("RGB").getdata())), 8)

    def test_btc_image_uses_same_standard_layout_without_trend_view(self):
        with patch("nexus.telegram_charts._tradingview_chart_png",
                   side_effect=AssertionError("Trend View must not be rendered")), \
             patch("nexus.telegram_charts._recent_smc_breakouts", return_value=[]), \
             patch("nexus.telegram_charts._latest_calculated_level_range", return_value=None):
            image_bytes = render_asset_chart(
                "PF_XBTUSD", candles(480, 65000.0),
                candles(480, 65000.0, 1800), candles(120, 65000.0, 900),
            )
        image = Image.open(BytesIO(image_bytes))
        self.assertEqual(image.size, (1200, 1280))
        self.assertEqual(image.format, "PNG")

    def test_standard_image_keeps_price_and_indicator_panels(self):
        with patch("nexus.telegram_charts._recent_smc_breakouts", return_value=[]), \
             patch("nexus.telegram_charts._latest_calculated_level_range", return_value=None):
            image_bytes = render_asset_chart(
                "PF_TESTUSD", candles(480), candles(480, 98.0, 1800),
                candles(120, 99.0, 900),
            )
        image = Image.open(BytesIO(image_bytes))
        self.assertEqual(image.size[0], 1200)
        self.assertEqual(image.size[1], 1280)

    def test_rejects_insufficient_candle_history(self):
        with self.assertRaises(ValueError):
            render_asset_chart("PF_TESTUSD", candles(10), candles(20, step=1800),
                               candles(20, step=900))


if __name__ == "__main__":
    unittest.main()
