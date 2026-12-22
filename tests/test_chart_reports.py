import unittest

from nexus.chart_reports import find_15m_order_blocks


def candle(ts, open_price=100.0, high=101.0, low=99.0, close=100.0):
    return {"time": ts, "open": open_price, "high": high,
            "low": low, "close": close, "volume": 1000.0}


class FifteenMinuteOrderBlockTests(unittest.TestCase):
    def test_finds_latest_bullish_order_block_before_confirmed_displacement(self):
        candles = [candle(i) for i in range(20)]
        candles[14] = candle(14, open_price=100, high=101, low=98, close=99)
        candles[15] = candle(15, open_price=100, high=103, low=99.5, close=102)
        result = find_15m_order_blocks(candles)
        self.assertTrue(result)
        self.assertEqual(result[0]["side"], "bullish")
        self.assertEqual(result[0]["low"], 98.0)
        self.assertEqual(result[0]["high"], 100.0)
        self.assertEqual(result[0]["displacement_time"], 15)

    def test_finds_latest_bearish_order_block_before_confirmed_displacement(self):
        candles = [candle(i) for i in range(20)]
        candles[14] = candle(14, open_price=100, high=102, low=99, close=101)
        candles[15] = candle(15, open_price=100, high=100.5, low=97, close=98)
        result = find_15m_order_blocks(candles)
        self.assertTrue(result)
        self.assertEqual(result[0]["side"], "bearish")
        self.assertEqual(result[0]["low"], 100.0)
        self.assertEqual(result[0]["high"], 102.0)
        self.assertEqual(result[0]["displacement_time"], 15)

    def test_returns_empty_when_history_is_too_short_or_no_displacement_exists(self):
        self.assertEqual(find_15m_order_blocks([candle(i) for i in range(15)]), [])
        self.assertEqual(find_15m_order_blocks([candle(i) for i in range(20)]), [])

    def test_ignores_malformed_and_non_finite_candles(self):
        candles = [candle(i) for i in range(20)]
        candles[14] = candle(14, open_price=100, high=101, low=98, close=99)
        candles[15] = candle(15, open_price=100, high=103, low=99.5, close=102)
        candles[3] = {"time": 3, "high": float("nan"), "low": 99}
        result = find_15m_order_blocks(candles)
        self.assertTrue(result)
        self.assertEqual(result[0]["side"], "bullish")


if __name__ == "__main__":
    unittest.main()
