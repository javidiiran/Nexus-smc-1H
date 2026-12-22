# NEXUS Engine 2 — Preserved Historical Replay Baseline

This note is an immutable reference summary for comparison with the new 50-coin swing reach/cross diagnostic. Do not overwrite or merge these numbers into the new study; report them as a separate earlier experiment.

## Earlier 1H structure replay (52 assets)

- 239 closed 1H candles per asset (approximately 10 days).
- 12,428 candles processed; 0 data errors.
- 1,013 active support/resistance zones identified.
- 4 confirmed triggers:
  - XRP long — 10 Dec 2026, 22:30 Tehran.
  - ZEC long — 11 Dec 2026, 00:30 Tehran.
  - AAVE long — 11 Dec 2026, 06:30 Tehran.
  - BNB short — 12 Dec 2026, 01:30 Tehran.
- Trigger confirmation was recorded only after the confirming 1H candle closed (one hour after its opening time).
- This replay did not calculate post-trigger returns, reconstruct historical BTC daily direction, or test 4H alignment. Four triggers were insufficient to judge detector quality.

## Earlier Binance swing-coincidence replay (separate experiment)

- 168 1H candles (approximately 7 days), 52 altcoins.
- 28 BTC swing events.
- 74.9% directional swing coincidence; on the 9 large coins, 77.8%.
- BTC swing confirmation used 3 left + 3 right candles and a reaction threshold of at least 0.65 ATR, with a 0–6 hour matching window.
- This is directional event coincidence, not trade win rate or profitability.

## Earlier Kraken 50-coin event study (separate experiment)

- 240-hour lookback.
- Zone-gated: 245 observations; mean directional follow-through +0.287% at 6h, +0.7906% at 12h, and -0.7569% at 24h; 24h positive rate 49.39%.
- Daily-rank/no-zone comparison: 360 observations; +0.161% at 6h, +0.2355% at 12h, and -0.8994% at 24h; 24h positive rate 44.17%.
- Descriptive observations only. Not independent trades and not evidence of profitability; fees, slippage, funding, and actual Engine 3 entries/exits were not modeled.

## Current task kept separate

The new study classifies the latest confirmed 1H swing per coin as not reached, touched and reacted, touched without reaction, or crossed/invalidated. It is a 30-day causal timing diagnostic. It does not replace these earlier results and does not modify production Engine 2.
