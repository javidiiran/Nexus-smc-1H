from __future__ import annotations

import hashlib
import hmac
import json
import os
import secrets
import time
from typing import Any
from urllib.parse import quote

import requests


class LBankClient:
    """LBank V3 read-only client. Order placement is intentionally unavailable."""

    BASE_URL = "https://openapi.lbank.com"
    MAX_HISTORY_DAYS = 90

    def __init__(self, *, api_key: str | None = None, api_secret: str | None = None,
                 session: requests.Session | None = None):
        self.api_key = api_key if api_key is not None else os.getenv("LBANK_API_KEY", "")
        self.api_secret = api_secret if api_secret is not None else os.getenv("LBANK_API_SECRET", "")
        self.session = session or requests.Session()
        self.timeout = (5, 20)

    @staticmethod
    def _canonical_query(params: dict[str, Any] | None) -> str:
        if not params:
            return ""
        pairs = []
        for key, value in params.items():
            if value is None:
                continue
            values = value if isinstance(value, (list, tuple)) else [value]
            for item in values:
                pairs.append((str(key), str(item)))
        pairs.sort(key=lambda pair: (pair[0], pair[1]))
        return "&".join(
            f"{quote(key, safe='~-._')}={quote(value, safe='~-._')}"
            for key, value in pairs
        )

    @staticmethod
    def _signature(secret: str, method: str, path: str, query: str,
                   body: bytes, timestamp: str, nonce: str) -> str:
        method = method.upper()
        body_hash = hashlib.sha256(body).hexdigest() if method == "POST" else ""
        canonical_query = query if method == "GET" else ""
        payload = f"{method}\n{path}\n{canonical_query}\n{body_hash}\n{timestamp}\n{nonce}"
        return hmac.new(secret.encode("utf-8"), payload.encode("utf-8"), hashlib.sha256).hexdigest()

    @staticmethod
    def _decode_data(response: requests.Response) -> dict[str, Any]:
        response.raise_for_status()
        payload = response.json()
        if not isinstance(payload, dict) or payload.get("code") not in (0, 200, "0", "200"):
            raise RuntimeError(f"LBank API error: {payload}")
        data = payload.get("data")
        if not isinstance(data, dict):
            raise RuntimeError("Unexpected LBank API response: data object is missing")
        return data

    def _request(self, method: str, path: str, *, params: dict[str, Any] | None = None,
                 body: dict[str, Any] | None = None) -> dict[str, Any]:
        if not self.api_key or not self.api_secret:
            raise RuntimeError("LBANK_API_KEY and LBANK_API_SECRET are required for private read-only API calls")

        method = method.upper()
        if method not in {"GET", "POST"}:
            raise ValueError("Only GET and POST are supported")
        if method == "POST" and params:
            raise ValueError("Private POST requests must put parameters in the JSON body")
        timestamp = str(time.time_ns())
        nonce = secrets.token_hex(16)
        query = self._canonical_query(params)
        body_bytes = json.dumps(body or {}, separators=(",", ":"), ensure_ascii=False).encode("utf-8") if method == "POST" else b""
        signature = self._signature(self.api_secret, method, path, query, body_bytes, timestamp, nonce)
        headers = {
            "ex-api-key": self.api_key,
            "ex-timestamp": timestamp,
            "ex-nonce": nonce,
            "ex-signature": signature,
            "ex-client-type": "API",
            "Content-Type": "application/json",
        }
        kwargs: dict[str, Any] = {"headers": headers, "timeout": self.timeout}
        if method == "GET":
            kwargs["params"] = query or None
        else:
            # Sign and transmit the exact same serialized bytes.
            kwargs["data"] = body_bytes
        response = self.session.request(method, f"{self.BASE_URL}{path}", **kwargs)
        return self._decode_data(response)

    def _public_post(self, path: str, body: dict[str, Any]) -> dict[str, Any]:
        body_bytes = json.dumps(body, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
        response = self.session.post(
            f"{self.BASE_URL}{path}",
            data=body_bytes,
            headers={"Content-Type": "application/json", "ex-timestamp": str(time.time_ns())},
            timeout=self.timeout,
        )
        return self._decode_data(response)

    def get_instruments(self, category: str = "linear",
                        symbol: str | None = None) -> list[dict[str, Any]]:
        if category not in {"spot", "linear"}:
            raise ValueError("category must be 'spot' or 'linear'")
        body: dict[str, Any] = {"category": category}
        if symbol:
            body["symbol"] = symbol
        data = self._public_post("/api/v3/market/symbols", body)
        instruments = data.get("list")
        if not isinstance(instruments, list):
            raise RuntimeError("LBank instruments response has no list")
        return instruments

    @staticmethod
    def resolve_symbol(source_symbol: str, explicit_mapping: dict[str, str],
                       instruments: list[dict[str, Any]]) -> str | None:
        """Resolve only an explicitly configured source-to-LBank mapping."""
        mapped = explicit_mapping.get(source_symbol)
        if not mapped:
            return None
        source = source_symbol.upper()
        if not source.startswith("PF_") or not source.endswith("USD"):
            return None
        source_base = source[3:-3]
        source_base = {"XBT": "BTC"}.get(source_base, source_base)
        for item in instruments:
            if (str(item.get("symbol", "")).upper() == mapped.upper()
                    and str(item.get("baseCoin", "")).upper() == source_base
                    and item.get("category") == "linear"
                    and str(item.get("status", "")).lower() == "online"
                    and str(item.get("state", "")) == "1"):
                return str(item["symbol"])
        return None

    def get_wallet_info(self, category: str = "linear") -> dict[str, Any]:
        if category not in {"spot", "linear"}:
            raise ValueError("category must be 'spot' or 'linear'")
        data = self._request(
            "GET", "/api/v3/account/wallet-balance", params={"category": category}
        )
        if not isinstance(data.get("currencyWalletList"), list):
            raise RuntimeError("LBank wallet response has no currencyWalletList")
        return data

    def get_wallet_balance(self, category: str = "linear") -> list[dict[str, Any]]:
        return self.get_wallet_info(category).get("currencyWalletList", [])

    def get_positions(self, symbol: str | None = None) -> list[dict[str, Any]]:
        positions: list[dict[str, Any]] = []
        cursor = ""
        for _ in range(20):
            params: dict[str, Any] = {"category": "linear", "limit": 100}
            if symbol:
                params["symbol"] = symbol
            if cursor:
                params["cursor"] = cursor
            data = self._request("GET", "/api/v3/position/list", params=params)
            page = data.get("perpetualPositions", [])
            if not isinstance(page, list):
                raise RuntimeError("LBank position response has invalid perpetualPositions")
            positions.extend(page)
            next_cursor = str(data.get("cursor") or "")
            if not next_cursor or next_cursor == cursor:
                return positions
            cursor = next_cursor
        raise RuntimeError("LBank position pagination exceeded the safety limit")

    def get_current_orders(self, *, symbol: str | None = None,
                          limit: int = 100) -> list[dict[str, Any]]:
        if not 1 <= limit <= 100:
            raise ValueError("limit must be between 1 and 100")
        results: list[dict[str, Any]] = []
        cursor = ""
        for _ in range(20):
            params: dict[str, Any] = {"category": "linear", "limit": limit}
            if symbol:
                params["symbol"] = symbol
            if cursor:
                params["cursor"] = cursor
            data = self._request("GET", "/api/v3/order/realtime", params=params)
            page = data.get("orders", [])
            if not isinstance(page, list):
                raise RuntimeError("LBank current-orders response has invalid orders")
            results.extend(page)
            next_cursor = str(data.get("cursor") or "")
            if not next_cursor or next_cursor == cursor or len(page) < limit:
                return results
            cursor = next_cursor
        raise RuntimeError("LBank current-orders pagination exceeded the safety limit")

    def get_order_details(self, *, order_id: str | None = None,
                          order_link_id: str | None = None) -> list[dict[str, Any]]:
        if bool(order_id) == bool(order_link_id):
            raise ValueError("Supply exactly one of order_id or order_link_id")
        field = "orderId" if order_id else "orderLinkId"
        value = order_id or order_link_id
        data = self._request(
            "POST", "/api/v3/order/user/his/detail",
            body={"category": "linear", field: value},
        )
        if isinstance(data.get("itemList"), list):
            return data["itemList"]
        item = data.get("item")
        if isinstance(item, dict):
            return [item]
        raise RuntimeError("LBank order-detail response has neither item nor itemList")

    @classmethod
    def _validate_history_window(cls, start_time: int, end_time: int) -> None:
        if start_time <= 0 or end_time <= start_time:
            raise ValueError("A valid start_time and end_time are required")
        if end_time - start_time > cls.MAX_HISTORY_DAYS * 24 * 60 * 60 * 1000:
            raise ValueError("LBank history queries are limited to 90 days")

    def get_order_history(self, start_time: int, end_time: int, *,
                          symbol: str | None = None, page_size: int = 100) -> list[dict[str, Any]]:
        self._validate_history_window(start_time, end_time)
        if not 1 <= page_size <= 100:
            raise ValueError("page_size must be between 1 and 100")
        results: list[dict[str, Any]] = []
        cursor = ""
        for page_index in range(1, 21):
            body: dict[str, Any] = {
                "category": "linear", "startTime": start_time, "endTime": end_time,
                "pageIndex": page_index, "pageSize": page_size,
            }
            if symbol:
                body["symbol"] = symbol
            if cursor:
                body["cursor"] = cursor
            data = self._request("POST", "/api/v3/order/user/history", body=body)
            page = data.get("itemList", [])
            if not isinstance(page, list):
                raise RuntimeError("LBank order history response has invalid itemList")
            results.extend(page)
            next_cursor = str(data.get("cursor") or "")
            if not next_cursor or next_cursor == cursor or len(page) < page_size:
                return results
            cursor = next_cursor
        raise RuntimeError("LBank order history pagination exceeded the safety limit")

    def get_trade_history(self, start_time: int, end_time: int, *,
                          symbol: str | None = None, order_id: str | None = None,
                          page_size: int = 100) -> list[dict[str, Any]]:
        self._validate_history_window(start_time, end_time)
        if bool(symbol) == bool(order_id):
            raise ValueError("Supply exactly one of symbol or order_id")
        if not 1 <= page_size <= 100:
            raise ValueError("page_size must be between 1 and 100")
        results: list[dict[str, Any]] = []
        cursor = ""
        for page_index in range(1, 21):
            body: dict[str, Any] = {
                "category": "linear", "startTime": start_time, "endTime": end_time,
                "pageIndex": page_index, "pageSize": page_size,
            }
            if symbol:
                body["symbol"] = symbol
            if order_id:
                body["orderId"] = order_id
            if cursor:
                body["cursor"] = cursor
            data = self._request("POST", "/api/v3/order/user/trade-history", body=body)
            page = data.get("list", [])
            if not isinstance(page, list):
                raise RuntimeError("LBank trade history response has invalid list")
            results.extend(page)
            next_cursor = str(data.get("cursor") or "")
            if not next_cursor or next_cursor == cursor or len(page) < page_size:
                return results
            cursor = next_cursor
        raise RuntimeError("LBank trade history pagination exceeded the safety limit")

    @staticmethod
    def candidate_contracts(source_symbol: str,
                            instruments: list[dict[str, Any]]) -> list[dict[str, Any]]:
        """Return informational base-asset matches; never treat them as approved mappings."""
        source = source_symbol.upper()
        if not source.startswith("PF_") or not source.endswith("USD"):
            return []
        base = source[3:-3]
        base = {"XBT": "BTC"}.get(base, base)
        matches = []
        for item in instruments:
            if (str(item.get("baseCoin", "")).upper() == base
                    and item.get("category") == "linear"
                    and str(item.get("status", "")).lower() == "online"
                    and str(item.get("state", "")) == "1"):
                matches.append(item)
        return matches

    def place_order(self, *_args, **_kwargs):
        raise RuntimeError(
            "Live order placement is disabled. LBank V3 order endpoints are beta-gated "
            "and this HUB has not passed contract mapping and end-to-end execution tests."
        )

    def get_position(self, symbol: str) -> list[dict[str, Any]]:
        return self.get_positions(symbol=symbol)
