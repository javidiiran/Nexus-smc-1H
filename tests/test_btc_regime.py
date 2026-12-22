import math
import unittest

from nexus.btc_regime import analyze_btc_market_regime, _apply_direction_confidence_gate


def candles(direction=1, count=260, amplitude=0.9, slope=0.28):
    rows = []
    previous = 100.0
    for i in range(count):
        close = 100.0 + direction * slope * i + amplitude * math.sin(i * 0.37)
        open_price = previous
        high = max(open_price, close) + 0.45
        low = min(open_price, close) - 0.45
        rows.append({
            "time": i * 3600000,
            "open": open_price,
            "high": high,
            "low": low,
            "close": close,
            "volume": 1000.0 + 100.0 * (1.0 + math.sin(i * 0.19)),
        })
        previous = close
    return rows


class BTCRegimeTests(unittest.TestCase):
    def test_strong_rising_market_is_classified_bullish(self):
        result = analyze_btc_market_regime(candles(1), candles(1))
        self.assertEqual(result["mode"], "directional_scan_gate")
        self.assertEqual(result["timeframes"]["1h"]["direction"], "bullish")
        self.assertIn(result["timeframes"]["1h"]["stage"], ("early", "middle", "late", "range"))
        self.assertEqual(result["timeframes"]["4h"]["direction"], "bullish")
        self.assertGreaterEqual(result["timeframes"]["1h"]["confidence"], 50)

    def test_strong_falling_market_is_classified_bearish(self):
        result = analyze_btc_market_regime(candles(-1), candles(-1))
        self.assertEqual(result["timeframes"]["1h"]["direction"], "bearish")
        self.assertIn(result["timeframes"]["1h"]["stage"], ("early", "middle", "late", "range"))
        self.assertEqual(result["timeframes"]["4h"]["direction"], "bearish")

    def test_insufficient_history_never_claims_a_direction(self):
        short = analyze_btc_market_regime(candles(1, count=40), candles(1, count=40))
        self.assertNotEqual(short["timeframes"]["1h"]["status"], "ok")
        self.assertEqual(short["timeframes"]["1h"]["direction"], "neutral")
        self.assertEqual(short["timeframes"]["1h"]["stage"], "range")
        self.assertEqual(short["timeframes"]["1h"]["stage_fa"], "رنج")

    def test_directional_gate_mode_is_explicit(self):
        result = analyze_btc_market_regime(candles(1), candles(1))
        self.assertEqual(result["mode"], "directional_scan_gate")
        self.assertIn("timeframes", result)
        self.assertIn("method", result)



    def test_model_b_requires_confidence_and_independent_confirmation_to_flip(self):
        weak_bear = {
            "direction": "bearish", "confidence": 72, "structure_direction": "mixed",
            "structure_breakout": "none", "ema20_slope_atr_6bars": -0.1,
            "plus_di14": 10, "minus_di14": 25, "adx14": 24, "supertrend_direction": "neutral",
        }
        result = _apply_direction_confidence_gate(weak_bear, "bullish")
        self.assertEqual(result["direction"], "bullish")
        self.assertEqual(result["direction_gate"]["reason"], "independent_confirmation_missing")
        confirmed = dict(weak_bear, structure_breakout="bearish")
        self.assertEqual(_apply_direction_confidence_gate(confirmed, "bullish")["direction"], "bearish")

    def test_model_b_confidence_50_is_necessary_for_flip(self):
        candidate = {
            "direction": "bearish", "confidence": 49.9, "structure_direction": "bearish",
            "structure_breakout": "bearish", "ema20_slope_atr_6bars": -0.1,
            "plus_di14": 10, "minus_di14": 25, "adx14": 24, "supertrend_direction": "bearish",
        }
        result = _apply_direction_confidence_gate(candidate, "bullish")
        self.assertEqual(result["direction"], "bullish")
        self.assertEqual(result["direction_gate"]["reason"], "confidence_below_50")

    def test_model_b_neutral_candidate_closes_direction_gate(self):
        self.assertEqual(_apply_direction_confidence_gate({"direction": "neutral"}, "bullish")["direction"], "neutral")

if __name__ == "__main__":
    unittest.main()
