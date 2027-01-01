from __future__ import annotations

import os


class LBankClient:
    """Fail-closed adapter placeholder; live trading stays disabled until API details are verified."""

    def __init__(self):
        self.api_key = os.getenv("LBANK_API_KEY", "")
        self.api_secret = os.getenv("LBANK_API_SECRET", "")
        self.live_enabled = os.getenv("ENABLE_LIVE_TRADING", "false").lower() == "true"

    def place_order(self, *_args, **_kwargs):
        if not self.live_enabled:
            raise RuntimeError("Live LBank order placement is disabled")
        raise NotImplementedError("LBank Futures contract/order adapter is not enabled yet")

    def get_position(self, *_args, **_kwargs):
        raise NotImplementedError("LBank position reconciliation is not enabled yet")
