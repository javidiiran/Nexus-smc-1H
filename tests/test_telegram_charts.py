import unittest

from PIL import Image
from io import BytesIO
from unittest.mock import patch

from nexus.telegram_charts import (
    render_asset_chart, _impulse_pair, _rsi_pair, _wavetrend_pair,
    _chart_candle_windows, _tradingview_chart_png, _fallback_tradingview_chart_png,
    _draw_smc_breakout_boxes, _draw_wavetrend_two_lines,
    LEVEL_BOX_CANDLES, SMC_BOX_CANDLES, SMC_15M_BOX_CANDLES, TRADINGVIEW_VISIBLE_CANDLES, GREEN, RED,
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
    def test_box_horizontal_lengths_are_fixed_in_visible_candles(self):
        self.assertEqual(LEVEL_BOX_CANDLES, 15)
        self.assertEqual(SMC_BOX_CANDLES, 10)
        self.assertEqual(SMC_15M_BOX_CANDLES, 7)

    def test_chart_separates_120_visible_1h_candles_from_calculation_windows(self):
        h1, m30, m15 = _chart_candle_windows(
            candles(480), candles(480, 98.0, 1800), candles(120, 99.0, 900),
        )
        self.assertEqual(len(h1), 120)
        self.assertEqual(len(m30), 240)
        self.assertEqual(len(m15), 50)

    def test_renders_nexus_1h_style_combined_png(self):
        with patch("nexus.telegram_charts._tradingview_chart_png", side_effect=fake_tradingview_chart_png):
            image_bytes = render_asset_chart(
                "PF_TESTUSD", candles(60), candles(40, 98.0, 1800),
                candles(40, 99.0, 900),
                level_range={"low": 99.0, "high": 101.0, "direction": "BUY"},
                btc_candles_1h=candles(120, 65000.0),
                btc_candles_30m=candles(480, 64000.0, 1800),
            )
        self.assertTrue(image_bytes.startswith(b"\x89PNG\r\n\x1a\n"))
        image = Image.open(BytesIO(image_bytes))
        self.assertEqual(image.size, (1200, 1860))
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
        with patch("nexus.telegram_charts._tradingview_chart_png", side_effect=fake_tradingview_chart_png) as tradingview:
            image_bytes = render_asset_chart(
                "PF_XBTUSD", candles(60, 65000.0),
                candles(480, 65000.0, 1800), candles(40, 65000.0, 900),
            )
        self.assertEqual(tradingview.call_count, 1)
        self.assertEqual(tradingview.call_args.args[1], "PF_XBTUSD")
        self.assertEqual(len(tradingview.call_args.args[0]), 20)
        image = Image.open(BytesIO(image_bytes))
        self.assertEqual(image.size, (1200, 1860))

    def test_trend_view_charts_show_wt_x_two_lines_for_last_20_candles(self):
        with patch("nexus.telegram_charts._tradingview_chart_png", side_effect=fake_tradingview_chart_png) as trend_view, \
             patch("nexus.telegram_charts._wavetrend_pair", wraps=_wavetrend_pair) as wavetrend:
            render_asset_chart(
                "PF_TESTUSD", candles(480), candles(480, 98.0, 1800),
                candles(120, 99.0, 900), btc_candles_1h=candles(480, 65000.0),
                btc_candles_30m=candles(480, 64000.0, 1800),
            )
        self.assertEqual([len(call.args[0]) for call in trend_view.call_args_list], [20, 20])
        self.assertEqual([call.args[1] for call in trend_view.call_args_list], ["PF_XBTUSD", "PF_TESTUSD"])
        self.assertEqual([call.kwargs["height"] for call in trend_view.call_args_list], [112, 112])
        # The two final WT_X panels calculate from full history, not just the visible 20 bars.
        self.assertEqual([len(call.args[0]) for call in wavetrend.call_args_list[-2:]], [480, 480])

    def test_non_btc_charts_use_their_own_15m_and_30m_smc_breakouts(self):
        with patch("nexus.telegram_charts._recent_smc_breakouts", return_value=[]) as smc, \
             patch("nexus.telegram_charts._tradingview_chart_png", side_effect=fake_tradingview_chart_png):
            render_asset_chart(
                "PF_TESTUSD", candles(480), candles(480, 98.0, 1800),
                candles(120, 99.0, 900),
                btc_candles_1h=candles(480, 65000.0),
                btc_candles_30m=candles(480, 64000.0, 1800),
            )
        self.assertEqual(len(smc.call_args_list), 2)
        self.assertEqual(len(smc.call_args_list[0].args[0]), 240)
        self.assertGreater(smc.call_args_list[0].args[0][-1]["close"], 98.0)
        self.assertEqual(smc.call_args_list[0].kwargs["timeframe_seconds"], 1800)
        self.assertEqual(len(smc.call_args_list[1].args[0]), 120)
        self.assertGreater(smc.call_args_list[1].args[0][-1]["close"], 99.0)
        self.assertEqual(smc.call_args_list[1].kwargs["timeframe_seconds"], 900)

    def test_all_five_smc_boxes_are_drawn_even_when_outside_price_scale(self):
        image = Image.new("RGB", (1200, 1860), (13, 19, 30))
        y0, y1, pmin, pmax = 100, 500, 90.0, 110.0
        events = [
            {"low": 95.0, "high": 100.0, "direction": "BUY", "creation_time": 1, "candle_time": 2},
            {"low": 112.0, "high": 118.0, "direction": "SELL", "creation_time": 3, "candle_time": 4},
            {"low": 80.0, "high": 85.0, "direction": "BUY", "creation_time": 5, "candle_time": 6},
            {"low": 92.0, "high": 96.0, "direction": "SELL", "creation_time": 7, "candle_time": 8},
            {"low": 115.0, "high": 120.0, "direction": "BUY", "creation_time": 9, "candle_time": 10},
        ]
        image, drawn = _draw_smc_breakout_boxes(
            image, events, lambda stamp: 100 + stamp * 20,
            lambda price: int(y1 - (price - pmin) / (pmax - pmin) * (y1 - y0)),
            pmin, pmax, 62, 1160, y0, y1, 10.0,
        )
        self.assertEqual(drawn, 5)
        self.assertEqual(image.size, (1200, 1860))

    def test_wavetrend_final_panels_are_exactly_two_thick_green_red_lines(self):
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

    def test_tradingview_visible_window_is_compact(self):
        self.assertEqual(TRADINGVIEW_VISIBLE_CANDLES, 20)

    def test_tradingview_local_fallback_draws_nonblank_chart(self):
        png = _fallback_tradingview_chart_png(
            [{"time": row["time"], "open": row["open"], "high": row["high"], "low": row["low"], "close": row["close"]} for row in candles(48)],
            "PF_TESTUSD", 640, 180,
        )
        image = Image.open(BytesIO(png)).convert("RGB")
        self.assertEqual(image.size, (640, 180))
        self.assertGreater(len(set(image.getdata())), 8)

    def test_tradingview_lightweight_chart_renders_a_real_png(self):
        image_bytes = _tradingview_chart_png(
            candles(120, 65000.0), "PF_XBTUSD", width=640, height=180,
        )
        self.assertTrue(image_bytes.startswith(b"\x89PNG\r\n\x1a\n"))
        image = Image.open(BytesIO(image_bytes))
        self.assertEqual(image.size, (640, 180))
        self.assertEqual(image.format, "PNG")
        self.assertEqual(image.mode, "RGB")

    def test_tradingview_renderer_rejects_fewer_than_20_closed_candles(self):
        with self.assertRaises(ValueError):
            _tradingview_chart_png(candles(19), "PF_TESTUSD")

    def test_rejects_insufficient_candle_history(self):
        with self.assertRaises(ValueError):
            render_asset_chart("PF_TESTUSD", candles(10), candles(10), candles(10))


if __name__ == "__main__":
    unittest.main()
