import hashlib
import hmac
import json
import unittest
from unittest.mock import Mock

from trade_hub.lbank import LBankClient


class FakeResponse:
    def __init__(self, payload):
        self.payload = payload

    def raise_for_status(self):
        return None

    def json(self):
        return self.payload


class FakeSession:
    def __init__(self, payload):
        self.payload = payload
        self.calls = []

    def request(self, method, url, **kwargs):
        self.calls.append((method, url, kwargs))
        return FakeResponse(self.payload)

    def post(self, url, **kwargs):
        self.calls.append(("POST", url, kwargs))
        return FakeResponse(self.payload)


class LBankV3Tests(unittest.TestCase):
    def test_canonical_query_sorts_keys_and_values(self):
        self.assertEqual(
            LBankClient._canonical_query({"symbol": "BTC USDT", "category": "linear", "limit": 100}),
            "category=linear&limit=100&symbol=BTC%20USDT",
        )

    def test_signature_uses_v3_newline_payload(self):
        timestamp = "1700000000000000000"
        nonce = "001122"
        payload = f"GET\\n/api/v3/position/list\\ncategory=linear&limit=100\\n\\n{timestamp}\\n{nonce}"
        expected = hmac.new(b"secret", payload.encode(), hashlib.sha256).hexdigest()
        actual = LBankClient._signature(
            "secret", "GET", "/api/v3/position/list",
            "category=linear&limit=100", b"", timestamp, nonce
        )
        self.assertEqual(actual, expected)

    def test_private_post_signs_exact_body_bytes_and_sends_them(self):
        session = FakeSession({"code": 200, "data": {"itemList": []}})
        client = LBankClient(api_key="key", api_secret="secret", session=session)
        client._request("POST", "/api/v3/order/user/history",
                        body={"category": "linear", "pageIndex": 1})
        _, _, kwargs = session.calls[0]
        sent = kwargs["data"]
        self.assertEqual(json.loads(sent), {"category": "linear", "pageIndex": 1})
        self.assertEqual(len(kwargs["headers"]["ex-signature"]), 64)
        timestamp = kwargs["headers"]["ex-timestamp"]
        nonce = kwargs["headers"]["ex-nonce"]
        payload = f"POST\\n/api/v3/order/user/history\\n\\n{hashlib.sha256(sent).hexdigest()}\\n{timestamp}\\n{nonce}"
        expected = hmac.new(b"secret", payload.encode(), hashlib.sha256).hexdigest()
        self.assertEqual(kwargs["headers"]["ex-signature"], expected)

    def test_public_instruments_request_and_explicit_mapping(self):
        session = FakeSession({"code": 200, "data": {"list": [
            {"symbol": "BTCUSDT", "category": "linear", "status": "online", "state": 1}
        ]}})
        client = LBankClient(session=session)
        instruments = client.get_instruments()
        self.assertEqual(session.calls[0][0], "POST")
        self.assertEqual(json.loads(session.calls[0][2]["data"]), {"category": "linear"})
        self.assertIsNone(client.resolve_symbol("PF_XBTUSD", {}, instruments))
        self.assertEqual(
            client.resolve_symbol("PF_XBTUSD", {"PF_XBTUSD": "BTCUSDT"}, instruments),
            "BTCUSDT",
        )

    def test_mapping_rejects_offline_contract(self):
        instruments = [{"symbol": "ETHUSDT", "category": "linear", "status": "offline", "state": 0}]
        self.assertIsNone(
            LBankClient.resolve_symbol("PF_ETHUSD", {"PF_ETHUSD": "ETHUSDT"}, instruments)
        )

    def test_history_window_is_limited_to_90_days(self):
        with self.assertRaisesRegex(ValueError, "90 days"):
            LBankClient._validate_history_window(1, 1 + 91 * 24 * 60 * 60 * 1000)

    def test_trade_history_requires_exactly_one_filter(self):
        client = LBankClient(api_key="key", api_secret="secret", session=FakeSession({"code": 200, "data": {"list": []}}))
        now = 1_800_000_000_000
        with self.assertRaisesRegex(ValueError, "exactly one"):
            client.get_trade_history(now - 1000, now)

    def test_private_calls_fail_closed_without_credentials(self):
        client = LBankClient(api_key="", api_secret="")
        with self.assertRaisesRegex(RuntimeError, "LBANK_API_KEY"):
            client.get_wallet_balance()


if __name__ == "__main__":
    unittest.main()
