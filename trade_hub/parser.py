from __future__ import annotations

import hashlib
import re
from typing import Any

NUMBER = r"[-+]?(?:\d+\.?\d*|\.\d+)"


def parse_message(text: str, message_id: int | None = None,
                  chat_id: int | str | None = None, date: int | None = None) -> dict[str, Any] | None:
    body = text or ""
    # Signal format used by BTC-Log: PF_SYMBOL | ... | ستاپ BUY/SELL.
    signal_line = next((line for line in body.splitlines()
                        if re.search(r"\bPF_[A-Z0-9]+USD\b", line)
                        and re.search(r"ستاپ\s+(BUY|SELL)", line, re.I)), None)
    if signal_line:
        symbol_match = re.search(r"\b(PF_[A-Z0-9]+USD)\b", signal_line)
        side_match = re.search(r"ستاپ\s+(BUY|SELL)", signal_line, re.I)
        entry = re.search(rf"قیمت ورود\s*:\s*({NUMBER})", body)
        stop = re.search(rf"حد ضرر\s*:\s*({NUMBER})", body)
        target = re.search(rf"حد سود\s*:\s*({NUMBER})", body)
        if not all((symbol_match, side_match, entry, stop, target)):
            return None
        symbol = symbol_match.group(1).upper()
        direction = side_match.group(1).upper()
        entry_value, stop_value, target_value = map(float, (entry.group(1), stop.group(1), target.group(1)))
        if min(entry_value, stop_value, target_value) <= 0:
            return None
        if direction == "BUY" and not stop_value < entry_value < target_value:
            return None
        if direction == "SELL" and not target_value < entry_value < stop_value:
            return None
        identity = f"{chat_id}:{message_id}" if chat_id is not None and message_id is not None else body
        signal_id = hashlib.sha256(identity.encode("utf-8")).hexdigest()[:24]
        return {
            "kind": "signal", "source": "BTC-Log", "signal_id": signal_id,
            "symbol": symbol, "direction": direction, "entry": entry_value,
            "stop_loss": stop_value, "take_profit": target_value,
            "telegram_chat_id": str(chat_id or ""), "telegram_message_id": message_id,
            "telegram_date": date,
        }

    # Portfolio status reports are stored as observations, never treated as execution commands.
    if "حد ضرر:" in body and "ورود:" in body and "حد سود:" in body:
        rows = []
        for block in re.split(r"─{3,}", body):
            symbol = re.search(r"\b(PF_[A-Z0-9]+USD)\b", block)
            entry = re.search(rf"ورود\s*:\s*({NUMBER})", block)
            sl = re.search(r"حد ضرر\s*:\s*(لمس شد|لمس نشده)", block)
            tp = re.search(r"حد سود\s*:\s*(لمس شد|لمس نشده)", block)
            if symbol and entry:
                rows.append({
                    "symbol": symbol.group(1), "entry": float(entry.group(1)),
                    "stop_touched": bool(sl and sl.group(1) == "لمس شد"),
                    "take_profit_touched": bool(tp and tp.group(1) == "لمس شد"),
                })
        if rows:
            identity = f"{chat_id}:{message_id}" if chat_id is not None and message_id is not None else body
            return {"kind": "portfolio_report",
                    "report_id": hashlib.sha256(identity.encode("utf-8")).hexdigest()[:24],
                    "rows": rows, "telegram_chat_id": str(chat_id or ""),
                    "telegram_message_id": message_id, "telegram_date": date}
    return None
