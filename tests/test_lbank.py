import hashlib
import hmac
import unittest

from trade_hub.lbank import LBankClient


class LBankV3Tests(unittest.TestCase):
    def test_canonical_query_sorts_keys_and_values(self):
        self.assertEqual(
            LBankClient._canonical_query({"symbol": "BTC USDT", "category": "linear", "limit": 100}),
            "category=linear&limit=100&symbol=BTC%20USDT",
        )

    def test_signature_uses_v3_newline_payload(self):
        timestamp = "1700000000000000000"
        nonce = "001122"
        payload = f"GET\n/api/v3/position/list\ncategory=linear&limit=100\n\n{timestamp}\n{nonce}"
        expected = hmac.new(b"secret", payload.encode(), hashlib.sha256).hexdigest()
        actual = LBankClient._signature(
            "secret", "GET", "/api/v3/position/list",
            "category=linear&limit=100", b"", timestamp, nonce
        )
        self.assertEqual(actual, expected)

    def test_private_calls_fail_closed_without_credentials(self):
        client = LBankClient(api_key="", api_secret="")
        with self.assertRaisesRegex(RuntimeError, "LBANK_API_KEY"):
            client.get_wallet_balance()


if __name__ == "__main__":
    unittest.main()
