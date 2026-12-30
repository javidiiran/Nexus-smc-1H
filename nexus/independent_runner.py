"""Independent NEXUS Engine 1/2 processes.

Engine 1 publishes market snapshots. Engine 2 selects and retains up to 20
BTC-permitted 1H pullback-continuation candidates using 1H RSI and fatigue,
then monitors the original 5M entry trigger and publishes final signals.
No orders are sent.
"""
from __future__ import annotations

import argparse
import hashlib
from math import ceil, isfinite
import json
import os
from io import BytesIO
import time
import uuid
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo
from typing import Any

import requests

from .engine1 import MarketIntelligenceEngine
from .engine2 import (
    TrendIntelligenceEngine, _hourly_candles, _hourly_candles_fresh,
    _quarter_hour_candles, _quarter_hour_candles_fresh, _hourly_trend_direction,
    _continuation_opportunity_score, _number, _smc_breakout_time_ms,
    BTC_PERMISSION_WINDOW_MS, ONE_HOUR_MS,
)
from .engine2_signals import EntryTradePlanner, _valid_entry_zone
from .fatigue_guard import evaluate_hourly_fatigue
from .pipeline_store import load_json, save_json
from .telegram_archive import archive_telegram_delivery
from .market_data import KrakenPublicClient
from .btc_regime import analyze_btc_market_regime
from .engine1 import _closed_candles, _snapshot, _returns, _rsi_signal_pair

ENGINE1_PATH = "data/engine1_latest.json"
ENGINE1_STATE_PATH = "data/engine1_state.json"
ENGINE2_PATH = "data/engine2_candidates.json"
ENGINE2_FILTER_REPORT_PATH = "data/engine2_filter_report.json"
ENGINE2_SIGNAL_STATE_PATH = "data/engine3_state.json"
ENGINE2_SIGNAL_ARCHIVE_PATH = "data/engine3_signal_archive.json"
ENGINE2_SIGNAL_PENDING_DELIVERY_PATH = "data/engine3_pending_signal_deliveries.json"
ENGINE2_SIGNAL_STATUS_PATH = "data/engine3_status.json"

SESSION_SECONDS = {"engine1": 340 * 60, "engine2": 340 * 60}
INTERVALS = {"engine1": 10 * 60, "engine2": 30}
MAX_ENGINE1_AGE_SECONDS = 15 * 60
MAX_ENGINE2_HANDOFF_AGE_SECONDS = 15 * 60
MAX_ACTIVE_CANDIDATES = 10
SELECTION_POLICY_VERSION = "healthy_daily_trend_1h_pullback_base_equal_weight_hourly_adx_er_24h_position_top10_60m_v4"
MAX_SIGNAL_LEVEL_EXTENSION_ATR = 0.75
BTC_SYMBOL = "PF_XBTUSD"
API = "https://api.telegram.org"

ENGINE2_SIGNAL_STATUS_PUBLISH_INTERVAL_SECONDS = 120
_LAST_ENGINE2_SIGNAL_STATUS_SIGNATURE: str | None = None
_LAST_ENGINE2_SIGNAL_STATUS_PUBLISHED_AT = 0.0
_LAST_SIGNAL_TOUCH_SCAN_AT: dict[str, float] = {}


def _engine2_signal_status_signature(document: dict[str, Any]) -> str:
    """Fingerprint actionable status, excluding clocks and frequently moving prices."""
    plans = []
    for plan in document.get("plans") or []:
        condition = plan.get("condition_status") or {}
        plans.append({
            "candidate_id": plan.get("candidate_id"),
            "symbol": plan.get("symbol"),
            "direction": plan.get("direction"),
            "status": plan.get("status"),
            "signal_gate_status": plan.get("signal_gate_status"),
            "15m": bool((plan.get("15m_trigger") or {}).get("raw_confirmed", (plan.get("15m_trigger") or {}).get("confirmed"))),
            "5m": bool((plan.get("5m_alignment") or {}).get("raw_confirmed", (plan.get("5m_alignment") or {}).get("confirmed"))),
            "1m": bool((plan.get("1m_macd_alignment") or {}).get("raw_confirmed", (plan.get("1m_macd_alignment") or {}).get("confirmed"))),
            "15m_sequence": bool((plan.get("15m_trigger") or {}).get("sequence_passed")),
            "5m_sequence": bool((plan.get("5m_alignment") or {}).get("sequence_passed")),
            "1m_sequence": bool((plan.get("1m_macd_alignment") or {}).get("sequence_passed")),
            "15m_smc_breakout": bool((plan.get("15m_smc_breakout") or {}).get("confirmed")),
            "15m_macd_cross": bool(plan.get("15m_macd_line_signal_cross")),
            "5m_macd_cross": bool(plan.get("5m_macd_line_signal_cross")),
            "btc_direction_matches": condition.get("btc_direction_matches"),
            "entry_setup_confirmed": plan.get("entry_setup_confirmed"),
            "live_price_inside_entry_zone": plan.get("live_price_inside_entry_zone"),
            "live_price_in_level_entry_window": plan.get("live_price_in_level_entry_window"),
            "level_position": (plan.get("level_position") or {}).get("state"),
            "signal_delivery_status": plan.get("signal_delivery_status"),
            "resolution_reason": plan.get("resolution_reason"),
        })
    gate = document.get("btc_gate") or {}
    freshness = document.get("report_freshness") or {}
    signature = {
        "reason": document.get("reason"),
        "source_engine2_generated_at": document.get("source_engine2_generated_at"),
        "source_engine1_generated_at": document.get("source_engine1_generated_at"),
        "btc_gate": {
            "active": gate.get("active"),
            "direction": gate.get("direction"),
            "stage": gate.get("stage"),
            "hourly_fatigue_status": (gate.get("hourly_fatigue_guard") or {}).get("status"),
            "hourly_fatigue_blocked": (gate.get("hourly_fatigue_guard") or {}).get("blocked"),
            "rsi_1h_allowed": (gate.get("rsi_1h") or {}).get("allowed"),
            "rsi_1h_value": (gate.get("rsi_1h") or {}).get("value"),
            "rsi_1h_signal": (gate.get("rsi_1h") or {}).get("signal"),
            "smc_15m_confirmation": {
                "direction": (gate.get("smc_15m_confirmation") or {}).get("direction"),
                "aligned_with_30m": (gate.get("smc_15m_confirmation") or {}).get("aligned_with_30m"),
            },
        },
        "candidate_count": document.get("candidate_count"),
        "setup_ready_count": document.get("setup_ready_count"),
        "waiting_confirmation_count": document.get("waiting_confirmation_count"),
        "signal_count": document.get("signal_count"),
        "new_signal_count": document.get("new_signal_count"),
        "pending_delivery_count": document.get("pending_delivery_count"),
        "complete": freshness.get("complete"),
        "levels_complete": freshness.get("levels_complete"),
        "plans": plans,
    }
    return json.dumps(signature, sort_keys=True, separators=(",", ":"), default=str)


def _refresh_telegram_market_window_button(
    document: dict[str, Any], token: str, repository: str
) -> None:
    """Refresh the final Telegram button from the latest Engine 2 market-window snapshot."""
    telegram_token = os.environ.get("TELEGRAM_BOT_TOKEN", "")
    if not token or not repository or not telegram_token:
        return
    try:
        # Use the exact snapshot just published by Engine 2. Re-reading GitHub
        # here can briefly return the previous cycle and leave a stale green/red button.
        engine2_document = document
        menu_state, _ = load_json(
            "data/telegram_menu_state.json", token, repository, default={}
        )
        message_id = (menu_state or {}).get("message_id") if isinstance(menu_state, dict) else None
        chat_id = (menu_state or {}).get("chat_id") if isinstance(menu_state, dict) else None
        if not message_id or not chat_id:
            return
        # Older menu-state records did not retain asset buttons. Do not edit
        # an unknown keyboard: replacing it would silently erase its controls.
        if "asset_buttons" not in (menu_state or {}):
            return
        preserved_asset_buttons = [
            [button] for button in (menu_state.get("asset_buttons") or [])
            if isinstance(button, dict)
            and str(button.get("callback_data") or "").startswith("asset_detail|")
        ]
        refreshed_keyboard = _telegram_inline_keyboard(engine2_document)
        payload = {
            "chat_id": chat_id, "message_id": message_id,
            "reply_markup": {"inline_keyboard": preserved_asset_buttons
                             + refreshed_keyboard.get("inline_keyboard", [])},
        }
        # The listener and Engine 2 are independent runners. Retry transient
        # Telegram/network failures so a single brief API hiccup cannot leave
        # the visible market-window button stale for the next whole cycle.
        response = None
        for attempt in range(3):
            try:
                response = requests.post(
                    f"{API}/bot{telegram_token}/editMessageReplyMarkup",
                    json=payload, timeout=30,
                )
                if response.status_code == 429 or response.status_code >= 500:
                    if attempt < 2:
                        retry_after = 1
                        try:
                            retry_after = int((response.json().get("parameters") or {}).get("retry_after", 1))
                        except (TypeError, ValueError, AttributeError):
                            pass
                        time.sleep(min(5, max(1, retry_after)))
                        continue
                break
            except requests.RequestException:
                if attempt >= 2:
                    raise
                time.sleep(2 ** attempt)
        if response is None:
            raise RuntimeError("Telegram market-window keyboard edit returned no response.")
        # Telegram returns HTTP 400 when the requested keyboard is already
        # identical; that is a successful no-op, not a failed refresh.
        if response.status_code == 400 and "message is not modified" in str(response.text).lower():
            return
        if not response.ok:
            raise RuntimeError(
                f"Telegram rejected market-window keyboard edit: "
                f"HTTP {response.status_code}: {str(response.text)[:500]}"
            )
        result = response.json()
        if not result.get("ok"):
            raise RuntimeError(f"Telegram rejected live menu refresh: {result}")
        print(
            f"Telegram market-window button refreshed on message {message_id}.",
            flush=True,
        )
    except Exception as exc:
        print(f"Telegram market-window button refresh skipped: {type(exc).__name__}: {exc}", flush=True)


def _save_engine2_signal_status_if_due(
    document: dict[str, Any], token: str, repository: str, message: str
) -> bool:
    """Publish changed actionable state immediately, otherwise refresh at most every 2 minutes."""
    global _LAST_ENGINE2_SIGNAL_STATUS_SIGNATURE, _LAST_ENGINE2_SIGNAL_STATUS_PUBLISHED_AT
    now_ts = utc_now().timestamp()
    signature = _engine2_signal_status_signature(document)
    changed = signature != _LAST_ENGINE2_SIGNAL_STATUS_SIGNATURE
    due = now_ts - _LAST_ENGINE2_SIGNAL_STATUS_PUBLISHED_AT >= ENGINE2_SIGNAL_STATUS_PUBLISH_INTERVAL_SECONDS
    if not changed and not due:
        _refresh_telegram_market_window_button(document, token, repository)
        return False
    save_json(ENGINE2_SIGNAL_STATUS_PATH, document, token, repository, message)
    _LAST_ENGINE2_SIGNAL_STATUS_SIGNATURE = signature
    _LAST_ENGINE2_SIGNAL_STATUS_PUBLISHED_AT = now_ts
    _refresh_telegram_market_window_button(document, token, repository)
    return True


def _save_engine2_signal_state_if_changed(
    document: dict[str, Any], previous: dict[str, Any], token: str, repository: str, message: str
) -> bool:
    """Avoid a GitHub commit when only the non-semantic updated_at clock changed."""
    comparable_new = {key: value for key, value in document.items() if key != "updated_at"}
    comparable_old = {key: value for key, value in previous.items() if key != "updated_at"}
    if comparable_new == comparable_old:
        return False
    save_json(ENGINE2_SIGNAL_STATE_PATH, document, token, repository, message)
    return True


def utc_now() -> datetime:
    return datetime.now(timezone.utc)


def parse_time(value: str | None) -> datetime | None:
    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        return parsed.replace(tzinfo=timezone.utc) if parsed.tzinfo is None else parsed
    except (TypeError, ValueError):
        return None




def _reconcile_symbol_signal_cooldowns(
    cooldowns: dict[str, Any], event_records: list[dict[str, Any]],
    now: datetime, cleared_at: str | None = None,
) -> dict[str, dict[str, Any]]:
    """Recover active per-symbol cooldowns from persisted signal records."""
    reconciled: dict[str, dict[str, Any]] = {}
    for raw_symbol, record in (cooldowns or {}).items():
        symbol = str(raw_symbol or "").strip().upper()
        if not symbol or not isinstance(record, dict):
            continue
        try:
            until_ts = float(record.get("until_ts", 0))
        except (TypeError, ValueError, OverflowError):
            until_ts = 0.0
        if until_ts > now.timestamp():
            reconciled[symbol] = dict(record)
    # Archive clearing is a display/history operation only. It must never
    # release a symbol's one-hour signal lock or permit a duplicate signal.
    for event in event_records or []:
        if not isinstance(event, dict):
            continue
        symbol = str(event.get("symbol") or "").strip().upper()
        from_resolution = (
            str(event.get("reason") or "") == "signal_issued"
            and bool(event.get("resolved_at"))
        )
        signal_time = parse_time(
            event.get("signal_at") or (event.get("resolved_at") if from_resolution else None)
        )
        if not symbol or signal_time is None:
            continue
        until_ts = signal_time.timestamp() + 60 * 60
        if until_ts <= now.timestamp():
            continue
        current = reconciled.get(symbol) or {}
        try:
            current_until = float(current.get("until_ts", 0))
        except (TypeError, ValueError, OverflowError):
            current_until = 0.0
        if until_ts > current_until:
            reconciled[symbol] = {
                "symbol": symbol,
                "signal_id": str(event.get("signal_id") or current.get("signal_id") or ""),
                "signal_at": signal_time.isoformat(),
                "until_ts": until_ts,
                "until": datetime.fromtimestamp(until_ts, tz=timezone.utc).isoformat(),
                "recovered_from_signal_record": True,
            }
    return reconciled


def _suppress_pending_signals_during_symbol_cooldown(
    events: list[dict[str, Any]], cooldowns: dict[str, Any], now_ts: float,
) -> bool:
    """Suppress queued events that are not the signal owning an active symbol lock."""
    changed = False
    for event in events:
        if not isinstance(event, dict) or event.get("delivery_status") not in (
            "pending", "charts_pending",
        ):
            continue
        symbol = str(event.get("symbol") or "").strip().upper()
        cooldown = (cooldowns or {}).get(symbol) or {}
        try:
            until_ts = float(cooldown.get("until_ts", 0))
        except (TypeError, ValueError, OverflowError):
            until_ts = 0.0
        if until_ts <= now_ts:
            continue
        locked_signal_id = str(cooldown.get("signal_id") or "")
        event_signal_id = str(event.get("signal_id") or "")
        if event_signal_id == locked_signal_id and locked_signal_id:
            continue
        event["delivery_status"] = "suppressed_symbol_cooldown"
        event["delivery_suppressed_reason"] = "another signal already owns this symbol's active one-hour cooldown"
        event["delivery_suppressed_at"] = utc_now().isoformat()
        changed = True
    return changed


def _reconcile_legacy_archive_pending_events(
    archive_events: list[dict[str, Any]],
    events: list[dict[str, Any]],
    cooldowns: dict[str, Any],
    now_ts: float,
) -> bool:
    """Recover legacy pending records without replaying the signal that owns an active lock."""
    pending_ids = {str(item.get("signal_id") or "") for item in events}
    changed_archive = False
    for legacy_event in archive_events:
        if legacy_event.get("delivery_status") not in ("pending", "charts_pending"):
            continue
        legacy_id = str(legacy_event.get("signal_id") or "")
        if legacy_id in pending_ids:
            continue
        symbol = str(legacy_event.get("symbol") or "").strip().upper()
        owner = (cooldowns or {}).get(symbol) or {}
        try:
            owner_until_ts = float(owner.get("until_ts", 0))
        except (TypeError, ValueError, OverflowError):
            owner_until_ts = 0.0
        if legacy_id and legacy_id == str(owner.get("signal_id") or "") and owner_until_ts > now_ts:
            legacy_event["delivery_status"] = "delivery_unknown"
            legacy_event["delivery_error"] = (
                "archive_pending_conflicts_with_persisted_signal_lock; automatic_replay_disabled"
            )
            legacy_event["delivery_reconciled_at"] = utc_now().isoformat()
            changed_archive = True
            continue
        events.append(dict(legacy_event))
        pending_ids.add(legacy_id)
    return changed_archive


def _trigger_event_time_ms(trigger: dict[str, Any] | None) -> int | None:
    try:
        item = trigger or {}
        raw = item.get("trigger_candle_close_time_ms")
        if raw is None:
            raw = item.get("trigger_candle_time_ms")
        value = int(float(raw))
    except (TypeError, ValueError, OverflowError):
        return None
    return value * 1000 if value < 10_000_000_000 else value



def _market_data_is_incomplete(asset: dict[str, Any]) -> bool:
    """Identify missing Engine 1 market fields that can be recovered from Kraken Futures."""
    if not isinstance(asset, dict) or asset.get("data_status") != "ok":
        return True
    frames = asset.get("timeframes") or {}
    if any((frames.get(tf) or {}).get("status") != "ok" for tf in ("1h", "4h")):
        return True
    if (asset.get("daily_trend") or {}).get("status") != "ok":
        return True
    if not isinstance(asset.get("last_price"), (int, float)) or asset.get("last_price") <= 0:
        return True
    derivatives = asset.get("derivatives") or {}
    return not isinstance(derivatives.get("quote_volume_24h"), (int, float))


def supplement_missing_engine1_futures_data(context: dict[str, Any]) -> dict[str, Any]:
    """Recover missing per-contract 1H/4H/1D market fields directly from Kraken Futures.

    BTC's daily regime is also recovered when absent, but is never inferred from
    1H/4H data. If Futures cannot provide sufficient closed daily candles, Engine 2
    keeps the BTC gate closed.
    """
    if not isinstance(context, dict):
        return {"attempted": 0, "updated": 0, "failed": 0, "symbols": []}
    assets = context.get("assets") if isinstance(context.get("assets"), dict) else {}
    targets = [
        symbol for symbol, asset in assets.items()
        if _market_data_is_incomplete(asset)
    ]
    btc = context.get("btc") if isinstance(context.get("btc"), dict) else {}
    if _market_data_is_incomplete(btc):
        targets.append(BTC_SYMBOL)
    targets = sorted(set(str(symbol).upper() for symbol in targets))
    if not targets:
        context["futures_fallback"] = {
            "checked_at": utc_now().isoformat(), "source": "Kraken Futures",
            "attempted": 0, "updated": 0, "failed": 0, "symbols": [],
        }
        return context["futures_fallback"]

    attempted = len(targets)
    updated: list[str] = []
    failed: list[str] = []
    try:
        client = KrakenPublicClient()
        tickers = client.get_perpetual_tickers()
        ticker_map = {str(item.get("symbol") or "").upper(): item for item in tickers}
        fetch_symbols = sorted(set(targets) | {BTC_SYMBOL})
        available = [symbol for symbol in fetch_symbols if symbol in ticker_map]
        missing_tickers = sorted(set(targets) - set(available))
        failed.extend(missing_tickers)
        if not available:
            raise RuntimeError("Kraken Futures returned no tickers for incomplete contracts")
        candles1, fail1 = client.get_many_1h(available, lookback_hours=240)
        candles4, fail4 = client.get_many_4h(available, lookback_hours=24 * 60)
        candles1d, fail1d = client.get_many_1d(available, lookback_days=60)
        now_ms = int(utc_now().timestamp() * 1000)
        btc1 = _closed_candles(candles1.get(BTC_SYMBOL, []), 3600, now_ms)
        btc_closes = [item["close"] for item in btc1]
        btc_returns = _returns(btc_closes)
        btc_momentum = (
            (btc_closes[-1] / btc_closes[-25] - 1.0) * 100.0
            if len(btc_closes) >= 25 and btc_closes[-25] else None
        )
        for symbol in targets:
            if symbol not in ticker_map:
                continue
            c1 = _closed_candles(candles1.get(symbol, []), 3600, now_ms)
            c4 = _closed_candles(candles4.get(symbol, []), 4 * 3600, now_ms)
            c1d = _closed_candles(candles1d.get(symbol, []), 24 * 3600, now_ms)
            if symbol in fail1 or symbol in fail4 or symbol in fail1d:
                failed.append(symbol)
            supplemental = _snapshot(
                symbol, c1, c4, btc_returns, btc_momentum, ticker_map[symbol], c1d
            )
            target = btc if symbol == BTC_SYMBOL else assets.setdefault(symbol, {})
            if not isinstance(target, dict):
                target = {}
                if symbol == BTC_SYMBOL:
                    context["btc"] = target
                else:
                    assets[symbol] = target
            filled: list[str] = []
            if target.get("data_status") != "ok" and supplemental.get("data_status") == "ok":
                for field in ("data_status", "last_closed_price", "last_price",
                              "last_price_source", "last_closed_candle_ms",
                              "closed_1h_candles", "closed_4h_candles"):
                    target[field] = supplemental.get(field)
                    filled.append(field)
            for timeframe in ("1h", "4h"):
                current_frame = (target.get("timeframes") or {}).get(timeframe) or {}
                source_frame = (supplemental.get("timeframes") or {}).get(timeframe) or {}
                if current_frame.get("status") != "ok" and source_frame.get("status") == "ok":
                    target.setdefault("timeframes", {})[timeframe] = source_frame
                    filled.append(f"timeframes.{timeframe}")
            current_daily = target.get("daily_trend") or {}
            source_daily = supplemental.get("daily_trend") or {}
            if current_daily.get("status") != "ok" and source_daily.get("status") == "ok":
                target["daily_trend"] = source_daily
                filled.append("daily_trend")
            elif current_daily.get("status") == "ok":
                for key, value in source_daily.items():
                    if current_daily.get(key) is None and value is not None:
                        current_daily[key] = value
                        filled.append(f"daily_trend.{key}")
            if target.get("last_price") is None and supplemental.get("last_price") is not None:
                target["last_price"] = supplemental["last_price"]
                target["last_price_source"] = "Kraken Futures fallback"
                filled.append("last_price")
            target_derivatives = target.setdefault("derivatives", {})
            for key, value in (supplemental.get("derivatives") or {}).items():
                if target_derivatives.get(key) is None and value is not None:
                    target_derivatives[key] = value
                    filled.append(f"derivatives.{key}")
            if filled:
                updated.append(symbol)
                target["futures_fallback_fields"] = sorted(set(filled))
            if symbol != BTC_SYMBOL:
                target["symbol"] = symbol
        context["assets"] = assets
    except Exception as exc:
        failed.extend(symbol for symbol in targets if symbol not in failed)
        context["futures_fallback_error"] = f"{type(exc).__name__}: {exc}"
    metadata = {
        "checked_at": utc_now().isoformat(), "source": "Kraken Futures",
        "attempted": attempted, "updated": len(updated),
        "failed": len(set(failed)), "symbols": updated,
        "failed_symbols": sorted(set(failed)),
    }
    context["futures_fallback"] = metadata
    return metadata


def engine1_snapshot_is_fresh(context: dict[str, Any], now: datetime | None = None) -> bool:
    """Accept only a valid Engine 1 snapshot from the previous 15 minutes."""
    generated = parse_time(context.get("generated_at"))
    if generated is None:
        return False
    current = now or utc_now()
    age_seconds = (current - generated).total_seconds()
    return -5 * 60 <= age_seconds <= MAX_ENGINE1_AGE_SECONDS


def engine2_handoff_is_fresh(document: dict[str, Any], now: datetime | None = None) -> bool:
    """Engine 2 accepts only a fresh Engine 2 handoff no older than 15 minutes."""
    if document.get("source_engine1_fresh") is not True:
        return False
    current = now or utc_now()
    for key in ("generated_at", "source_engine1_generated_at"):
        stamp = parse_time(document.get(key))
        if stamp is None:
            return False
        age_seconds = (current - stamp).total_seconds()
        if not -5 * 60 <= age_seconds <= MAX_ENGINE2_HANDOFF_AGE_SECONDS:
            return False
    return True


ENGINE2_WINDOW_HISTORY_PATH = "data/btc_market_window_history.json"


def _record_btc_market_window_transition(
    document: dict[str, Any], token: str, repository: str,
) -> None:
    """Persist exact seven-hour BTC SMC windows and direction-change transitions."""
    now = utc_now()
    gate = document.get("btc_gate") or {}
    window = gate.get("window") or {}
    raw_direction = str(gate.get("direction") or "").lower()
    active = bool(
        document.get("source_engine1_fresh") is True
        and gate.get("active") is True
        and raw_direction in ("bullish", "bearish")
    )
    direction = raw_direction if active else None

    def timestamp_from_ms(value: Any) -> datetime | None:
        try:
            number = float(value)
            if number <= 0:
                return None
            return datetime.fromtimestamp(number / 1000.0, tz=timezone.utc)
        except (TypeError, ValueError, OverflowError, OSError):
            return None

    breakout_start = timestamp_from_ms(window.get("started_at_ms"))
    expiry = timestamp_from_ms(window.get("expires_at_ms"))
    event = gate.get("event") or {}
    event_id = str(event.get("event_id") or "") or None

    history, _ = load_json(ENGINE2_WINDOW_HISTORY_PATH, token, repository, default={})
    if not isinstance(history, dict):
        history = {}
    intervals = list(history.get("intervals") or [])
    last = intervals[-1] if intervals else None
    last_open = bool(isinstance(last, dict) and last.get("end_at") is None)
    last_direction = str(last.get("direction") or "").lower() if last_open else None
    last_event_id = str(last.get("event_id") or "") or None if last_open else None

    # A new SMC event restarts the seven-hour timer even when its direction
    # matches the previous window. The same event across repeated cycles does not.
    new_event = bool(
        active and (
            not last_open
            or direction != last_direction
            or (event_id and event_id != last_event_id)
            or (breakout_start and parse_time(last.get("start_at")) and
                breakout_start > parse_time(last.get("start_at")))
        )
    )
    changed = False
    if last_open and (
        not active or new_event
    ):
        if new_event and breakout_start is not None:
            end_at = breakout_start
            end_reason = "new_smc_breakout_replaced_previous_window"
        elif not window.get("active_by_time", True) and expiry is not None:
            end_at = expiry
            end_reason = "seven_hour_window_expired"
        elif raw_direction in ("bullish", "bearish") and raw_direction != last_direction and breakout_start is not None:
            end_at = breakout_start
            end_reason = "opposite_smc_breakout_cancelled_previous_window"
        else:
            end_at = now
            end_reason = "window_closed_or_secondary_condition_failed"
        last["end_at"] = end_at.isoformat()
        last["end_reason"] = end_reason
        changed = True
        last_open = False

    if active and not last_open:
        start_at = breakout_start or now
        intervals.append({
            "start_at": start_at.isoformat(), "end_at": None,
            "direction": direction, "event_id": event_id,
            "expires_at": expiry.isoformat() if expiry is not None else None,
        })
        changed = True
    if not changed:
        return
    cutoff = now - timedelta(hours=24)
    retained = []
    for item in intervals:
        start = parse_time(item.get("start_at")) if isinstance(item, dict) else None
        end = parse_time(item.get("end_at")) if isinstance(item, dict) else None
        if start is not None and (end is None or end >= cutoff):
            retained.append(item)
    history = {
        "schema_version": "nexus.btc_market_window_history.v2",
        "updated_at": now.isoformat(),
        "tracking_started_at": history.get("tracking_started_at") or now.isoformat(),
        "intervals": retained,
    }
    save_json(
        ENGINE2_WINDOW_HISTORY_PATH, history, token, repository,
        "Record NEXUS BTC seven-hour SMC permission windows",
    )

def _close_engine2_handoff(
    document: dict[str, Any], token: str, repository: str,
    reason: str, live_check: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Fail closed immediately when a live BTC permission check detects closure."""
    closed = dict(document)
    now = utc_now().isoformat()
    gate = dict(closed.get("btc_gate") or {})
    gate.update({
        "active": False,
        "direction": None,
        "rejection_reasons": [reason],
    })
    if live_check is not None:
        gate["live_final_check"] = live_check
    closed.update({
        "generated_at": now,
        "source_engine1_fresh": False,
        "btc_gate": gate,
        "selected_top_10": [],
        "active_candidates": [],
        "selected_count": 0,
        "candidate_count": 0,
        "engine2_signal_closed_reason": reason, "engine3_closed_reason": reason,
    })
    _record_btc_market_window_transition(closed, token, repository)
    save_json(
        ENGINE2_PATH, closed, token, repository,
        "Fail-close NEXUS Engine 2 handoff after Engine 2 live BTC guard",
    )
    _refresh_telegram_market_window_button(closed, token, repository)
    return closed


def _telegram_inline_keyboard(status_document: dict[str, Any] | None = None) -> dict[str, Any]:
    """Build controls using only the latest fresh Engine 2 market-window decision."""
    icon, label = "⚪", "پنجره بسته | وضعیت نامشخص"
    try:
        if isinstance(status_document, dict) and status_document.get("schema_version", "").startswith("nexus.engine2."):
            status = status_document
        else:
            token = os.environ.get("GITHUB_TOKEN", "")
            repository = os.environ.get("GITHUB_REPOSITORY", "")
            status, _ = load_json(ENGINE2_PATH, token, repository, default={})
        generated_at = parse_time(status.get("generated_at")) if isinstance(status, dict) else None
        age = (utc_now() - generated_at).total_seconds() if generated_at is not None else None
        gate = (status or {}).get("btc_gate") or {}
        direction = str(gate.get("direction") or "").lower()
        fresh = age is not None and -5 * 60 <= age <= 15 * 60
        if (fresh and status.get("source_engine1_fresh") is True
                and gate.get("active") is True):
            if direction == "bullish":
                icon, label = "🟢", "پنجره باز | BUY مجاز"
            elif direction == "bearish":
                icon, label = "🔴", "پنجره باز | SELL مجاز"
        elif fresh:
            # Show all closed-gate causes on the persistent Telegram menu.
            # Keep the button under Telegram's 64-character text limit.
            reasons = gate.get("rejection_reasons") or [
                status.get("engine2_signal_closed_reason") or "window_closed_unknown"
            ]
            short_labels = {
                "btc_30m_smc_breakout_unavailable": "شکست 30m",
                "btc_30m_smc_direction_unavailable": "شکست 30m",
                "btc_30m_smc_data_unavailable": "داده شکست 30m",
                "btc_30m_smc_data_stale": "داده شکست 30m قدیمی",
                "btc_30m_smc_direction_mismatch": "جهت شکست 30m",
                "btc_30m_smc_color_mismatch": "رنگ شکست 30m",
                "btc_15m_smc_breakout_missing_or_misaligned_with_30m": "شکست 15m/30m",
                "btc_15m_smc_breakout_unavailable": "شکست 15m",
                "btc_15m_smc_direction_mismatch": "جهت شکست 15m",
                "btc_15m_smc_data_unavailable": "داده شکست 15m",
                "btc_15m_smc_data_stale": "داده شکست 15m قدیمی",
                "btc_hourly_fatigue_blocked": "خستگی 1h",
                "btc_hourly_fatigue_blocked_or_unknown": "خستگی 1h",
                "btc_hourly_fatigue_data_unavailable": "داده خستگی 1h",
                "btc_hourly_fatigue_data_stale": "داده خستگی 1h قدیمی",
                "btc_hourly_rsi_signal_misaligned": "RSI 1h",
                "btc_hourly_rsi_signal_misaligned_or_unknown": "RSI 1h",
                "btc_hourly_rsi_signal_unavailable": "داده RSI 1h",
                "btc_hourly_rsi_at_breakout_unavailable": "RSI 1h در زمان شکست",
                "btc_hourly_rsi_not_on_required_side_of_50_at_breakout": "RSI 1h خارج از شرط ۵۰",
                "btc_30m_smc_seven_hour_window_expired_or_unknown": "پنجره ۷ساعته منقضی",
                "engine1_snapshot_missing": "داده موتور 1",
                "engine1_snapshot_stale": "داده موتور 1 قدیمی",
                "engine2_handoff_stale": "داده موتور 2 قدیمی",
                "engine2_btc_market_window_closed": "مجوز BTC بسته",
                "btc_live_direction_changed_since_engine2_handoff": "تغییر جهت BTC",
            }
            compact = [short_labels.get(str(reason), "علت نامشخص") for reason in reasons]
            label = "پنجره بسته | " + "، ".join(compact or ["علت نامشخص"])
            if len(label) > 64:
                label = label[:64]
    except Exception:
        pass
    return {"inline_keyboard": [
        [{"text": "₿ گزارش وضعیت فعلی بیت‌کوین", "callback_data": "current_assets"}],
        [{"text": "🌐 گزارش وضعیت بازار", "callback_data": "market_report"}],
        [{"text": "📊 لیست ۱۰ ارز", "callback_data": "show_top10"}],
        [{"text": "🎯 نقطه ورود ۱۰ ارز", "callback_data": "entry_points"}],
        [{"text": "🔄 اسکن بازار / انتخاب مجدد ۱۰ ارز", "callback_data": "full_scan"}],
        [{"text": "📚 آرشیو سیگنال‌های نهایی", "callback_data": "signal_archive"}],
        [{"text": "🗑 پاک کردن سیگنال‌های نهایی", "callback_data": "clear_signal_archive"}],
        [{"text": f"{icon} {label}", "callback_data": "market_window_status"}],
    ]}


def send_telegram(text: str, include_menu: bool = True) -> bool:
    token = os.environ.get("TELEGRAM_BOT_TOKEN", "")
    chat_id = os.environ.get("TELEGRAM_CHAT_ID", "")
    if not token or not chat_id:
        print("Telegram credentials unavailable; report remains pending where applicable.", flush=True)
        return False
    message_payload = {"chat_id": chat_id, "text": text, "disable_web_page_preview": True}
    if include_menu:
        message_payload["reply_markup"] = _telegram_inline_keyboard()
    response = requests.post(
        f"{API}/bot{token}/sendMessage",
        json=message_payload,
        timeout=30,
    )
    response.raise_for_status()
    payload = response.json()
    if not payload.get("ok"):
        raise RuntimeError(f"Telegram rejected NEXUS message: {payload}")
    telegram_result = payload.get("result") or {}
    archive_telegram_delivery(
        kind="text", text=text, telegram_result=telegram_result,
        source="independent_runner",
    )
    if include_menu and telegram_result.get("message_id"):
        try:
            save_json(
                "data/telegram_menu_state.json",
                {"chat_id": chat_id, "message_id": telegram_result["message_id"],
                 "asset_buttons": [],
                 "updated_at": utc_now().isoformat()},
                os.environ.get("GITHUB_TOKEN", ""),
                os.environ.get("GITHUB_REPOSITORY", ""),
                "Remember latest NEXUS automatic report menu message",
            )
        except Exception as exc:
            print(f"Could not persist automatic Telegram menu message id: {type(exc).__name__}: {exc}", flush=True)
    return True

def _dispatch_engine2_refill(
    token: str, repository: str, force_reselect: bool = False,
    source_generated_at: str | None = None,
) -> bool:
    """Dispatch one Engine 2 pass for a newly published Engine 1 package or Engine 2 refill request."""
    if not token or not repository:
        return False
    payload = {"ref": "main"}
    if force_reselect:
        payload["inputs"] = {"force_reselect": "true"}
    # Engine 2 runs once per handoff. If an active pass began before this
    # Engine 1 snapshot, queue one follow-up so the newest package is not skipped.
    try:
        active_response = requests.get(
            f"https://api.github.com/repos/{repository}/actions/workflows/nexus-engine2.yml/runs",
            headers={
                "Authorization": f"Bearer {token}",
                "Accept": "application/vnd.github+json",
                "X-GitHub-Api-Version": "2022-11-28",
            },
            params={"branch": "main", "per_page": 20},
            timeout=30,
        )
        active_response.raise_for_status()
        runs = active_response.json().get("workflow_runs") or []
        active_runs = [
            run for run in runs
            if run.get("head_branch") == "main"
            and run.get("status") in ("queued", "pending", "in_progress")
        ]
        if active_runs:
            # Engine 2 is a persistent monitor: its 30-second loop reloads the
            # latest Engine 1 snapshot itself. Do not queue a second long-lived
            # runner for each publication while one is already active.
            print("engine1: an Engine 2 monitor is already active and will consume the newest snapshot.", flush=True)
            return True
    except requests.RequestException as exc:
        print(
            f"engine1: could not verify Engine 2 monitor state; attempting dispatch: "
            f"{type(exc).__name__}: {exc}",
            flush=True,
        )

    last_error = None
    for attempt in range(3):
        try:
            response = requests.post(
                f"https://api.github.com/repos/{repository}/actions/workflows/nexus-engine2.yml/dispatches",
                headers={
                    "Authorization": f"Bearer {token}",
                    "Accept": "application/vnd.github+json",
                    "X-GitHub-Api-Version": "2022-11-28",
                },
                json=payload,
                timeout=30,
            )
            response.raise_for_status()
            if response.status_code == 204:
                return True
            last_error = RuntimeError(
                f"Engine 2 dispatch returned HTTP {response.status_code}"
            )
        except requests.RequestException as exc:
            last_error = exc
        if attempt < 2:
            time.sleep(3)
    raise RuntimeError(f"Could not start Engine 2 after Engine 1 publication: {last_error}")


def _btc_summary(context: dict[str, Any]) -> dict[str, Any]:
    btc = context.get("btc") or {}
    daily = btc.get("daily_trend") or {}
    regime_1h = ((btc.get("regime_analysis") or {}).get("timeframes") or {}).get("1h") or {}
    smc_30m = btc.get("smc_30m_latest_breakout") or {}
    smc_15m = btc.get("smc_15m_latest_breakout") or btc.get("smc_15m_latest_box") or {}
    gate = TrendIntelligenceEngine._btc_gate(context)
    btc_h1 = (btc.get("timeframes") or {}).get("1h") or {}
    effective_direction = gate.get("direction") or regime_1h.get("direction") or btc_h1.get("direction")
    effective_stage = gate.get("stage") or regime_1h.get("stage") or btc_h1.get("trend_lifecycle_stage") or btc_h1.get("trend_stage")
    stage_fa = gate.get("stage_fa") or btc_h1.get("trend_lifecycle_stage_fa") or {
        "early": "ابتدای روند", "middle": "میانه روند سالم",
        "late": "انتهای روند", "range": "رنج", "transition": "گذار",
    }.get(effective_stage, "نامشخص")
    direction_fa = {"bullish": "صعودی", "bearish": "نزولی", "neutral": "خنثی"}.get(effective_direction, "نامشخص")
    reason_labels = {
        "btc_1h_data_unavailable": "داده معتبر روند یک‌ساعته بیت‌کوین در دسترس نیست",
        "btc_1h_data_stale": "داده یک‌ساعته بیت‌کوین قدیمی است",
        "btc_1h_has_no_directional_trend": "روند یک‌ساعته بیت‌کوین جهت صعودی یا نزولی مشخصی ندارد",
        "btc_1h_is_neutral_or_range": "روند یک‌ساعته بیت‌کوین خنثی یا رنج است",
        "btc_1h_trend_is_late": "بیت‌کوین در انتهای روند یک‌ساعته است",
        "btc_1h_trend_stage_unavailable": "مرحله روند یک‌ساعته بیت‌کوین نامشخص است",
        "btc_hourly_rsi_signal_misaligned_or_unknown": "RSI یک‌ساعته بیت‌کوین نسبت به خط سیگنال در جهت مجاز نیست یا داده آن موجود نیست",
        "btc_hourly_rsi_not_on_required_side_of_50_at_breakout": "RSI یک‌ساعته بیت‌کوین هنگام شکست در سمت مجاز سطح ۵۰ نیست",
        "btc_hourly_rsi_at_breakout_unavailable": "RSI یک‌ساعته بیت‌کوین در زمان شکست موجود نیست",
        "btc_30m_smc_seven_hour_window_expired_or_unknown": "پنجره هفت‌ساعته شکست SMC بیت‌کوین منقضی یا نامشخص است",
        "btc_hourly_fatigue_blocked_or_unknown": "بیت‌کوین در جهت مجاز در یک‌ساعته خسته است یا داده خستگی موجود نیست",
    }
    frames = btc.get("timeframes") or {}
    h1 = frames.get("1h") or {}
    h4 = frames.get("4h") or {}
    regime_frames = (btc.get("regime_analysis") or {}).get("timeframes") or {}
    regime_1h = regime_frames.get("1h") or {}
    regime_4h = regime_frames.get("4h") or {}
    return {
        "direction": effective_direction or "unknown", "direction_fa": direction_fa,
        "stage": effective_stage or "unknown", "stage_fa": stage_fa,
        "daily_stage": daily.get("trend_stage", "unknown"), "timeframe": "1h",
        # The regime classifier is the authoritative BTC direction source for
        # Engine 2. Keep the persisted hourly context on that same source;
        # legacy indicator profiles remain fallback-only.
        "hourly_context": {
            "1h_direction": regime_1h.get("direction") or h1.get("direction", "unknown"),
            "1h_stage": regime_1h.get("stage_fa") or h1.get("trend_lifecycle_stage_fa", h1.get("trend_stage", "نامشخص")),
            "1h_trend_score": regime_1h.get("trend_score") if regime_1h.get("trend_score") is not None else h1.get("trend_score"),
            "1h_adx14": regime_1h.get("adx14") if regime_1h.get("adx14") is not None else (h1.get("dmi_adx14") or {}).get("adx"),
            "4h_direction": regime_4h.get("direction") or h4.get("direction", "unknown"),
            "4h_stage": regime_4h.get("stage_fa") or h4.get("trend_lifecycle_stage_fa", h4.get("trend_stage", "نامشخص")),
            "4h_trend_score": regime_4h.get("trend_score") if regime_4h.get("trend_score") is not None else h4.get("trend_score"),
            "4h_adx14": regime_4h.get("adx14") if regime_4h.get("adx14") is not None else (h4.get("dmi_adx14") or {}).get("adx"),
        },
        "scan_allowed": bool(gate.get("active")),
        "scan_reasons_fa": [reason_labels.get(reason, reason) for reason in gate.get("rejection_reasons") or []],
        # 30m SMC is the BTC window's directional source; 15m is its confirmation.
        "smc_30m_color": smc_30m.get("color_fa", smc_30m.get("color", "نامشخص")),
        "smc_30m_status": smc_30m.get("status", "unavailable"),
        "smc_15m_color": smc_15m.get("color_fa", smc_15m.get("color", "نامشخص")),
        "smc_15m_status": smc_15m.get("status", "unavailable"),
        "smc_15m_confirmation_status": smc_15m.get("status", "unavailable"),
        "as_of": context.get("generated_at"),
    }


def _btc_three_state(context: dict[str, Any]) -> str:
    """Return BTC's actual 1H regime direction, independent of the admission stage."""
    btc = context.get("btc") or {}
    regime = btc.get("regime_analysis") or {}
    hourly = (regime.get("timeframes") or {}).get("1h") or {}
    if regime.get("status") != "ok" or hourly.get("status") != "ok":
        hourly = (btc.get("timeframes") or {}).get("1h") or {}
        if hourly.get("status") not in (None, "ok"):
            return "unknown"
    direction = str(hourly.get("direction") or "unknown").lower()
    if direction in ("bullish", "bearish"):
        return direction
    if direction in ("neutral", "range", "sideways"):
        return "neutral" if direction == "neutral" else "range"
    return "unknown"


def _btc_regime_transition_changed(previous: Any, current: str) -> bool:
    """Notify only when the actual 1H BTC direction/regime changes."""
    if isinstance(previous, (list, tuple)):
        previous = previous[0] if previous else None
    if current not in ("bullish", "bearish", "neutral", "range"):
        return False
    return previous != current



def _publish_btc_lifecycle_transition(context: dict[str, Any], state: dict[str, Any],
                                      token: str, repository: str) -> bool:
    """Report BTC 1H direction and stage transitions; never time-limit signal scanning."""
    btc = context.get("btc") or {}
    profile = ((btc.get("regime_analysis") or {}).get("timeframes") or {}).get("1h") or {}
    if profile.get("status") != "ok":
        return False
    direction, stage = profile.get("direction"), profile.get("stage")
    direction = str(direction or "").strip().lower()
    direction_map = {"bullish": "صعودی", "bearish": "نزولی",
                     "neutral": "خنثی", "range": "خنثی", "sideways": "خنثی"}
    if direction not in direction_map:
        return False
    stage_raw = str(stage or "").strip().lower()
    stage_map = {
        "early": "شروع / انتقال", "developing": "شروع / انتقال",
        "transition": "شروع / انتقال",
        "middle": "ادامه", "persistent": "ادامه",
        "late": "خستگی", "late_or_extended": "خستگی",
    }
    stage_fa = stage_map.get(stage_raw) if direction in ("bullish", "bearish") else None
    direction_key = "btc_lifecycle_1h_direction"
    stage_key = "btc_lifecycle_1h_stage_key"
    previous_direction = state.get(direction_key)
    previous_stage_key = state.get(stage_key)
    current_stage_key = f"{direction}:{stage_raw}" if stage_fa else None
    direction_changed = previous_direction is not None and previous_direction != direction
    stage_changed = (previous_direction == direction and current_stage_key is not None
                     and previous_stage_key is not None and previous_stage_key != current_stage_key)
    if previous_direction is None:
        state[direction_key] = direction
        if current_stage_key:
            state[stage_key] = current_stage_key
        state.pop("btc_direction_signal_window", None)
        return False
    if direction_changed or stage_changed:
        dot = "🟢" if direction == "bullish" else "🔴" if direction == "bearish" else "🟡"
        lines = [
            f"{dot} ₿ NEXUS FUTURES | گزارش مستقل تغییر روند بیت‌کوین (1H)",
            f"جهت فعلی BTC: {direction_map[direction]}",
        ]
        if direction_changed:
            lines.append(f"تغییر جهت: {direction_map.get(previous_direction, 'نامشخص')} ← {direction_map[direction]}")
            if stage_fa:
                lines.append(f"مرحله فعلی روند جدید: {stage_fa}")
            if direction in ("bullish", "bearish"):
                lines.append("اسکن و بررسی سیگنال‌ها از این پس فقط در جهت روند معتبر یک‌ساعته BTC انجام می‌شود.")
            else:
                lines.append("با خنثی شدن جهت BTC، انتخاب ارز و صدور سیگنال متوقف می‌شود.")
        elif stage_changed:
            previous_stage = str(previous_stage_key).split(":", 1)[-1]
            lines.append(f"تغییر مرحله روند {direction_map[direction]}: {stage_map.get(previous_stage, 'نامشخص')} ← {stage_fa}")
        try:
            if not send_telegram("\n".join(lines), include_menu=True):
                return False
        except Exception as exc:
            print(f"BTC lifecycle notification failed: {type(exc).__name__}: {exc}", flush=True)
            return False
    state[direction_key] = direction
    if current_stage_key:
        state[stage_key] = current_stage_key
    elif direction == "neutral":
        state[stage_key] = None
    state.pop("btc_direction_signal_window", None)
    return True


def _market_snapshot(context: dict[str, Any], symbol: str, live_prices: dict[str, float]) -> dict[str, Any]:
    snapshot = dict(context.get("btc") or {}) if symbol == BTC_SYMBOL else dict((context.get("assets") or {}).get(symbol) or {})
    if not snapshot:
        return {"symbol": symbol, "data_status": "unavailable"}
    snapshot["live_price_at_signal"] = live_prices.get(symbol.upper(), snapshot.get("last_price"))
    return snapshot


def _candidate_market_snapshot(candidate: dict[str, Any], live_price: float | None) -> dict[str, Any]:
    """Build the signal's asset context only from the exact Engine 2 handoff fields."""
    daily = candidate.get("daily") or {}
    hourly = candidate.get("hourly") or {}
    return {
        "symbol": candidate.get("symbol"),
        "data_status": "ok",
        "last_price": live_price,
        "daily_trend": {
            "direction": candidate.get("direction"),
            "trend_stage": daily.get("trend_stage"),
            "return_24h_pct": candidate.get("daily_return_24h_pct"),
        },
        "timeframes": {
            "1h": {
                "status": "ok",
                "direction": hourly.get("direction"),
                "momentum_pct": {"1bar": hourly.get("return_1h_pct")},
            },
        },
        "technical_rating": candidate.get("technical_rating") or {},
    }


def _format_market_snapshot(title: str, snapshot: dict[str, Any]) -> list[str]:
    """Minimal market block: daily/hourly change, six TR-ALL dots, and BTC 1H and XAUT daily phase."""
    if not snapshot or snapshot.get("data_status") == "unavailable":
        return [f"{title}: دادهٔ بازار در دسترس نیست."]
    from main import format_market_asset_summary, format_asset_summary
    symbol = str(snapshot.get("symbol") or title)
    if symbol in (BTC_SYMBOL, "PF_XAUTUSD"):
        return [f"— {title} —", format_market_asset_summary(symbol, snapshot)]
    daily = snapshot.get("daily_trend") or {}
    h1 = (snapshot.get("timeframes") or {}).get("1h") or {}
    direction = daily.get("direction")
    item = {
        "symbol": symbol,
        "direction": direction,
        "technical_rating": snapshot.get("technical_rating") or {},
        "hourly": {"return_1h_pct": (h1.get("momentum_pct") or {}).get("1bar")},
        "daily_return_24h_pct": daily.get("return_24h_pct"),
    }
    return [f"— {title} —", format_asset_summary(item)]


def _format_rsi14_1h(title: str, snapshot: dict[str, Any]) -> list[str]:
    """Report the latest closed-candle RSI(14) from the 1H market snapshot."""
    timeframes = snapshot.get("timeframes") or {}
    hourly = timeframes.get("1h") or {}
    value = hourly.get("rsi14")
    if not isinstance(value, (int, float)) or isinstance(value, bool) or not isfinite(float(value)):
        return [f"RSI(14) یک‌ساعته {title}: ناموجود"]
    value = float(value)
    status = "اشباع خرید" if value > 70 else "اشباع فروش" if value < 30 else "محدوده میانی"
    return [f"RSI(14) یک‌ساعته {title}: {value:.1f} ({status})"]


def _btc_30m_breakout_notification(context: dict[str, Any]) -> str:
    """Format one confirmed BTC 30m SMC breakout; reporting only, no scan control."""
    btc = context.get("btc") or {}
    breakout = btc.get("smc_30m_latest_breakout") or {}
    event = breakout.get("event") or {}
    try:
        stamp = float(event.get("candle_time"))
        if stamp < 100000000000:
            stamp *= 1000
        local_time = datetime.fromtimestamp(
            stamp / 1000.0, tz=timezone.utc
        ).astimezone(ZoneInfo("Asia/Tehran")).strftime("%Y-%m-%d %H:%M:%S")
    except (TypeError, ValueError, OverflowError, OSError):
        local_time = "نامشخص"
    direction = "صعودی / BUY 🟢" if event.get("direction") == "bullish" else "نزولی / SELL 🔴"
    smc_15m = btc.get("smc_15m_latest_breakout") or {}
    event_15m = smc_15m.get("event") or {}
    direction_15m = str(smc_15m.get("direction") or event_15m.get("direction") or "").lower()
    direction_30m = str(event.get("direction") or "").lower()
    confirmation_15m = (
        "هم‌جهت" if direction_15m == direction_30m and direction_15m in ("bullish", "bearish")
        else "مخالف" if direction_15m in ("bullish", "bearish") else "ناموجود"
    )
    technical = btc.get("technical_rating") or {}
    ratings = technical.get("ratings") or {}
    macd = (btc.get("technical_macd") or {}).get("timeframes") or {}
    frames = ("5m", "15m", "30m", "1h", "4h", "1d")
    icons = {"BULLISH": "🟢", "BEARISH": "🔴", "NEUTRAL": "🟡"}
    rating_line = " | ".join(
        f"{tf}:{icons.get(str(ratings.get(tf) or '').upper(), '⚪')}" for tf in frames
    )
    macd_line = []
    for tf in frames:
        item = macd.get(tf) or {}
        icon = icons.get(str(item.get("direction") or "").upper(), "⚪")
        value, signal = item.get("macd"), item.get("signal")
        macd_line.append(
            f"{tf}:{icon} ({value:.4g}/{signal:.4g})"
            if isinstance(value, (int, float)) and isinstance(signal, (int, float))
            else f"{tf}:{icon}"
        )
    return "\n".join([
        "🚨 NEXUS SMC | شکست جدید بیت‌کوین در ۳۰ دقیقه",
        f"جهت شکست SMC در ۳۰ دقیقه: {direction}",
        f"تأیید آخرین شکست SMC در ۱۵ دقیقه: {confirmation_15m}",
        f"زمان کندل شکست: {local_time} (تهران)",
        f"محدوده باکس SMC: {event.get('low', 'نامشخص')} تا {event.get('high', 'نامشخص')}",
        f"قیمت بسته‌شدن کندل شکست: {event.get('close', 'نامشخص')}",
        f"Technical Rating ALL [5m,15m,30m,1h,4h,1d]: {rating_line}",
        "MACD [5m,15m,30m,1h,4h,1d] (MACD/Signal): " + " | ".join(macd_line),
        "این گزارش اطلاع‌رسانی است؛ چرخه اسکن و منطق تعیین جهت را تغییر نمی‌دهد.",
    ])


def _queue_and_deliver_btc_30m_breakouts(
    context: dict[str, Any], state: dict[str, Any]
) -> None:
    """Queue each new closed 30m BTC breakout and retry Telegram delivery in later cycles."""
    btc = context.get("btc") or {}
    breakout = btc.get("smc_30m_latest_breakout") or {}
    event = breakout.get("event") or {}
    event_id = event.get("event_id")
    pending = list(state.get("pending_btc_30m_breakout_reports") or [])
    known_ids = {
        str(item.get("event_id")) for item in pending if isinstance(item, dict)
    }
    last_id = state.get("last_btc_30m_breakout_event_id")

    if breakout.get("status") == "ok" and event_id and str(event_id) != str(last_id) and str(event_id) not in known_ids:
        if last_id is None:
            # On the first deployment, only treat a very recent event as new.
            try:
                stamp = float(event.get("candle_time"))
                if stamp < 100000000000:
                    stamp *= 1000
                age_seconds = utc_now().timestamp() - stamp / 1000.0
            except (TypeError, ValueError, OverflowError):
                age_seconds = float("inf")
            if -300 <= age_seconds <= 40 * 60:
                pending.append(dict(event))
            else:
                # Seed old history without announcing it as a new event.
                state["last_btc_30m_breakout_event_id"] = str(event_id)
        else:
            pending.append(dict(event))

    while pending:
        queued_event = pending[0]
        report_context = dict(context)
        report_btc = dict(btc)
        report_btc["smc_30m_latest_breakout"] = {
            "status": "ok", "timeframe": "30m", "event": queued_event,
        }
        report_context["btc"] = report_btc
        try:
            delivered = send_telegram(_btc_30m_breakout_notification(report_context), include_menu=True)
            if not delivered:
                state["last_notification_delivered"] = False
                state["last_btc_30m_breakout_delivery_status"] = "pending_credentials_or_telegram"
                break
        except Exception as exc:
            state["last_notification_delivered"] = False
            state["last_btc_30m_breakout_delivery_status"] = "pending_telegram_error"
            print(f"BTC 30m breakout report pending retry: {type(exc).__name__}: {exc}", flush=True)
            break
        state["last_notification_delivered"] = True
        state["last_btc_30m_breakout_delivery_status"] = "delivered"
        state["last_btc_30m_breakout_event_id"] = str(queued_event.get("event_id"))
        state["last_btc_30m_breakout_reported_at"] = utc_now().isoformat()
        pending.pop(0)

    state["automatic_telegram_reports"] = "enabled"
    state["automatic_btc_30m_breakout_reports"] = "enabled"
    state["automatic_engine2_signal_final_signal_reports"] = "enabled"
    if not pending and state.get("last_btc_30m_breakout_reported_at"):
        # This timestamp is written only after send_telegram confirms success.
        state["last_notification_delivered"] = True
        state["last_btc_30m_breakout_delivery_status"] = "delivered"
    state["pending_btc_30m_breakout_reports"] = pending


def run_engine1_cycle(token: str, repository: str) -> None:
    state, _ = load_json(ENGINE1_STATE_PATH, token, repository, default={})
    state = state if isinstance(state, dict) else {}
    state.pop("btc_direction_signal_window", None)
    previous_btc_direction = state.get("btc_direction_gate_accepted")
    context = MarketIntelligenceEngine().run(previous_btc_direction=previous_btc_direction)
    context["handoff_metadata"] = {
        "published_at": utc_now().isoformat(),
        "producer": "engine1",
        "independent_cycle_id": str(uuid.uuid4()),
    }
    # Independent BTC lifecycle reporting reads only Engine 1's existing 1H output.
    # Direction and stage changes are informational; no signal timer is opened.
    summary = _btc_summary(context)
    # Reporting runs within the existing Engine 1 cycle; scan cadence and dispatch are unchanged.
    _queue_and_deliver_btc_30m_breakouts(context, state)
    # Automatic Telegram reporting is intentionally limited to BTC 30m SMC
    # breakouts and final Engine 2 signals. BTC 1H lifecycle transitions stay silent.
    gate_info = (((context.get("btc") or {}).get("regime_analysis") or {}).get("timeframes") or {}).get("1h") or {}
    if gate_info.get("direction") in ("bullish", "bearish", "neutral"):
        state["btc_direction_gate_accepted"] = gate_info["direction"]
        # Keep the 1H lifecycle checkpoint current without publishing an
        # automatic 1H transition alert. Only BTC 30m SMC breaks and final
        # Engine 2 signals are allowed to generate automatic Telegram reports.
        lifecycle_stage = gate_info.get("stage") or gate_info.get("trend_stage") or "unknown"
        state["btc_lifecycle_1h_direction"] = gate_info["direction"]
        state["btc_lifecycle_1h_stage_key"] = f"{gate_info['direction']}:{lifecycle_stage}"
    state.update({
        "last_btc_summary": summary,
        "automatic_signal_reports_unchanged": True,
        "updated_at": utc_now().isoformat(),
    })
    save_json(ENGINE1_STATE_PATH, state, token, repository,
              "Persist independent NEXUS BTC 1H lifecycle report state")
    save_json(
        ENGINE1_PATH, context, token, repository,
        "Publish latest independent NEXUS Engine 1 market snapshot and BTC direction window",
        compress=True,
    )
    force_reselect = os.environ.get("NEXUS_FORCE_RESELECT", "").strip().lower() in ("1", "true", "yes")
    if _dispatch_engine2_refill(
        token, repository, force_reselect=force_reselect,
        source_generated_at=context.get("generated_at"),
    ):
        if force_reselect:
            os.environ["NEXUS_FORCE_RESELECT"] = "false"
        print("engine1: published fresh market package and dispatched Engine 2.", flush=True)
    print(json.dumps({
        "engine": "engine1", "status": "ok",
        "generated_at": context.get("generated_at"),
        "universe": len(context.get("assets") or {}),
        "btc": summary,
    }, ensure_ascii=False), flush=True)


def _candidate_key(item: dict[str, Any]) -> str:
    """Identify a watchlist row by its basket/source key, not its market symbol."""
    source_key = item.get("source_key")
    if source_key is None or str(source_key).strip() == "":
        source_key = item.get("symbol", "")
    return f"{source_key}|{item.get('direction', '')}"

def _candidate_swing_box_status(candidate: dict[str, Any], live_price: Any) -> bool | None:
    """True for the original 15m level and a fresh early aligned departure; false for invalid prices."""
    setup = candidate.get("swing_setup") or {}
    if not isinstance(setup, dict) or setup.get("price_box_atr_timeframe") != "15m":
        return None
    try:
        price = float(live_price)
        low = float(setup.get("allowed_price_box_low"))
        high = float(setup.get("allowed_price_box_high"))
    except (TypeError, ValueError, OverflowError):
        return None
    if not all(isfinite(value) for value in (price, low, high)) or low > high:
        return False
    direction = str(candidate.get("direction") or "").lower()
    if direction == "bullish" and price < low:
        return False
    if direction == "bearish" and price > high:
        return False
    favorable_outside = (direction == "bullish" and price > high) or (direction == "bearish" and price < low)
    atr = _number(setup.get("atr"))
    if favorable_outside and (atr is None or atr <= 0):
        return False
    box_center = (low + high) / 2.0
    extension = (
        max(0.0, (price - box_center) / atr)
        if direction == "bullish" and favorable_outside and atr
        else max(0.0, (box_center - price) / atr)
        if direction == "bearish" and favorable_outside and atr
        else 0.0
    )
    position = setup.get("level_position") or {}
    if position.get("state") in ("counter_correction", "overextended", "wrong_side", "weak_departure"):
        return False
    if extension > MAX_SIGNAL_LEVEL_EXTENSION_ATR:
        return False
    if extension > 0:
        return bool(position.get("moving_toward_signal") is True)
    return True


def _pending_event_is_current_candidate(
    event: dict[str, Any], candidates: list[dict[str, Any]],
) -> bool:
    """A queued signal is current only for the exact symbol, side and admitted box ID."""
    symbol = str(event.get("symbol") or "").strip().upper()
    direction = str(event.get("direction") or "").strip().lower()
    candidate_id = str(event.get("candidate_id") or "")
    if not symbol or direction not in ("bullish", "bearish") or not candidate_id:
        return False
    return any(
        str(candidate.get("symbol") or "").strip().upper() == symbol
        and str(candidate.get("direction") or "").strip().lower() == direction
        and str(candidate.get("candidate_id") or "") == candidate_id
        for candidate in candidates
    )


def _is_final_signal_resolution(item: dict[str, Any] | None) -> bool:
    """Mark only this candidate ID resolved after a signal; later re-entry is allowed."""
    return isinstance(item, dict) and item.get("reason") in (
        "signal_issued", "signal_already_archived",
    )




def _candidate_set_hash(items: list[dict[str, Any]], btc_gate: dict[str, Any]) -> str:
    stable = {
        "btc": (btc_gate.get("direction"), btc_gate.get("active")),
        "candidates": sorted((x.get("candidate_id"), x.get("symbol"), x.get("direction")) for x in items),
    }
    return hashlib.sha256(json.dumps(stable, sort_keys=True).encode()).hexdigest()


def _merge_level_box_candidate_retention(
    fresh_candidates: list[dict[str, Any]], previous_candidates: list[dict[str, Any]],
    engine1_context: dict[str, Any], btc_direction: str | None, now_ms: int,
    expired_candidate_keys: set[str] | None = None,
) -> list[dict[str, Any]]:
    """Retain valid top-10 candidates for a fixed 60-minute signal-search window."""
    direction = str(btc_direction or "").lower()
    if direction not in ("bullish", "bearish"):
        return []
    now_iso = datetime.fromtimestamp(now_ms / 1000, tz=timezone.utc).isoformat()
    previous_by_symbol = {
        str(item.get("symbol") or "").upper(): item for item in previous_candidates
        if isinstance(item, dict) and str(item.get("direction") or "").lower() == direction
    }
    pool: dict[str, dict[str, Any]] = {}
    for fresh in fresh_candidates:
        if not isinstance(fresh, dict) or fresh.get("eligible") is not True:
            continue
        symbol = str(fresh.get("symbol") or "").upper()
        if not symbol or str(fresh.get("direction") or "").lower() != direction:
            continue
        setup = fresh.get("discovery_setup") or {}
        structure = setup.get("continuation_structure") or fresh.get("continuation_structure") or {}
        rsi = fresh.get("asset_1h_rsi") or {}
        fatigue = fresh.get("asset_1h_fatigue_guard") or {}
        if (
            structure.get("qualified") is not True
            or rsi.get("allowed") is not True
            or fresh.get("asset_1h_fatigue_allowed") is not True
            or fatigue.get("status") != "healthy" or fatigue.get("blocked") is True
            or (fresh.get("asset_gate") or {}).get("daily_trend_healthy") is not True
        ):
            continue
        if f"{symbol}|{direction}" in (expired_candidate_keys or set()):
            continue
        prior = previous_by_symbol.get(symbol)
        if prior and prior.get("selection_policy_version") != SELECTION_POLICY_VERSION:
            prior = None
        selected_at = (prior or {}).get("selected_at") or now_iso
        try:
            selected_dt = datetime.fromisoformat(str(selected_at).replace("Z", "+00:00"))
            if selected_dt.tzinfo is None:
                selected_dt = selected_dt.replace(tzinfo=timezone.utc)
            age_ms = now_ms - int(selected_dt.timestamp() * 1000)
        except (TypeError, ValueError, OverflowError):
            selected_dt, age_ms, selected_at = datetime.fromtimestamp(now_ms / 1000, tz=timezone.utc), 0, now_iso
        search_window_ms = 60 * 60_000
        if age_ms < -5 * 60_000 or age_ms >= search_window_ms:
            continue
        item = dict(fresh)
        item["selected_at"] = selected_at
        item["last_selected_at"] = now_iso
        item["candidate_id"] = (
            (prior or {}).get("candidate_id")
            or hashlib.sha256(f"{symbol}|{direction}|{selected_at}".encode("utf-8")).hexdigest()[:32]
        )
        item["signal_search_deadline_ms"] = int(selected_dt.timestamp() * 1000) + search_window_ms
        item["selection_expires_at_ms"] = item["signal_search_deadline_ms"]
        item["selection_origin"] = "persistent_incumbent" if prior else "new_selection"
        item["retained"] = bool(prior)
        item["retention_policy"] = "retain_while_healthy_daily_trend_1h_structure_rsi_fatigue_and_btc_window_valid; fixed_60m_signal_search"
        item["signal_search_window_minutes"] = 60
        item["selection_policy_version"] = SELECTION_POLICY_VERSION
        item["btc_direction"] = direction
        item["selection_priority"] = "healthy_daily_trend_then_1h_pullback_base_then_equal_weight_hourly_adx_er_24h_price_position_and_continuation_score"
        pool[symbol] = item
    selected = sorted(
        pool.values(),
        key=lambda item: (
            -float(item.get("score") or 0.0),
            -float((item.get("opportunity") or {}).get("forward_opportunity_score") or 0.0),
            str(item.get("symbol") or ""),
        ),
    )[:MAX_ACTIVE_CANDIDATES]
    for rank, item in enumerate(selected, 1):
        item["rank"] = rank
    return selected



def _set_engine2_workflow_output(has_candidates: bool) -> None:
    """Expose the current handoff to GitHub Actions so Engine 2 starts only with candidates."""
    output_path = os.environ.get("GITHUB_OUTPUT")
    if not output_path:
        return
    try:
        with open(output_path, "a", encoding="utf-8") as handle:
            handle.write("has_candidates=" + ("true" if has_candidates else "false") + chr(10))
    except OSError as exc:
        print(f"Could not publish Engine 2 workflow output: {type(exc).__name__}: {exc}", flush=True)


def _ensure_engine2_signal_monitor(token: str, repository: str) -> bool:
    """Deprecated compatibility shim; Engine 2 now runs signal checks itself."""
    return False


def run_engine2_live_gate_cycle(token: str, repository: str) -> None:
    """Recheck BTC permission and the live 1H pullback-continuation list."""
    document, _ = load_json(ENGINE2_PATH, token, repository, default={})
    if not isinstance(document, dict):
        return
    gate = document.get("btc_gate") or {}
    direction = str(gate.get("direction") or "").lower()
    if gate.get("active") is not True or direction not in ("bullish", "bearish"):
        if (document.get("selected_top_10")
                or document.get("active_candidates") or gate.get("active") is True):
            reason = str((gate.get("rejection_reasons") or ["btc_market_window_closed"])[0])
            _close_engine2_handoff(document, token, repository, reason)
        else:
            _refresh_telegram_market_window_button(document, token, repository)
        _set_engine2_workflow_output(False)
        return

    live = _btc_final_signal_gate(KrakenPublicClient(), direction)
    live_direction = str(live.get("btc_direction") or "").lower()
    if live.get("allowed") is not True or live_direction != direction:
        reason = str(live.get("reason") or "btc_live_direction_changed")
        _close_engine2_handoff(document, token, repository, reason, live)
        _set_engine2_workflow_output(False)
        return

    engine1_context, _ = load_json(ENGINE1_PATH, token, repository, default=None)
    if not isinstance(engine1_context, dict) or not engine1_snapshot_is_fresh(engine1_context):
        reason = "engine1_snapshot_stale_or_missing_during_1h_continuation_revalidation"
        _close_engine2_handoff(document, token, repository, reason, live)
        _set_engine2_workflow_output(False)
        return

    now_ms = int(utc_now().timestamp() * 1000)
    current = (
        list(document.get("selected_top_10")
             or document.get("active_candidates") or [])
        if document.get("selection_policy_version") == SELECTION_POLICY_VERSION else []
    )
    fresh_result = TrendIntelligenceEngine().run(engine1_context)
    fresh_candidates = list(fresh_result.get("ranked_eligible_candidates") or fresh_result.get("selected_top_10") or [])
    fresh_symbols = {
        str(x.get("symbol") or "").upper() for x in fresh_candidates
        if isinstance(x, dict) and x.get("eligible") is True
    }
    expired_keys = (
        {
            str(x) for x in (document.get("selection_expired_candidate_keys") or [])
            if str(x).endswith("|" + direction)
        } & {f"{symbol}|{direction}" for symbol in fresh_symbols}
        if document.get("selection_policy_version") == SELECTION_POLICY_VERSION else set()
    )
    for old in current:
        symbol = str(old.get("symbol") or "").upper()
        if symbol not in fresh_symbols:
            continue
        try:
            selected_dt = datetime.fromisoformat(str(old.get("selected_at") or "").replace("Z", "+00:00"))
            if selected_dt.tzinfo is None:
                selected_dt = selected_dt.replace(tzinfo=timezone.utc)
            if now_ms - int(selected_dt.timestamp() * 1000) >= 60 * 60_000:
                expired_keys.add(f"{symbol}|{direction}")
        except (TypeError, ValueError, OverflowError):
            pass
    alive = _merge_level_box_candidate_retention(
        fresh_candidates, current, engine1_context, direction, now_ms, expired_keys
    )
    alive_ids = [str(item.get("candidate_id") or "") for item in alive]
    current_ids = [str(item.get("candidate_id") or "") for item in current]
    removed = [
        str(item.get("symbol") or "unknown").upper()
        for item in current
        if str(item.get("candidate_id") or "") not in set(alive_ids)
    ]
    updated = dict(document)
    updated_at = utc_now().isoformat()
    updated.update({
        "selected_top_10": alive,
        "selection_policy_version": SELECTION_POLICY_VERSION,
        "selection_expired_candidate_keys": sorted(expired_keys),
        "active_candidates": alive,
        "selected_count": len(alive), "candidate_count": len(alive),
        "live_asset_revalidation": {
            "status": "ok", "checked": len(current), "retained": len(alive),
            "removed_count": len(removed), "removed_symbols": removed,
            "policy": "retain_valid_healthy_daily_trend_1h_structure_rsi_fatigue; fixed 60m signal-search deadline",
            "checked_at": updated_at,
        },
        "candidate_set_hash": _candidate_set_hash(alive, gate),
    })
    if alive_ids != current_ids:
        updated["generated_at"] = updated_at
        updated["source_engine1_generated_at"] = engine1_context.get("generated_at")
        save_json(ENGINE2_PATH, updated, token, repository,
                  "Revalidate NEXUS Engine 2 pullback-continuation candidates")
    _refresh_telegram_market_window_button(updated, token, repository)
    _set_engine2_workflow_output(bool(alive))
    print(json.dumps({
        "engine": "engine2", "status": "1h_pullback_continuation_revalidated",
        "remaining": len(alive), "removed": removed,
    }, ensure_ascii=False), flush=True)



def run_engine2_cycle(token: str, repository: str) -> None:
    """Publish up to 10 BTC-permitted 1H continuation candidates passing all mandatory asset gates."""
    context, _ = load_json(ENGINE1_PATH, token, repository, default=None)
    if not isinstance(context, dict):
        now = utc_now().isoformat()
        closed = {
            "schema_version": "nexus.engine2.candidates.v3",
            "engine": "engine2_btc_permission_1h_continuation_top10_selector",
            "generated_at": now, "source_engine1_generated_at": None,
            "source_engine1_fresh": False,
            "btc_gate": {
                "active": False, "direction": None, "timeframe": "30m",
                "rejection_reasons": ["engine1_snapshot_missing"],
            },
            "selected_top_10": [], "active_candidates": [],
            "selected_count": 0, "candidate_count": 0,
            "universe_count": 0, "raw_eligible_count": 0,
            "selection_diagnostics": {},
        }
        _record_btc_market_window_transition(closed, token, repository)
        save_json(
            ENGINE2_PATH, closed, token, repository,
            "Close NEXUS market window when Engine 1 snapshot is missing",
        )
        _refresh_telegram_market_window_button(closed, token, repository)
        _set_engine2_workflow_output(False)
        print("engine2: Engine 1 snapshot missing; market scan disabled and list cleared.", flush=True)
        return
    fresh = engine1_snapshot_is_fresh(context)
    if not fresh:
        gate = {
            "active": False, "direction": None, "timeframe": "30m",
            "source": "Scanner-1 SMC", "rejection_reasons": ["engine1_snapshot_stale"],
        }
        raw_result = None
    else:
        # Evaluate all four BTC permission conditions BEFORE iterating assets.
        # A closed/unknown window means no market scan and no candidate formation.
        gate = TrendIntelligenceEngine._btc_gate(context)
        raw_result = None
        if gate.get("active") is True and gate.get("direction") in ("bullish", "bearish"):
            # Confirm all four BTC permission gates against live Kraken candles
            # BEFORE allowing Engine 2 to scan or form any asset list.
            live_gate = _btc_final_signal_gate(
                KrakenPublicClient(), str(gate.get("direction") or "")
            )
            if (live_gate.get("allowed") is not True
                    or str(live_gate.get("btc_direction") or "").lower()
                    != str(gate.get("direction") or "").lower()):
                gate = dict(gate)
                gate.update({
                    "active": False,
                    "rejection_reasons": [str(live_gate.get("reason") or "btc_live_gate_closed")],
                    "live_final_check": live_gate,
                })
            else:
                gate = dict(gate)
                gate["live_final_check"] = live_gate
                raw_result = TrendIntelligenceEngine().run(context)
                gate = dict(raw_result.get("btc_gate") or gate)
                gate["live_final_check"] = live_gate

    now = utc_now().isoformat()
    now_ms = int(utc_now().timestamp() * 1000)
    if raw_result is None:
        raw_result = {
            "btc_gate": gate, "selected_top_10": [], "all_asset_evaluations": [],
            "universe_count": 0, "eligible_count": 0, "selection_diagnostics": {},
        }
    gate = dict(raw_result.get("btc_gate") or gate)
    # Only read/retain prior candidates when the global BTC window is open.
    # Closed-window cycles skip all candidate-selection work.
    if gate.get("active") is True and gate.get("direction") in ("bullish", "bearish"):
        previous_document, _ = load_json(ENGINE2_PATH, token, repository, default={})
        same_policy = (
            isinstance(previous_document, dict)
            and previous_document.get("selection_policy_version") == SELECTION_POLICY_VERSION
        )
        previous_candidates = (
            (previous_document.get("selected_top_10") or previous_document.get("active_candidates") or [])
            if same_policy else []
        )
        previous_expired_keys = set(
            previous_document.get("selection_expired_candidate_keys") or []
        ) if same_policy else set()
    else:
        previous_candidates = []
        previous_expired_keys = set()
    # A candidate gets one fixed 60-minute signal-search window; re-entry is
    # allowed only after its 1H setup ceases and later reforms.
    fresh_candidates = list(raw_result.get("ranked_eligible_candidates") or raw_result.get("selected_top_10") or [])
    if gate.get("active") is True and gate.get("direction") in ("bullish", "bearish"):
        direction = str(gate.get("direction") or "").lower()
        fresh_symbols = {
            str(x.get("symbol") or "").upper() for x in fresh_candidates
            if isinstance(x, dict) and x.get("eligible") is True
        }
        expired_keys = (
            {
                str(x) for x in previous_expired_keys if str(x).endswith("|" + direction)
            } & {f"{symbol}|{direction}" for symbol in fresh_symbols}
        )
        for old in previous_candidates:
            symbol = str(old.get("symbol") or "").upper()
            if symbol not in fresh_symbols:
                continue
            try:
                selected_dt = datetime.fromisoformat(str(old.get("selected_at") or "").replace("Z", "+00:00"))
                if selected_dt.tzinfo is None:
                    selected_dt = selected_dt.replace(tzinfo=timezone.utc)
                if now_ms - int(selected_dt.timestamp() * 1000) >= 60 * 60_000:
                    expired_keys.add(f"{symbol}|{direction}")
            except (TypeError, ValueError, OverflowError):
                pass
        selected = _merge_level_box_candidate_retention(
            fresh_candidates, list(previous_candidates), context, direction, now_ms, expired_keys,
        )
    else:
        selected = []
        expired_keys = set()
    for candidate in selected:
        candidate.setdefault("selection_origin", "new_selection")
        candidate.setdefault("selected_at", now)
        candidate["source_engine1_generated_at"] = context.get("generated_at")

    selected_quality_passed_count = sum(
        1 for item in selected if (item.get("opportunity") or {}).get("quality_passed") is True
    )
    persistent_quality_override_count = sum(
        1 for item in selected
        if item.get("selection_origin") == "persistent_incumbent"
        and (item.get("opportunity") or {}).get("quality_passed") is not True
    )
    newly_selected_count = sum(
        1 for item in selected if item.get("selection_origin") == "new_selection"
    )
    selection_diagnostics = dict(raw_result.get("selection_diagnostics") or {})
    selection_diagnostics.update({
        "selected_quality_passed_count": selected_quality_passed_count,
        "newly_selected_count": newly_selected_count,
        "persistent_quality_override_count": persistent_quality_override_count,
    })

    filter_report = {
        "generated_at": now, "engine": "engine2_1h_pullback_continuation_top10_selection",
        "btc_gate": gate, "universe_count": raw_result.get("universe_count", 0),
        "eligible_count": raw_result.get("eligible_count", len(selected)),
        "selected_count": len(selected),
        "selection_policy": raw_result.get("selection_policy") or {},
        "selection_diagnostics": selection_diagnostics,
        "per_asset": [
            {
                "symbol": x.get("symbol"), "eligible": bool(x.get("eligible")),
                "direction": x.get("direction"),
                "swing_setup": x.get("swing_setup") or {},
                "continuation_structure": ((x.get("discovery_setup") or {}).get("continuation_structure") or {}),
                "asset_1h_rsi": x.get("asset_1h_rsi") or {},
                "asset_1h_fatigue_guard": x.get("asset_1h_fatigue_guard") or {},
                "adx_er_priority": (x.get("opportunity") or {}).get("adx_er_priority") or {},
                "asset_gate": x.get("asset_gate") or {},
                "opportunity_quality": x.get("opportunity") or {},
                "rejection_reasons": x.get("rejection_reasons") or [],
                "daily_return_24h_pct": x.get("daily_return_24h_pct"),
                "change_6h_pct": x.get("change_6h_pct"),
            }
            for x in raw_result.get("all_asset_evaluations") or []
        ],
    }
    document = {
        "schema_version": "nexus.engine2.candidates.v3",
        "selection_policy_version": SELECTION_POLICY_VERSION,
        "engine": "engine2_btc_permission_1h_pullback_continuation_top10_and_integrated_signal_monitor",
        "generated_at": now,
        "source_engine1_generated_at": context.get("generated_at"),
        "source_engine1_fresh": fresh,
        "btc_gate": gate,
        "btc_30m_smc_latest_breakout": ((context.get("btc") or {}).get("smc_30m_latest_breakout") or {}),
        "btc_hourly_direction": gate.get("direction") or "unknown",
        "market_context": {
            "btc": context.get("btc") or {},
            "assets": {
                "PF_XAUTUSD": (context.get("assets") or {}).get("PF_XAUTUSD") or {},
            },
        },
        "active_candidates": selected,
        "selected_top_10": selected,
        "selection_expired_candidate_keys": sorted(expired_keys),
        "selected_count": len(selected),
        "candidate_count": len(selected),
        "newly_selected_count": newly_selected_count,
        "retained_count": len(selected) - newly_selected_count,
        "persistent_quality_override_count": persistent_quality_override_count,
        "resolved_blocks": {},
        "universe_count": raw_result.get("universe_count", len(context.get("assets") or {})),
        "raw_eligible_count": raw_result.get("eligible_count", len(selected)),
        "selection_diagnostics": selection_diagnostics,
        "filter_report_summary": {
            "eligible_count": raw_result.get("eligible_count", len(selected)),
            "selected_count": len(selected),
            "support_box_count": (raw_result.get("selection_diagnostics") or {}).get("support_box_count", 0),
            "resistance_box_count": (raw_result.get("selection_diagnostics") or {}).get("resistance_box_count", 0),
            "continuation_structure_count": sum(1 for x in selected if ((x.get("discovery_setup") or {}).get("continuation_structure") or {}).get("qualified") is True),
            "rsi_1h_gate_count": sum(1 for x in selected if (x.get("asset_1h_rsi") or {}).get("allowed") is True),
            "fatigue_1h_gate_count": sum(1 for x in selected if x.get("asset_1h_fatigue_allowed") is True),
            "hourly_adx_ranking_weight": 1.0 / 3.0,
            "hourly_er_ranking_weight": 1.0 / 3.0,
            "price_24h_position_ranking_weight": 1.0 / 3.0,
            "price_24h_position_timeframe": "1h",
            "price_24h_position_lookback_closed_candles": 24,
            "adx_er_ranking_timeframes": ["1h"],
            "signal_search_window_minutes": 60,
            "ranked_candidate_count": len(selected),
            "selected_quality_passed_count": selected_quality_passed_count,
            "newly_selected_count": newly_selected_count,
            "persistent_quality_override_count": persistent_quality_override_count,
            "ranking_priority": (raw_result.get("selection_policy") or {}).get("ranking_priority", []),
        },
        "candidate_set_hash": _candidate_set_hash(selected, gate),
        "policy": "BTC market-window permission and final signal controls remain unchanged. Candidate selection is replaced: require a healthy daily trend aligned with BTC, a completed 1H pullback/base with initial return toward the main trend, direction-aligned 1H RSI and non-blocked 1H fatigue. Rank the best 10 by continuation opportunity with equal weights for closed-1H ADX, closed-1H ER and position within the prior 24 closed 1H candles (BUY favors the low; SELL favors the high). Remove daily-mover top-10 priority, all 6H ADX/ER ranking, legacy 15M SQZMOM admission and 4H asset-trend selection gates. Every candidate has a fixed 60-minute signal-search window. Entry uses the original 5M formula. No standalone Engine 3 process or order execution is used.",
        "automatic_telegram_report": "BTC 30m breakout alerts are sent by Engine 1; Engine 2 refreshes the window button and does not duplicate breakout alerts.",
    }
    _record_btc_market_window_transition(document, token, repository)
    save_json(
        ENGINE2_PATH, document, token, repository,
        "Publish NEXUS SMC-only Engine 2 candidate handoff",
    )
    # The Telegram market-window control is refreshed on every Engine 2 cycle,
    # including closed/unknown states and zero-candidate results.
    # Close/refresh the visible Telegram window before slower diagnostics writes.
    _refresh_telegram_market_window_button(document, token, repository)
    save_json(
        ENGINE2_FILTER_REPORT_PATH, filter_report, token, repository,
        "Publish NEXUS SMC-only Engine 2 diagnostics",
    )
    has_active_candidates = bool(gate.get("active") is True and selected)
    _set_engine2_workflow_output(has_active_candidates)
    print(json.dumps({
        "engine": "engine2",
        "status": "ok" if gate.get("active") is True else "market_window_closed",
        "btc_gate": gate, "market_scan_started": bool(gate.get("active") is True),
        "active_candidates": len(selected),
        "symbols": [x.get("symbol") for x in selected],
    }, ensure_ascii=False), flush=True)


def live_entry_confirmed(plan: dict[str, Any], live_price: float | None = None) -> bool:
    """Confirm entry using the original latest-closed-5M MACD trigger formula."""
    if str(plan.get("status") or "").lower() in {
        "insufficient_data", "data_fetch_failed", "invalidated", "no_setup",
    }:
        return False

    def passed(item: Any) -> bool:
        if not isinstance(item, dict):
            return False
        # sequence_passed reflects this cycle's raw result; no prior pass is latched.
        if "sequence_passed" in item:
            return item.get("sequence_passed") is True
        return item.get("confirmed") is True  # compatibility for direct callers/tests

    technical = passed(plan.get("5m_alignment"))
    valid_price = (
        isinstance(live_price, (int, float)) and not isinstance(live_price, bool)
        and isfinite(float(live_price)) and float(live_price) > 0
    )
    return bool(technical and valid_price)

def _live_asset_fatigue_gate(
    client: KrakenPublicClient, candidate: dict[str, Any], direction: str,
) -> dict[str, Any]:
    """Apply the fresh 1H asset-fatigue guard after the 5m final trigger."""
    try:
        now_ms = int(utc_now().timestamp() * 1000)
        raw = client.get_candles(str(candidate.get("symbol") or ""), "1h", lookback_hours=240)
        candles = _closed_candles(raw, 3600, now_ms)
        if not _hourly_candles_fresh(candles, now_ms):
            return {"allowed": False, "reason": "asset_1h_fatigue_data_stale_or_missing"}
        fatigue = evaluate_hourly_fatigue(candles, direction)
        if fatigue.get("status") != "healthy" or fatigue.get("blocked") is True:
            return {
                "allowed": False, "reason": "asset_1h_fatigue_blocked_or_unknown",
                "fatigue": fatigue,
            }
        return {
            "allowed": True, "reason": "asset_1h_fatigue_clear",
            "fatigue": fatigue,
        }
    except Exception as exc:
        return {
            "allowed": False, "reason": "asset_1h_fatigue_validation_failed",
            "error": f"{type(exc).__name__}: {exc}",
        }


def _final_signal_geometry(
    plan: dict[str, Any], live_price: float | None, direction: str
) -> dict[str, Any]:
    """Calculate mandatory protective-stop and structural-target geometry for final issuance."""
    if (not isinstance(live_price, (int, float)) or isinstance(live_price, bool)
            or not isfinite(float(live_price)) or live_price <= 0):
        return {"valid": False, "reason": "قیمت زنده معتبر برای ورود نهایی در دسترس نیست."}
    side = "long" if direction == "bullish" else "short" if direction == "bearish" else None
    if side is None:
        return {"valid": False, "reason": "جهت سیگنال نهایی معتبر نیست."}

    entry = float(live_price)
    raw_stop = plan.get("stop_loss")
    swing_key = "swing_low_15m" if side == "long" else "swing_high_15m"
    swing = plan.get(swing_key)
    buffer = plan.get("stop_atr_buffer_15m")
    stop = None
    if (isinstance(swing, (int, float)) and not isinstance(swing, bool)
            and isfinite(float(swing)) and float(swing) > 0
            and isinstance(buffer, (int, float)) and not isinstance(buffer, bool)
            and isfinite(float(buffer)) and float(buffer) > 0):
        structural_stop = float(swing) - float(buffer) if side == "long" else float(swing) + float(buffer)
        raw_stop_valid = (
            isinstance(raw_stop, (int, float)) and not isinstance(raw_stop, bool)
            and isfinite(float(raw_stop)) and float(raw_stop) > 0
        )
        if structural_stop > 0 and (structural_stop < entry if side == "long" else structural_stop > entry):
            if raw_stop_valid:
                candidate_stop = float(raw_stop)
                # A supplied stop is accepted only if it is at least as
                # protective as the buffered 15M swing boundary.
                if candidate_stop < structural_stop if side == "long" else candidate_stop > structural_stop:
                    stop = candidate_stop
                else:
                    stop = structural_stop
            else:
                stop = structural_stop

    # Keep only original intact 1H structural targets that remain ahead of
    # the actual live entry. Never fall back to stale targets behind market.
    raw_targets = plan.get("targets") or {}
    valid_values = []
    for value in raw_targets.values():
        if (not isinstance(value, (int, float)) or isinstance(value, bool)
                or not isfinite(float(value)) or value <= 0):
            continue
        target = float(value)
        if target > entry if side == "long" else target < entry:
            valid_values.append(target)
    ordered = sorted(set(valid_values), reverse=(side == "short"))
    targets = {f"tp{index}": value for index, value in enumerate(ordered, 1)}

    risk_distance = abs(entry - stop) if stop is not None else None
    risk_pct = risk_distance / entry * 100.0 if risk_distance is not None else None
    risk_reward = (
        {key: abs(value - entry) / risk_distance for key, value in targets.items()}
        if risk_distance is not None and risk_distance > 0 else {}
    )
    nearest_rr = min(risk_reward.values()) if risk_reward else None
    leverage = plan.get("recommended_leverage", 10.0)
    if (not isinstance(leverage, (int, float)) or isinstance(leverage, bool)
            or not isfinite(float(leverage)) or leverage <= 0):
        leverage = 10.0
    margin_loss = risk_pct * float(leverage) if risk_pct is not None else None

    # Final issuance requires a valid stop beyond the 15M swing and at least
    # one intact 1H target in the signal direction. RR and leverage exposure
    # remain diagnostics and do not impose extra thresholds.
    if stop is None:
        return {"valid": False, "reason": "حد ضرر معتبر پشت سویینگ ۱۵دقیقه در سمت درست قیمت زنده موجود نیست."}
    if not targets:
        return {"valid": False, "reason": "هیچ هدف ساختاری معتبر یک‌ساعته در جهت سیگنال و فراتر از قیمت ورود زنده موجود نیست."}
    return {
        "valid": True, "entry_price": entry, "stop_loss": stop,
        "targets": targets, "risk_distance": risk_distance,
        "risk_pct_price": risk_pct, "risk_reward": risk_reward,
        "nearest_target_reward_risk": nearest_rr,
        "recommended_leverage": float(leverage),
        "margin_loss_pct_at_recommended_leverage": margin_loss,
        "protective_stop_available": stop is not None,
        "structural_target_available": bool(targets),
    }


def _signal_time_details(signal_at: str | None) -> tuple[str, str]:
    """Render the immutable final-confirmation time in Tehran and its live age."""
    confirmed_at = parse_time(signal_at)
    if confirmed_at is None:
        return "نامشخص", "زمان تأیید نهایی در دسترس نیست"
    age_seconds = max(0, int((utc_now() - confirmed_at.astimezone(timezone.utc)).total_seconds()))
    local_time = confirmed_at.astimezone(ZoneInfo("Asia/Tehran")).strftime("%Y-%m-%d %H:%M:%S")
    hours, remainder = divmod(age_seconds, 3600)
    minutes, seconds = divmod(remainder, 60)
    if hours:
        age_text = f"{hours} ساعت و {minutes} دقیقه و {seconds} ثانیه"
    elif minutes:
        age_text = f"{minutes} دقیقه و {seconds} ثانیه"
    else:
        age_text = f"{seconds} ثانیه"
    freshness = "تازه" if age_seconds <= 30 * 60 else "⚠️ بیش از ۳۰ دقیقه از تأیید گذشته؛ سیگنال قدیمی است"
    return local_time, f"{age_text} | {freshness}"


def _signal_message(event: dict[str, Any]) -> str:
    side = "خرید 🟢 (BUY)" if event.get("direction") == "bullish" else "فروش 🔴 (SELL)"
    tehran_signal_time, signal_age_text = _signal_time_details(event.get("signal_at"))
    def fmt_number(value: Any, spec: str = ".8g", fallback: str = "ناموجود") -> str:
        return format(value, spec) if isinstance(value, (int, float)) else fallback

    def fatigue_summary(label: str, guard: dict[str, Any] | None) -> str:
        guard = guard if isinstance(guard, dict) else {}
        status_labels = {
            "healthy": "سالم و بدون خستگی مؤثر",
            "caution": "هشدار خستگی",
            "blocked": "خسته / فرسوده",
            "unknown": "نامشخص",
        }
        status = status_labels.get(str(guard.get("status") or "unknown"), "نامشخص")
        score = guard.get("score")
        score_text = f"{score}/100" if isinstance(score, (int, float)) else "ناموجود"
        blocked = "بله" if guard.get("blocked") is True else "خیر" if guard.get("blocked") is False else "نامشخص"
        reversal = "تأیید شده" if guard.get("reversal_confirmed") is True else "تأیید نشده" if guard.get("reversal_confirmed") is False else "نامشخص"
        evidence = guard.get("evidence_group_count")
        evidence_text = str(evidence) if isinstance(evidence, (int, float)) else "نامشخص"
        return f"خستگی ۱H {label}: {status} | امتیاز: {score_text} | مسدودکننده: {blocked} | شواهد مستقل: {evidence_text} | برگشت روند: {reversal}"

    asset_fatigue_text = fatigue_summary("ارز", event.get("hourly_fatigue_guard"))
    btc_fatigue_text = fatigue_summary(
        "بیت‌کوین", (event.get("btc_final_check") or {}).get("hourly_fatigue_guard"),
    )

    targets = event.get("targets") or {}
    target_text = " | ".join(
        f"TP{i}: {fmt_number(targets.get(key))}"
        for i, key in enumerate(("tp1", "tp2", "tp3", "tp4"), 1)
        if isinstance(targets.get(key), (int, float))
    )
    display_item = {
        "symbol": event.get("symbol"), "direction": event.get("direction"),
        "technical_rating": event.get("technical_rating"),
        "hourly_fatigue_guard": event.get("hourly_fatigue_guard") or {},
        "hourly": event.get("hourly") or {},
        "daily_return_24h_pct": event.get("daily_return_24h_pct"),
        "asset_1h_log_regression_midline": event.get("asset_1h_log_regression_midline"),
        "daily_directional_top_10": event.get("daily_directional_top_10") is True,
    }
    from main import format_asset_summary
    risk_reward = event.get("risk_reward") or {}
    if not risk_reward:
        entry_price = event.get("entry_price")
        stop_price = event.get("stop_loss")
        risk_distance = (
            abs(float(entry_price) - float(stop_price))
            if isinstance(entry_price, (int, float)) and isinstance(stop_price, (int, float))
            else 0.0
        )
        if risk_distance > 0:
            risk_reward = {
                key: abs(float(target) - float(entry_price)) / risk_distance
                for key, target in (event.get("targets") or {}).items()
                if isinstance(target, (int, float))
            }
    nearest_rr = event.get("nearest_target_reward_risk")
    numeric_rr = [value for value in risk_reward.values() if isinstance(value, (int, float))]
    if nearest_rr is None and numeric_rr:
        nearest_rr = min(numeric_rr)
    risk_reward_text = " | ".join(
        f"{key.upper()} {float(value):.2f}R"
        for key, value in risk_reward.items()
        if isinstance(value, (int, float))
    )
    planned_zone = event.get("planned_entry_zone") or {}
    planned_zone_text = (
        f"{planned_zone['low']:.8g} تا {planned_zone['high']:.8g}"
        if isinstance(planned_zone.get("low"), (int, float))
        and isinstance(planned_zone.get("high"), (int, float))
        else "ناموجود"
    )
    volume_15m = event.get("volume_ratio_15m")
    volume_15m_confirmed = event.get("volume_participation_15m_confirmed")
    if volume_15m_confirmed is None:
        volume_15m_confirmed = (
            ((event.get("15m_trigger") or {}).get("checks") or {}).get("volume_participation")
        )
    volume_15m_status = (
        "بله" if volume_15m_confirmed is True
        else "خیر" if volume_15m_confirmed is False
        else "نامشخص"
    )
    volume_15m_text = (
        f"{float(volume_15m):.2f}x میانگین | مشارکت در امتیاز تریگر: {volume_15m_status}"
        if isinstance(volume_15m, (int, float)) else "ناموجود"
    )
    volume_5m = event.get("volume_ratio_5m")
    volume_5m_text = (
        f"{float(volume_5m):.2f}x میانگین (اطلاعاتی؛ شرط مستقل صدور سیگنال نیست)"
        if isinstance(volume_5m, (int, float)) else "ناموجود"
    )
    lines = [
        "🚨 NEXUS FUTURES | سیگنال خودکار نهایی موتور دوم",

        format_asset_summary(display_item),
        f"وضعیت سیگنال: نهایی | جهت: {side}",
        f"زمان تأیید نهایی (تهران): {event.get('signal_at_tehran') or tehran_signal_time}",
        f"مدت سپری‌شده از تأیید نهایی تا ارسال: {signal_age_text}",
        f"قیمت زنده هنگام تأیید: {fmt_number(event.get('live_price'))}",
        "──────── SETUP ────────",
        f"قیمت فعلی مبنای ستاپ: {fmt_number(event.get('setup_entry_price'))}",
        f"حد ضرر ۶ساعته (SL): {fmt_number(event.get('setup_stop_loss_6h'))} | وضعیت: {event.get('setup_stop_status', 'ناموجود')}",
        f"فاصله تا SL: {fmt_number(event.get('setup_stop_distance'))} | فاصله درصدی: {fmt_number(event.get('setup_stop_distance_pct'), '.3f')}%",
        f"اهرم پیشنهادی: {fmt_number(event.get('setup_recommended_leverage'), '.2f')}x | زیان در SL: ۳۰٪ موجودی اولیه با فرض مارجین ۱۰۰٪ موجودی",
        f"حد سود ۲۴ساعته Log Regression (TP): {fmt_number(event.get('setup_take_profit_24h'))} | شیب ساعتی: {fmt_number(event.get('setup_logreg_slope_pct_hour'), '.4f')}% | وضعیت: {event.get('setup_tp_status', 'ناموجود')}",
        "اولین برخورد SL/TP: در انتظار",
        "────────────────────",
        f"قیمت ورود: {fmt_number(event.get('entry_price'))}",
        (f"محدوده ورود: {fmt_number((event.get('entry_zone') or {}).get('low'))} تا {fmt_number((event.get('entry_zone') or {}).get('high'))}"
         if event.get("entry_zone") else "نوع ورود: قیمت بازار در لحظه تکمیل تمام شروط"),
        f"برنامه ورود اولیه: {event.get('planned_entry', 'ناموجود')} | محدوده مرجع اولیه: {planned_zone_text} (صرفاً مرجع؛ نه سفارش Limit)",

        f"کف/سقف محاسبه‌شده 5M: کف {fmt_number(event.get('swing_low_5m'), fallback='ناموجود')} | سقف {fmt_number(event.get('swing_high_5m'), fallback='ناموجود')}",
        f"کف/سقف ساختاری 1H: کف {fmt_number(event.get('hourly_structural_floor_1h'))} | سقف {fmt_number(event.get('hourly_structural_ceiling_1h'))}",
        f"قیمت ورود نهایی: {fmt_number(event.get('entry_price'))} | مبنای ورود: قیمت بازار هنگام تکمیل شروط",
        (f"حد ضرر ساختاری اعتبارسنجی ورود 15M (جدا از SL ستاپ): {fmt_number(event.get('stop_loss'))} | کف/سقف مبنا: {fmt_number(event.get('stop_structure_level_15m'))}"
         if event.get("stop_structure_timeframe") == "15m"
         else f"حد ضرر ساختاری اعتبارسنجی ورود 1H (جدا از SL ستاپ): {fmt_number(event.get('stop_loss'))} | سطح مبنا: {fmt_number(event.get('stop_structure_level_1h'))}"),
        f"اهداف ساختاری 1H: {target_text}",
        f"ریسک قیمتی حد ضرر ساختاری فعلی (جدا از SL شش‌ساعته SETUP): {fmt_number(event.get('risk_pct_price'), '.2f')}%",
        f"نسبت سود به ریسک هدف‌ها: {risk_reward_text or 'ناموجود'} | نزدیک‌ترین هدف: {nearest_rr if nearest_rr is not None else 'ناموجود'}R",
        f"اهرم و ریسک ساختاری قدیمی (صرفاً تشخیصی؛ مبنای ستاپ نیست): {fmt_number(event.get('recommended_leverage'), '.1f', 'ناموجود')}x | زیان مارجین برآوردی: {fmt_number(event.get('margin_loss_pct_at_recommended_leverage'), '.1f')}%",
         f"شیب دو نوک هیستوگرام MACD 5M: {((event.get('5m_alignment') or {}).get('slope_pattern') or 'نامشخص')}",
        f"شیب دو نوک هیستوگرام MACD 1M: {((event.get('1m_macd_alignment') or {}).get('slope_pattern') or 'نامشخص')}",
        f"وضعیت تأیید ستاپ موتور دوم: {'تکمیل شده' if event.get('entry_setup_confirmed', True) else 'در انتظار تکمیل'}",
        f"مجوز نهایی BTC (شکست SMC ۳۰دقیقه + خستگی جهت‌دار ۱H + RSI/سیگنال ۱H): {'تأیید شد' if event.get('btc_final_check', {}).get('allowed') else 'تأیید نشد'} | جهت: {event.get('btc_final_check', {}).get('btc_direction', 'نامشخص')} | خستگی: {(event.get('btc_final_check', {}).get('hourly_fatigue_guard') or {}).get('status', 'نامشخص')} | RSI: {(event.get('btc_final_check', {}).get('rsi_1h') or {}).get('value', 'نامشخص')} | سیگنال: {(event.get('btc_final_check', {}).get('rsi_1h') or {}).get('signal', 'نامشخص')}",
        asset_fatigue_text,
        btc_fatigue_text,
    ]
    lines.extend(_format_rsi14_1h(
        f"ارز {event.get('symbol') or 'سیگنال'}", event.get("asset_market") or {},
    ))
    lines.extend(_format_rsi14_1h("بیت‌کوین", event.get("btc_market") or {}))
    lines.extend(_format_market_snapshot("بیت‌کوین", event.get("btc_market") or {}))
    lines.extend(_format_market_snapshot("طلا / XAUT", event.get("gold_market") or {}))
    lines.append("این پیام سیگنال تحلیلی است؛ هیچ سفارش معاملاتی به صرافی ارسال نشده است.")
    return "\n".join(lines)


def _load_ticker_prices(client: KrakenPublicClient, symbols: list[str]) -> dict[str, float]:
    wanted = {str(x).upper() for x in symbols}
    prices: dict[str, float] = {}
    for ticker in client.get_perpetual_tickers():
        symbol = str(ticker.get("symbol") or "").upper()
        if symbol not in wanted:
            continue
        try:
            price = float(ticker.get("last"))
        except (TypeError, ValueError):
            continue
        if price > 0:
            prices[symbol] = price
    return prices


def _send_signal_chart_images(event: dict[str, Any]) -> bool:
    """Deliver asset-chart buttons only; actual images require an explicit user click."""
    token = os.environ.get("TELEGRAM_BOT_TOKEN", "")
    chat_id = os.environ.get("TELEGRAM_CHAT_ID", "")
    if not token or not chat_id:
        return True
    candidate = event.get("candidate") if isinstance(event.get("candidate"), dict) else {}
    asset = event.get("asset") if isinstance(event.get("asset"), dict) else {}
    signal_symbol = str(
        event.get("symbol") or event.get("asset_symbol")
        or candidate.get("symbol") or asset.get("symbol") or ""
    ).strip().upper()
    if not signal_symbol:
        print("signal delivery: signal symbol is missing; chart buttons remain pending.", flush=True)
        return False
    symbols = list(dict.fromkeys([BTC_SYMBOL, "PF_XAUTUSD", signal_symbol]))
    delivered = set(str(item).upper() for item in (event.get("chart_delivered_symbols") or []))
    if all(symbol in delivered for symbol in symbols):
        return True
    rows = [
        [{"text": f"📈 ارز | {symbol}", "callback_data": f"asset_detail|{symbol}"}]
        for symbol in symbols
    ]
    rows.extend(_telegram_inline_keyboard().get("inline_keyboard", []))
    payload = {
        "chat_id": chat_id,
        "text": (
            f"📊 نمودارهای مربوط به سیگنال {signal_symbol}\n"
            "برای مشاهدهٔ نمودار BTC، XAUT یا ارز سیگنال، دکمهٔ همان ارز را بزنید. "
            "هیچ تصویری به‌صورت خودکار ارسال نمی‌شود."
        ),
        "disable_web_page_preview": True,
        "reply_markup": {"inline_keyboard": rows},
    }
    response = requests.post(
        f"{API}/bot{token}/sendMessage", json=payload, timeout=30,
    )
    response.raise_for_status()
    result = response.json()
    if not result.get("ok"):
        raise RuntimeError(f"Telegram rejected signal asset buttons: {result}")
    telegram_result = result.get("result") or {}
    archive_telegram_delivery(
        kind="text", text=payload["text"], telegram_result=telegram_result,
        source="independent_runner_signal_asset_buttons",
    )
    event["chart_delivered_symbols"] = symbols
    # This signal message owns its inline keyboard in Telegram. Do not write its
    # message_id into telegram_menu_state.json: that state belongs exclusively
    # to the latest report/menu message that Engine 2 refreshes. Keeping the
    # two message lifecycles separate prevents later refreshes from targeting
    # this signal message or replacing its asset buttons.
    return True


def _calculate_signal_setup_levels(
    symbol: str, direction: str, live_price: Any, signal_at: datetime,
    log_regression: dict[str, Any] | None, client: KrakenPublicClient,
) -> dict[str, Any]:
    """Build report-only 6H SL, 24H Log Regression TP and 30% full-balance risk leverage."""
    result: dict[str, Any] = {
        "setup_entry_price": _number(live_price),
        "setup_stop_loss_6h": None, "setup_stop_distance": None,
        "setup_stop_distance_pct": None, "setup_recommended_leverage": None,
        "setup_balance_loss_pct": 30.0, "setup_margin_assumption_pct": 100.0,
        "setup_take_profit_24h": None, "setup_logreg_slope_pct_hour": None,
        "setup_stop_status": "unavailable", "setup_tp_status": "unavailable",
    }
    entry = _number(live_price)
    side = str(direction or "").lower()
    if entry is None or entry <= 0 or side not in ("bullish", "bearish"):
        return result

    # Closed one-minute candles covering the exact six hours before signal issuance.
    try:
        candles = client.get_candles(symbol, "1m", lookback_hours=7)
        signal_ms = int(signal_at.timestamp() * 1000)
        closed = []
        for candle in candles:
            try:
                stamp = int(float(candle.get("time")))
                if stamp < 10_000_000_000:
                    stamp *= 1000
                high, low = float(candle.get("high")), float(candle.get("low"))
            except (TypeError, ValueError, OverflowError):
                continue
            if high <= 0 or low <= 0 or high < low:
                continue
            if signal_ms - 6 * 60 * 60 * 1000 <= stamp and stamp + 60_000 <= signal_ms:
                closed.append((stamp, high, low))
        closed.sort(key=lambda item: item[0])
        # Require at least five hours of valid minute bars; the min/max is
        # calculated across the exact six-hour window before signal issuance.
        if len(closed) >= 300:
            stop = min(row[2] for row in closed) if side == "bullish" else max(row[1] for row in closed)
            correctly_placed = stop < entry if side == "bullish" else stop > entry
            if correctly_placed:
                distance = abs(entry - stop)
                distance_pct = distance / entry * 100.0
                result.update({
                    "setup_stop_loss_6h": stop,
                    "setup_stop_distance": distance,
                    "setup_stop_distance_pct": distance_pct,
                    "setup_recommended_leverage": 30.0 / distance_pct if distance_pct > 0 else None,
                    "setup_stop_status": "ok",
                })
            else:
                result["setup_stop_status"] = "six_hour_extreme_not_beyond_entry"
        else:
            result["setup_stop_status"] = "insufficient_six_hour_minute_history"
    except Exception as exc:
        result["setup_stop_status"] = f"market_data_error:{type(exc).__name__}"

    # Project the existing 1H Log Regression midline's hourly percentage slope
    # forward for 24 hours. This is report-only and does not affect signal gating.
    lr = log_regression if isinstance(log_regression, dict) else {}
    current = _number(lr.get("current_midline"))
    previous = _number(lr.get("previous_midline"))
    slope_pct = _number(lr.get("slope_pct"))
    if current is not None and previous is not None and current > 0 and previous > 0:
        ratio = current / previous
        try:
            projected = current * (ratio ** 24)
        except (OverflowError, ZeroDivisionError):
            projected = None
        if projected is not None and projected > 0 and isfinite(projected):
            result["setup_logreg_slope_pct_hour"] = (ratio - 1.0) * 100.0
            aligned = projected > entry if side == "bullish" else projected < entry
            if aligned:
                result["setup_take_profit_24h"] = projected
                result["setup_tp_status"] = "ok"
            else:
                result["setup_tp_status"] = "projected_midline_not_in_signal_direction"
    elif slope_pct is not None and current is not None and current > 0:
        try:
            projected = current * ((1.0 + slope_pct / 100.0) ** 24)
        except (OverflowError, ValueError):
            projected = None
        if projected is not None and projected > 0 and isfinite(projected):
            result["setup_logreg_slope_pct_hour"] = slope_pct
            aligned = projected > entry if side == "bullish" else projected < entry
            if aligned:
                result["setup_take_profit_24h"] = projected
                result["setup_tp_status"] = "ok"
            else:
                result["setup_tp_status"] = "projected_midline_not_in_signal_direction"
    else:
        result["setup_tp_status"] = "log_regression_slope_unavailable"
    return result


def _update_signal_archive_first_touch(
    archive_events: list[dict[str, Any]], client: KrakenPublicClient,
    token: str, repository: str, cleared_at: str | None = None,
) -> bool:
    """Persist first 1m-candle touch; avoid a GitHub write on every monitoring cycle."""
    now = utc_now()
    now_ms = int(now.timestamp() * 1000)
    cleared_time = parse_time(cleared_at)
    grouped: dict[str, list[dict[str, Any]]] = {}
    for event in archive_events:
        if not isinstance(event, dict) or event.get("setup_first_touch"):
            continue
        if event.get("setup_stop_loss_6h") is None or event.get("setup_take_profit_24h") is None:
            continue
        signal_at = parse_time(event.get("signal_at"))
        if signal_at is None or (cleared_time and signal_at <= cleared_time):
            continue
        symbol = str(event.get("symbol") or "").strip().upper()
        if symbol:
            grouped.setdefault(symbol, []).append(event)

    changed = False
    for symbol, records in grouped.items():
        first_scan_records = [
            event for event in records
            if parse_time(event.get("setup_tracking_started_at")) is None
        ]
        if not first_scan_records and now.timestamp() - _LAST_SIGNAL_TOUCH_SCAN_AT.get(symbol, 0.0) < 55:
            continue

        # On first scan, recover from signal time (up to seven days). Later
        # scans use a rolling two-hour overlap, enough for the 30s engine loop
        # without rewriting the archive on every cycle.
        recoverable = []
        history_gap_started_ids: set[int] = set()
        for event in first_scan_records:
            signal_at = parse_time(event.get("signal_at"))
            if signal_at is None:
                continue
            age_hours = max(1, int(ceil((now - signal_at).total_seconds() / 3600.0)) + 1)
            if age_hours > 168:
                event["setup_tracking_history_gap"] = True
                event["setup_tracking_started_at"] = now.isoformat()
                history_gap_started_ids.add(id(event))
                changed = True
            else:
                recoverable.append((event, age_hours))
        lookback_hours = max([2, *(age for _, age in recoverable)])
        try:
            candles = client.get_candles(symbol, "1m", lookback_hours=lookback_hours)
        except Exception as exc:
            print(f"SL/TP touch scan unavailable for {symbol}: {type(exc).__name__}: {exc}", flush=True)
            continue

        parsed = []
        for candle in candles:
            try:
                stamp = int(float(candle.get("time")))
                if stamp < 10_000_000_000:
                    stamp *= 1000
                high, low = float(candle.get("high")), float(candle.get("low"))
            except (TypeError, ValueError, OverflowError):
                continue
            close_ms = stamp + 60_000
            if low > 0 and high >= low and close_ms <= now_ms:
                parsed.append((stamp, close_ms, high, low))
        parsed.sort(key=lambda item: item[0])

        for event in records:
            if event.get("setup_first_touch") or id(event) in history_gap_started_ids:
                continue
            signal_at = parse_time(event.get("signal_at"))
            if signal_at is None:
                continue
            first_scan = parse_time(event.get("setup_tracking_started_at")) is None
            tracking_started = parse_time(event.get("setup_tracking_started_at"))
            lower_bound = (
                signal_at.timestamp() * 1000 if first_scan
                else max(
                    now_ms - 2 * 60 * 60 * 1000,
                    tracking_started.timestamp() * 1000 if tracking_started else signal_at.timestamp() * 1000,
                )
            )
            side = str(event.get("direction") or "").lower()
            stop = float(event["setup_stop_loss_6h"])
            target = float(event["setup_take_profit_24h"])
            for stamp, close_ms, high, low in parsed:
                # The signal can be issued in the middle of a 1m candle. Its
                # OHLC range includes trades from before issuance, so it cannot
                # establish the first post-signal SL/TP touch. On the first
                # historical scan, only candles opened at/after signal time count.
                if (stamp < lower_bound if first_scan else close_ms <= lower_bound):
                    continue
                sl_hit = low <= stop if side == "bullish" else high >= stop
                tp_hit = high >= target if side == "bullish" else low <= target
                if sl_hit or tp_hit:
                    if sl_hit and tp_hit:
                        event["setup_first_touch"] = "ambiguous_same_1m_candle"
                    elif event.get("setup_tracking_history_gap"):
                        event["setup_first_touch"] = "sl_after_history_gap" if sl_hit else "tp_after_history_gap"
                    else:
                        event["setup_first_touch"] = "sl" if sl_hit else "tp"
                    event["setup_first_touch_at"] = datetime.fromtimestamp(
                        close_ms / 1000, tz=timezone.utc
                    ).isoformat()
                    event["setup_first_touch_candle"] = {
                        "open_time": datetime.fromtimestamp(stamp / 1000, tz=timezone.utc).isoformat(),
                        "high": high, "low": low,
                    }
                    changed = True
                    break
            if first_scan and not event.get("setup_tracking_started_at"):
                event["setup_tracking_started_at"] = now.isoformat()
                changed = True
        _LAST_SIGNAL_TOUCH_SCAN_AT[symbol] = now.timestamp()

    if changed:
        save_json(
            ENGINE2_SIGNAL_ARCHIVE_PATH,
            {"schema_version": "nexus.engine3.signals.v2", "events": archive_events,
             **({"cleared_at": cleared_at} if cleared_at else {})},
            token, repository, "Track first NEXUS signal SL/TP touch", compress=True,
        )
    return changed


def _signal_archive_record(event: dict[str, Any]) -> dict[str, Any]:
    """Persist the signal identity and complete decision snapshot for reliable rehydration."""
    fields = (
        "candidate_id", "signal_id", "entry_price", "stop_loss", "targets",
        "setup_entry_price", "setup_stop_loss_6h", "setup_stop_distance",
        "setup_stop_distance_pct", "setup_recommended_leverage",
        "setup_balance_loss_pct", "setup_margin_assumption_pct",
        "setup_take_profit_24h", "setup_logreg_slope_pct_hour",
        "setup_stop_status", "setup_tp_status", "setup_first_touch",
        "setup_first_touch_at", "setup_first_touch_candle",
        "setup_tracking_started_at", "setup_tracking_history_gap",
        "entry_zone", "planned_entry", "planned_entry_zone",
        "swing_low_15m", "swing_high_15m", "stop_structure_timeframe",
        "stop_structure_level_15m", "risk_distance", "risk_pct_price",
        "risk_reward", "nearest_target_reward_risk",
        "margin_loss_pct_at_recommended_leverage", "15m_trigger",
        "5m_alignment", "1m_macd_alignment", "macd_sequence",
        "hourly_fatigue_guard", "asset_live_final_gate",
        "btc_direction_current", "btc_gate", "btc_final_check",
        "source_engine1_generated_at", "source_engine2_generated_at",
        "technical_rating", "hourly", "daily_return_24h_pct",
        "asset_1h_log_regression_midline", "daily_directional_top_10",
        "signal_at_tehran", "delivery_status", "chart_delivered_symbols",
    )
    record = {
        "symbol": str(event.get("symbol") or event.get("asset_symbol") or "").upper(),
        "direction": str(event.get("direction") or "").lower(),
        "signal_at": event.get("signal_at"),
        "signal_price": event.get("live_price", event.get("signal_price")),
        "price_after_1h": None, "price_after_1h_at": None, "price_after_1h_status": "pending",
        "price_after_6h": None, "price_after_6h_at": None, "price_after_6h_status": "pending",
        "price_after_12h": None, "price_after_12h_at": None, "price_after_12h_status": "pending",
        "price_after_24h": None, "price_after_24h_at": None, "price_after_24h_status": "pending",
        "setup_first_touch": None, "setup_first_touch_at": None,
        "setup_tracking_started_at": None, "setup_tracking_history_gap": False,
    }
    for field in fields:
        if field in event:
            record[field] = event[field]
    return record


def _update_signal_archive_price_checkpoints(
    archive_events: list[dict[str, Any]], client: KrakenPublicClient,
    token: str, repository: str, cleared_at: str | None = None,
) -> bool:
    """Capture the first closed 1m candle at/after each target, retrying each cycle for up to 10m.

    The cycle runs the lookup as soon as the target time has passed. If the target
    candle is not yet available (or the API temporarily fails), the checkpoint
    stays pending for the next Engine 2 cycle, but never beyond 10 minutes.
    Existing checkpoint prices remain immutable; this is archive-only storage.
    """
    checkpoints = (
        (3600, "price_after_1h", "price_after_1h_at", "price_after_1h_status"),
        (21600, "price_after_6h", "price_after_6h_at", "price_after_6h_status"),
        (43200, "price_after_12h", "price_after_12h_at", "price_after_12h_status"),
        (86400, "price_after_24h", "price_after_24h_at", "price_after_24h_status"),
    )
    now = utc_now()
    now_ts = now.timestamp()
    now_ms = int(now_ts * 1000)
    cleared_time = parse_time(cleared_at)
    due_by_symbol: dict[str, list[tuple[dict[str, Any], int, str, str, str]]] = {}
    changed = False

    for event in archive_events:
        if not isinstance(event, dict):
            continue
        signal_at = parse_time(event.get("signal_at"))
        candidate = event.get("candidate") if isinstance(event.get("candidate"), dict) else {}
        asset = event.get("asset") if isinstance(event.get("asset"), dict) else {}
        symbol = str(
            event.get("symbol") or event.get("asset_symbol")
            or candidate.get("symbol") or asset.get("symbol") or ""
        ).strip().upper()
        if signal_at is None or not symbol or (cleared_time and signal_at <= cleared_time):
            continue

        for seconds, price_field, at_field, status_field in checkpoints:
            # Never overwrite a previously captured checkpoint.
            if event.get(price_field) is not None:
                continue
            if event.get(status_field) in ("unavailable", "missed_window"):
                continue

            target_ms = int((signal_at.timestamp() + seconds) * 1000)
            deadline_ms = target_ms + 10 * 60 * 1000
            if now_ms < target_ms:
                continue
            if now_ms > deadline_ms:
                event[status_field] = "unavailable"
                event[at_field] = None
                event[f"{price_field}_checked_at"] = now.isoformat()
                event[f"{price_field}_delay_seconds"] = int((now_ms - target_ms) / 1000)
                changed = True
                continue

            due_by_symbol.setdefault(symbol, []).append(
                (event, target_ms, price_field, at_field, status_field)
            )

    for symbol, due_items in due_by_symbol.items():
        try:
            # Only recent candles around the just-due target are required.
            candles = client.get_candles(symbol, "1m", lookback_hours=2)
        except Exception as exc:
            print(
                f"signal archive candles unavailable for {symbol}; checkpoints remain pending "
                f"for the next cycle: {type(exc).__name__}: {exc}", flush=True,
            )
            continue

        closed: list[tuple[int, float]] = []
        for candle in candles:
            try:
                stamp = int(float(candle.get("time")))
                if stamp < 10_000_000_000:
                    stamp *= 1000
                price = float(candle.get("close"))
            except (TypeError, ValueError):
                continue
            close_at = stamp + 60_000
            if price > 0 and close_at <= now_ms:
                closed.append((close_at, price))
        closed.sort(key=lambda item: item[0])

        for event, target_ms, price_field, at_field, status_field in due_items:
            if event.get(price_field) is not None or event.get(status_field) in ("unavailable", "missed_window"):
                continue
            deadline_ms = target_ms + 10 * 60 * 1000
            # Use the first candle that CLOSED at/after the target time. Do not
            # substitute the nearest candle before the target or the current ticker.
            matches = [
                (close_at, price) for close_at, price in closed
                if target_ms <= close_at <= min(now_ms, deadline_ms)
            ]
            if matches:
                actual_ms, price = matches[0]
                event[price_field] = float(price)
                event[at_field] = datetime.fromtimestamp(
                    actual_ms / 1000, tz=timezone.utc
                ).isoformat()
                event[status_field] = "recorded"
                event[f"{price_field}_checked_at"] = now.isoformat()
                event[f"{price_field}_delay_seconds"] = int((now_ms - target_ms) / 1000)
                changed = True
            elif now_ms >= deadline_ms:
                # The full 10-minute retry allowance elapsed without a usable
                # closed candle; stop retrying and record the missing checkpoint.
                event[status_field] = "unavailable"
                event[at_field] = None
                event[f"{price_field}_checked_at"] = now.isoformat()
                event[f"{price_field}_delay_seconds"] = int((now_ms - target_ms) / 1000)
                changed = True

    if changed:
        save_json(
            ENGINE2_SIGNAL_ARCHIVE_PATH,
            {"schema_version": "nexus.engine3.signals.v2", "events": archive_events,
             **({"cleared_at": cleared_at} if cleared_at else {})},
            token, repository, "Update NEXUS archived signal performance checkpoints", compress=True,
        )
    return changed


def _signal_chart_level_range(event: dict[str, Any]) -> dict[str, Any] | None:
    """Extract the immutable Engine 2 1H support/resistance box for charting."""
    candidate = event.get("candidate") if isinstance(event.get("candidate"), dict) else {}
    level_box = candidate.get("swing_setup") or event.get("swing_setup") or {}
    low = _number(level_box.get("allowed_price_box_low") or level_box.get("zone_low"))
    high = _number(level_box.get("allowed_price_box_high") or level_box.get("zone_high"))
    if low is None or high is None or not 0 < low < high:
        return None
    direction = str(event.get("direction") or candidate.get("direction") or "").lower()
    return {
        "low": low, "high": high,
        "direction": "BUY" if direction == "bullish" else "SELL",
    }

def _deliver_pending_signal_events(
    events: list[dict[str, Any]], token: str, repository: str,
    cleared_at: str | None = None,
    allowed_signal_ids: set[str] | None = None,
) -> int:
    """Claim signal delivery durably before sending; never retry an uncertain Telegram outcome."""
    delivered_count = 0
    changed = False
    cleared_time = parse_time(cleared_at)
    retained_events = []
    for event in events:
        event_time = parse_time(event.get("signal_at"))
        if cleared_time is not None and (event_time is None or event_time <= cleared_time):
            changed = True
            continue
        retained_events.append(event)
        if allowed_signal_ids is not None and str(event.get("signal_id") or "") not in allowed_signal_ids:
            continue
        delivery_status = event.get("delivery_status")
        if delivery_status == "sending":
            event["delivery_status"] = "delivery_unknown"
            event["delivery_error"] = "previous_send_interrupted_after_claim"
            event["delivery_reconciled_at"] = utc_now().isoformat()
            changed = True
            continue
        if delivery_status == "pending":
            event["delivery_status"] = "sending"
            event["send_started_at"] = utc_now().isoformat()
            try:
                save_json(
                    ENGINE2_SIGNAL_PENDING_DELIVERY_PATH,
                    {"schema_version": "nexus.engine3.pending-deliveries.v1", "events": events},
                    token, repository, "Claim NEXUS signal delivery before Telegram send",
                    compress=True,
                )
            except Exception as exc:
                event["delivery_status"] = "pending"
                event.pop("send_started_at", None)
                print(
                    f"engine2 signal delivery claim could not be persisted; Telegram send skipped: {type(exc).__name__}: {exc}",
                    flush=True,
                )
                continue
            try:
                if not send_telegram(_signal_message(event), include_menu=False):
                    event["delivery_status"] = "pending"
                    event.pop("send_started_at", None)
                    changed = True
                    continue
                event["delivery_status"] = "charts_pending"
                event["text_delivered_at"] = utc_now().isoformat()
                delivery_status = "charts_pending"
                try:
                    save_json(
                        ENGINE2_SIGNAL_PENDING_DELIVERY_PATH,
                        {"schema_version": "nexus.engine3.pending-deliveries.v1", "events": events},
                        token, repository, "Confirm NEXUS signal text delivery before chart buttons",
                        compress=True,
                    )
                except Exception as exc:
                    event["delivery_status"] = "delivery_unknown"
                    event["delivery_error"] = f"telegram_accepted_but_confirmation_write_failed:{type(exc).__name__}"
                    changed = True
                    print(
                        f"engine2 signal text was accepted but confirmation could not be persisted: {type(exc).__name__}: {exc}",
                        flush=True,
                    )
                    continue
            except Exception as exc:
                event["delivery_status"] = "delivery_unknown"
                event["delivery_error"] = f"telegram_send_outcome_unknown:{type(exc).__name__}"
                event["delivery_reconciled_at"] = utc_now().isoformat()
                changed = True
                print(
                    f"engine2 signal delivery outcome is unknown; automatic retry disabled: {type(exc).__name__}: {exc}",
                    flush=True,
                )
                continue
        if delivery_status == "charts_pending":
            previously_delivered_charts = list(event.get("chart_delivered_symbols") or [])
            try:
                if not _send_signal_chart_images(event):
                    changed = changed or event.get("chart_delivered_symbols", []) != previously_delivered_charts
                    continue
                event["delivery_status"] = "delivered"
                event["delivered_at"] = utc_now().isoformat()
                delivered_count += 1
                changed = True
            except Exception as exc:
                changed = changed or event.get("chart_delivered_symbols", []) != previously_delivered_charts
                print(
                    f"engine2 signal charts remain pending: {type(exc).__name__}: {exc}",
                    flush=True,
                )
    if changed:
        events[:] = [event for event in retained_events if event.get("delivery_status") != "delivered"]
        save_json(
            ENGINE2_SIGNAL_PENDING_DELIVERY_PATH,
            {"schema_version": "nexus.engine3.pending-deliveries.v1", "events": events},
            token, repository, "Update pending NEXUS signal delivery queue", compress=True,
        )
    return delivered_count


def _btc_final_signal_gate(client: KrakenPublicClient, direction: str) -> dict[str, Any]:
    """Revalidate the seven-hour BTC 30m SMC window, 15m confirmation and breakout-time RSI(14)."""
    checked_at = utc_now().isoformat()
    direction = str(direction or "").strip().lower()
    if direction not in ("bullish", "bearish"):
        return {"allowed": False, "reason": "btc_30m_smc_direction_unavailable", "checked_at": checked_at}
    try:
        now_ms = int(utc_now().timestamp() * 1000)

        # Re-read the BTC 30m structure immediately before signal issuance.
        # The latest confirmed 30m break owns a seven-hour window; a newer
        # opposite break replaces it and therefore invalidates the old handoff.
        from .smc_breakout import candles_from_rows, latest_smc_breakout
        raw_30m = client.get_candles(BTC_SYMBOL, "30m", lookback_hours=240)
        closed_30m = _closed_candles(raw_30m, 30 * 60, now_ms)
        if len(closed_30m) < 80:
            return {"allowed": False, "reason": "btc_30m_smc_data_unavailable", "checked_at": checked_at}
        latest_30m_time = int(closed_30m[-1].get("time") or 0)
        if now_ms - latest_30m_time > 90 * 60 * 1000:
            return {"allowed": False, "reason": "btc_30m_smc_data_stale", "checked_at": checked_at}
        smc_candles = candles_from_rows(closed_30m, 30 * 60, now_ms)
        latest_breakout = latest_smc_breakout(smc_candles)
        live_direction = str((latest_breakout or {}).get("direction") or "").strip().lower()
        live_color = str((latest_breakout or {}).get("color") or "").strip().lower()
        expected_color = "green" if live_direction == "bullish" else "red" if live_direction == "bearish" else ""
        if live_direction not in ("bullish", "bearish"):
            return {
                "allowed": False, "reason": "btc_30m_smc_breakout_unavailable",
                "btc_direction": live_direction or "unknown",
                "latest_smc_breakout": latest_breakout, "checked_at": checked_at,
            }
        if live_direction != direction:
            return {
                "allowed": False, "reason": "btc_30m_smc_direction_mismatch",
                "btc_direction": live_direction, "handoff_direction": direction,
                "latest_smc_breakout": latest_breakout, "checked_at": checked_at,
            }
        if live_color != expected_color:
            return {
                "allowed": False, "reason": "btc_30m_smc_color_mismatch",
                "btc_direction": live_direction, "breakout_color": live_color or "unknown",
                "expected_breakout_color": expected_color,
                "latest_smc_breakout": latest_breakout, "checked_at": checked_at,
            }
        breakout_event = (latest_breakout or {}).get("event") or latest_breakout or {}
        breakout_time_ms = _smc_breakout_time_ms(breakout_event)
        breakout_age_ms = now_ms - breakout_time_ms if breakout_time_ms is not None else None
        if breakout_age_ms is None or breakout_age_ms < -5 * 60 * 1000 or breakout_age_ms > BTC_PERMISSION_WINDOW_MS:
            return {
                "allowed": False, "reason": "btc_30m_smc_seven_hour_window_expired_or_unknown",
                "btc_direction": live_direction, "latest_smc_breakout": latest_breakout,
                "window": {"duration_hours": 7, "started_at_ms": breakout_time_ms,
                           "expires_at_ms": breakout_time_ms + BTC_PERMISSION_WINDOW_MS if breakout_time_ms is not None else None},
                "checked_at": checked_at,
            }

        # A second, independent 15m SMC break must agree with the 30m break.
        # Missing, stale, or opposite 15m structure fails closed before issuance.
        raw_15m = client.get_candles(BTC_SYMBOL, "15m", lookback_hours=72)
        closed_15m = _closed_candles(raw_15m, 15 * 60, now_ms)
        if len(closed_15m) < 80:
            return {"allowed": False, "reason": "btc_15m_smc_data_unavailable",
                    "btc_direction": direction, "latest_smc_breakout": latest_breakout,
                    "checked_at": checked_at}
        latest_15m_time = int(closed_15m[-1].get("time") or 0)
        if now_ms - latest_15m_time > 45 * 60 * 1000:
            return {"allowed": False, "reason": "btc_15m_smc_data_stale",
                    "btc_direction": direction, "latest_smc_breakout": latest_breakout,
                    "checked_at": checked_at}
        smc_15m_candles = candles_from_rows(closed_15m, 15 * 60, now_ms)
        latest_15m_breakout = latest_smc_breakout(smc_15m_candles)
        live_15m_direction = str((latest_15m_breakout or {}).get("direction") or "").strip().lower()
        if live_15m_direction not in ("bullish", "bearish"):
            return {"allowed": False, "reason": "btc_15m_smc_breakout_unavailable",
                    "btc_direction": direction, "latest_smc_breakout": latest_breakout,
                    "latest_15m_smc_breakout": latest_15m_breakout,
                    "checked_at": checked_at}
        if live_15m_direction != direction:
            return {"allowed": False, "reason": "btc_15m_smc_direction_mismatch",
                    "btc_direction": direction, "live_15m_direction": live_15m_direction,
                    "latest_smc_breakout": latest_breakout,
                    "latest_15m_smc_breakout": latest_15m_breakout,
                    "checked_at": checked_at}

        # Re-read closed BTC 1H candles and re-apply directional fatigue immediately
        # before issuance; missing or stale data fails closed.
        raw_1h = client.get_candles(BTC_SYMBOL, "1h", lookback_hours=240)
        closed_1h = _closed_candles(raw_1h, 60 * 60, now_ms)
        if len(closed_1h) < 60:
            return {"allowed": False, "reason": "btc_hourly_fatigue_data_unavailable",
                    "btc_direction": direction, "latest_smc_breakout": latest_breakout,
                    "checked_at": checked_at}
        latest_1h_time = int(closed_1h[-1].get("time") or 0)
        if now_ms - latest_1h_time > 3 * 60 * 60 * 1000:
            return {"allowed": False, "reason": "btc_hourly_fatigue_data_stale",
                    "btc_direction": direction, "latest_smc_breakout": latest_breakout,
                    "checked_at": checked_at}
        rsi_candles_at_break = [
            row for row in closed_1h
            if int(row.get("time") or 0) + ONE_HOUR_MS <= breakout_time_ms
        ]
        btc_fatigue = evaluate_hourly_fatigue(rsi_candles_at_break, direction)
        if btc_fatigue.get("status") == "unknown":
            return {"allowed": False, "reason": "btc_hourly_fatigue_data_unavailable",
                    "btc_direction": direction, "hourly_fatigue_guard": btc_fatigue,
                    "latest_smc_breakout": latest_breakout, "checked_at": checked_at}
        if btc_fatigue.get("blocked") is True:
            return {"allowed": False, "reason": "btc_hourly_fatigue_blocked",
                    "btc_direction": direction, "hourly_fatigue_guard": btc_fatigue,
                    "latest_smc_breakout": latest_breakout, "checked_at": checked_at}
        # RSI is checked against the 1H candle that had closed by the
        # 30m breakout candle's close. Its later movement cannot terminate
        # the seven-hour permission window.
        rsi_value, rsi_signal = _rsi_signal_pair(rsi_candles_at_break)
        if rsi_value is None:
            return {"allowed": False, "reason": "btc_hourly_rsi_at_breakout_unavailable",
                    "btc_direction": direction, "hourly_fatigue_guard": btc_fatigue,
                    "rsi_1h": {"status": "unknown", "value": rsi_value, "signal": rsi_signal},
                    "latest_smc_breakout": latest_breakout, "checked_at": checked_at}
        rsi_threshold_ok = rsi_value < 50.0 if direction == "bullish" else rsi_value > 50.0
        rsi_state = {"status": "ok", "value": round(rsi_value, 4),
                     "signal": round(rsi_signal, 4) if rsi_signal is not None else None,
                     "allowed": bool(rsi_threshold_ok), "timeframe": "1h",
                     "rule": "BUY: RSI below 50 at the SMC breakout; SELL: RSI above 50 at the SMC breakout"}
        if not rsi_threshold_ok:
            return {"allowed": False, "reason": "btc_hourly_rsi_not_on_required_side_of_50_at_breakout",
                    "btc_direction": direction, "hourly_fatigue_guard": btc_fatigue,
                    "rsi_1h": rsi_state, "latest_smc_breakout": latest_breakout,
                    "checked_at": checked_at}

        return {
            "allowed": True, "reason": "btc_30m_smc_seven_hour_window_15m_fatigue_and_rsi50_confirmed",
            "btc_direction": direction,
            "direction_source": "latest_valid_BTC_30m_SMC_breakout",
            "hourly_fatigue_guard": btc_fatigue, "rsi_1h": rsi_state,
            "window": {"duration_hours": 7, "started_at_ms": breakout_time_ms,
                       "expires_at_ms": breakout_time_ms + BTC_PERMISSION_WINDOW_MS,
                       "remaining_seconds": max(0, int((breakout_time_ms + BTC_PERMISSION_WINDOW_MS - now_ms) / 1000))},
            "latest_smc_breakout": latest_breakout,
            "latest_15m_smc_breakout": latest_15m_breakout,
            "checked_at": checked_at,
        }
    except Exception as exc:
        return {"allowed": False, "reason": f"btc_final_gate_failed:{type(exc).__name__}", "checked_at": checked_at}


def _engine2_signal_live_market_window(market_client: KrakenPublicClient,
                                  handoff_gate: dict[str, Any]) -> dict[str, Any]:
    """Require the current BTC market window to still match the Engine 2 handoff."""
    handoff_direction = str(handoff_gate.get("direction") or "").strip().lower()
    if handoff_gate.get("active") is not True or handoff_direction not in ("bullish", "bearish"):
        return {"allowed": False, "reason": "engine2_btc_market_window_closed",
                "btc_direction": handoff_direction or None}
    live = _btc_final_signal_gate(market_client, handoff_direction)
    live_direction = str(live.get("btc_direction") or "").strip().lower()
    if live.get("allowed") is not True:
        return {**live, "allowed": False}
    if live_direction != handoff_direction:
        return {**live, "allowed": False,
                "reason": "btc_live_direction_changed_since_engine2_handoff"}
    return live


def run_engine2_signal_cycle(token: str, repository: str) -> None:
    document, _ = load_json(ENGINE2_PATH, token, repository, default={})
    document = document if isinstance(document, dict) else {}
    # A closed BTC market window invalidates every candidate, even if an older
    # handoff document still contains a previously selected list.
    btc_gate = document.get("btc_gate") or {}
    selected_snapshot = list(document.get("selected_top_10") or [])
    active_snapshot = document.get("active_candidates")
    def _identity(rows: list[dict[str, Any]]) -> list[tuple[str, str, str]]:
        return [
            (str(row.get("candidate_id") or ""),
             str(row.get("symbol") or "").strip().upper(),
             str(row.get("direction") or "").strip().lower())
            for row in rows if isinstance(row, dict)
        ]
    canonical_list_valid = (
        len(selected_snapshot) <= MAX_ACTIVE_CANDIDATES
        and (active_snapshot is None or _identity(selected_snapshot) == _identity(list(active_snapshot or [])))
        and (document.get("selected_count") is None
             or str(document.get("selected_count")) == str(len(selected_snapshot)))
        and all(candidate_id and symbol and direction in ("bullish", "bearish")
                for candidate_id, symbol, direction in _identity(selected_snapshot))
    )
    candidates = (
        selected_snapshot
        if btc_gate.get("active") is True and canonical_list_valid else []
    )
    archive, _ = load_json(ENGINE2_SIGNAL_ARCHIVE_PATH, token, repository, default={"events": []})
    archive = archive if isinstance(archive, dict) else {"events": []}
    archive_cleared_at = archive.get("cleared_at")
    archive_events = list(archive.get("events") or [])
    pending_doc, _ = load_json(ENGINE2_SIGNAL_PENDING_DELIVERY_PATH, token, repository, default={"events": []})
    pending_doc = pending_doc if isinstance(pending_doc, dict) else {"events": []}
    events = list(pending_doc.get("events") or [])
    # The signal lock is committed before the pending queue and archive. If a
    # delivered event later disappears from the queue, an old archive copy
    # must never resurrect it as pending and resend the same Telegram text.
    signal_state_for_recovery, _ = load_json(
        ENGINE2_SIGNAL_STATE_PATH, token, repository, default={},
    )
    signal_state_for_recovery = (
        signal_state_for_recovery if isinstance(signal_state_for_recovery, dict) else {}
    )
    recovery_cooldowns = signal_state_for_recovery.get("symbol_signal_cooldowns") or {}
    archive_delivery_reconciled = _reconcile_legacy_archive_pending_events(
        archive_events, events, recovery_cooldowns, utc_now().timestamp(),
    )
    cleared_time = parse_time(archive_cleared_at)
    archive_keys = {(str(x.get("symbol") or "").upper(), str(x.get("direction") or "").lower(),
                     str(x.get("signal_at") or "")) for x in archive_events}
    for pending_event in events:
        stamp = parse_time(pending_event.get("signal_at"))
        if stamp is None or (cleared_time and stamp <= cleared_time):
            continue
        key = (str(pending_event.get("symbol") or "").upper(), str(pending_event.get("direction") or "").lower(),
               str(pending_event.get("signal_at") or ""))
        if key not in archive_keys:
            archive_events.append(_signal_archive_record(pending_event))
            archive_keys.add(key)
    if archive_delivery_reconciled or len(archive_events) != len(archive.get("events") or []):
        save_json(ENGINE2_SIGNAL_ARCHIVE_PATH,
                  {"schema_version": "nexus.engine3.signals.v2", "events": archive_events,
                   **({"cleared_at": archive_cleared_at} if archive_cleared_at else {})},
                  token, repository, "Reconcile NEXUS final-signal archive", compress=True)

    # An empty or closed Engine 2 handoff disables Engine 2 immediately:
    # no market client, archive price scan, pending delivery, or entry planning.
    has_trackable_signal_setup = any(
        isinstance(event, dict)
        and event.get("setup_first_touch") is None
        and event.get("setup_stop_loss_6h") is not None
        and event.get("setup_take_profit_24h") is not None
        for event in archive_events
    )
    archive_touch_client = KrakenPublicClient() if has_trackable_signal_setup else None
    if archive_touch_client is not None:
        _update_signal_archive_first_touch(
            archive_events, archive_touch_client, token, repository, archive_cleared_at,
        )

    if not candidates or btc_gate.get("active") is not True:
        # Reuse the state already loaded for archive reconciliation above.
        # Avoid a redundant repository read and keep closed/empty-cycle paths
        # deterministic for both runtime and mocked regression tests.
        state = signal_state_for_recovery
        inactive_state = {
            "schema_version": "nexus.engine3.state.v1",
            "updated_at": utc_now().isoformat(),
            "resolved_candidates": state.get("resolved_candidates") or {},
            "symbol_signal_cooldowns": state.get("symbol_signal_cooldowns") or {},
            "candidate_windows": {},
        }
        _save_engine2_signal_state_if_changed(
            inactive_state, state, token, repository,
            "Disable NEXUS Engine 2 when Engine 2 watchlist is empty",
        )
        inactive_status = {
            "schema_version": "nexus.engine3.status.v1",
            "checked_at": utc_now().isoformat(),
            "source_engine2_generated_at": document.get("generated_at"),
            "source_engine1_generated_at": document.get("source_engine1_generated_at"),
            "btc_gate": btc_gate,
            "market_context": document.get("market_context") or {},
            "candidate_count": 0, "paused_candidate_count": 0,
            "setup_ready_count": 0, "waiting_confirmation_count": 0,
            "planned_level_count": 0, "signal_count": 0,
            "pending_delivery_count": 0, "plans": [],
            "reason": (
                "engine2_top10_snapshot_mismatch" if not canonical_list_valid and btc_gate.get("active") is True
                else "no_active_engine2_candidates" if not candidates and btc_gate.get("active") is True
                else "btc_market_window_closed"
            ),
        }
        _save_engine2_signal_status_if_due(
            inactive_status, token, repository,
            "Disable NEXUS Engine 2 for closed window or empty Engine 2 list",
        )
        print(json.dumps({
            "engine": "engine2_signal", "status": "inactive",
            "reason": inactive_status["reason"], "candidate_count": 0,
        }, ensure_ascii=False), flush=True)
        return
    market_client = archive_touch_client or KrakenPublicClient()
    live_cycle_gate = None
    if candidates:
        live_cycle_gate = _engine2_signal_live_market_window(market_client, btc_gate)
        if live_cycle_gate.get("allowed") is not True:
            reason = str(live_cycle_gate.get("reason") or "btc_live_market_window_closed")
            document = _close_engine2_handoff(
                document, token, repository, reason, live_cycle_gate,
            )
            # Reuse the state already loaded for archive reconciliation.
            # A second repository read is unnecessary and makes this safety
            # path fragile when the backing store is briefly unavailable.
            state = signal_state_for_recovery
            inactive_state = {
                "schema_version": "nexus.engine3.state.v1",
                "updated_at": utc_now().isoformat(),
                "resolved_candidates": state.get("resolved_candidates") or {},
                "symbol_signal_cooldowns": state.get("symbol_signal_cooldowns") or {},
                "candidate_windows": {},
            }
            _save_engine2_signal_state_if_changed(
                inactive_state, state, token, repository,
                "Disable NEXUS Engine 2 after live BTC market-window closure",
            )
            inactive_status = {
                "schema_version": "nexus.engine3.status.v1",
                "checked_at": utc_now().isoformat(),
                "source_engine2_generated_at": document.get("generated_at"),
                "source_engine1_generated_at": document.get("source_engine1_generated_at"),
                "btc_gate": document.get("btc_gate") or {},
                "market_context": document.get("market_context") or {},
                "candidate_count": 0, "paused_candidate_count": 0,
                "setup_ready_count": 0, "waiting_confirmation_count": 0,
                "planned_level_count": 0, "signal_count": 0,
                "pending_delivery_count": 0, "plans": [],
                "reason": reason,
            }
            _save_engine2_signal_status_if_due(
                inactive_status, token, repository,
                "Stop NEXUS Engine 2 immediately after live BTC gate closes",
            )
            print(json.dumps({
                "engine": "engine2_signal", "status": "inactive",
                "reason": reason, "candidate_count": 0,
            }, ensure_ascii=False), flush=True)
            return
    _update_signal_archive_price_checkpoints(
        archive_events, market_client, token, repository, archive_cleared_at
    )
    handoff_btc_direction = str((document.get("btc_gate") or {}).get("direction") or
                                document.get("btc_hourly_direction") or "").lower()
    handoff_candidate_count = len(candidates)
    state = signal_state_for_recovery
    previous_state_document = json.loads(json.dumps(state))

    # Rebuild the per-symbol lock before touching the delivery queue. Only the
    # signal that owns an active lock may continue delivery; other queued events
    # for that symbol are suppressed and cannot be replayed.
    resolved = state.get("resolved_candidates") or {}
    symbol_signal_cooldowns = _reconcile_symbol_signal_cooldowns(
        dict(state.get("symbol_signal_cooldowns") or {}),
        [*archive_events, *events, *resolved.values()],
        utc_now(), cleared_at=archive_cleared_at,
    )
    if _suppress_pending_signals_during_symbol_cooldown(
        events, symbol_signal_cooldowns, utc_now().timestamp(),
    ):
        save_json(
            ENGINE2_SIGNAL_PENDING_DELIVERY_PATH,
            {"schema_version": "nexus.engine3.pending-deliveries.v1", "events": events},
            token, repository, "Suppress duplicate queued NEXUS signals during symbol cooldown",
            compress=True,
        )

    # Do not deliver a previously queued signal after any BTC market-window
    # condition has closed or changed. Recheck live SMC, directional fatigue,
    # and RSI/signal alignment for each queued signal before Telegram delivery.
    allowed_pending_ids: set[str] = set()
    queued_pending = [
        event for event in events
        if event.get("delivery_status") in ("pending", "charts_pending")
        and _pending_event_is_current_candidate(event, candidates)
    ]
    if queued_pending:
        latest_handoff_for_delivery, _ = load_json(ENGINE2_PATH, token, repository, default={})
        latest_handoff_for_delivery = latest_handoff_for_delivery if isinstance(latest_handoff_for_delivery, dict) else {}
        latest_gate_for_delivery = latest_handoff_for_delivery.get("btc_gate") or {}
        latest_candidates_for_delivery = (
            list(latest_handoff_for_delivery.get("selected_top_10") or [])
            if latest_gate_for_delivery.get("active") is True else []
        )
        if latest_gate_for_delivery.get("active") is True:
            for pending_event in queued_pending:
                pending_direction = str(pending_event.get("direction") or "").lower()
                # Delivery is authorized only by the newest Engine 2 snapshot.
                if not _pending_event_is_current_candidate(pending_event, latest_candidates_for_delivery):
                    continue
                if pending_direction not in ("bullish", "bearish"):
                    continue
                pending_gate = _btc_final_signal_gate(market_client, pending_direction)
                signal_id = str(pending_event.get("signal_id") or "")
                if pending_gate.get("allowed") is True and signal_id:
                    allowed_pending_ids.add(signal_id)
    _deliver_pending_signal_events(
        events, token, repository, cleared_at=archive_cleared_at,
        allowed_signal_ids=allowed_pending_ids,
    )
    if isinstance(resolved, list):
        resolved = {str(x): {"reason": "legacy_resolved"} for x in resolved}
    resolved = dict(resolved)
    previous_candidate_windows = dict(state.get("candidate_windows") or {})
    candidate_windows = {}
    now = utc_now()
    now_ts = now.timestamp()
    # Engine 2 is strictly scoped to the current Engine 2 handoff.
    # A candidate remains eligible while Engine 2's persistence rule keeps it listed.
    merged_candidates = []
    for incoming in candidates:
        candidate = dict(incoming)
        cid = str(candidate.get("candidate_id") or "")
        symbol = str(candidate.get("symbol") or "").strip().upper()
        direction = str(candidate.get("direction") or "").strip().lower()
        if not cid or not symbol or direction not in ("bullish", "bearish"):
            continue
        candidate.pop("expires_at", None)
        resolution = resolved.get(cid) or {}
        if isinstance(resolution, dict) and resolution.get("reason") in (
            "level_departure_invalid", "engine2_signal_invalidated", "swing_box_exit",
        ):
            # Legacy level invalidations and removed 1h/2h timers are not
            # authoritative; current Engine 2 membership and the immutable
            # current Engine 2 membership and the 60-minute candidate lifecycle govern persistence.
            resolved.pop(cid, None)
        if cid in resolved:
            merged_candidates.append(candidate)
            continue
        previous_window = previous_candidate_windows.get(cid) or {}
        previous_symbol = str(previous_window.get("symbol") or "").strip().upper()
        previous_direction = str(previous_window.get("direction") or "").strip().lower()
        # Older persisted windows may not carry identity fields; adopt them
        # while the candidate remains in the current Engine 2 handoff.
        same_identity = (
            (not previous_symbol or previous_symbol == symbol)
            and (not previous_direction or previous_direction == direction)
        )
        window = dict(previous_window) if same_identity else {}
        window.update({
            "symbol": symbol, "direction": direction,
            "last_selected_at": candidate.get("last_selected_at") or candidate.get("selected_at"),
            "candidate_snapshot": dict(candidate),
        })
        window.pop("expires_at", None)
        window.pop("first_seen_at", None)
        candidate_windows[cid] = window
        merged_candidates.append(candidate)
    candidates = merged_candidates
    current_candidate_ids = {str(item.get("candidate_id")) for item in candidates if item.get("candidate_id")}
    # Keep duplicate-signal protection for a week, but do not let old
    # invalidated/expired candidate windows grow the persistent state forever.
    resolved_cutoff = now_ts - 7 * 24 * 60 * 60
    for cid, record in list(resolved.items()):
        resolved_at = parse_time((record or {}).get("resolved_at")) if isinstance(record, dict) else None
        if resolved_at and resolved_at.timestamp() < resolved_cutoff:
            resolved.pop(cid, None)
    active_for_entry: list[dict[str, Any]] = []
    for candidate in candidates:
        cid = str(candidate.get("candidate_id") or "")
        if not cid or cid in resolved:
            continue
        candidate.pop("expires_at", None)
        active_for_entry.append(candidate)
    # The complete BTC market window (30m SMC direction, directional 1H fatigue,
    # and aligned 1H RSI/signal) is required for list planning and final signals.
    btc_direction = str(
        document.get("btc_hourly_direction") or btc_gate.get("direction") or ""
    ).strip().lower()
    btc_directional = bool(btc_gate.get("active")) and btc_direction in ("bullish", "bearish")
    # Keep the complete Engine 2 handoff for planning/reporting.
    if not candidates or not btc_directional:
        empty_state = {
            "schema_version": "nexus.engine3.state.v1",
            "updated_at": utc_now().isoformat(),
            "resolved_candidates": resolved,
            "symbol_signal_cooldowns": symbol_signal_cooldowns,
            "candidate_windows": candidate_windows,
        }
        _save_engine2_signal_state_if_changed(
            empty_state, previous_state_document, token, repository,
            "Persist empty NEXUS Engine 2 candidate state",
        )
        empty_status = {
            "schema_version": "nexus.engine3.status.v1",
            "checked_at": utc_now().isoformat(),
            "source_engine2_generated_at": document.get("generated_at"),
            "source_engine1_generated_at": document.get("source_engine1_generated_at"),
            "btc_gate": btc_gate,
            "market_context": document.get("market_context") or {},
            "candidate_count": 0, "paused_candidate_count": len(candidates),
            "setup_ready_count": 0, "waiting_confirmation_count": 0,
            "planned_level_count": 0, "signal_count": 0,
            "pending_delivery_count": sum(1 for event in events if event.get("delivery_status") in ("pending", "charts_pending")),
            "plans": [],
            "reason": (
                "btc_live_market_window_closed"
                if live_cycle_gate is not None and live_cycle_gate.get("allowed") is not True
                else "no_active_engine2_candidates" if not candidates
                else "btc_30m_smc_direction_unavailable"
            ),
        }
        _save_engine2_signal_status_if_due(
            empty_status, token, repository,
            "Publish empty NEXUS Engine 2 signal status",
        )
        return

    planner = EntryTradePlanner()
    # Engine 2 plans the exact canonical Engine 2 selected_top_10 snapshot that
    # the Telegram "لیست ۱۰ ارز" button displays; no local re-ranking or rebuild.
    ranked = {
        "selected_top_10": candidates,
        "generated_at": document.get("generated_at"),
        "selected_count": len(candidates),
        "candidate_set_hash": document.get("candidate_set_hash"),
    }
    result = planner.run(ranked)
    result["source_engine2_selected_symbols"] = [
        str(item.get("symbol") or "").upper() for item in candidates
    ]
    result["source_engine2_candidate_ids"] = [
        str(item.get("candidate_id") or "") for item in candidates
    ]
    result["source_engine2_candidate_set_hash"] = document.get("candidate_set_hash")
    # Entry is checked directly on the original 5M formula; the 15M stage is not a gate.
    for candidate, plan in zip(candidates, result.get("plans") or []):
        cid = str(candidate.get("candidate_id") or "")
        if not cid or plan.get("status") == "invalidated":
            continue
        trigger15 = plan.get("15m_trigger") or {}
        trigger5 = plan.get("5m_alignment") or {}
        trigger1 = plan.get("1m_macd_alignment") or {}
        # A previous sequential/zero-side latch must never authorize a signal.
        window = candidate_windows.get(cid) or {}
        window.pop("macd_sequence", None)
        window.pop("pending_15m_trigger", None)
        all_passed = trigger5.get("confirmed") is True
        for item in (trigger15, trigger5, trigger1):
            item["raw_confirmed"] = bool(item.get("confirmed"))
            item["sequence_passed"] = bool(item.get("confirmed"))
        plan["15m_trigger"], plan["5m_alignment"] = trigger15, trigger5
        plan["1m_macd_alignment"] = trigger1
        plan["1m_trend_alignment"] = trigger1
        plan["macd_sequence"] = {
            "stage": "complete" if all_passed else "waiting_5m_trigger",
            "policy_version": "5m_latest_two_closed_histogram_tips_slope_v1",
            "simultaneous": True,
            "15m_informational": bool(trigger15.get("confirmed")),
            "5m_passed": bool(trigger5.get("confirmed")),
            "1m_informational": bool(trigger1.get("confirmed")),
        }
        plan["macd_sequence_stage"] = "complete" if all_passed else "waiting_5m_trigger"
        plan["entry_setup_confirmed"] = all_passed
        if all_passed:
            plan.update({
                "status": "waiting_confirmation",
                "signal_gate_status": "waiting_for_final_btc_gate",
                "plan_status": "5m_macd_trigger_confirmed_waiting_btc",
                "reason": "تریگر اصلی پنج‌دقیقه در کندل بسته‌شده تأیید شده است؛ کنترل‌های نهایی باقی است.",
            })
        else:
            missing = []
            plan.update({
                "status": "waiting_confirmation",
                "signal_gate_status": "waiting_for_5m_macd_slope_trigger",
                "reason": "در انتظار تریگر اصلی شیب دو نوک آخر هیستوگرام MACD پنج‌دقیقه.",
            })
        candidate_windows[cid] = window

    current_state_document = {
        "schema_version": "nexus.engine3.state.v1", "updated_at": utc_now().isoformat(),
        "resolved_candidates": resolved, "symbol_signal_cooldowns": symbol_signal_cooldowns,
        "candidate_windows": candidate_windows,
    }
    _save_engine2_signal_state_if_changed(
        current_state_document, previous_state_document, token, repository,
        "Persist current NEXUS Engine 2 five-minute trigger state",
    )
    symbols = [str(x.get("symbol")) for x in candidates if x.get("symbol")]
    prices = _load_ticker_prices(planner.client, symbols + [BTC_SYMBOL, "PF_XAUTUSD"])
    # Re-read Engine 2 only when a plan is actually ready to issue a signal.
    latest_handoff_for_issuance = None
    latest_gate_for_issuance = {}
    latest_candidates_for_issuance: list[dict[str, Any]] = []
    new_events = []
    for candidate, plan in zip(candidates, result.get("plans") or []):
        symbol = str(plan.get("symbol") or "").strip().upper()
        candidate_id = str(candidate.get("candidate_id") or "")
        cooldown = symbol_signal_cooldowns.get(symbol) or {}
        try:
            cooldown_until = float(cooldown.get("until_ts", 0))
        except (TypeError, ValueError):
            cooldown_until = 0.0
        if cooldown_until > now_ts:
            plan.update({
                "status": "cooldown",
                "signal_gate_status": "symbol_one_hour_signal_cooldown",
                "signal_cooldown_until": cooldown.get("until"),
                "reason": "این ارز پس از سیگنال قبلی در دوره خاموشی یک‌ساعته است؛ بررسی آن ادامه دارد اما سیگنال جدید صادر نمی‌شود.",
            })
            continue
        if not candidate_id:
            continue
        candidate_window = candidate_windows.get(candidate_id) or {}
        if plan.get("direction") != candidate.get("direction"):
            continue
        if plan.get("status") == "invalidated":
            if (resolved.get(candidate_id) or {}).get("reason") not in ("signal_issued", "signal_already_archived"):
                resolved[candidate_id] = {
                    "symbol": symbol, "direction": candidate.get("direction"),
                    "reason": "engine2_signal_invalidated", "resolved_at": utc_now().isoformat(),
                }
            candidate_windows.pop(candidate_id, None)
            continue
        live_price = prices.get(symbol.upper())
        plan["live_price"] = live_price
        direction = str(candidate.get("direction") or "")
        fresh_swing_setup = plan.get("swing_setup") or candidate.get("swing_setup") or {}
        plan["swing_setup"] = dict(fresh_swing_setup)
        plan["level_position"] = dict(
            plan.get("level_position") or plan["swing_setup"].get("level_position") or {}
        )
        if plan["level_position"]:
            plan["swing_setup"]["level_position"] = dict(plan["level_position"])
            plan["swing_setup"]["price_position"] = plan["level_position"].get("state")
        plan["level_position_fa"] = {
            "inside_box_range": "داخل باکس سطح؛ رنج",
            "inside_box_directional_start": "داخل باکس سطح؛ آغاز حرکت هم‌جهت",
            "initial_directional_move": "خروج اولیه/حرکت آغازین هم‌جهت",
            "early_directional_exit": "خروج اولیه تأییدشده در جهت سیگنال",
            "counter_correction": "اصلاح خلاف جهت پس از خروج",
            "overextended": "بیش‌ازحد دور از سطح",
        }.get(plan["level_position"].get("state"), "موقعیت سطح نامشخص")
        level_candidate = dict(candidate)
        level_candidate["swing_setup"] = plan["swing_setup"]
        swing_box_status = _candidate_swing_box_status(level_candidate, live_price)
        plan["live_price_inside_swing_box"] = (
            True if swing_box_status is True and plan["level_position"].get("state", "").startswith("inside_box")
            else False if swing_box_status is False else None
        )
        plan["live_price_in_level_entry_window"] = swing_box_status
        plan["swing_box_active"] = swing_box_status
        # The displayed level state is diagnostic only; Engine 2 controls membership
        # using 1H continuation structure, 1H RSI and 1H fatigue.
        # The final asset-side control is fresh 1H fatigue after the
        # 5M-only MACD trigger; no legacy
        # rolling-window, follow-through, volume, SMC or EMA trigger may veto them.
        entry_confirmed_live = live_entry_confirmed(plan, live_price)
        plan["live_entry_confirmed"] = entry_confirmed_live
        plan["live_price_inside_entry_zone"] = bool(
            live_price is not None and
            isinstance((plan.get("entry_zone") or {}).get("low"), (int, float)) and
            isinstance((plan.get("entry_zone") or {}).get("high"), (int, float)) and
            (plan.get("entry_zone") or {})["low"] <= live_price <= (plan.get("entry_zone") or {})["high"]
        )
        if not entry_confirmed_live:
            if plan.get("macd_sequence_stage") == "waiting_5m_trigger":
                plan["signal_gate_status"] = "waiting_for_5m_macd_slope_trigger"
                plan["reason"] = "در انتظار تریگر اصلی شیب دو نوک آخر هیستوگرام MACD پنج‌دقیقه."
            else:
                plan["signal_gate_status"] = "waiting_for_live_price"
                plan["reason"] = "تریگر ۵ دقیقه تأیید شده است؛ قیمت زنده معتبر برای محاسبه ورود نهایی موجود نیست."
            continue
        # After the 5M entry trigger, the asset's fresh 1H fatigue guard
        # remains as an additional final signal control.
        asset_live_gate = _live_asset_fatigue_gate(
            planner.client, candidate, direction,
        )
        plan["asset_live_final_gate"] = asset_live_gate
        if asset_live_gate.get("fatigue") is not None:
            plan["hourly_fatigue_guard"] = asset_live_gate["fatigue"]
        if asset_live_gate.get("allowed") is not True:
            asset_gate_reason = str(asset_live_gate.get("reason") or "asset_live_final_gate_blocked")
            fatigue_block = "fatigue" in asset_gate_reason
            plan.update({
                "status": "blocked_fatigue" if fatigue_block else "waiting_confirmation",
                "signal_gate_status": asset_gate_reason,
                "reason": (
                    "محافظ خستگی یک‌ساعتهٔ ارز مسدود است یا داده معتبر ندارد؛ سیگنال صادر نشد."
                    if fatigue_block else
                    "اعتبارسنجی نهایی خستگی یک‌ساعته ارز تأیید نشد؛ سیگنال صادر نشد."
                ),
            })
            continue
        # The asset's own 1H fatigue guard runs only after the current 5m
        # MACD histogram slope trigger passes.
        fatigue_guard = plan.get("hourly_fatigue_guard") or {}
        fatigue_status = str(fatigue_guard.get("status") or "unknown").lower()
        if fatigue_status != "healthy" or fatigue_guard.get("blocked") is True:
            plan.update({
                "status": "blocked_fatigue",
                "signal_gate_status": "asset_1h_fatigue_guard_blocked_or_unknown",
                "plan_status": "asset_1h_fatigue_guard_blocked_or_unknown",
                "reason": "تریگر ۵ دقیقه عبور کرده است، اما خستگی یک‌ساعته همین ارز مسدود است یا داده معتبر ندارد؛ سیگنال صادر نشد.",
            })
            continue
        if latest_handoff_for_issuance is None:
            # Close the race where Engine 2 updates its list during Engine 2's
            # market-data fetch and planning phase.
            latest_handoff_for_issuance, _ = load_json(ENGINE2_PATH, token, repository, default={})
            latest_handoff_for_issuance = latest_handoff_for_issuance if isinstance(latest_handoff_for_issuance, dict) else {}
            latest_gate_for_issuance = latest_handoff_for_issuance.get("btc_gate") or {}
            latest_candidates_for_issuance = (
                list(latest_handoff_for_issuance.get("selected_top_10") or [])
                if latest_gate_for_issuance.get("active") is True else []
            )
        if (
            latest_gate_for_issuance.get("active") is not True
            or not _pending_event_is_current_candidate({
                "symbol": symbol, "direction": candidate.get("direction"),
                "candidate_id": candidate_id,
            }, latest_candidates_for_issuance)
        ):
            plan["signal_gate_status"] = "candidate_not_in_latest_engine2_list"
            plan["reason"] = "این ارز در آخرین فهرست معتبر موتور دوم حضور ندارد؛ صدور سیگنال انجام نشد."
            continue
        # The current Engine 2 handoff is authoritative for direction; the live
        # final gate rechecks BTC 30m SMC and BTC directional 1H fatigue.
        if not bool(btc_gate.get("active")) or direction != handoff_btc_direction:
            plan["status"] = "waiting_confirmation"
            plan["signal_gate_status"] = "btc_15m_30m_smc_permission_closed"
            plan["plan_status"] = "waiting_for_aligned_btc_15m_30m_smc_permission"
            plan["entry_setup_confirmed"] = False
            plan["reason"] = "پنجره بازار BTC بسته است؛ شکست‌های SMC پانزده‌دقیقه‌ای و نیم‌ساعته و کنترل‌های یک‌ساعته باید هم‌زمان تأیید شوند."
            continue
        btc_check = _btc_final_signal_gate(planner.client, direction)
        plan["btc_final_check"] = btc_check
        if not btc_check.get("allowed"):
            gate_reason = str(btc_check.get("reason") or "btc_final_gate_unavailable")
            fatigue_failure = "fatigue" in gate_reason
            if gate_reason == "btc_30m_smc_direction_mismatch":
                reason_fa = "آخرین شکست معتبر SMC نیم‌ساعته بیت‌کوین تغییر جهت داده و با جهت این نامزد هم‌خوان نیست؛ سیگنال صادر نشد."
            elif gate_reason == "btc_15m_smc_direction_mismatch":
                reason_fa = "آخرین شکست معتبر SMC پانزده‌دقیقه‌ای بیت‌کوین با شکست نیم‌ساعته هم‌جهت نیست؛ سیگنال صادر نشد."
            elif gate_reason in ("btc_30m_smc_breakout_unavailable", "btc_30m_smc_data_unavailable"):
                reason_fa = "شکست معتبر یا داده کافی SMC نیم‌ساعته بیت‌کوین برای تأیید نهایی در دسترس نیست؛ سیگنال صادر نشد."
            elif gate_reason in ("btc_15m_smc_breakout_unavailable", "btc_15m_smc_data_unavailable"):
                reason_fa = "شکست معتبر یا داده کافی SMC پانزده‌دقیقه‌ای بیت‌کوین برای تأیید نهایی در دسترس نیست؛ سیگنال صادر نشد."
            elif gate_reason == "btc_15m_smc_data_stale":
                reason_fa = "داده SMC پانزده‌دقیقه‌ای بیت‌کوین قدیمی است؛ تا دریافت داده تازه سیگنال صادر نمی‌شود."
            elif gate_reason == "btc_30m_smc_data_stale":
                reason_fa = "داده SMC نیم‌ساعته بیت‌کوین قدیمی است؛ تا دریافت داده تازه سیگنال صادر نمی‌شود."
            else:
                reason_fa = "محافظ خستگی یک‌ساعته BTC یا کنترل نهایی بازار عبور را تأیید نکرد؛ سیگنال صادر نشد."
            plan.update({
                "status": "blocked_fatigue" if fatigue_failure else "waiting_confirmation",
                "signal_gate_status": gate_reason,
                "plan_status": gate_reason,
                "reason": reason_fa,
            })
            continue
        # A final signal is not valid without a protective 15M swing stop
        # and at least one intact 1H structural target beyond the live entry.
        geometry = _final_signal_geometry(plan, live_price, direction)
        if geometry.get("valid") is not True:
            plan.update({
                "status": "waiting_confirmation",
                "signal_gate_status": "mandatory_stop_or_structural_target_unavailable",
                "plan_status": "mandatory_stop_or_structural_target_unavailable",
                "reason": geometry.get("reason") or "حد ضرر یا هدف ساختاری معتبر موجود نیست؛ سیگنال صادر نشد.",
                "live_entry_geometry": geometry,
            })
            continue
        plan["live_entry_geometry"] = geometry
        plan.update({
            "live_entry_risk_reward": geometry.get("risk_reward") or {},
            "nearest_target_reward_risk": geometry.get("nearest_target_reward_risk"),
            "risk_pct_price": geometry.get("risk_pct_price"),
            "margin_loss_pct_at_recommended_leverage": geometry.get("margin_loss_pct_at_recommended_leverage"),
        })
        # Publish only levels that remain valid relative to the live entry.
        # The geometry validator above is a hard veto: no signal without a valid 15M stop and 1H target.
        plan["entry"] = live_price
        plan["live_entry_price"] = live_price
        plan["stop_loss"] = geometry.get("stop_loss")
        plan["targets"] = geometry.get("targets") or {}
        plan["status"] = "setup_ready"
        plan["signal_gate_status"] = "5m_macd_slope_confirmation_asset_1h_fatigue_and_btc_market_permission"
        plan["plan_status"] = "5m_macd_slope_and_btc_market_permission_plus_fatigue_clear"
        plan["entry_setup_confirmed"] = True
        signal_id = hashlib.sha256(candidate_id.encode()).hexdigest()[:24]
        signal_issued_at = utc_now()
        plan["btc_direction_current"] = handoff_btc_direction
        event = {
            "signal_id": signal_id,
            "candidate_id": candidate_id,
            "symbol": symbol,
            "direction": candidate.get("direction"),
            "candidate_score": candidate.get("score"),
            "candidate_rank": candidate.get("rank"),
            "candidate_phase": candidate.get("phase"),
            "technical_rating": candidate.get("technical_rating") or {},
            "hourly": candidate.get("hourly") or {},
            "daily_return_24h_pct": candidate.get("daily_return_24h_pct"),
            "asset_1h_log_regression_midline": candidate.get("asset_1h_log_regression_midline"),
            "daily_directional_top_10": candidate.get("daily_directional_top_10") is True,
            "hourly_fatigue_guard": plan.get("hourly_fatigue_guard") or {},
            "asset_live_final_gate": asset_live_gate,
            "signal_at": signal_issued_at.isoformat(),
            "signal_at_tehran": signal_issued_at.astimezone(ZoneInfo("Asia/Tehran")).strftime("%Y-%m-%d %H:%M:%S"),
            "btc_direction_current": handoff_btc_direction,
            "live_price": live_price,
            "entry_price": geometry.get("entry_price") or live_price,
            "entry_zone": plan.get("entry_zone"),
            "swing_setup": plan.get("swing_setup") or candidate.get("swing_setup") or {},
            "planned_entry": plan.get("planned_entry"),
            "planned_entry_zone": plan.get("planned_entry_zone"),
            "swing_low_5m": plan.get("swing_low_5m"),
            "swing_high_5m": plan.get("swing_high_5m"),
            "hourly_structural_floor_1h": plan.get("hourly_structural_floor_1h"),
            "hourly_structural_ceiling_1h": plan.get("hourly_structural_ceiling_1h"),
            "stop_structure_timeframe": plan.get("stop_structure_timeframe"),
            "stop_structure_level_15m": plan.get("stop_structure_level_15m"),
            "swing_low_15m": plan.get("swing_low_15m"),
            "swing_high_15m": plan.get("swing_high_15m"),
            "volume_ratio_15m": plan.get("volume_ratio_15m"),
            "15m_trigger": plan.get("15m_trigger"),
            "5m_alignment": plan.get("5m_alignment"),
            "1m_macd_alignment": plan.get("1m_macd_alignment"),
            "macd_sequence": plan.get("macd_sequence"),
            "swing_reference": plan.get("swing_reference"),
            "swing_reference_type": plan.get("swing_reference_type"),
            "current_reference_price": plan.get("current_reference_price"),
            "distance_to_entry_pct": plan.get("distance_to_entry_pct"),
            "stop_loss": geometry.get("stop_loss"),
            "targets": geometry.get("targets") or {},
            "risk_distance": geometry.get("risk_distance"),
            "risk_pct_price": geometry.get("risk_pct_price"),
            "risk_reward": geometry.get("risk_reward") or {},
            "nearest_target_reward_risk": geometry.get("nearest_target_reward_risk"),
            "recommended_leverage": geometry.get("recommended_leverage", plan.get("recommended_leverage", 10.0)),
            "margin_loss_pct_at_recommended_leverage": geometry.get("margin_loss_pct_at_recommended_leverage"),
            "trigger": "15m_MACD_slope_then_5m_MACD_slope",
            "15m_trigger": plan.get("15m_trigger"),
            "5m_alignment": plan.get("5m_alignment"),
            "1m_macd_alignment": plan.get("1m_macd_alignment"),
            "macd_sequence": plan.get("macd_sequence"),
            "volume_ratio_5m": plan.get("volume_ratio_5m"),
            "volume_confirmation_floor": plan.get("volume_confirmation_floor"),
            "five_minute_volume_confirmed": bool(plan.get("five_minute_volume_confirmed")),
            "volume_participation_15m_confirmed": bool(
                ((plan.get("15m_trigger") or {}).get("checks") or {}).get("volume_participation_0_65x")
            ),
            "entry_setup_confirmed": True,
            "entry_basis": plan.get("entry_basis"),
            "source_engine2_generated_at": document.get("generated_at"),
            "source_engine1_generated_at": document.get("source_engine1_generated_at"),
            "btc_gate": document.get("btc_gate") or {},
            "btc_final_check": plan.get("btc_final_check") or {},
            "btc_market": _market_snapshot(document.get("market_context") or {}, BTC_SYMBOL, prices),
            "gold_market": _market_snapshot(document.get("market_context") or {}, "PF_XAUTUSD", prices),
            # Preserve Engine 1's full 1H indicator snapshot, including RSI(14).
            "asset_market": _market_snapshot(
                document.get("market_context") or {}, symbol, prices,
            ),
            "entry_confluence_score": plan.get("entry_confluence_score"),
            "entry_confluence_checks": plan.get("entry_confluence_checks"),
            "macd_confirmation": plan.get("macd_confirmation"),
            "sqzmom_confirmation": plan.get("sqzmom_confirmation"),
            "rsi14_5m": plan.get("rsi14_5m"),
            "smc_zone_status": plan.get("smc_zone_status"),
            "bollinger_5m": plan.get("bollinger_5m"),
            "dmi_adx_5m": plan.get("dmi_adx_5m"),
            "structure_5m": plan.get("structure_5m"),
            "delivery_status": "pending",
        }
        event.update(_calculate_signal_setup_levels(
            symbol, str(candidate.get("direction") or ""), live_price, signal_issued_at,
            candidate.get("asset_1h_log_regression_midline"), market_client,
        ))
        new_events.append(event)
        cooldown_until_ts = signal_issued_at.timestamp() + 60 * 60
        symbol_signal_cooldowns[symbol] = {
            "symbol": symbol,
            "signal_id": signal_id,
            "signal_at": signal_issued_at.isoformat(),
            "until_ts": cooldown_until_ts,
            "until": datetime.fromtimestamp(cooldown_until_ts, tz=timezone.utc).isoformat(),
        }
        # Keep the final-signal marker for report rehydration only. It is not
        # consulted as a lock: the same listed candidate is evaluated next cycle.
        resolved[candidate_id] = {
            "symbol": symbol, "direction": candidate.get("direction"),
            "reason": "signal_issued", "resolved_at": event["signal_at"],
        }

    if new_events:
        # Commit the symbol lock before any Telegram delivery. If a workflow is
        # cancelled after sending but before its final state write, the next run
        # can also reconstruct it from the queued/archive signal record.
        pre_delivery_state = {
            "schema_version": "nexus.engine3.state.v1",
            "updated_at": utc_now().isoformat(),
            "resolved_candidates": resolved,
            "symbol_signal_cooldowns": symbol_signal_cooldowns,
            "candidate_windows": candidate_windows,
            "last_engine2_refill_request_at": state.get("last_engine2_refill_request_at"),
        }
        save_json(ENGINE2_SIGNAL_STATE_PATH, pre_delivery_state, token, repository,
                  "Persist NEXUS one-hour signal cooldown before Telegram delivery")
        events.extend(new_events)
        save_json(ENGINE2_SIGNAL_PENDING_DELIVERY_PATH,
                  {"schema_version": "nexus.engine3.pending-deliveries.v1", "events": events},
                  token, repository, "Queue new NEXUS final-signal deliveries", compress=True)
        latest_archive, _ = load_json(ENGINE2_SIGNAL_ARCHIVE_PATH, token, repository, default={"events": []})
        latest_archive = latest_archive if isinstance(latest_archive, dict) else {"events": []}
        latest_events = list(latest_archive.get("events") or [])
        archive_cleared_at = latest_archive.get("cleared_at")
        existing_keys = {(str(x.get("symbol") or "").upper(), str(x.get("direction") or "").lower(),
                          str(x.get("signal_at") or "")) for x in latest_events}
        for event in new_events:
            key = (str(event.get("symbol") or "").upper(), str(event.get("direction") or "").lower(),
                   str(event.get("signal_at") or ""))
            if key not in existing_keys:
                latest_events.append(_signal_archive_record(event))
                existing_keys.add(key)
        save_json(ENGINE2_SIGNAL_ARCHIVE_PATH,
                  {"schema_version": "nexus.engine3.signals.v2", "events": latest_events,
                   **({"cleared_at": archive_cleared_at} if archive_cleared_at else {})},
                  token, repository, "Archive compact NEXUS final signals", compress=True)
        archive_events = latest_events
        # Only the signals created from this current Engine 2 candidate batch
        # may be delivered immediately; older queued signals must pass the
        # current-list membership and live BTC checks above.
        allowed_pending_ids.update(
            str(event.get("signal_id") or "") for event in new_events
            if str(event.get("signal_id") or "")
        )
        _deliver_pending_signal_events(
            events, token, repository, cleared_at=archive_cleared_at,
            allowed_signal_ids=allowed_pending_ids,
        )

    state = {
        "schema_version": "nexus.engine3.state.v1",
        "updated_at": utc_now().isoformat(),
        "resolved_candidates": resolved,
        "symbol_signal_cooldowns": symbol_signal_cooldowns,
        "candidate_windows": candidate_windows,
        "last_engine2_refill_request_at": state.get("last_engine2_refill_request_at"),
    }
    save_json(ENGINE2_SIGNAL_STATE_PATH, state, token, repository,
              "Persist NEXUS Engine 2 candidate resolution state")
    new_signal_candidate_ids = {
        str(event.get("candidate_id") or "") for event in new_events
        if event.get("candidate_id")
    }
    published_plans = []
    for candidate, plan in zip(candidates, result.get("plans") or []):
        live_price = prices.get(str(plan.get("symbol") or "").upper())
        zone = plan.get("entry_zone") or {}
        published = dict(plan)
        published["swing_setup"] = dict(plan.get("swing_setup") or candidate.get("swing_setup") or {})
        published["level_position"] = dict(
            plan.get("level_position") or published["swing_setup"].get("level_position") or {}
        )
        published["level_position_fa"] = {
            "inside_box_range": "داخل باکس سطح؛ رنج",
            "inside_box_directional_start": "داخل باکس سطح؛ آغاز حرکت هم‌جهت",
            "initial_directional_move": "خروج اولیه/حرکت آغازین هم‌جهت",
            "early_directional_exit": "خروج اولیه تأییدشده در جهت سیگنال",
            "counter_correction": "اصلاح خلاف جهت پس از خروج",
            "overextended": "بیش‌ازحد دور از سطح",
            "wrong_side": "شکست سمت مخالف سطح",
            "weak_departure": "خروج بدون حرکت هم‌جهت معتبر",
        }.get(published["level_position"].get("state"), "موقعیت سطح نامشخص")
        live_inside_zone = (
            live_price is not None
            and isinstance(zone.get("low"), (int, float))
            and isinstance(zone.get("high"), (int, float))
            and zone["low"] <= live_price <= zone["high"]
        )
        if live_price is None or live_price <= 0:
            signal_gate_status = "live_ticker_unavailable"
            signal_gate_reason = "قیمت زنده از Kraken دریافت نشده است."
        elif plan.get("entry_basis") == "live_market_price_when_all_conditions_confirmed" and plan.get("status") == "setup_ready":
            signal_gate_status = "live_market_entry_checking_btc"
            signal_gate_reason = "زنجیره شیب دو نوک آخر هیستوگرام در ۱۵M، سپس ۵M و سپس ۱M کامل شده است؛ قیمت زنده برای ورود بررسی می‌شود."
        elif plan.get("status") == "setup_ready" and not live_inside_zone:
            signal_gate_status = "waiting_for_live_entry_zone"
            signal_gate_reason = "محرک قبلی تأیید شده، اما قیمت زنده هنوز داخل محدوده ورود نیست."
        elif plan.get("status") == "setup_ready" and live_inside_zone:
            signal_gate_status = "live_entry_zone_touched_checking_btc"
            signal_gate_reason = "قیمت به محدوده ورود رسیده؛ بررسی نهایی روند یک‌ساعته BTC لازم است."
        elif plan.get("plan_status") == "waiting_for_structural_pullback":
            signal_gate_status = "waiting_for_safe_pullback_zone"
            signal_gate_reason = "برای قیمت فعلی هنوز محدوده اصلاحی معتبر با فاصله ایمن از سقف/کف ساختاری وجود ندارد."
        elif plan.get("plan_status") == "waiting_for_structural_target":
            signal_gate_status = "waiting_for_structural_target"
            signal_gate_reason = plan.get("reason") or "هدف ساختاری معتبر 1H هنوز موجود نیست."
        elif plan.get("signal_gate_status") in (
            "waiting_for_15m_trigger", "waiting_for_5m_trigger", "waiting_for_5m_alignment",
            "waiting_for_1m_trend_alignment", "waiting_for_final_btc_gate",
            "waiting_for_structural_target", "waiting_for_15m_swing",
            "waiting_for_valid_live_entry_price", "waiting_for_valid_live_risk_geometry",
            "live_ticker_unavailable"
        ):
            signal_gate_status = plan.get("signal_gate_status")
            signal_gate_reason = plan.get("reason") or "شرط مرحله‌ای ورود هنوز کامل نشده است."
        elif plan.get("status") == "waiting_confirmation":
            signal_gate_status = plan.get("signal_gate_status") or "waiting_for_structural_setup"
            signal_gate_reason = plan.get("reason") or "شرط مرحله‌ای ورود هنوز کامل نشده است."
        else:
            signal_gate_status = str(plan.get("status") or "unknown")
            signal_gate_reason = plan.get("reason") or "شرایط صدور سیگنال کامل نیست."
        published.update({
            "candidate_id": candidate.get("candidate_id"),
            "source_engine2_generated_at": document.get("generated_at"),
            "condition_status": {
                "checked_at": utc_now().isoformat(),
                "15m_trigger_informational": bool((plan.get("15m_trigger") or {}).get("raw_confirmed", (plan.get("15m_trigger") or {}).get("confirmed"))),
                "5m_alignment": bool((plan.get("5m_alignment") or {}).get("raw_confirmed", (plan.get("5m_alignment") or {}).get("confirmed"))),
                "1m_macd_alignment": bool((plan.get("1m_macd_alignment") or {}).get("raw_confirmed", (plan.get("1m_macd_alignment") or {}).get("confirmed"))),
                "15m_sequence_passed": bool((plan.get("15m_trigger") or {}).get("sequence_passed")),
                "5m_sequence_passed": bool((plan.get("5m_alignment") or {}).get("sequence_passed")),
                "1m_sequence_passed": bool((plan.get("1m_macd_alignment") or {}).get("sequence_passed")),
                "btc_30m_smc_gate_active": bool(btc_gate.get("active")),
                "btc_30m_smc_gate_direction": btc_gate.get("direction"),
                "asset_hourly_fatigue_status": ((plan.get("hourly_fatigue_guard") or {}).get("status")),
                "asset_hourly_fatigue_blocked": bool((plan.get("hourly_fatigue_guard") or {}).get("blocked")),
                "btc_direction_matches": bool(
                    (btc_gate.get("direction") == "bullish" and
                     str(plan.get("direction") or candidate.get("direction") or "").lower() in {"bullish", "long", "buy"})
                    or
                    (btc_gate.get("direction") == "bearish" and
                     str(plan.get("direction") or candidate.get("direction") or "").lower() in {"bearish", "short", "sell"})
                ),
                "structural_target_available": bool(plan.get("targets")),
                "protective_stop_available": isinstance(plan.get("stop_loss"), (int, float)),
                "live_price_available": isinstance(live_price, (int, float)) and live_price > 0,
                "live_price_inside_swing_box": plan.get("live_price_inside_swing_box"),
                "live_price_in_level_entry_window": plan.get("live_price_in_level_entry_window"),
                "level_position": published.get("level_position"),
                "level_position_fa": published.get("level_position_fa"),
                "swing_box_active": plan.get("swing_box_active"),
                "technical_confirmations_complete": bool(plan.get("live_entry_confirmed")),
                "live_market_entry_validated": False,
                "live_entry_gate_required": False,
                "candidate_lifetime": "while_present_in_engine2_persistent_list",
            },
            "rank": candidate.get("rank"),
            "score": candidate.get("score"),
            "phase": candidate.get("phase"),
            "daily": candidate.get("daily") or {},
            "daily_return_24h_pct": candidate.get("daily_return_24h_pct"),
            "technical_rating": candidate.get("technical_rating") or {},
            "hourly": candidate.get("hourly") or {},
            "live_price": live_price,
            "live_price_inside_entry_zone": live_inside_zone,
            "signal_gate_status": signal_gate_status,
            "signal_gate_reason": signal_gate_reason,
            "distance_live_to_entry_pct": (
                abs(live_price / plan["entry"] - 1.0) * 100.0
                if live_price is not None and isinstance(plan.get("entry"), (int, float)) and plan["entry"] > 0
                else None
            ),
        })
        candidate_id = str(candidate.get("candidate_id") or "")
        resolved_item = resolved.get(candidate_id) if candidate_id else None
        if isinstance(resolved_item, dict):
            resolution_reason = resolved_item.get("reason")
            if resolution_reason in ("signal_issued", "signal_already_archived"):
                # Mark signal_issued only in the cycle that created the event.
                # Historical archive facts may be shown, but they must not mask
                # this cycle's fresh Engine 2 evaluation or act as a signal lock.
                if candidate_id in new_signal_candidate_ids:
                    published["status"] = "signal_issued"
                    published["signal_gate_status"] = "signal_issued"
                    published["signal_gate_reason"] = "تمام شروط ورود و مجوز نهایی برقرار شد؛ سیگنال در آرشیو ثبت شده است."
                    published["reason"] = "سیگنال نهایی صادر و در آرشیو دائمی ثبت شد."
                archived_event = next(
                    (event for event in [*events, *archive_events]
                     if str(event.get("candidate_id") or "") == candidate_id),
                    None,
                )
                if isinstance(archived_event, dict):
                    archived_targets = archived_event.get("targets") or {}
                    archived_stop = archived_event.get("stop_loss")
                    archived_entry = archived_event.get("entry_price")
                    published["signal_at"] = archived_event.get("signal_at")
                    published["signal_delivery_status"] = archived_event.get("delivery_status")
                    published["signal_live_price"] = archived_event.get("live_price")
                    published["signal_entry_price"] = archived_entry
                    published["live_entry_confirmed"] = True
                    published["entry_status"] = (
                        "live_market_entry_confirmed"
                        if archived_event.get("entry_basis") == "live_market_price_when_all_conditions_confirmed"
                        else "archived_final_signal"
                    )
                    published["entry_basis"] = archived_event.get("entry_basis", published.get("entry_basis"))
                    if isinstance(archived_entry, (int, float)):
                        published["entry"] = archived_entry
                        published["live_entry_price"] = archived_entry
                    if isinstance(archived_stop, (int, float)):
                        published["stop_loss"] = archived_stop
                    if archived_targets:
                        published["targets"] = archived_targets
                    for field in (
                        "risk_pct_price", "recommended_leverage",
                        "margin_loss_pct_at_recommended_leverage",
                    ):
                        if archived_event.get(field) is not None:
                            published[field] = archived_event[field]
                    condition = dict(published.get("condition_status") or {})
                    archived_btc_gate = archived_event.get("btc_gate") or {}
                    archived_btc_check = archived_event.get("btc_final_check") or {}
                    condition.update({
                        "15m_trigger": bool((archived_event.get("15m_trigger") or {}).get("confirmed")),
                        "5m_alignment": bool((archived_event.get("5m_alignment") or {}).get("confirmed")),
                        "1m_macd_alignment": bool((archived_event.get("1m_macd_alignment") or {}).get("confirmed")),
                        "btc_30m_smc_gate_active": bool(archived_btc_gate.get("active")),
                        "btc_30m_smc_gate_direction": archived_btc_gate.get("direction"),
                        "btc_direction_matches": bool(archived_btc_check.get("allowed")),
                        "structural_target_available": bool(archived_targets),
                        "protective_stop_available": isinstance(archived_stop, (int, float)),
                        "live_market_entry_validated": False,
                        "technical_confirmations_complete": True,
                        "live_entry_gate_required": False,
                    })
                    published["condition_status"] = condition
                    current_price = published.get("live_price")
                    if isinstance(current_price, (int, float)) and isinstance(archived_entry, (int, float)) and archived_entry > 0:
                        published["distance_live_to_entry_pct"] = abs(current_price / archived_entry - 1.0) * 100.0
            elif "expired" in str(resolution_reason or ""):
                published["status"] = "expired"
            elif resolution_reason in ("engine2_signal_invalidated", "swing_box_exit", "level_departure_invalid"):
                published["status"] = "invalidated"
                if resolution_reason == "swing_box_exit":
                    published["signal_gate_status"] = "swing_box_exit"
                    published["signal_gate_reason"] = (
                        "قیمت زنده از باکس ثابت سویینگ ۱ساعته خارج شده؛ نامزد از پایش فعال موتور دوم حذف شد."
                    )
            else:
                published["status"] = "resolved"
            published["resolution_reason"] = resolution_reason
        published_plans.append(published)
    # Engine 2's planner may internally sort by setup readiness. The persisted
    # handoff must nevertheless preserve Engine 2's canonical candidate order
    # exactly, because the Telegram entry report validates identity and order.
    candidate_order = {
        str(candidate.get("candidate_id") or ""): index
        for index, candidate in enumerate(candidates)
    }
    published_plans.sort(
        key=lambda plan: candidate_order.get(str(plan.get("candidate_id") or ""), len(candidate_order))
    )
    # Reports and signal context must remain tied to the exact Engine 1 snapshot
    # embedded in the Engine 2 handoff; never mix a newer Engine 1 cycle into old plans.
    market_context = dict(document.get("market_context") or {})
    market_context.setdefault("generated_at", document.get("source_engine1_generated_at"))
    planned_level_count = sum(
        1 for plan in published_plans
        if isinstance(plan.get("entry"), (int, float))
        and isinstance(plan.get("stop_loss"), (int, float))
    )
    structural_target_count = sum(1 for plan in published_plans if bool(plan.get("targets")))
    fully_planned_count = sum(
        1 for plan in published_plans
        if isinstance(plan.get("entry"), (int, float))
        and isinstance(plan.get("stop_loss"), (int, float))
        and bool(plan.get("targets"))
    )
    signal_count = sum(
        1 for plan in published_plans
        if plan.get("status") == "signal_issued"
        or (plan.get("status") == "cooldown" and plan.get("resolution_reason") == "signal_issued")
    )
    # "Ready" means every gate has passed and a final signal was recorded in
    # this same cycle; a merely technical-ready plan is still waiting.
    setup_ready_count = signal_count
    report_checked_at = utc_now()
    status = {
        "schema_version": "nexus.engine3.status.v1",
        "checked_at": report_checked_at.isoformat(),
        "checked_at_tehran": report_checked_at.astimezone(ZoneInfo("Asia/Tehran")).strftime("%Y-%m-%d %H:%M:%S"),
        "report_freshness": {
            "status": "fresh",
            "max_age_seconds": 300,
            "checked_at": utc_now().isoformat(),
            "refresh_interval_seconds": INTERVALS.get("engine2", 30),
            "expected_candidate_count": len(candidates),
            "published_plan_count": len(published_plans),
            "complete": len(published_plans) == len(candidates),
            "planned_level_count": planned_level_count,
            "structural_target_count": structural_target_count,
            "fully_planned_count": fully_planned_count,
            "levels_complete": fully_planned_count == len(candidates),
        },
        "source_engine2_generated_at": document.get("generated_at"),
        "source_engine1_generated_at": document.get("source_engine1_generated_at"),
        "source_engine2_candidate_set_hash": document.get("candidate_set_hash"),
        "source_engine2_selected_count": len(candidates),
        "source_engine2_selected_symbols": [
            str(item.get("symbol") or "").upper() for item in candidates
        ],
        "source_engine2_candidate_ids": [
            str(item.get("candidate_id") or "") for item in candidates
        ],
        "source_engine2_canonical_list_valid": canonical_list_valid,
        "btc_gate": btc_gate,
        "market_context": market_context,
        "candidate_count": len(candidates),
        "setup_ready_count": setup_ready_count,
        "waiting_confirmation_count": sum(1 for x in published_plans if x.get("status") == "waiting_confirmation"),
        "planned_level_count": planned_level_count,
        "structural_target_count": structural_target_count,
        "fully_planned_count": fully_planned_count,
        "signal_count": signal_count,
        "new_signal_count": len(new_events),
        "pending_delivery_count": sum(1 for event in events if event.get("delivery_status") in ("pending", "charts_pending")),
        "plans": published_plans,
    }
    _save_engine2_signal_status_if_due(
        status, token, repository, "Publish NEXUS Engine 2 signal-monitor status",
    )
    print(json.dumps({
        "engine": "engine2", "status": "ok", "candidates": len(candidates),
        "signals_created": len(new_events),
        "signal_symbols": [x.get("symbol") for x in new_events],
        "invalidated": sum(1 for x in result.get("plans", []) if x.get("status") == "invalidated"),
    }, ensure_ascii=False), flush=True)


# Backward-compatible test/import alias; no separate Engine 2 process is started.



def run_once(engine: str, token: str, repository: str) -> None:
    if engine == "engine1":
        run_engine1_cycle(token, repository)
    elif engine == "engine2":
        run_engine2_cycle(token, repository)
    else:
        raise ValueError(f"Unsupported engine: {engine}")


def main() -> int:
    parser = argparse.ArgumentParser(description="Independent continuous NEXUS engine runner")
    parser.add_argument("--engine", choices=("engine1", "engine2"), required=True)
    parser.add_argument("--once", action="store_true", help="Run one cycle and exit.")
    args = parser.parse_args()
    token = os.environ.get("GITHUB_TOKEN", "")
    repository = os.environ.get("GITHUB_REPOSITORY", "")
    if not token or not repository:
        raise RuntimeError("GITHUB_TOKEN and GITHUB_REPOSITORY are required.")
    interval = INTERVALS[args.engine]
    session_limit = SESSION_SECONDS[args.engine]
    session_started = time.monotonic()
    cycle_number = 0
    last_engine2_source_generation: str | None = None
    while True:
        cycle_number += 1
        started = time.monotonic()
        should_run = True
        observed_generation: str | None = None
        if args.engine == "engine2" and not args.once:
            latest_snapshot, _ = load_json(ENGINE1_PATH, token, repository, default=None)
            if isinstance(latest_snapshot, dict):
                observed_generation = str(latest_snapshot.get("generated_at") or "") or None
            snapshot_time = parse_time(observed_generation)
            snapshot_age = (
                (utc_now() - snapshot_time).total_seconds()
                if snapshot_time is not None else None
            )
            snapshot_stale = (
                snapshot_age is None
                or snapshot_age < -5 * 60
                or snapshot_age > MAX_ENGINE1_AGE_SECONDS
            )
            has_new_snapshot = (
                observed_generation is not None
                and observed_generation != last_engine2_source_generation
            )
            # New snapshots trigger full selection immediately. If Engine 1
            # stops publishing, re-check the last snapshot every 30 seconds so
            # the BTC window and Telegram button fail closed as soon as stale.
            # Engine 2 also rechecks each candidate for a 5m signal on every cycle.
            should_run = has_new_snapshot or snapshot_stale
            if not should_run:
                print("engine2: latest Engine 1 snapshot is unchanged and fresh; checking only the live BTC permission gate.", flush=True)
        try:
            if args.engine == "engine2" and not args.once and not should_run:
                run_engine2_live_gate_cycle(token, repository)
            if should_run:
                run_once(args.engine, token, repository)
                if args.engine == "engine2" and observed_generation is not None:
                    last_engine2_source_generation = observed_generation
            # Engine 2 also owns the continuous 5m entry check. Run it on
            # every 30-second cycle, including cycles without a new Engine 1 snapshot.
            if args.engine == "engine2" and not args.once:
                run_engine2_signal_cycle(token, repository)
        except Exception as exc:
            print(
                f"{args.engine} cycle #{cycle_number} failed: {type(exc).__name__}: {exc}",
                flush=True,
            )

        # Engine 1 publishes every ten minutes. Engine 2 is a persistent
        # consumer and evaluates only a newly published Engine 1 snapshot.
        # Engine 2 runs discovery and signal confirmation in one continuous loop.
        if args.once or time.monotonic() - session_started >= session_limit:
            break
        elapsed = time.monotonic() - started
        time.sleep(max(5.0, interval - elapsed))
    print(f"{args.engine} session ended after {cycle_number} cycle(s).", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
