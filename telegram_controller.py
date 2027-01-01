from __future__ import annotations

import os
import time
import requests

from trade_hub.database import SignalStore
from trade_hub.parser import parse_message
from trade_hub.risk import calculate_position
from trade_hub.lbank import LBankClient

API = "https://api.telegram.org"
TOKEN = os.getenv("TELEGRAM_BOT_TOKEN", "")
DESTINATION_CHAT = os.getenv("TELEGRAM_CHAT_ID", "")
SOURCE_CHAT = os.getenv("BTC_LOG_CHAT_ID", "")
POLL_SECONDS = 25
RUN_SECONDS = int(os.getenv("LISTENER_RUN_SECONDS", "240"))


def telegram(method: str, payload: dict) -> dict:
    if not TOKEN:
        raise RuntimeError("TELEGRAM_BOT_TOKEN is missing")
    response = requests.post(f"{API}/bot{TOKEN}/{method}", json=payload, timeout=35)
    response.raise_for_status()
    data = response.json()
    if not data.get("ok"):
        raise RuntimeError(f"Telegram API error: {data}")
    return data["result"]


def notify(text: str) -> None:
    if DESTINATION_CHAT:
        telegram("sendMessage", {"chat_id": DESTINATION_CHAT, "text": text})


def run() -> None:
    if not SOURCE_CHAT:
        raise RuntimeError("BTC_LOG_CHAT_ID is missing; configure the BTC-Log source chat")
    store = SignalStore(os.getenv("TRADE_HUB_DB", "trade_hub.sqlite3"))
    lbank = LBankClient()
    me = telegram("getMe", {})
    print(f"Telegram receiver online as @{me.get('username', 'unknown')}", flush=True)

    # Resume from the last successfully handled Telegram update.
    offset = store.get_offset()
    deadline = time.monotonic() + RUN_SECONDS
    while time.monotonic() < deadline:
        updates = telegram("getUpdates", {
            "offset": offset,
            "timeout": POLL_SECONDS,
            "allowed_updates": ["channel_post", "message"],
        })
        for update in updates:
            update_id = int(update["update_id"])
            offset = update_id + 1
            store.set_offset(offset)
            message = update.get("channel_post") or update.get("message") or {}
            chat = message.get("chat") or {}
            if str(chat.get("id")) != str(SOURCE_CHAT):
                continue
            text = message.get("text") or message.get("caption") or ""
            parsed = parse_message(text, message_id=message.get("message_id"),
                                   chat_id=chat.get("id"), date=message.get("date"))
            if parsed is None:
                continue
            if parsed["kind"] == "signal":
                if not store.insert_signal(parsed):
                    continue
                notify(
                    "📥 سیگنال BTC-Log دریافت شد؛ هنوز سفارشی ارسال نشده است.\n"
                    f"{parsed['symbol']} | {parsed['direction']}\n"
                    f"Entry: {parsed['entry']} | SL: {parsed['stop_loss']} | TP: {parsed['take_profit']}\n"
                    "اجرای واقعی تا تکمیل اتصال و تست LBank غیرفعال است."
                )
                print(f"Accepted signal {parsed['signal_id']}", flush=True)
            elif parsed["kind"] == "portfolio_report":
                store.record_portfolio_report(parsed)
                notify("📊 گزارش پایش سبد BTC-Log دریافت و ذخیره شد؛ این گزارش به‌تنهایی دستور بستن معامله نیست.")
    print("Telegram polling window completed.", flush=True)


if __name__ == "__main__":
    run()
