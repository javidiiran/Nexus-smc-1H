from __future__ import annotations

import re
from typing import Any

import requests


class HyperliquidClient:
    """Read-only Hyperliquid REST client. This class has no signing or trading methods."""

    URLS = {
        "mainnet": "https://api.hyperliquid.xyz",
        "testnet": "https://api.hyperliquid-testnet.xyz",
    }
    ADDRESS_RE = re.compile(r"^0x[a-fA-F0-9]{40}$")

    def __init__(self, *, environment: str = "testnet",
                 session: requests.Session | None = None):
        environment = environment.strip().lower()
        if environment not in self.URLS:
            raise ValueError("HL_ENV must be 'testnet' or 'mainnet'")
        self.environment = environment
        self.base_url = self.URLS[environment]
        self.session = session or requests.Session()
        self.timeout = (5, 20)

    @classmethod
    def validate_address(cls, address: str) -> str:
        address = str(address or "").strip()
        if not cls.ADDRESS_RE.fullmatch(address):
            raise ValueError("A valid 0x-prefixed 20-byte Hyperliquid account address is required")
        return address

    def _info(self, payload: dict[str, Any]) -> Any:
        response = self.session.post(
            f"{self.base_url}/info",
            json=payload,
            headers={"Content-Type": "application/json"},
            timeout=self.timeout,
        )
        response.raise_for_status()
        try:
            return response.json()
        except ValueError as exc:
            raise RuntimeError("Hyperliquid returned invalid JSON") from exc

    def get_meta(self) -> dict[str, Any]:
        data = self._info({"type": "meta"})
        if not isinstance(data, dict) or not isinstance(data.get("universe"), list):
            raise RuntimeError("Unexpected Hyperliquid meta response")
        return data

    def get_all_mids(self) -> dict[str, str]:
        data = self._info({"type": "allMids"})
        if not isinstance(data, dict):
            raise RuntimeError("Unexpected Hyperliquid allMids response")
        return data

    def get_user_state(self, address: str) -> dict[str, Any]:
        address = self.validate_address(address)
        data = self._info({"type": "clearinghouseState", "user": address})
        if not isinstance(data, dict) or not isinstance(data.get("assetPositions"), list):
            raise RuntimeError("Unexpected Hyperliquid clearinghouseState response")
        return data

    def get_open_orders(self, address: str, *, frontend: bool = True) -> list[dict[str, Any]]:
        address = self.validate_address(address)
        request_type = "frontendOpenOrders" if frontend else "openOrders"
        data = self._info({"type": request_type, "user": address})
        if not isinstance(data, list) or any(not isinstance(item, dict) for item in data):
            raise RuntimeError("Unexpected Hyperliquid open-orders response")
        return data
