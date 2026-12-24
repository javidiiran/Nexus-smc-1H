import unittest

from PIL import Image
from io import BytesIO
from unittest.mock import patch

from nexus.telegram_charts import (
    render_asset_chart, _impulse_pair, _rsi_pair, _wavetrend_pair,
    _chart_candle_windows, _tradingview_chart_png, _fallback_tradingview_chart_png,
    _draw_wavetrend_two_lines, TRADINGVIEW_VISIBLE_CANDLES, GREEN, RED,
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


def fake_tradingview_chart_png(candles_for_chart, symbol, width=1110, height=187):
    output = BytesIO()
    Image.new("RGB", (width, height), (20, 29, 43)).save(output, format="PNG")
    return output.getvalue()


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

    def test_asset_image_contains_only_btc_and_asset_trend_views(self):
        with patch("nexus.telegram_charts._tradingview_chart_png",
                   side_effect=fake_tradingview_chart_png) as trend_view, \
             patch("nexus.telegram_charts._recent_smc_breakouts",
                   side_effect=AssertionError("SMC chart must not be drawn")), \
             patch("nexus.telegram_charts._latest_calculated_level_range",
                   side_effect=AssertionError("support/resistance chart must not be drawn")):
            image_bytes = render_asset_chart(
                "PF_TESTUSD", candles(480), candles(480, 98.0, 1800),
                candles(120, 99.0, 900),
                level_range={"low": 99.0, "high": 101.0, "direction": "BUY"},
                btc_candles_1h=candles(480, 65000.0),
                btc_candles_30m=candles(480, 64000.0, 1800),
            )
        self.assertEqual(trend_view.call_count, 2)
        self.assertEqual([call.args[1] for call in trend_view.call_args_list],
                         ["PF_XBTUSD", "PF_TESTUSD"])
        self.assertEqual([len(call.args[0]) for call in trend_view.call_args_list], [20, 20])
        self.assertEqual([call.kwargs["height"] for call in trend_view.call_args_list], [205, 205])
        image = Image.open(BytesIO(image_bytes))
        self.assertEqual(image.size, (1200, 900))
        self.assertEqual(image.format, "PNG")

    def test_btc_image_contains_only_its_own_trend_view(self):
        with patch("nexus.telegram_charts._tradingview_chart_png",
                   side_effect=fake_tradingview_chart_png) as trend_view:
            image_bytes = render_asset_chart(
                "PF_XBTUSD", candles(480, 65000.0),
                candles(480, 65000.0, 1800), candles(120, 65000.0, 900),
            )
        self.assertEqual(trend_view.call_count, 1)
        self.assertEqual(trend_view.call_args.args[1], "PF_XBTUSD")
        self.assertEqual(len(trend_view.call_args.args[0]), 20)
        image = Image.open(BytesIO(image_bytes))
        self.assertEqual(image.size, (1200, 480))

    def test_both_trend_view_wavetrend_panels_calculate_full_history_and_plot_last_20(self):
        with patch("nexus.telegram_charts._tradingview_chart_png",
                   side_effect=fake_tradingview_chart_png), \
             patch("nexus.telegram_charts._wavetrend_pair",
                   wraps=_wavetrend_pair) as wavetrend:
            render_asset_chart(
                "PF_TESTUSD", candles(480), [], [],
                btc_candles_1h=candles(480, 65000.0),
            )
        self.assertEqual([len(call.args[0]) for call in wavetrend.call_args_list], [480, 480])

    def test_trend_view_visible_window_is_exactly_20_closed_candles(self):
        self.assertEqual(TRADINGVIEW_VISIBLE_CANDLES, 20)

    def test_wavetrend_panel_is_exactly_two_thick_green_red_lines(self):
        class DrawSpy:
            def __init__(self):
                self.calls = []
            def line(self, points, **kwargs):
                self.calls.append((points, kwargs))
        spy = DrawSpy()
        _draw_wavetrend_two_lines(
            spy, [float(i) for i in range(20)], [float(20 - i) for i in range(20)],
            0, 100, 0, 100, -5.0, 25.0,
        )
        self.assertEqual(len(spy.calls), 2)
        self.assertEqual([call[1]["fill"] for call in spy.calls], [GREEN, RED])
        self.assertEqual([call[1]["width"] for call in spy.calls], [5, 5])
        self.assertEqual([len(call[0]) for call in spy.calls], [20, 20])

    def test_tradingview_local_fallback_draws_nonblank_chart(self):
        png = _fallback_tradingview_chart_png(
            [{"time": row["time"], "open": row["open"], "high": row["high"],
              "low": row["low"], "close": row["close"]} for row in candles(48)],
            "PF_TESTUSD", 640, 180,
        )
        image = Image.open(BytesIO(png)).convert("RGB")
        self.assertEqual(image.size, (640, 180))
        self.assertGreater(len(set(image.getdata())), 8)

    def test_tradingview_renderer_rejects_fewer_than_20_closed_candles(self):
        with self.assertRaises(ValueError):
            _tradingview_chart_png(candles(19), "PF_TESTUSD")

    def test_rejects_insufficient_asset_or_btc_history(self):
        with self.assertRaises(ValueError):
            render_asset_chart("PF_TESTUSD", candles(10), [], [],
                               btc_candles_1h=candles(30))
        with self.assertRaises(ValueError):
            render_asset_chart("PF_TESTUSD", candles(30), [], [],
                               btc_candles_1h=candles(19))


if __name__ == "__main__":
    unittest.main()
