# NEXUS TRADE HUB

Independent automated-trading hub. Current rollout is **signal intake and risk calculation only**; live order placement remains disabled until the LBank contract mapping, API permissions, and end-to-end safety tests are verified.

## Current configuration
- Signal source: BTC-Log Telegram channel
- Execution venue: LBank Futures (adapter is intentionally disabled)
- Risk budget: 1% of configured LBank account equity per accepted signal
- Default leverage: 10x
- Margin mode target: isolated
- Branch: main only

## Telegram setup
Configure repository Actions secrets:
- `TELEGRAM_BOT_TOKEN`: bot token used by this service to receive updates and send notifications
- `TELEGRAM_CHAT_ID`: destination chat for HUB notifications
- `BTC_LOG_CHAT_ID`: source channel/group chat ID where BTC-Log posts signals; add this bot to that channel/group and grant permission to read posts

The bot must be able to receive channel posts. The listener polls Telegram using `getUpdates`; do not configure a webhook for the same bot while polling is enabled.

## LBank secrets (not used for live orders yet)
- `LBANK_API_KEY`
- `LBANK_API_SECRET`

Do not enable withdrawals. Never commit credentials.

## Operation
GitHub Actions runs the Telegram listener every five minutes for a short polling window. It parses only new messages from the configured BTC-Log source, stores a durable local SQLite ledger in the runner workspace, and reports accepted/rejected signal details. For production-grade durable deduplication across ephemeral runners, configure a persistent database before enabling live trading.

## Safety
- Live order placement is deliberately disabled.
- The portfolio report (SL/TP touched) is informational only; LBank position state must be the source of truth before any close action.
- Risk sizing uses entry-to-stop distance and reduces size for fee/slippage reserve.
- No order is sent if required fields, contract mapping, account equity, or exchange constraints are missing.
