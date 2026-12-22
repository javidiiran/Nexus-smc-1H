import unittest

from nexus.technical_ratings import (
    TV_INTERVAL_COLUMNS,
    classify_recommendation,
    tradingview_ticker_for_futures_symbol,
    _parse_rows,
)


class Scanner76TechnicalRatingTests(unittest.TestCase):
    def test_scanner_76_thresholds_are_preserved_exactly(self):
        self.assertEqual(classify_recommendation(0.10001), "BULLISH")
        self.assertEqual(classify_recommendation(-0.10001), "BEARISH")
        self.assertEqual(classify_recommendation(0.1), "NEUTRAL")
        self.assertEqual(classify_recommendation(-0.1), "NEUTRAL")
        self.assertEqual(classify_recommendation(0.0), "NEUTRAL")
        self.assertIsNone(classify_recommendation(None))

    def test_source_timeframes_match_scanner_76(self):
        self.assertEqual(tuple(TV_INTERVAL_COLUMNS), ("5m", "15m", "30m", "1h", "4h", "1d"))
        self.assertEqual(tuple(TV_INTERVAL_COLUMNS.values()), ("5", "15", "30", "60", "240", ""))

    def test_kraken_futures_contract_maps_to_source_style_spot_ticker(self):
        self.assertEqual(tradingview_ticker_for_futures_symbol("PF_XBTUSD"), "KRAKEN:XBTUSD")
        self.assertEqual(tradingview_ticker_for_futures_symbol("PF_ETHUSD"), "KRAKEN:ETHUSD")
        self.assertEqual(tradingview_ticker_for_futures_symbol("PI_SOLUSD"), "KRAKEN:SOLUSD")
        self.assertIsNone(tradingview_ticker_for_futures_symbol("UNKNOWN"))

    def test_tradingview_rows_are_mapped_back_to_futures_symbols(self):
        rows = [{"s": "KRAKEN:ETHUSD", "d": [0.2, 0.1, 0.15, -0.2, 0.0, 0.4]}]
        parsed = _parse_rows(rows, {"PF_ETHUSD": "KRAKEN:ETHUSD"})
        self.assertEqual(parsed["PF_ETHUSD"], [0.2, 0.1, 0.15, -0.2, 0.0, 0.4])

    def test_btc_macd_reporting_uses_six_timeframes_without_changing_rating_source(self):
        from unittest.mock import patch
        from nexus.technical_ratings import fetch_technical_macd, TV_MACD_COLUMNS

        values = []
        expected = {}
        for timeframe, (macd_value, signal_value) in zip(
            TV_INTERVAL_COLUMNS, [(2, 1), (-2, -1), (0, 0), (3, 2), (-3, -2), (1, 2)]
        ):
            values.extend([macd_value, signal_value])
            expected[timeframe] = (
                "BULLISH" if macd_value > signal_value
                else "BEARISH" if macd_value < signal_value else "NEUTRAL"
            )
        response = type("Response", (), {
            "raise_for_status": lambda self: None,
            "json": lambda self: {"data": [{"s": "KRAKEN:XBTUSD", "d": values}]},
        })()
        with patch("nexus.technical_ratings.SESSION.post", return_value=response) as post:
            result = fetch_technical_macd("PF_XBTUSD")

        self.assertEqual(post.call_count, 1)
        self.assertEqual(len(TV_MACD_COLUMNS), 12)
        self.assertEqual(result["status"], "ok")
        self.assertEqual(
            {tf: item["direction"] for tf, item in result["timeframes"].items()},
            expected,
        )

    def test_incomplete_batch_row_retries_single_ticker_for_all_six_timeframes(self):
        from unittest.mock import patch
        from nexus.technical_ratings import fetch_technical_ratings

        with patch("nexus.technical_ratings._request_ratings", side_effect=[
            [{"s": "KRAKEN:TESTUSD", "d": [0.2, -0.2, 0.0]}],
            [{"s": "KRAKEN:TESTUSD", "d": [0.2, -0.2, 0.0, 0.3, -0.3, 0.15]}],
        ]) as request:
            result = fetch_technical_ratings(["PF_TESTUSD"])

        self.assertEqual(request.call_count, 2)
        self.assertEqual(result["PF_TESTUSD"]["ratings"], {
            "5m": "BULLISH", "15m": "BEARISH", "30m": "NEUTRAL",
            "1h": "BULLISH", "4h": "BEARISH", "1d": "BULLISH",
        })


if __name__ == "__main__":
    unittest.main()
