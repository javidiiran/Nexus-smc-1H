from __future__ import annotations

import hashlib
import hmac
import os
import secrets
import time
from typing import Any
from urllib.parse import quote, urlencode

import requests


class LBankClient:
    """Read-only LBank V3 client. Order placement is intentionally unavailable."""

    BASE_URL = "https://openapi.lbank.com"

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
        body_hash = hashlib.sha256(body).hexdigest() if method.upper() == "POST" else ""
        payload = f"{method.upper()}\\n{path}\\n{query if method.upper() == 'GET' else ''}\\n{body_hash}\\n{timestamp}\\n{nonce}"
        return hmac.new(secret.encode(), payload.encode(), hashlib.sha256).hexdigest()

    def _request(self, method: str, path: str, *, params: dict[str, Any] | None = None,
                 body: dict[str, Any] | None = None) -> dict[str, Any]:
        if not self.api_key or not self.api_secret:
            raise RuntimeError("LBANK_API_KEY and LBANK_API_SECRET are required for private read-only API calls")

        timestamp = str(time.time_ns())
        nonce = secrets.token_hex(16)
        query = self._canonical_query(params)
        signature = self._signature(self.api_secret, method, path, query, b"", timestamp, nonce)
        headers = {
            "ex-api-key": self.api_key,
            "ex-timestamp": timestamp,
            "ex-nonce": nonce,
            "ex-signature": signature,
            "ex-client-type": "API",
            "Content-Type": "application/json",
        }
        response = self.session.request(
            method.upper(), f"{self.BASE_URL}{path}", params=params,
            headers=headers, timeout=self.timeout,
        )
        response.raise_for_status()
        payload = response.json()
        if not isinstance(payload, dict) or payload.get("code") not in (0, 200, "0", "200"):
            raise RuntimeError(f"LBank API error: {payload}")
        data = payload.get("data")
        if not isinstance(data, dict):
            raise RuntimeError("Unexpected LBank API response: data object is missing")
        return data

    def get_wallet_balance(self, category: str = "linear") -> list[dict[str, Any]]:
        if category not in {"spot", "linear"}:
            raise ValueError("category must be 'spot' or 'linear'")
        data = self._request(
            "GET", "/api/v3/account/wallet-balance", params={"category": category}
        )
        wallets = data.get("currencyWalletList")
        if not isinstance(wallets, list):
            raise RuntimeError("LBank wallet response has no currencyWalletList")
        return wallets

    def get_positions(self) -> list[dict[str, Any]]:
        positions: list[dict[str, Any]] = []
        cursor = ""
        for _ in range(20):
            params: dict[str, Any] = {"category": "linear", "limit": 100}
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

    def place_order(self, *_args, **_kwargs):
        raise RuntimeError(
            "Live order placement is disabled. LBank V3 order endpoints are beta-gated "
            "and this HUB has not passed contract mapping and end-to-end execution tests."
        )

    def get_position(self, symbol: str) -> list[dict[str, Any]]:
        return [p for p in self.get_positions() if p.get("symbol") == symbol]
