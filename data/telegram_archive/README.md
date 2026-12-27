# NEXUS Telegram Delivery Archive

This directory stores successfully delivered Telegram report messages and the original chart image bytes.

- One JSON metadata record is written per delivered text message or photo.
- Photo records point to a sibling `.image.<filename>` file containing the exact bytes uploaded to Telegram.
- Records are append-only and grouped by UTC date: `YYYY/MM/DD/`.
- Each record includes delivery time, source sender, message kind, report text or caption, Telegram message ID/date, and image path when applicable.
- Archive writes happen only after Telegram confirms delivery. An archive-storage failure is logged and does not interrupt report delivery.
- The archive is readable from the GitHub repository tree and can be reviewed in later NEXUS maintenance sessions.

The archive begins with deliveries made after this feature was deployed. Telegram's Bot API does not provide a history endpoint for backfilling arbitrary older outgoing bot messages.
