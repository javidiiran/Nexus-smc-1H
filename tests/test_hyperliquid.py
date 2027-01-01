import unittest
from unittest.mock import Mock

from trade_hub.hyperliquid import HyperliquidClient


class FakeResponse:
    def __init__(self, payload):
        self.payload = payload

    def raise_for_status(self):
        return None

    def json(self):
        return self.payload


class HyperliquidClientTests(unittest.TestCase):
    def test_defaults_to_testnet_and_reads_meta(self):
        session = Mock()
        session.post.return_value = FakeResponse({"universe": [{"name": "BTC"}]})
        client = HyperliquidClient(session=session)
        self.assertEqual(client.base_url, "https://api.hyperliquid-testnet.xyz")
        self.assertEqual(client.get_meta()["universe"][0]["name"], "BTC")
        args, kwargs = session.post.call_args
        self.assertEqual(args[0], "https://api.hyperliquid-testnet.xyz/info")
        self.assertEqual(kwargs["json"], {"type": "meta"})

    def test_mainnet_must_be_explicit(self):
        client = HyperliquidClient(environment="mainnet")
        self.assertEqual(client.base_url, "https://api.hyperliquid.xyz")

    def test_rejects_unknown_environment(self):
        with self.assertRaisesRegex(ValueError, "HL_ENV"):
            HyperliquidClient(environment="production")

    def test_user_state_uses_master_account_address(self):
        address = "0x" + "1" * 40
        payload = {"assetPositions": [], "marginSummary": {"accountValue": "25"}}
        session = Mock()
        session.post.return_value = FakeResponse(payload)
        client = HyperliquidClient(session=session)
        self.assertEqual(client.get_user_state(address), payload)
        self.assertEqual(session.post.call_args.kwargs["json"],
                         {"type": "clearinghouseState", "user": address})

    def test_rejects_invalid_account_address_before_network_call(self):
        session = Mock()
        client = HyperliquidClient(session=session)
        with self.assertRaisesRegex(ValueError, "account address"):
            client.get_user_state("not-an-address")
        session.post.assert_not_called()

    def test_open_orders_uses_frontend_schema(self):
        address = "0x" + "a" * 40
        rows = [{"coin": "BTC", "oid": 123, "isPositionTpsl": True}]
        session = Mock()
        session.post.return_value = FakeResponse(rows)
        client = HyperliquidClient(session=session)
        self.assertEqual(client.get_open_orders(address), rows)
        self.assertEqual(session.post.call_args.kwargs["json"],
                         {"type": "frontendOpenOrders", "user": address})

    def test_rejects_unexpected_open_orders_shape(self):
        session = Mock()
        session.post.return_value = FakeResponse({"orders": []})
        client = HyperliquidClient(session=session)
        with self.assertRaisesRegex(RuntimeError, "open-orders"):
            client.get_open_orders("0x" + "b" * 40)

    def test_no_private_key_or_order_submission_interface(self):
        client = HyperliquidClient()
        self.assertFalse(hasattr(client, "place_order"))
        self.assertFalse(hasattr(client, "sign"))
