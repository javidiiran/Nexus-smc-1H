import tempfile
import unittest
from pathlib import Path

from trade_hub.database import SignalStore


class SignalStoreTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.store = SignalStore(str(Path(self.temp.name) / "ledger.sqlite3"))

    def tearDown(self):
        self.temp.cleanup()

    def test_signal_defaults_to_received_not_traded(self):
        signal = {"signal_id": "abc", "symbol": "PF_BTCUSD", "direction": "BUY"}
        self.assertTrue(self.store.insert_signal(signal))
        self.assertFalse(self.store.insert_signal(signal))
        stored = self.store.list_signals()[0]
        self.assertEqual(stored["status"], "received")
        self.assertEqual(stored["execution"], "not_submitted")

    def test_signal_lifecycle_can_be_updated(self):
        self.store.insert_signal({"signal_id": "abc", "symbol": "PF_BTCUSD"})
        self.assertTrue(self.store.update_signal("abc", status="open", exchange_order_id="123"))
        stored = self.store.list_signals()[0]
        self.assertEqual(stored["status"], "open")
        self.assertEqual(stored["exchange_order_id"], "123")

    def test_exchange_snapshot_round_trip(self):
        self.store.record_exchange_snapshot("linear_balance", {"USDT": 10})
        self.assertEqual(
            self.store.latest_exchange_snapshot("linear_balance"), {"USDT": 10}
        )


if __name__ == "__main__":
    unittest.main()
