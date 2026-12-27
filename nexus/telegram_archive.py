"""Append-only archive of successfully delivered Telegram reports and chart images.

Each delivery gets a unique GitHub Contents path, avoiding shared-file write races
between the independent NEXUS engines. Archive failures never block Telegram delivery.
"""
from __future__ import annotations

import base64
import json
import os
import time
import uuid
from datetime import datetime, timezone
from typing import Any

import requests

GITHUB_API = "https://api.github.com"
TIMEOUT = 35


def archive_telegram_delivery(
    *,
    kind: str,
    text: str = "",
    caption: str = "",
    telegram_result: dict[str, Any] | None = None,
    image_bytes: bytes | None = None,
    image_name: str | None = None,
    source: str = "nexus",
) -> bool:
    """Persist one successful Telegram delivery as metadata plus optional original image."""
    token = os.environ.get("GITHUB_TOKEN", "")
    repository = os.environ.get("GITHUB_REPOSITORY", "javidiiran/nexus-futures")
    if not token or not repository:
        print("Telegram archive skipped: GitHub credentials unavailable.", flush=True)
        return False

    result = telegram_result if isinstance(telegram_result, dict) else {}
    sent_at = datetime.now(timezone.utc).isoformat()
    day = sent_at[:10].replace("-", "/")
    delivery_id = f"{datetime.now(timezone.utc).strftime('%H%M%S%f')}-{uuid.uuid4().hex[:12]}"
    base = f"data/telegram_archive/{day}/{delivery_id}"
    image_path = None

    headers = {
        "Authorization": f"Bearer {token}",
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28",
    }

    def put_file(path: str, raw: bytes, message: str) -> None:
        last_error: Exception | None = None
        for attempt in range(3):
            try:
                response = requests.put(
                    f"{GITHUB_API}/repos/{repository}/contents/{path}",
                    headers=headers,
                    json={
                        "message": message,
                        "content": base64.b64encode(raw).decode("ascii"),
                        "branch": "main",
                    },
                    timeout=TIMEOUT,
                )
                if response.status_code == 429 or response.status_code >= 500:
                    last_error = RuntimeError(
                        f"GitHub archive API returned HTTP {response.status_code}: {response.text[:300]}"
                    )
                    if attempt < 2:
                        time.sleep(2 ** attempt)
                        continue
                response.raise_for_status()
                return
            except requests.RequestException as exc:
                last_error = exc
                if attempt < 2:
                    time.sleep(2 ** attempt)
                    continue
                raise
        if last_error:
            raise last_error

    try:
        if image_bytes:
            safe_name = os.path.basename(image_name or "telegram-photo.png")
            image_path = f"{base}.image.{safe_name}"
            put_file(image_path, image_bytes, f"Archive Telegram report image {delivery_id}")

        message = {
            "schema_version": "nexus.telegram.delivery.v1",
            "delivery_id": delivery_id,
            "sent_at": sent_at,
            "source": source,
            "kind": kind,
            "text": text,
            "caption": caption,
            "telegram_message_id": result.get("message_id"),
            "telegram_date": result.get("date"),
            "telegram_chat_id": (result.get("chat") or {}).get("id"),
            "image_path": image_path,
        }
        put_file(
            f"{base}.json",
            json.dumps(message, ensure_ascii=False, indent=2).encode("utf-8"),
            f"Archive Telegram {kind} delivery {delivery_id}",
        )
        print(f"Telegram archive saved: {base}.json", flush=True)
        return True
    except Exception as exc:
        print(
            f"Telegram archive write failed (delivery was already sent): "
            f"{type(exc).__name__}: {exc}",
            flush=True,
        )
        return False
