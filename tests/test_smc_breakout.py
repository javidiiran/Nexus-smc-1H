import unittest
from unittest.mock import patch

from nexus.smc_breakout import (
    Candle, OrderBlock, first_post_creation_breakout,
    ob_price_bounds, latest_smc_breakout, scan_smc_symbol, recent_smc_box_touch_events,
    build_all_smc_boxes,
)


def candle(index, close):
    return Candle(
        time=index * 30 * 60 * 1000, open=close,
        high=close + 1.0, low=close - 1.0, close=close,
    )


class ScannerOneSMCPortTests(unittest.TestCase):
    def test_bullish_breakout_is_only_after_creation_candle(self):
        candles = [candle(0, 95), candle(1, 105), candle(2, 101)]
        block = OrderBlock(100, 90, 1, 0, 1)
        self.assertEqual(first_post_creation_breakout(block, candles), (2, "BUY"))

    def test_bearish_breakout_is_only_after_creation_candle(self):
        candles = [candle(0, 105), candle(1, 85), candle(2, 89)]
        block = OrderBlock(110, 90, -1, 0, 1)
        self.assertEqual(first_post_creation_breakout(block, candles), (2, "SELL"))

    def test_creation_candle_does_not_count_as_breakout(self):
        candles = [candle(0, 95), candle(1, 105)]
        block = OrderBlock(100, 90, 1, 0, 1)
        self.assertIsNone(first_post_creation_breakout(block, candles))

    def test_box_bounds_are_normalized_without_mutating_luxalgo_fields(self):
        block = OrderBlock(90, 100, 1, 0, 1)
        self.assertEqual(ob_price_bounds(block), (90, 100))
        self.assertEqual((block.bar_high, block.bar_low), (90, 100))

    def test_latest_breakout_maps_buy_to_bullish_green(self):
        candles = [candle(i, 95) for i in range(205)]
        block = OrderBlock(100, 90, 1, 0, 203)
        candles[204] = candle(204, 105)
        with patch("nexus.smc_breakout.build_all_smc_boxes", return_value=[("swing", block)]):
            event = latest_smc_breakout(candles, lookback=3)
        self.assertEqual(event["direction"], "bullish")
        self.assertEqual(event["direction_raw"], "BUY")
        self.assertEqual(event["color"], "green")

    def test_latest_breakout_maps_sell_to_bearish_red(self):
        candles = [candle(i, 105) for i in range(205)]
        block = OrderBlock(110, 100, -1, 0, 203)
        candles[204] = candle(204, 95)
        with patch("nexus.smc_breakout.build_all_smc_boxes", return_value=[("swing", block)]):
            event = latest_smc_breakout(candles, lookback=3)
        self.assertEqual(event["direction"], "bearish")
        self.assertEqual(event["direction_raw"], "SELL")
        self.assertEqual(event["color"], "red")

    def test_scanner1_coin_selector_prefers_nearest_breakout_boundary(self):
        candles = [candle(i, 95) for i in range(205)]
        candles[204] = candle(204, 103)
        farther = OrderBlock(100, 90, 1, 0, 203)
        nearer = OrderBlock(102, 92, 1, 1, 202)
        with patch("nexus.smc_breakout.build_all_smc_boxes",
                   return_value=[("internal", farther), ("swing", nearer)]):
            event = scan_smc_symbol(candles, lookback=3, required_direction="BUY")
        self.assertEqual(event["kind"], "swing")
        self.assertEqual(event["distance"], 1.0)

    def test_recent_box_touch_events_are_collected_for_both_smc_box_families(self):
        candles = [candle(i, 100) for i in range(205)]

        def fake_build(candles, length, kind, touch_events=None, touch_from_index=0,
                       history_blocks=None):
            if touch_events is not None:
                touch_events.append({
                    "box_direction": "bearish", "kind": kind,
                    "candle_time": candles[-1].time,
                })
            return []

        with patch("nexus.smc_breakout.build_order_blocks", side_effect=fake_build):
            events = recent_smc_box_touch_events(candles, lookback_bars=4)
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0]["box_direction"], "bearish")

    def test_build_all_smc_boxes_collects_created_history_even_when_not_active(self):
        candles = [candle(i, 100) for i in range(205)]
        history = []

        def fake_build(rows, length, kind, touch_events=None, touch_from_index=0,
                       history_blocks=None):
            if history_blocks is not None:
                history_blocks.append((kind, OrderBlock(101, 99, 1, 0, 10)))
            return []

        with patch("nexus.smc_breakout.build_order_blocks", side_effect=fake_build):
            active = build_all_smc_boxes(candles, history_blocks=history)
        self.assertEqual(active, [])
        self.assertEqual([kind for kind, _ in history], ["internal", "swing"])

    def test_scanner1_coin_selector_rejects_breakout_older_than_three_closed_candles(self):
        candles = [candle(i, 95) for i in range(205)]
        candles[201] = candle(201, 105)
        old_box = OrderBlock(100, 90, 1, 0, 200)
        with patch("nexus.smc_breakout.build_all_smc_boxes", return_value=[("swing", old_box)]):
            self.assertIsNone(scan_smc_symbol(candles, lookback=3, required_direction="BUY"))


if __name__ == "__main__":
    unittest.main()
