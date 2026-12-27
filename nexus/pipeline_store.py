"""Atomic JSON handoff storage for the three independent NEXUS engines."""
from __future__ import annotations

import base64
import gzip
import json
import time
from typing import Any

import requests

API = "https://api.github.com"
BRANCH = "main"
TIMEOUT = 35
_ENCODING_KEY = "_nexus_storage_encoding"


def encode_value(value: Any, compress: bool = False) -> Any:
    if not compress:
        return value
    raw = json.dumps(value, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    packed = gzip.compress(raw, compresslevel=6, mtime=0)
    return {
        _ENCODING_KEY: "gzip+base64",
        "data": base64.b64encode(packed).decode("ascii"),
    }


def decode_value(value: Any) -> Any:
    if isinstance(value, dict) and value.get(_ENCODING_KEY) == "gzip+base64":
        packed = base64.b64decode(value.get("data") or "", validate=True)
        return json.loads(gzip.decompress(packed).decode("utf-8"))
    return value


def _headers(token: str) -> dict[str, str]:
    return {
        "Accept": "application/vnd.github+json",
        "Authorization": f"Bearer {token}",
        "X-GitHub-Api-Version": "2022-11-28",
    }


def load_json(path: str, token: str, repository: str,
              default: Any = None) -> tuple[Any, str | None]:
    if not token or not repository:
        raise RuntimeError("GITHUB_TOKEN and GITHUB_REPOSITORY are required for NEXUS engine handoffs.")
    response = requests.get(
        f"{API}/repos/{repository}/contents/{path}",
        headers=_headers(token), params={"ref": BRANCH}, timeout=TIMEOUT,
    )
    if response.status_code == 404:
        return default, None
    response.raise_for_status()
    payload = response.json()
    encoded = payload.get("content") or ""
    if not encoded.strip():
        # GitHub's Contents API omits inline content for files larger than 1 MB.
        # Engine 1's compressed OHLCV snapshot can exceed that limit, so fetch
        # the same immutable blob by SHA rather than treating it as missing.
        blob_sha = payload.get("sha")
        if not blob_sha:
            raise RuntimeError(f"GitHub returned neither inline content nor a blob SHA for NEXUS handoff {path}.")
        blob_response = requests.get(
            f"{API}/repos/{repository}/git/blobs/{blob_sha}",
            headers=_headers(token), timeout=TIMEOUT,
        )
        blob_response.raise_for_status()
        blob_payload = blob_response.json()
        encoded = blob_payload.get("content") or ""
        if not encoded.strip():
            raise RuntimeError(f"GitHub returned no blob content for NEXUS handoff {path}.")
    raw = base64.b64decode(encoded).decode("utf-8")
    return decode_value(json.loads(raw)), payload.get("sha")


def save_json(path: str, value: Any, token: str, repository: str,
              message: str, attempts: int = 6, compress: bool = False) -> str:
    """Write one engine-owned file, refreshing its blob SHA after concurrent branch updates."""
    if not token or not repository:
        raise RuntimeError("GITHUB_TOKEN and GITHUB_REPOSITORY are required for NEXUS engine handoffs.")
    url = f"{API}/repos/{repository}/contents/{path}"
    stored_value = encode_value(value, compress=compress)
    encoded = base64.b64encode(
        json.dumps(stored_value, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    ).decode("ascii")
    for attempt in range(attempts):
        current = requests.get(
            url, headers=_headers(token), params={"ref": BRANCH}, timeout=TIMEOUT,
        )
        if current.status_code == 404:
            sha = None
        else:
            current.raise_for_status()
            sha = current.json().get("sha")
            existing_content = current.json().get("content") or ""
            if existing_content.strip():
                try:
                    existing = json.loads(base64.b64decode(existing_content).decode("utf-8"))
                    if existing == stored_value:
                        return str(sha or "")
                except (ValueError, json.JSONDecodeError):
                    pass
        body = {
            "message": message,
            "content": encoded,
            "branch": BRANCH,
        }
        if sha:
            body["sha"] = sha
        saved = requests.put(url, headers=_headers(token), json=body, timeout=TIMEOUT)
        if saved.status_code in (409, 422) and attempt < attempts - 1:
            time.sleep(0.5 * (attempt + 1))
            continue
        saved.raise_for_status()
        result_sha = (saved.json().get("content") or {}).get("sha")
        if not result_sha:
            raise RuntimeError(f"GitHub did not confirm persistence of {path}.")
        return str(result_sha)
    raise RuntimeError(f"Could not persist {path} after {attempts} concurrent-write retries.")
