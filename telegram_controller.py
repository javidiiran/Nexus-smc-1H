from __future__ import annotations

import os
import time
import requests

from trade_hub.database import SignalStore
from trade_hub.parser import parse_message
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


def _money(value) -> str:
    try:
        return f"{float(value):,.4f}"
    except (TypeError, ValueError):
        return "نامشخص"


def send_balance(lbank: LBankClient) -> None:
    wallets = lbank.get_wallet_balance("linear")
    if not wallets:
        notify("💰 حساب Futures در LBank موجودی قابل‌نمایشی برنگرداند.")
        return
    lines = ["💰 موجودی حساب Futures در LBank", "مرجع: داده زنده صرافی"]
    for wallet in wallets:
        currency = wallet.get("currency", "?")
        equity = _money(wallet.get("equity"))
        wallet_balance = _money(wallet.get("walletBalance"))
        available = _money(wallet.get("availableBalance"))
        margin = _money(wallet.get("marginBalance"))
        frozen = _money(wallet.get("assetFrozenAmount"))
        if any(float(wallet.get(k) or 0) != 0 for k in
               ("equity", "walletBalance", "availableBalance", "marginBalance", "assetFrozenAmount")):
            lines.append(
                f"\n{currency}: Equity {equity} | Wallet {wallet_balance}"
                f"\nقابل‌استفاده: {available} | مارجین: {margin} | فریز: {frozen}"
            )
    notify("\n".join(lines))


def send_contracts(lbank: LBankClient, symbol: str | None = None) -> None:
    instruments = lbank.get_instruments("linear", symbol=symbol)
    if not instruments:
        notify("برای این نماد قرارداد خطی فعالی در فهرست LBank پیدا نشد.")
        return
    lines = ["📚 مشخصات قراردادهای LBank Futures", "این فهرست فقط اطلاعات بازار است؛ هیچ نمادی خودکار به سیگنال متصل نمی‌شود."]
    for item in instruments[:25]:
        lines.append(
            f"\\n{item.get('symbol', '?')} | {item.get('status', '?')} | state={item.get('state', '?')}"
            f"\\nحداقل مقدار: {item.get('minOrderQty', '?')} | حداقل ارزش: {item.get('minOrderAmount', '?')}"
            f"\\nگام مقدار: {item.get('quantityPrecision', '?')} | دقت قیمت: {item.get('pricePrecision', '?')}"
        )
    notify("\\n".join(lines))


def send_order_history(lbank: LBankClient) -> None:
    end_time = time.time_ns() // 1_000_000
    start_time = end_time - 7 * 24 * 60 * 60 * 1000
    orders = lbank.get_order_history(start_time, end_time, page_size=100)
    if not orders:
        notify("در هفت روز اخیر سفارشی در تاریخچه LBank پیدا نشد.")
        return
    lines = ["🧾 تاریخچه سفارش‌های LBank | ۷ روز اخیر"]
    for order in orders[:12]:
        lines.append(
            f"\\n{order.get('symbol', '?')} | {order.get('side', '?')} | {order.get('orderStatus', '?')}"
            f"\\nمقدار: {order.get('orderQty', '?')} | اجراشده: {order.get('cumExecQty', '?')}"
            f" | میانگین اجرا: {order.get('avgPrice', '?')}"
            f"\\nOrder ID: {order.get('orderId', '?')}"
        )
    if len(orders) > 12:
        lines.append(f"\\nفقط ۱۲ مورد از {len(orders)} سفارش نمایش داده شد.")
    notify("\\n".join(lines))


def send_positions(lbank: LBankClient) -> None:
    positions = lbank.get_positions()
    active = [p for p in positions if float(p.get("qty") or 0) != 0]
    if not active:
        notify("📭 در حساب Futures صرافی پوزیشن بازی ثبت نشده است.")
        return
    lines = ["📌 پوزیشن‌های باز واقعی LBank"]
    for p in active:
        lines.append(
            f"\n{p.get('symbol', '?')} | {p.get('side', '?')}"
            f"\nورود: {_money(p.get('entryPrice'))} | Mark: {_money(p.get('markPrice'))}"
            f"\nSL: {_money(p.get('stopLoss'))} | TP: {_money(p.get('takeProfit'))}"
            f"\nPnL شناور: {_money(p.get('positionUpl'))} | مارجین: {_money(p.get('positionIm'))}"
        )
    notify("\n".join(lines))


def send_signals(store: SignalStore) -> None:
    signals = store.list_signals(20)
    if not signals:
        notify("هنوز سیگنالی در دفتر HUB ثبت نشده است.")
        return
    lines = ["🧾 آخرین سیگنال‌های ثبت‌شده (حداکثر ۲۰ مورد)"]
    for s in signals:
        status = s.get("status", "received")
        execution = s.get("execution", "not_submitted")
        status_label = {
            "received": "دریافت‌شده",
            "submitted": "سفارش ارسال‌شده",
            "open": "پوزیشن باز",
            "closed_tp": "بسته‌شده با TP",
            "closed_sl": "بسته‌شده با SL",
            "closed_other": "بسته‌شده؛ علت نیازمند بررسی",
            "rejected": "ردشده توسط صرافی",
        }.get(status, status)
        execution_label = "معامله واقعی ثبت نشده" if execution == "not_submitted" else execution
        lines.append(
            f"\n{s.get('symbol')} | {s.get('direction')} | {status_label}"
            f"\nورود: {_money(s.get('entry'))} | SL: {_money(s.get('stop_loss'))} | TP: {_money(s.get('take_profit'))}"
            f"\n{execution_label}"
        )
    notify("\n".join(lines))


def handle_command(text: str, store: SignalStore, lbank: LBankClient) -> bool:
    parts = (text or "").strip().split(maxsplit=1)
    command = parts[0].split("@")[0].lower() if parts else ""
    argument = parts[1].strip().upper() if len(parts) > 1 else None
    if command in {"/start", "/help"}:
        notify(
            "NEXUS TRADE HUB\n"
            "/balance — موجودی حساب Futures\n"
            "/positions — پوزیشن‌های باز واقعی LBank\n"
            "/signals — آخرین سیگنال‌ها و وضعیت ثبت‌شده\n"
            "/report — گزارش موجودی، پوزیشن‌ها و سیگنال‌ها"
        )
    elif command in {"/balance", "/positions", "/signals", "/report", "/contracts", "/orders"}:
        try:
            if command in {"/balance", "/report"}:
                send_balance(lbank)
            if command in {"/positions", "/report"}:
                send_positions(lbank)
            if command in {"/signals", "/report"}:
                send_signals(store)
            if command == "/contracts":
                send_contracts(lbank, argument)
            if command == "/orders":
                send_order_history(lbank)
        except Exception as exc:
            # Keep polling alive when exchange credentials or API access are unavailable.
            notify(f"⚠️ دریافت اطلاعات ناموفق بود: {exc}")
    else:
        return False
    return True


def run() -> None:
    if not SOURCE_CHAT:
        raise RuntimeError("BTC_LOG_CHAT_ID is missing; configure the BTC-Log source chat")
    if not DESTINATION_CHAT:
        raise RuntimeError("TELEGRAM_CHAT_ID is missing; configure the HUB destination chat")

    store = SignalStore(os.getenv("TRADE_HUB_DB", "trade_hub.sqlite3"))
    lbank = LBankClient()
    me = telegram("getMe", {})
    print(f"Telegram receiver online as @{me.get('username', 'unknown')}", flush=True)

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
            message = update.get("channel_post") or update.get("message") or {}
            chat = message.get("chat") or {}
            chat_id = str(chat.get("id", ""))
            text = message.get("text") or message.get("caption") or ""

            if chat_id == str(DESTINATION_CHAT) and text.startswith("/"):
                handle_command(text, store, lbank)
            elif chat_id == str(SOURCE_CHAT):
                parsed = parse_message(
                    text, message_id=message.get("message_id"),
                    chat_id=chat.get("id"), date=message.get("date")
                )
                if parsed and parsed["kind"] == "signal":
                    if store.insert_signal(parsed):
                        notify(
                            "📥 سیگنال BTC-Log دریافت و در دفتر HUB ثبت شد؛ "
                            "این به معنی انجام معامله نیست.\n"
                            f"{parsed['symbol']} | {parsed['direction']}\n"
                            f"Entry: {parsed['entry']} | SL: {parsed['stop_loss']} | TP: {parsed['take_profit']}\n"
                            "وضعیت: دریافت‌شده؛ سفارش واقعی ارسال نشده است."
                        )
                        print(f"Recorded signal {parsed['signal_id']}", flush=True)
                elif parsed and parsed["kind"] == "portfolio_report":
                    store.record_portfolio_report(parsed)
                    notify(
                        "📊 گزارش تحلیلی سبد BTC-Log دریافت و ذخیره شد؛ "
                        "این گزارش به‌تنهایی وضعیت اجرای معامله در LBank را تعیین نمی‌کند."
                    )

            # Advance the offset only after this update has been handled successfully.
            store.set_offset(update_id + 1)
            offset = update_id + 1

    print("Telegram polling window completed.", flush=True)


if __name__ == "__main__":
    run()
