# NEXUS TRADE HUB

Independent Telegram-to-LBank Futures monitoring hub.

## Current operating scope

- Signal source: BTC-Log Telegram channel.
- Destination: the HUB Telegram chat.
- Exchange: LBank Futures (V3, read-only account/position queries).
- Risk policy target: 1% of configured account equity per accepted signal.
- Default leverage target: 10x; isolated margin is the intended mode.
- Default branch: `main` only.
- Live order placement: **disabled**. Signals are recorded as received, never labeled traded until an exchange order and position are independently reconciled.

## Telegram commands

Send these commands in the configured HUB destination chat:

- `/start` or `/help`: command guide.
- `/balance`: live Futures wallet equity, wallet balance, available balance, margin balance, frozen amount, and account margin mode by currency.
- `/positions`: current LBank Futures positions, entry/mark prices, exchange SL/TP, unrealized PnL, and initial margin.
- `/settings SYMBOL`: read-only leverage, margin mode, and position mode for a contract (including when no position is open).
- `/size PF_SYMBOL`: calculates a risk-limited quantity using the latest saved signal, explicit symbol mapping, LBank equity/available balance, contract quantity increment and minimums, and verified 10x isolated settings. It never places an order.
- `/signals`: latest 20 received signals and their explicit lifecycle status.
- `/contracts [page|SYMBOL]`: live linear-contract metadata; 12 contracts per page, or one requested symbol.
- `/candidates PF_SYMBOL`: informational base-asset matches for a Kraken Futures source symbol. This is not an approved mapping.
- `/openorders [SYMBOL]`: currently open LBank Futures orders.
- `/orders`: historical orders from the last seven days.
- `/trades SYMBOL`: actual execution records for a symbol over the last seven days.
- `/order ORDER_ID`: order detail by LBank order ID.
- `/report`: balance, positions, and signal ledger.

A BTC-Log signal is initially recorded as `received` / `not_submitted`. The bot does not claim that it was traded. TP/SL completion is not inferred from BTC-Log portfolio commentary; it must be reconciled against LBank order/position history before a signal can be marked `closed_tp` or `closed_sl`.

## GitHub Actions

- `NEXUS Trade Hub Listener` runs every five minutes and can also be started manually.
- Runs are serialized to prevent overlapping Telegram polling.
- The SQLite ledger is restored/saved through GitHub Actions cache. This is best-effort persistence, not a guaranteed permanent database; cache eviction or GitHub cache failure can interrupt offset/history continuity. Do not enable live execution on this persistence layer.
- Unit tests run before the listener starts.
- `پاکسازی یک‌جای سوابق Actions` is a manual destructive action. It requires the exact confirmation string `DELETE_ALL_HISTORY`, deletes repository Actions artifacts and completed workflow runs, and cancels active runs. The cleanup run itself is preserved because GitHub does not allow a workflow to delete its own in-progress run; run cleanup again later to remove runs that were cancelled during the first pass.

## Required repository Actions secrets

- `TELEGRAM_BOT_TOKEN`: Telegram bot token.
- `TELEGRAM_CHAT_ID`: destination chat ID for commands and notifications.
- `BTC_LOG_CHAT_ID`: source BTC-Log channel/group ID.
- `LBANK_API_KEY`: LBank V3 API key with Futures read/query permission.
- `LBANK_API_SECRET`: matching LBank V3 secret.
- `LBANK_SYMBOL_MAP` (optional until sizing is used): JSON object of manually reviewed mappings, e.g. `{"PF_XBTUSD":"BTCUSDT"}`. Never add a mapping until quote/settlement currency, contract type, quantity unit, and price behavior are confirmed.

Add the bot to the BTC-Log source channel/group and grant it permission to receive channel posts. Do not configure a webhook for the same bot while this service uses `getUpdates` polling.

For LBank API keys, use read-only/query permissions only. Never grant withdrawal permission. Do not expose credentials in commits or Telegram messages.

## LBank API and live-trading gate

The adapter follows LBank's V3 signed-request format and implements read-only Futures wallet balance, positions, contract metadata, current open orders, order details, historical orders, and trade-history queries. The Telegram interface exposes contract pagination, candidate base-asset matching, open orders, seven-day executions, and individual order details. POST request bodies are serialized once and the exact transmitted bytes are used for signature generation. LBank's current V3 documentation states that order placement is beta-gated and may return `1710018` unless LBank enables endpoint access. In addition, BTC-Log symbols such as `PF_XBTUSD` are not automatically mapped to LBank V3 contract symbols. The `/candidates PF_XBTUSD` helper only suggests online linear contracts with the same base asset (normalizing Kraken XBT to BTC); it does not approve a mapping. Quote/settlement currency, contract specification, quantity unit, and economic equivalence still require manual review. Source-to-LBank mappings must be explicitly configured and checked against online contract metadata; the code deliberately does not infer mappings such as PF_XBTUSD to BTCUSDT. The `/size` calculator uses decimal arithmetic, rounds quantity down to LBank's documented quantity increment, checks minimum quantity/value and available margin, and caps estimated risk at 1% including fee/slippage reserves. It requires a manually supplied `LBANK_SYMBOL_MAP` entry and verifies the contract base asset, 10x leverage, and ISOLATED mode before displaying a suggested size. This is a sizing estimate, not a guarantee of realized loss. Order placement, fill reconciliation, TP/SL closure classification, and end-to-end sandbox/live verification remain mandatory before any real order feature can be enabled.

No order is sent by this repository. The `place_order` method intentionally fails closed.

## Risk calculation

The sizing module calculates a theoretical position size using entry-to-stop distance, a maximum 1% equity risk budget, and fee/slippage reserve. It does not submit an order or guarantee realized loss will remain within 1% (gaps, slippage, funding, liquidation, and execution constraints can change the result).

## Local tests

```bash
python -m pip install -r requirements.txt
python -m unittest discover -s tests -v
```

## Hyperliquid (read-only phase)

The HUB includes an independent Hyperliquid read-only adapter. It defaults to Testnet and does not implement private-key signing, leverage changes, order placement, cancellation, or transfers.

Configure these optional GitHub Actions repository variables:
- HL_ACCOUNT_ADDRESS: public master-account address (use the master address, not an agent-wallet address).
- HL_ENV: testnet by default; set to mainnet only deliberately.

Telegram commands:
- /hl_balance: account value, margin used, and withdrawable balance.
- /hl_positions: account value and open positions.
- /hl_orders: open orders.

The integration only calls the public /info endpoint. No Hyperliquid private key or agent wallet is required for this read-only phase. Agent-wallet approval and signed Testnet order testing are not enabled.
