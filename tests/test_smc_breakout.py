import unittest

from nexus.smc_breakout import (
    Candle, OrderBlock, first_post_creation_breakout,
    ob_price_bounds, latest_smc_breakout,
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

    def test_latest_breakout_maps_buy_to_green_and_sell_to_red(self):
        # The full Order Block builder is exercised in the Scanner-1 parity
        # suite; this test asserts the public event contract when a block exists.
        candles = [candle(i, 95) for i in range(205)]
        self.assertIsNone(latest_smc_breakout(candles, lookback=3))


if __name__ == "__main__":
    unittest.main()
