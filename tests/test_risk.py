import unittest
from trade_hub.risk import calculate_position


class RiskTests(unittest.TestCase):
    def test_one_percent_risk_and_ten_x(self):
        result = calculate_position(equity=1000, entry=5.053, stop_loss=4.938)
        self.assertAlmostEqual(result.risk_budget, 10)
        self.assertAlmostEqual(result.leverage, 10)
        self.assertLess(result.notional, 1000 / (abs(5.053-4.938)/5.053))
        self.assertAlmostEqual(result.margin_required, result.notional / 10)

    def test_risk_above_one_percent_rejected(self):
        with self.assertRaises(ValueError):
            calculate_position(equity=1000, entry=100, stop_loss=99, risk_fraction=0.02)


if __name__ == "__main__":
    unittest.main()
