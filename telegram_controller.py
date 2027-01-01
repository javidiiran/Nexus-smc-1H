from __future__ import annotations

import json
import os
import time
import requests

from trade_hub.database import SignalStore
from trade_hub.parser import parse_message
from trade_hub.lbank import LBankClient
from trade_hub.hyperliquid import HyperliquidClient
from trade_hub.risk import calculate_exchange_position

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
    account = lbank.get_wallet_info("linear")
    wallets = account["currencyWalletList"]
    if not wallets:
        notify("💰 حساب Futures در LBank موجودی قابل‌نمایشی برنگرداند.")
        return
    lines = [
        "💰 موجودی حساب Futures در LBank",
        f"حالت حساب: {account.get('accountMode', 'نامشخص')} | Margin mode: {account.get('isMarginMode', 'نامشخص')}",
        "مرجع: داده زنده صرافی",
    ]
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


def send_contracts(lbank: LBankClient, argument: str | None = None) -> None:
    page = 1
    symbol = argument
    if argument and argument.isdigit():
        page = max(1, int(argument))
        symbol = None
    instruments = lbank.get_instruments("linear", symbol=symbol)
    if not instruments:
        notify("برای این نماد قرارداد خطی فعالی در فهرست LBank پیدا نشد.")
        return
    page_size = 12
    total_pages = max(1, (len(instruments) + page_size - 1) // page_size)
    if page > total_pages:
        notify(f"صفحه نامعتبر است؛ تعداد صفحات موجود: {total_pages}")
        return
    start = (page - 1) * page_size
    lines = [f"📚 مشخصات قراردادهای LBank Futures | صفحه {page}/{total_pages}",
             "این فهرست فقط اطلاعات بازار است؛ هیچ نمادی خودکار به سیگنال متصل نمی‌شود."]
    for item in instruments[start:start + page_size]:
        lines.append(
            f"\n{item.get('symbol', '?')} | {item.get('status', '?')} | state={item.get('state', '?')}"
            f"\nحداقل مقدار: {item.get('minOrderQty', '?')} | حداقل ارزش: {item.get('minOrderAmount', '?')}"
            f"\nگام مقدار: {item.get('quantityPrecision', '?')} | دقت قیمت: {item.get('pricePrecision', '?')}"
        )
    notify("\n".join(lines))


def send_mapping_candidates(lbank: LBankClient, source_symbol: str | None) -> None:
    if not source_symbol:
        notify("نماد منبع را مشخص کن؛ نمونه: /candidates PF_XBTUSD")
        return
    instruments = lbank.get_instruments("linear")
    candidates = lbank.candidate_contracts(source_symbol, instruments)
    if not candidates:
        notify(f"برای {source_symbol} قرارداد خطی آنلاین با دارایی پایه هم‌نام پیدا نشد.")
        return
    lines = [f"🔎 نامزدهای احتمالی برای {source_symbol}",
             "هشدار: تطبیق فقط بر اساس دارایی پایه است؛ این نتیجه تأیید نهایی نماد، نوع قرارداد یا ارز تسویه نیست."]
    for item in candidates:
        lines.append(
            f"\n{item.get('symbol')} | base={item.get('baseCoin')} | quote={item.get('quoteCoin')}"
            f"\nحداقل مقدار: {item.get('minOrderQty')} | حداقل ارزش: {item.get('minOrderAmount')}"
            f" | گام مقدار: {item.get('quantityPrecision')}"
        )
    notify("\n".join(lines))


def send_open_orders(lbank: LBankClient, symbol: str | None = None) -> None:
    orders = lbank.get_current_orders(symbol=symbol)
    if not orders:
        notify("در حال حاضر سفارش باز Futures در LBank پیدا نشد.")
        return
    lines = ["📋 سفارش‌های باز LBank"]
    for order in orders[:15]:
        lines.append(
            f"\n{order.get('symbol', '?')} | {order.get('side', '?')} | {order.get('orderStatus', '?')}"
            f"\nنوع: {order.get('orderType', '?')} | مقدار: {order.get('orderQty', '?')}"
            f" | اجراشده: {order.get('cumExecQty', '?')} | باقی‌مانده: {order.get('leavesQty', '?')}"
            f"\nOrder ID: {order.get('orderId', '?')}"
        )
    notify("\n".join(lines))


def send_trade_history(lbank: LBankClient, symbol: str | None) -> None:
    if not symbol:
        notify("نماد قرارداد را مشخص کن؛ نمونه: /trades BTCUSDT")
        return
    end_time = time.time_ns() // 1_000_000
    start_time = end_time - 7 * 24 * 60 * 60 * 1000
    trades = lbank.get_trade_history(start_time, end_time, symbol=symbol, page_size=100)
    if not trades:
        notify(f"برای {symbol} در هفت روز اخیر اجرای سفارشی پیدا نشد.")
        return
    lines = [f"🧾 اجراهای واقعی LBank | {symbol} | هفت روز اخیر"]
    for trade in trades[:15]:
        lines.append(
            f"\n{trade.get('action', '?')} | {trade.get('side', '?')} | قیمت: {trade.get('execPrice', '?')}"
            f"\nمقدار: {trade.get('execQty', '?')} | کارمزد: {trade.get('execFee', '?')} {trade.get('settleCoin', '')}"
            f" | PnL تحقق‌یافته: {trade.get('cumClosedPnl', '?')}"
            f"\nOrder: {trade.get('orderId', '?')} | Exec: {trade.get('execId', '?')}"
        )
    notify("\n".join(lines))


def send_order_detail(lbank: LBankClient, order_id: str | None) -> None:
    if not order_id:
        notify("شناسه سفارش را مشخص کن؛ نمونه: /order ORDER_ID")
        return
    items = lbank.get_order_details(order_id=order_id)
    if not items:
        notify("جزئیات سفارشی برای این شناسه پیدا نشد.")
        return
    lines = ["🔍 جزئیات سفارش LBank"]
    for item in items[:10]:
        lines.append(
            f"\n{item.get('symbol', '?')} | {item.get('side', '?')} | {item.get('orderStatus', '?')}"
            f"\nمقدار: {item.get('orderQty', '?')} | اجرا: {item.get('cumExecQty', '?')}"
            f" | میانگین: {item.get('avgPrice', '?')}"
            f"\nاهرم: {item.get('leverage', '?')}x | Margin: {item.get('isolated', '?')}"
            f" | SL: {item.get('slTriggerPrice', '?')} | TP: {item.get('tpTriggerPrice', '?')}"
            f"\nOrder ID: {item.get('orderId', '?')} | Link: {item.get('orderLinkId', '?')}"
        )
    notify("\n".join(lines))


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
            f"\n{order.get('symbol', '?')} | {order.get('side', '?')} | {order.get('orderStatus', '?')}"
            f"\nمقدار: {order.get('orderQty', '?')} | اجراشده: {order.get('cumExecQty', '?')}"
            f" | میانگین اجرا: {order.get('avgPrice', '?')}"
            f"\nOrder ID: {order.get('orderId', '?')}"
        )
    if len(orders) > 12:
        lines.append(f"\nفقط ۱۲ مورد از {len(orders)} سفارش نمایش داده شد.")
    notify("\n".join(lines))


def send_hyperliquid_account(client: HyperliquidClient, address: str | None,
                             *, include_positions: bool = True) -> None:
    if not address:
        notify("برای اتصال خواندنی Hyperliquid، متغیر HL_ACCOUNT_ADDRESS را در GitHub Actions تنظیم کن.")
        return
    state = client.get_user_state(address)
    margin = state.get("marginSummary") or {}
    lines = [
        f"📊 حساب Hyperliquid | {client.environment.upper()} | فقط خواندنی",
        f"ارزش حساب: {_money(margin.get('accountValue'))} USDC",
        f"مارجین مصرف‌شده: {_money(margin.get('totalMarginUsed'))} USDC",
        f"موجودی قابل برداشت: {_money(state.get('withdrawable'))} USDC",
    ]
    if include_positions:
        active = []
        for row in state.get("assetPositions", []):
            position = row.get("position") or {}
            try:
                size = float(position.get("szi") or 0)
            except (TypeError, ValueError):
                continue
            if size:
                active.append((position, size))
        lines.append("\nپوزیشن‌های باز:")
        if not active:
            lines.append("پوزیشن بازی وجود ندارد.")
        for position, size in active:
            direction = "LONG" if size > 0 else "SHORT"
            lines.append(
                f"\n{position.get('coin', '?')} | {direction} | اندازه: {abs(size)}"
                f"\nورود: {_money(position.get('entryPx'))} | لیکوییدیشن: {_money(position.get('liquidationPx'))}"
                f"\nاهرم: {(position.get('leverage') or {}).get('value', '?')}x"
                f" | PnL شناور: {_money(position.get('unrealizedPnl'))}"
            )
    notify("\n".join(lines))


def send_hyperliquid_orders(client: HyperliquidClient, address: str | None) -> None:
    if not address:
        notify("برای اتصال خواندنی Hyperliquid، متغیر HL_ACCOUNT_ADDRESS را در GitHub Actions تنظیم کن.")
        return
    orders = client.get_open_orders(address)
    if not orders:
        notify(f"در Hyperliquid ({client.environment.upper()}) سفارش بازی وجود ندارد.")
        return
    lines = [f"📋 سفارش‌های باز Hyperliquid | {client.environment.upper()} | فقط خواندنی"]
    for order in orders[:15]:
        side = "BUY" if order.get("side") == "B" else "SELL"
        lines.append(
            f"\n{order.get('coin', '?')} | {side} | {order.get('orderType', '?')}"
            f"\nقیمت: {order.get('limitPx', '?')} | اندازه باقیمانده: {order.get('sz', '?')}"
            f" | Trigger: {order.get('triggerPx', '?')} | ID: {order.get('oid', '?')}"
        )
    notify("\n".join(lines))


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


def _load_symbol_mapping() -> dict[str, str]:
    raw = os.getenv("LBANK_SYMBOL_MAP", "{}")
    try:
        mapping = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise RuntimeError("LBANK_SYMBOL_MAP must be valid JSON") from exc
    if not isinstance(mapping, dict) or any(
        not isinstance(k, str) or not isinstance(v, str) for k, v in mapping.items()
    ):
        raise RuntimeError("LBANK_SYMBOL_MAP must be a JSON object of source-symbol to LBank-symbol strings")
    return mapping


def send_position_size(store: SignalStore, lbank: LBankClient,
                       source_symbol: str | None) -> None:
    if not source_symbol:
        notify("نماد سیگنال را مشخص کن؛ نمونه: /size PF_XBTUSD")
        return
    mapping = _load_symbol_mapping()
    instruments = lbank.get_instruments("linear")
    exchange_symbol = lbank.resolve_symbol(source_symbol, mapping, instruments)
    if not exchange_symbol:
        notify(
            f"برای {source_symbol} نگاشت تأییدشده‌ای در LBANK_SYMBOL_MAP وجود ندارد "
            "یا قرارداد با دارایی پایه/وضعیت آنلاین مطابقت ندارد. ابتدا /candidates را بررسی کن."
        )
        return

    signal = next(
        (item for item in store.list_signals(100) if item.get("symbol") == source_symbol),
        None,
    )
    if not signal:
        notify(f"سیگنال ذخیره‌شده‌ای برای {source_symbol} پیدا نشد.")
        return

    instrument = next((item for item in instruments
                       if item.get("symbol", "").upper() == exchange_symbol.upper()), None)
    if not instrument:
        notify("مشخصات قرارداد از فهرست زنده LBank پیدا نشد.")
        return
    wallet_info = lbank.get_wallet_info("linear")
    quote_coin = str(instrument.get("quoteCoin", "")).upper()
    wallet = next((item for item in wallet_info["currencyWalletList"]
                   if str(item.get("currency", "")).upper() == quote_coin), None)
    if not wallet:
        notify(f"کیف پول تسویه {quote_coin or 'نامشخص'} در حساب Futures پیدا نشد.")
        return

    settings = lbank.get_positions(symbol=exchange_symbol)
    if not settings:
        notify("تنظیمات اهرم و مارجین قرارداد از LBank قابل‌خواندن نبود؛ محاسبه متوقف شد.")
        return
    setting = settings[0]
    actual_leverage = str(setting.get("leverage", ""))
    account_mode = str(setting.get("accountMode", ""))
    if account_mode.upper() != "ISOLATED" or actual_leverage not in {"10", "10.0"}:
        notify(
            f"محاسبه متوقف شد: تنظیم فعلی {exchange_symbol} برابر اهرم {actual_leverage or '?'}x "
            f"و حالت {account_mode or '?'} است؛ سیاست محاسبه HUB اهرم 10x و ISOLATED است. "
            "این ربات تنظیمات صرافی را تغییر نمی‌دهد."
        )
        return

    try:
        sizing = calculate_exchange_position(
            equity=wallet.get("equity", 0),
            entry=signal["entry"],
            stop_loss=signal["stop_loss"],
            instrument=instrument,
            leverage=10,
            risk_fraction="0.01",
            available_balance=wallet.get("availableBalance", 0),
        )
    except (KeyError, TypeError, ValueError) as exc:
        notify(f"محاسبه حجم برای {source_symbol} ممکن نیست: {exc}")
        return

    notify(
        f"🧮 حجم پیشنهادی محاسباتی | {source_symbol} → {exchange_symbol}\\n"
        f"جهت: {signal.get('direction')} | ورود: {signal['entry']} | حد ضرر: {signal['stop_loss']}\\n"
        f"حجم: {sizing.quantity} | ارزش اسمی: {sizing.notional} {quote_coin}\\n"
        f"مارجین تخمینی: {sizing.margin_required} {quote_coin} | اهرم: 10x ISOLATED\\n"
        f"بودجه ریسک ۱٪: {sizing.risk_budget} | زیان تخمینی با ذخیره کارمزد/لغزش: {sizing.estimated_risk}\\n"
        "این فقط محاسبه است؛ هیچ سفارش یا تغییری در حساب ارسال نشده است."
    )


def send_contract_settings(lbank: LBankClient, symbol: str | None) -> None:
    if not symbol:
        notify("نماد قرارداد را مشخص کن؛ نمونه: /settings BTCUSDT")
        return
    rows = lbank.get_positions(symbol=symbol)
    if not rows:
        notify(f"اطلاعات تنظیمات قرارداد {symbol} از LBank دریافت نشد.")
        return
    item = rows[0]
    lines = [
        f"⚙️ تنظیمات حساب برای {symbol}",
        f"اهرم: {item.get('leverage', 'نامشخص')}x",
        f"حالت مارجین: {item.get('accountMode', 'نامشخص')}",
        f"حالت پوزیشن: {item.get('positionMode', 'نامشخص')} (0=تک‌جهته، 3=دوطرفه)",
        f"وضعیت پوزیشن: {item.get('positionStatus', 'بدون پوزیشن/نامشخص')}",
        "این دستور فقط می‌خواند و هیچ تنظیمی را تغییر نمی‌دهد.",
    ]
    notify("\\n".join(lines))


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


def handle_command(text: str, store: SignalStore, lbank: LBankClient,
                   hyperliquid: HyperliquidClient, hl_address: str | None) -> bool:
    parts = (text or "").strip().split(maxsplit=1)
    command = parts[0].split("@")[0].lower() if parts else ""
    argument = parts[1].strip().upper() if len(parts) > 1 else None
    if command in {"/start", "/help"}:
        notify(
            "NEXUS TRADE HUB\n"
            "/balance — موجودی حساب Futures\n"
            "/positions — پوزیشن‌های باز واقعی LBank\n"
            "/signals — آخرین سیگنال‌ها و وضعیت ثبت‌شده\n"
            "/contracts [page|SYMBOL] — فهرست قراردادها؛ ۱۲ مورد در هر صفحه\n"
            "/candidates PF_SYMBOL — نامزدهای احتمالی تطبیق نماد\n"
            "/openorders [SYMBOL] — سفارش‌های باز واقعی\n"
            "/orders — تاریخچه سفارش‌های هفت روز اخیر\n"
            "/trades SYMBOL — اجراهای واقعی هفت روز اخیر\n"
            "/order ORDER_ID — جزئیات سفارش\n"
            "/report — گزارش موجودی، پوزیشن‌ها و سیگنال‌ها\n"
            "/hl_balance — موجودی و پوزیشن‌های Hyperliquid (فقط خواندنی)\n"
            "/hl_positions — پوزیشن‌های باز Hyperliquid (فقط خواندنی)\n"
            "/hl_orders — سفارش‌های باز Hyperliquid (فقط خواندنی)"
        )
    elif command in {"/balance", "/positions", "/signals", "/report", "/contracts", "/orders",
                     "/candidates", "/openorders", "/trades", "/order", "/settings", "/size",
                     "/hl_balance", "/hl_positions", "/hl_orders"}:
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
            if command == "/candidates":
                send_mapping_candidates(lbank, argument)
            if command == "/openorders":
                send_open_orders(lbank, argument)
            if command == "/trades":
                send_trade_history(lbank, argument)
            if command == "/order":
                send_order_detail(lbank, argument)
            if command == "/settings":
                send_contract_settings(lbank, argument)
            if command == "/size":
                send_position_size(store, lbank, argument)
            if command in {"/hl_balance", "/hl_positions"}:
                send_hyperliquid_account(hyperliquid, hl_address,
                                         include_positions=(command == "/hl_positions"))
            if command == "/hl_orders":
                send_hyperliquid_orders(hyperliquid, hl_address)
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
    hyperliquid = HyperliquidClient(environment=os.getenv("HL_ENV", "testnet"))
    hl_address = os.getenv("HL_ACCOUNT_ADDRESS", "").strip() or None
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
                handle_command(text, store, lbank, hyperliquid, hl_address)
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
