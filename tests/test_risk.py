import unittest
from trade_hub.risk import calculate_position, calculate_exchange_position
from decimal import Decimal


class RiskTests(unittest.TestCase):
    def test_one_percent_risk_and_ten_x(self):
        result = calculate_position(equity=1000, entry=5.053, stop_loss=4.938)
        self.assertAlmostEqual(result.risk_budget, 10)
        self.assertAlmostEqual(result.leverage, 10)
        self.assertLess(result.notional, 1000 / (abs(5.053-4.938)/5.053))
        self.assertAlmostEqual(result.margin_required, result.notional / 10)


    def test_exchange_sizing_rounds_down_to_contract_step_and_caps_risk(self):
        instrument = {
            "quantityPrecision": "0.01", "minOrderQty": "0.01",
            "minOrderAmount": "5", "maxOrderQty": "1000",
        }
        result = calculate_exchange_position(
            equity=1000, entry=100, stop_loss=95, instrument=instrument,
            available_balance=100,
        )
        self.assertEqual(result.quantity % Decimal("0.01"), Decimal("0"))
        self.assertLessEqual(result.estimated_risk, result.risk_budget)
        self.assertEqual(result.leverage, Decimal("10"))

    def test_exchange_sizing_rejects_below_exchange_minimum(self):
        instrument = {
            "quantityPrecision": "1", "minOrderQty": "1",
            "minOrderAmount": "1000", "maxOrderQty": "1000",
        }
        with self.assertRaisesRegex(ValueError, "minimum order"):
            calculate_exchange_position(
                equity=100, entry=100, stop_loss=99, instrument=instrument
            )

    def test_exchange_sizing_rejects_insufficient_available_margin(self):
        instrument = {
            "quantityPrecision": "0.001", "minOrderQty": "0.001",
            "minOrderAmount": "1", "maxOrderQty": "1000",
        }
        with self.assertRaisesRegex(ValueError, "available balance"):
            calculate_exchange_position(
                equity=1000, entry=100, stop_loss=90, instrument=instrument,
                available_balance=0.01,
            )

    def test_exchange_sizing_rejects_risk_above_one_percent(self):
        instrument = {
            "quantityPrecision": "0.01", "minOrderQty": "0.01",
            "minOrderAmount": "1", "maxOrderQty": "1000",
        }
        with self.assertRaisesRegex(ValueError, "1%"):
            calculate_exchange_position(
                equity=1000, entry=100, stop_loss=90, instrument=instrument,
                risk_fraction="0.02",
            )

    def test_risk_above_one_percent_rejected(self):
        with self.assertRaises(ValueError):
            calculate_position(equity=1000, entry=100, stop_loss=99, risk_fraction=0.02)


if __name__ == "__main__":
    unittest.main()
