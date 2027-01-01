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
        payload = f"GET\n/api/v3/position/list\ncategory=linear&limit=100\n\n{timestamp}\n{nonce}"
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
        payload = f"POST\n/api/v3/order/user/history\n\n{hashlib.sha256(sent).hexdigest()}\n{timestamp}\n{nonce}"
        expected = hmac.new(b"secret", payload.encode(), hashlib.sha256).hexdigest()
        self.assertEqual(kwargs["headers"]["ex-signature"], expected)

    def test_public_instruments_request_and_explicit_mapping(self):
        session = FakeSession({"code": 200, "data": {"list": [
            {"symbol": "BTCUSDT", "baseCoin": "BTC", "category": "linear", "status": "online", "state": 1}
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

    def test_mapping_rejects_wrong_base_asset_even_when_explicit(self):
        instruments = [{"symbol": "ETHUSDT", "baseCoin": "ETH", "category": "linear",
                        "status": "online", "state": 1}]
        self.assertIsNone(
            LBankClient.resolve_symbol("PF_XBTUSD", {"PF_XBTUSD": "ETHUSDT"}, instruments)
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

    def test_candidate_contracts_only_suggest_online_linear_base_matches(self):
        instruments = [
            {"symbol": "BTCUSDT", "baseCoin": "BTC", "quoteCoin": "USDT",
             "category": "linear", "status": "online", "state": 1},
            {"symbol": "BTCUSD", "baseCoin": "BTC", "quoteCoin": "USD",
             "category": "linear", "status": "offline", "state": 0},
            {"symbol": "ETHUSDT", "baseCoin": "ETH", "quoteCoin": "USDT",
             "category": "linear", "status": "online", "state": 1},
        ]
        candidates = LBankClient.candidate_contracts("PF_XBTUSD", instruments)
        self.assertEqual([x["symbol"] for x in candidates], ["BTCUSDT"])
        self.assertEqual(LBankClient.candidate_contracts("BTCUSDT", instruments), [])

    def test_current_orders_reads_open_orders_endpoint(self):
        session = FakeSession({"code": 200, "data": {"orders": [{"orderId": "o1"}]}})
        client = LBankClient(api_key="key", api_secret="secret", session=session)
        orders = client.get_current_orders(symbol="BTCUSDT")
        self.assertEqual(orders, [{"orderId": "o1"}])
        self.assertTrue(session.calls[0][1].endswith("/api/v3/order/realtime"))
        self.assertIn("symbol=BTCUSDT", session.calls[0][2]["params"])

    def test_order_details_uses_order_id_and_returns_item(self):
        session = FakeSession({"code": 200, "data": {"item": {"orderId": "o1"}}})
        client = LBankClient(api_key="key", api_secret="secret", session=session)
        self.assertEqual(client.get_order_details(order_id="o1"), [{"orderId": "o1"}])
        self.assertEqual(json.loads(session.calls[0][2]["data"]),
                         {"category": "linear", "orderId": "o1"})

    def test_trade_history_omits_unused_filter(self):
        session = FakeSession({"code": 200, "data": {"list": []}})
        client = LBankClient(api_key="key", api_secret="secret", session=session)
        now = 1_800_000_000_000
        client.get_trade_history(now - 1000, now, symbol="BTCUSDT")
        body = json.loads(session.calls[0][2]["data"])
        self.assertEqual(body["symbol"], "BTCUSDT")
        self.assertNotIn("orderId", body)

    def test_wallet_info_returns_account_mode_and_wallets(self):
        session = FakeSession({"code": 200, "data": {
            "accountMode": "ISOLATED", "isMarginMode": True,
            "currencyWalletList": [{"currency": "USDT", "equity": "100"}],
        }})
        client = LBankClient(api_key="key", api_secret="secret", session=session)
        info = client.get_wallet_info()
        self.assertEqual(info["accountMode"], "ISOLATED")
        self.assertEqual(info["currencyWalletList"][0]["currency"], "USDT")

    def test_private_calls_fail_closed_without_credentials(self):
        client = LBankClient(api_key="", api_secret="")
        with self.assertRaisesRegex(RuntimeError, "LBANK_API_KEY"):
            client.get_wallet_balance()


if __name__ == "__main__":
    unittest.main()
