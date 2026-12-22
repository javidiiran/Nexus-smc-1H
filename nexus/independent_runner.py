"""Independent, continuously running NEXUS Engine 1/2/3 processes.

Engine 1 publishes market snapshots; Engine 2 consumes those snapshots and
publishes a BTC-gated candidate handoff; Engine 3 consumes that handoff and
is the only component allowed to publish final trade signals. No orders are sent.
"""
from __future__ import annotations

import argparse
import hashlib
from math import isfinite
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
from .engine2 import (TrendIntelligenceEngine, _hourly_swing_zone, _hourly_candles, _number,
                     _e2_atr, _classify_level_position, MAX_FAVORABLE_LEVEL_EXTENSION_ATR)
from .engine3 import EntryTradePlanner, _valid_entry_zone
from .fatigue_guard import evaluate_hourly_fatigue
from .pipeline_store import load_json, save_json
from .telegram_archive import archive_telegram_delivery
from .market_data import KrakenPublicClient
from .btc_regime import analyze_btc_market_regime
from .engine1 import _closed_candles, _snapshot, _returns

ENGINE1_PATH = "data/engine1_latest.json"
ENGINE1_STATE_PATH = "data/engine1_state.json"
ENGINE2_PATH = "data/engine2_candidates.json"
ENGINE2_FILTER_REPORT_PATH = "data/engine2_filter_report.json"
ENGINE3_STATE_PATH = "data/engine3_state.json"
ENGINE3_ARCHIVE_PATH = "data/engine3_signal_archive.json"
ENGINE3_PENDING_DELIVERY_PATH = "data/engine3_pending_signal_deliveries.json"
ENGINE3_STATUS_PATH = "data/engine3_status.json"

SESSION_SECONDS = {"engine1": 340 * 60, "engine2": 340 * 60, "engine3": 340 * 60}
INTERVALS = {"engine1": 10 * 60, "engine2": 10 * 60, "engine3": 30}
MAX_ENGINE1_AGE_SECONDS = 15 * 60
MAX_ENGINE2_HANDOFF_AGE_SECONDS = 30 * 60
MAX_ACTIVE_CANDIDATES = 10
BTC_SYMBOL = "PF_XBTUSD"
API = "https://api.telegram.org"

ENGINE3_STATUS_PUBLISH_INTERVAL_SECONDS = 120
_LAST_ENGINE3_STATUS_SIGNATURE: str | None = None
_LAST_ENGINE3_STATUS_PUBLISHED_AT = 0.0


def _engine3_status_signature(document: dict[str, Any]) -> str:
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
            "15m": bool((plan.get("15m_trigger") or {}).get("confirmed")),
            "5m": bool((plan.get("5m_alignment") or {}).get("confirmed")),
            "1m": bool((plan.get("1m_macd_alignment") or {}).get("confirmed")),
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


def _save_engine3_status_if_due(
    document: dict[str, Any], token: str, repository: str, message: str
) -> bool:
    """Publish changed actionable state immediately, otherwise refresh at most every 2 minutes."""
    global _LAST_ENGINE3_STATUS_SIGNATURE, _LAST_ENGINE3_STATUS_PUBLISHED_AT
    now_ts = utc_now().timestamp()
    signature = _engine3_status_signature(document)
    changed = signature != _LAST_ENGINE3_STATUS_SIGNATURE
    due = now_ts - _LAST_ENGINE3_STATUS_PUBLISHED_AT >= ENGINE3_STATUS_PUBLISH_INTERVAL_SECONDS
    if not changed and not due:
        return False
    save_json(ENGINE3_STATUS_PATH, document, token, repository, message)
    _LAST_ENGINE3_STATUS_SIGNATURE = signature
    _LAST_ENGINE3_STATUS_PUBLISHED_AT = now_ts
    return True


def _save_engine3_state_if_changed(
    document: dict[str, Any], previous: dict[str, Any], token: str, repository: str, message: str
) -> bool:
    """Avoid a GitHub commit when only the non-semantic updated_at clock changed."""
    comparable_new = {key: value for key, value in document.items() if key != "updated_at"}
    comparable_old = {key: value for key, value in previous.items() if key != "updated_at"}
    if comparable_new == comparable_old:
        return False
    save_json(ENGINE3_STATE_PATH, document, token, repository, message)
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
    """Engine 3 accepts an Engine 2 handoff up to 30 minutes old, if its source was marked fresh."""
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


def _telegram_inline_keyboard() -> dict[str, Any]:
    """Keep the scanner controls attached to automatic alerts and final signals."""
    return {"inline_keyboard": [
        [{"text": "🌐 گزارش وضعیت بازار", "callback_data": "market_report"}],
        [{"text": "📊 لیست ۱۰ ارز", "callback_data": "show_top20"}],
        [{"text": "🎯 نقطه ورود ۱۰ ارز", "callback_data": "entry_points"}],
        [{"text": "🔄 اسکن کامل بازار", "callback_data": "full_scan"}],
        [{"text": "📚 آرشیو سیگنال‌های نهایی", "callback_data": "signal_archive"}],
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
    archive_telegram_delivery(
        kind="text", text=text, telegram_result=payload.get("result") or {},
        source="independent_runner",
    )
    return True

def _dispatch_engine2_refill(
    token: str, repository: str, force_reselect: bool = False,
    source_generated_at: str | None = None,
) -> bool:
    """Dispatch one Engine 2 pass for a newly published Engine 1 package or Engine 3 refill request."""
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
            # A queued consumer will load the newest snapshot when it starts.
            if any(run.get("status") in ("queued", "pending") for run in active_runs):
                print("engine1: an Engine 2 pass is already queued and will consume the newest snapshot.", flush=True)
                return True
            source_at = parse_time(source_generated_at)
            started_times = [
                parse_time(run.get("run_started_at") or run.get("created_at"))
                for run in active_runs
            ]
            started_times = [stamp for stamp in started_times if stamp is not None]
            newest_started = max(started_times) if started_times else None
            if source_at is None or newest_started is None or newest_started >= source_at:
                print("engine1: an Engine 2 pass started after the current snapshot and will consume it.", flush=True)
                return True
            # The active pass started before this Engine 1 publication and may
            # already have loaded the previous package. Queue one follow-up pass;
            # the workflow concurrency group keeps this to a single pending run.
            print("engine1: queueing one Engine 2 follow-up for the newer Engine 1 snapshot.", flush=True)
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
    smc = btc.get("smc_15m_latest_box") or {}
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
        "smc_15m_color": smc.get("color_fa", "نامشخص"),
        "smc_15m_status": smc.get("status", "unavailable"), "as_of": context.get("generated_at"),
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
            if not send_telegram("\n".join(lines), include_menu=False):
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


def _snapshot_tf(snapshot: dict[str, Any], timeframe: str) -> dict[str, Any]:
    return (snapshot.get("timeframes") or {}).get(timeframe) or {}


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
    try:
        _publish_btc_lifecycle_transition(context, state, token, repository)
    except Exception as exc:
        # Display-only BTC reporting must never interrupt Engine 1 publication or Engine 2 dispatch.
        print(f"BTC lifecycle reporting isolated: {type(exc).__name__}: {exc}", flush=True)
    gate_info = (((context.get("btc") or {}).get("regime_analysis") or {}).get("timeframes") or {}).get("1h") or {}
    if gate_info.get("direction") in ("bullish", "bearish", "neutral"):
        state["btc_direction_gate_accepted"] = gate_info["direction"]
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
    """True for the level and a fresh early aligned departure; false for wrong-side/late/correcting prices."""
    setup = candidate.get("swing_setup") or {}
    if not isinstance(setup, dict) or setup.get("price_box_atr_timeframe") != "1h":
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
    if extension > MAX_FAVORABLE_LEVEL_EXTENSION_ATR:
        return False
    if extension > 0:
        return bool(position.get("moving_toward_signal") is True)
    return True


def _signal_key(item: dict[str, Any]) -> str:
    """Signal cooldown identity: one symbol and direction, independent of source row."""
    return f"{str(item.get('symbol') or '').strip().upper()}|{item.get('direction', '')}"


def _signal_cooldown_active(events: list[dict[str, Any]], symbol: str,
                            direction: str, now: datetime | None = None) -> bool:
    now = now or utc_now()
    target = f"{str(symbol or '').strip().upper()}|{direction}"
    for event in events:
        if _signal_key(event) != target:
            continue
        signal_at = parse_time(event.get("signal_at"))
        if signal_at is not None and 0 <= (now - signal_at).total_seconds() < 3600:
            return True
    return False


def _is_final_signal_resolution(item: dict[str, Any] | None) -> bool:
    """Mark only this candidate ID resolved after a signal; later re-entry is allowed."""
    return isinstance(item, dict) and item.get("reason") in (
        "signal_issued", "signal_already_archived",
    )


TECHNICAL_RATING_TIMEFRAMES = ("5m", "15m", "30m", "1h", "4h", "1d")


def _format_technical_rating_all(value: dict[str, Any] | None, direction: str | None = None) -> str:
    """Six dots encode raw Technical Rating ALL direction, not candidate alignment."""
    ratings = value or {}
    if isinstance(ratings.get("ratings"), dict):
        ratings = ratings["ratings"]
    # Raw Technical Rating ALL direction: BUY/BULLISH=green, SELL/BEARISH=red.
    labels = {"BULLISH": "🟢", "BEARISH": "🔴", "NEUTRAL": "🟡"}
    return "".join(
        labels.get(str(ratings.get(timeframe) or "").upper(), "⚪")
        for timeframe in TECHNICAL_RATING_TIMEFRAMES
    )


def _engine2_candidate_rank_key(item: dict[str, Any]) -> tuple[float, float]:
    """Rank eligible in-zone candidates by aligned daily return, then overall score."""
    components = item.get("components") or {}
    return (
        float(components.get("aligned_24h_return_pct") or 0.0),
        float(item.get("score") or 0.0),
    )


def _rank_active_candidates(items: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Re-rank retained and newly selected candidates with Engine 2's exact priority."""
    ranked = sorted(items, key=_engine2_candidate_rank_key, reverse=True)
    for index, item in enumerate(ranked, 1):
        item["rank"] = index
    return ranked


def _candidate_set_hash(items: list[dict[str, Any]], btc_gate: dict[str, Any]) -> str:
    stable = {
        "btc": (btc_gate.get("direction"), btc_gate.get("active")),
        "candidates": sorted((x.get("candidate_id"), x.get("symbol"), x.get("direction")) for x in items),
    }
    return hashlib.sha256(json.dumps(stable, sort_keys=True).encode()).hexdigest()


def _build_engine2_filter_report(
    raw_result: dict[str, Any], active: list[dict[str, Any]], generated_at: str
) -> dict[str, Any]:
    """Explain every Engine 2 admission/rejection without changing selection rules."""
    evaluations = [item for item in (raw_result.get("all_asset_evaluations") or []) if isinstance(item, dict)]
    reasons: dict[str, int] = {}
    zone_rejections: dict[str, int] = {}
    scored = 0
    btc_gate_excluded = 0
    zone_qualified = 0
    per_asset = []
    active_keys = {_candidate_key(item) for item in active}
    for item in evaluations:
        if item.get("evaluation_status") == "scored":
            scored += 1
        if item.get("phase") == "skipped_by_btc_regime_gate":
            btc_gate_excluded += 1
        rejection_reasons = list(dict.fromkeys(str(x) for x in (item.get("rejection_reasons") or [])))
        for reason in rejection_reasons:
            reasons[reason] = reasons.get(reason, 0) + 1
        setup = item.get("discovery_setup") or {}
        zone = setup.get("zone") or {}
        if item.get("evaluation_status") == "scored":
            if zone.get("qualified") is True:
                zone_qualified += 1
            else:
                zone_reason = str(zone.get("reason") or "zone_not_qualified")
                zone_rejections[zone_reason] = zone_rejections.get(zone_reason, 0) + 1
        symbol = str(item.get("symbol") or item.get("source_key") or "UNKNOWN").upper()
        per_asset.append({
            "symbol": symbol, "direction": item.get("direction"),
            "evaluation_status": item.get("evaluation_status"),
            "eligible": bool(item.get("eligible")),
            "selected_or_retained": _candidate_key(item) in active_keys,
            "rejection_reasons": rejection_reasons,
            "zone": {
                "qualified": bool(zone.get("qualified")), "reason": zone.get("reason"),
                "location": zone.get("location"), "distance_atr": zone.get("distance_atr"),
                "zone_score": zone.get("zone_score"), "zone_low": zone.get("zone_low"),
                "zone_high": zone.get("zone_high"),
            },
        })
    diagnostics = raw_result.get("selection_diagnostics") or {}
    return {
        "generated_at": generated_at, "btc_gate": raw_result.get("btc_gate") or {},
        "universe_count": raw_result.get("universe_count", len(evaluations)),
        "scored_count": scored, "btc_gate_excluded_count": btc_gate_excluded,
        "zone_qualified_count": zone_qualified,
        "zone_rejected_count": max(0, scored - zone_qualified),
        "eligible_count": raw_result.get("eligible_count", 0),
        "newly_selected_count": sum(1 for item in active if not item.get("retained")),
        "retained_count": sum(1 for item in active if item.get("retained")),
        "selected_count": len(active),
        "rejection_counts": dict(sorted(reasons.items(), key=lambda pair: (-pair[1], pair[0]))),
        "zone_rejection_counts": dict(sorted(zone_rejections.items(), key=lambda pair: (-pair[1], pair[0]))),
        "diagnostics": diagnostics,
        "per_asset": sorted(per_asset, key=lambda row: (row["eligible"], row["symbol"])),
    }


def _engine2_filter_report_text(document: dict[str, Any]) -> str:
    report = document.get("filter_report_summary") or {}
    reasons = report.get("rejection_counts") or {}
    zone_reasons = report.get("zone_rejection_counts") or {}
    lines = [
        "📋 گزارش فیلترهای کاشف ارز | موتور دوم",
        f"کل بازار ورودی: {report.get('universe_count', 0)}",
        f"بررسی‌شده: {report.get('scored_count', 0)} | ردشده به‌علت مجوز BTC: {report.get('btc_gate_excluded_count', 0)}",
        f"محدوده حمایت/مقاومت تأییدشده: {report.get('zone_qualified_count', 0)} | ردشده در تشخیص محدوده: {report.get('zone_rejected_count', 0)}",
        f"واجد شرایط نهایی: {report.get('eligible_count', 0)} | انتخاب جدید: {report.get('newly_selected_count', 0)} | حفظ‌شده: {report.get('retained_count', 0)}",
        "بیشترین دلایل حذف:",
    ]
    top_reasons = list(reasons.items())[:8]
    if top_reasons:
        lines.extend(f"• {reason}: {count}" for reason, count in top_reasons)
    else:
        lines.append("• هنوز داده تشخیصی ثبت نشده است.")
    if zone_reasons:
        lines.append("دلایل رد محدوده ۱ساعته:")
        lines.extend(f"• {reason}: {count}" for reason, count in list(zone_reasons.items())[:6])
    lines.append("جزئیات تک‌تک ارزها در data/engine2_filter_report.json ذخیره شده است.")
    return "\n".join(lines)


def _engine2_watchlist_report(document: dict[str, Any]) -> str:
    gate = document.get("btc_gate") or {}
    permitted_direction = gate.get("direction")
    candidates = [x for x in (document.get("active_candidates") or [])
                  if permitted_direction in ("bullish", "bearish")
                  and x.get("direction") == permitted_direction]
    direction_fa = {"bullish": "صعودی", "bearish": "نزولی"}.get(gate.get("direction"), "نامشخص")
    market_context = document.get("market_context") or {}
    btc_context = market_context.get("btc") or {}
    xaut_context = (market_context.get("assets") or {}).get("PF_XAUTUSD") or {}
    from main import (
        format_market_asset_summary, format_btc_regime_report_lines,
        format_final_direction_permission_lines,
    )
    generated_at = parse_time(document.get("generated_at"))
    generated_at_tehran = (
        generated_at.astimezone(ZoneInfo("Asia/Tehran")).strftime("%Y-%m-%d %H:%M:%S")
        if generated_at else "نامشخص"
    )
    lines = [
        *format_final_direction_permission_lines(gate),
        *format_btc_regime_report_lines(btc_context, include_smc=False),
        "🧠 NEXUS FUTURES | موتور دوم — فهرست نامزدهای هم‌جهت با BTC",
        f"آخرین به‌روزرسانی فهرست همین چرخه (تهران): {generated_at_tehran}",
        "وضعیت بیت‌کوین:",
        format_market_asset_summary(BTC_SYMBOL, btc_context),
        "روند طلا / XAUT:",
        format_market_asset_summary("PF_XAUTUSD", xaut_context),
        (
            "⏱️ آلارم زمان‌بندی BTC در ۱ساعته: "
            + ("سطح جهت‌دار در حال آزمون است" if (document.get("btc_timing_alarm") or {}).get("near_level") else "هنوز سطح فعال نزدیک قیمت تأیید نشده")
            + (" | تریگر برگشت تأیید شده" if (document.get("btc_timing_alarm") or {}).get("trigger_confirmed") else " | تریگر برگشت BTC هنوز تأیید نشده")
            + " — فقط عامل کمکی رتبه‌بندی است و اسکن ارزها را متوقف نمی‌کند."
        ),
        f"نامزدهای هم‌جهت فعال در پایش موتور سوم: {len(candidates)}/{MAX_ACTIVE_CANDIDATES}",
        "نامزد حفظ‌شده در هر چرخه دوباره از نظر هم‌جهتی روند ۱H و ۴H ارز، خستگی ۱H و ماندن قیمت در باکس ثابت بررسی می‌شود؛ مرحله BTC فقط نمایشی است. سیگنال فقط پس از زنجیره ترتیبی MACD در ۱۵M، سپس ۵M و سپس ۱M صادر می‌شود؛ هر مرحله پس از عبور قفل می‌شود و کل زنجیره از عبور ۱۵M حداکثر ۹۰ دقیقه فرصت دارد.",
        "",
        _engine2_filter_report_text(document),
        "",
    ]
    if not gate.get("active"):
        lines.append("پذیرش نامزد جدید متوقف است؛ جهت صعودی/نزولی یک‌ساعته BTC معتبر نیست یا داده آن قدیمی است. مرحله روند صرفاً اطلاعاتی است.")
        lines.append("نامزدهای قبلی فقط تا وقتی جهت یک‌ساعته BTC ثابت است و قیمت داخل همان باکس اصلی حمایت/مقاومت یک‌ساعته باقی مانده حفظ می‌شوند؛ فیلترهای انتخاب مجدد روی آن‌ها اعمال نمی‌شود.")
    if not candidates:
        lines.append("در حال حاضر نامزد فعالی برای پایش وجود ندارد.")
    from main import format_asset_summary
    for item in candidates:
        lines.append(format_asset_summary(item))
    lines.extend(["", f"جهت مجاز نهایی برای کل فهرست: {direction_fa} | مجوز یک‌ساعته BTC: {'فعال' if gate.get('active') else 'بسته'}"])
    return "\n".join(lines)


def _swing_persistence_setup(
    asset: dict[str, Any] | None,
    direction: str,
    stored_setup: dict[str, Any] | None = None,
) -> dict[str, Any] | None:
    """Retain an admitted candidate only while price stays in its immutable multi-day 1h S/R box."""
    if direction not in ("bullish", "bearish"):
        return None
    # Missing per-coin data is not proof that price left the box. Preserve an
    # incumbent with a valid stored 1H box until a fresh quote can be checked.
    asset = asset if isinstance(asset, dict) else {}
    stored = dict(stored_setup) if isinstance(stored_setup, dict) else {}
    stored_low, stored_high = stored.get("allowed_price_box_low"), stored.get("allowed_price_box_high")
    # Engine 2 defers pivot confirmation to Engine 3, so its original
    # discovery box may carry pivot_timeframe="engine3". The 1H box itself
    # is still authoritative and must be frozen at first admission.
    has_box = (
        stored.get("price_box_atr_timeframe") == "1h"
        and isinstance(stored_low, (int, float)) and not isinstance(stored_low, bool)
        and isinstance(stored_high, (int, float)) and not isinstance(stored_high, bool)
        and float(stored_high) > float(stored_low)
    )
    price = asset.get("last_price") or asset.get("last_closed_price")
    if not isinstance(price, (int, float)) or isinstance(price, bool) or price <= 0:
        if has_box:
            stored["price_check_status"] = "unavailable_preserved"
            return stored
        return None
    if not has_box:
        # Legacy 15m/30m boxes are not carried forward. Rebuild the incumbent's
        # admission box from the current multi-day 1h support/resistance zone.
        zone = _hourly_swing_zone(asset, direction)
        if not zone.get("qualified"):
            return None
        zone_low, zone_high = zone.get("zone_low"), zone.get("zone_high")
        if not all(isinstance(value, (int, float)) and not isinstance(value, bool)
                   for value in (zone_low, zone_high)):
            return None
        stored_low, stored_high = float(zone_low), float(zone_high)
        stored.update({
            "required_location": zone.get("location"),
            "pivot_timeframe": "1h",
            "price_box_atr_timeframe": "1h",
            "price_box_rule": "fixed_admission_multi_day_1h_swing_box_until_live_price_exit",
            "allowed_price_box_low": round(stored_low, 10),
            "allowed_price_box_high": round(stored_high, 10),
            "supply_demand_zone_low": zone_low,
            "supply_demand_zone_high": zone_high,
            "pivot_price": zone.get("pivot_price"),
            "pivot_age_bars": zone.get("age_bars"),
            "pivot_age_minutes": zone.get("age_minutes"),
            "distance_atr": zone.get("distance_atr"),
            "pivot_shape": zone.get("pivot_shape"),
            "touch_count": zone.get("touch_count"),
            "average_rejection_atr": zone.get("average_rejection_atr"),
            "market_indicators": zone.get("market_indicators"),
        })
    candles = _hourly_candles(asset)
    atr = _e2_atr(candles, 14) if len(candles) >= 80 else _number(stored.get("atr"))
    if atr is None or atr <= 0:
        if float(stored_low) <= float(price) <= float(stored_high):
            stored.update({"qualified": True, "current_price": float(price),
                           "price_check_status": "inside_original_1h_level",
                           "level_position": {"state": "inside_box_range", "eligible": True}})
            return stored
        return None
    position = _classify_level_position(
        candles, float(price), direction, float(stored_low), float(stored_high), float(atr)
    )
    if not position.get("eligible"):
        return None
    stored.update({
        "qualified": True, "current_price": float(price), "atr": float(atr),
        "distance_atr": position.get("distance_atr"),
        "price_position": position.get("state"), "level_position": position,
        "max_favorable_extension_atr": MAX_FAVORABLE_LEVEL_EXTENSION_ATR,
        "price_box_rule": "immutable_1h_level_with_early_directional_departure_window",
        "price_check_status": position.get("state"),
    })
    return stored

def run_engine2_cycle(token: str, repository: str) -> None:
    context, _ = load_json(ENGINE1_PATH, token, repository, default=None)
    if not isinstance(context, dict):
        print("engine2: waiting for the first Engine 1 snapshot.", flush=True)
        return
    if not engine1_snapshot_is_fresh(context):
        print("engine2: Engine 1 snapshot is stale; no new candidate selection is allowed.", flush=True)
        fresh = False
        raw_result = {
            "btc_gate": {"active": False, "direction": None, "stage": "unknown",
                         "stage_fa": "نامشخص", "confidence": None,
                         "rejection_reasons": ["engine1_snapshot_stale"]},
            "selected_top_20": [],
        }
    else:
        fresh = True
        # Apply BTC 1H direction/data validity before optional Futures fallback.
        # The separate lifecycle window below is metadata for final signal gating only.
        gate_precheck = TrendIntelligenceEngine._btc_gate(context)
        if gate_precheck.get("active"):
            fallback = supplement_missing_engine1_futures_data(context)
        else:
            fallback = {
                "checked_at": utc_now().isoformat(),
                "source": "Kraken Futures",
                "attempted": 0, "updated": 0, "failed": 0,
                "symbols": [], "failed_symbols": [],
                "skipped_reason": "btc_1h_directional_gate_closed",
            }
        raw_result = TrendIntelligenceEngine().run(context)
        raw_result["futures_fallback"] = fallback

    previous, _ = load_json(ENGINE2_PATH, token, repository, default={})
    previous = previous if isinstance(previous, dict) else {}
    engine3_state, _ = load_json(ENGINE3_STATE_PATH, token, repository, default={})
    engine3_state = engine3_state if isinstance(engine3_state, dict) else {}
    resolved = engine3_state.get("resolved_candidates") or {}
    if isinstance(resolved, list):
        resolved = {str(x): {"reason": "legacy_resolved"} for x in resolved}
    resolved_ids = set(resolved)
    # Signal history is not a permanent candidate filter. The only duplicate
    # protection is the one-hour same-symbol+direction cooldown at final issuance.
    blocked = previous.get("resolved_blocks") or {}
    if not isinstance(blocked, dict):
        blocked = {}
    blocked = {
        key: value for key, value in blocked.items()
        if not (isinstance(value, dict)
                and value.get("reason") in ("signal_issued", "signal_already_archived"))
    }
    current_gate = raw_result.get("btc_gate") or {}
    force_reselect = os.environ.get("NEXUS_FORCE_RESELECT", "").strip().lower() in ("1", "true", "yes")
    source_snapshot_at = parse_time(context.get("generated_at"))
    reconsiderable_reasons = {
        "thirty_minute_engine3_entry_window_expired", "thirty_minute_entry_window_expired",
        "btc_direction_changed", "swing_box_exit", "engine3_invalidated", "btc_final_direction_mismatch",
    }

    def block_can_reconsider(
        block: dict[str, Any], candidate: dict[str, Any] | None = None
    ) -> bool:
        if not isinstance(block, dict):
            return False
        resolved_block = resolved.get(str(block.get("candidate_id") or "")) or {}
        reason = block.get("reason") or resolved_block.get("reason")
        block_at = parse_time(
            block.get("blocked_at") or block.get("expired_at") or resolved_block.get("resolved_at")
        )
        if reason == "swing_box_exit":
            old_box = block.get("swing_setup") or {}
            new_box = (candidate or {}).get("swing_setup") or {}
            old_low = _number(old_box.get("supply_demand_zone_low"))
            old_high = _number(old_box.get("supply_demand_zone_high"))
            new_low = _number(new_box.get("supply_demand_zone_low"))
            new_high = _number(new_box.get("supply_demand_zone_high"))
            if None in (old_low, old_high, new_low, new_high):
                old_low = _number(old_box.get("allowed_price_box_low"))
                old_high = _number(old_box.get("allowed_price_box_high"))
                new_low = _number(new_box.get("allowed_price_box_low"))
                new_high = _number(new_box.get("allowed_price_box_high"))
            tolerance = max(abs(old_low or 0.0), abs(old_high or 0.0), 1e-12) * 1e-8
            new_zone = (
                None not in (old_low, old_high, new_low, new_high)
                and (abs(float(new_low) - float(old_low)) > tolerance
                     or abs(float(new_high) - float(old_high)) > tolerance)
            )
            old_pivot = _number(old_box.get("pivot_price"))
            new_pivot = _number(new_box.get("pivot_price"))
            old_age = _number(old_box.get("pivot_age_bars"))
            new_age = _number(new_box.get("pivot_age_bars"))
            if not new_zone and old_pivot is not None and new_pivot is not None:
                new_zone = abs(new_pivot - old_pivot) > tolerance
            if not new_zone and old_age is not None and new_age is not None:
                new_zone = new_age < old_age
            return bool(
                new_zone and source_snapshot_at is not None and block_at is not None
                and source_snapshot_at > block_at
            )
        return bool(
            reason in reconsiderable_reasons and source_snapshot_at is not None
            and block_at is not None and source_snapshot_at > block_at
        )

    # Candidate lists have no duplicate-symbol filter and are not blocked by
    # prior signal history. The one-hour guard runs only at final signal issuance.
    # Engine 2 owns the score and ranking. Keep its full eligible pool only for
    # persistence/refill; Engine 3 only confirms the ordered MACD histogram color transitions.
    raw_selected = list(raw_result.get("selected_top_20") or [])
    if fresh and current_gate.get("active"):
        eligible_pool = raw_result.get("all_asset_evaluations")
        if isinstance(eligible_pool, list):
            raw_selected = [
                item for item in eligible_pool
                if item.get("eligible") and item.get("direction") == current_gate.get("direction")
                and str(item.get("symbol") or "").strip()
            ]
            raw_selected.sort(key=_engine2_candidate_rank_key, reverse=True)
        for index, item in enumerate(raw_selected, 1):
            item["rank"] = index
            item["btc_direction"] = current_gate.get("direction")
    current_keys = {_candidate_key(x) for x in raw_selected}
    if fresh and current_gate.get("active"):
        blocked = {
            k: v for k, v in blocked.items()
            if k in current_keys or (
                isinstance(v, dict) and v.get("reason") in ("btc_direction_changed", "swing_box_exit")
            )
        }

    gate_open = bool((raw_result.get("btc_gate") or {}).get("active"))
    # A changed BTC 1H direction clears old candidates. A closed 1H admission
    # BTC lifecycle stage is report-only; direction and freshness alone gate admission.
    btc_regime = ((context.get("btc") or {}).get("regime_analysis") or {})
    btc_1h_profile = (btc_regime.get("timeframes") or {}).get("1h") or {}
    hourly_direction = str(
        current_gate.get("direction") or btc_1h_profile.get("direction") or "unknown"
    ).lower()
    previous_btc_context = (previous.get("market_context") or {}).get("btc") or {}
    previous_btc_1h = ((previous_btc_context.get("regime_analysis") or {}).get("timeframes") or {}).get("1h") or {}
    previous_hourly_direction = str(
        previous.get("btc_hourly_direction")
        or ((previous.get("btc_gate") or {}).get("direction")
            if (previous.get("btc_gate") or {}).get("timeframe") == "1h" else None)
        or previous_btc_1h.get("direction")
        or "unknown"
    ).lower()
    gate_reasons = set(current_gate.get("rejection_reasons") or [])
    hourly_direction_unchanged = (
        hourly_direction in ("bullish", "bearish")
        and hourly_direction == previous_hourly_direction
        and "btc_1h_data_unavailable" not in gate_reasons
        and "btc_1h_data_stale" not in gate_reasons
        and "btc_1h_has_no_directional_trend" not in gate_reasons
    )
    # Incumbents persist on their original multi-day 1h swing box while BTC's
    # 1H direction is unchanged. Lifecycle stage is informational only and
    # never pauses new admissions or forces an incumbent out of its box.
    # Iterate prior incumbents even when BTC direction changed so the
    # change is recorded and the old direction is removed deterministically.
    previous_active = (
        list(previous.get("active_candidates") or [])
        if fresh and not force_reselect else []
    )
    if force_reselect:
        blocked = {}
    active: list[dict[str, Any]] = []
    active_keys: set[str] = set()
    now = utc_now()
    all_evaluations = raw_result.get("all_asset_evaluations")
    evaluation_pool = all_evaluations if isinstance(all_evaluations, list) else raw_selected
    raw_evaluations_by_key = {
        _candidate_key(item): item for item in evaluation_pool
        if isinstance(item, dict) and item.get("symbol")
    }
    context_assets = context.get("assets") or {}
    candidate_windows = engine3_state.get("candidate_windows") or {}
    for old in previous_active:
        cid = str(old.get("candidate_id") or "")
        key = _candidate_key(old)
        if cid and cid in resolved_ids:
            resolution = resolved.get(cid) or {}
            if (
                isinstance(resolution, dict)
                and resolution.get("reason") == "swing_box_exit"
                and key in current_keys
            ):
                blocked[key] = {
                    "candidate_id": cid,
                    "blocked_at": resolution.get("resolved_at") or now.isoformat(),
                    "reason": "swing_box_exit",
                    "swing_setup": dict(resolution.get("swing_setup") or old.get("swing_setup") or {}),
                }
            # A resolved candidate ID is never retained. If the same old zone
            # is still being proposed in this cycle, block that stale zone;
            # otherwise do not create a needless symbol-level blacklist.
            continue
        if key in active_keys or not old.get("symbol") or old.get("direction") not in ("bullish", "bearish"):
            continue
        kept = dict(old)
        current_gate = raw_result.get("btc_gate") or {}
        source_rating = ((context.get("assets") or {}).get(str(old.get("symbol") or "")) or {}).get("technical_rating") or {}
        source_ratings = source_rating.get("ratings") or {}
        kept["technical_rating"] = {
            timeframe: source_ratings.get(timeframe)
            for timeframe in TECHNICAL_RATING_TIMEFRAMES
        }
        old_direction = str(old.get("direction") or "")
        if hourly_direction in ("bullish", "bearish") and old_direction != hourly_direction:
            blocked[key] = {
                "candidate_id": cid, "blocked_at": now.isoformat(),
                "reason": "btc_direction_changed",
            }
            continue
        # Same-direction incumbents remain only while still inside the current
        # daily top-ten shortlist; no historical candidate bypasses the new gate.
        if key not in current_keys:
            continue
        if not hourly_direction_unchanged:
            continue
        if not fresh:
            continue
        asset = context_assets.get(str(old.get("symbol") or "").strip().upper())
        if asset is None:
            asset = next((value for source_key, value in context_assets.items()
                          if str((value or {}).get("symbol") or source_key).strip().upper()
                          == str(old.get("symbol") or "").strip().upper()), None)
        # Check the immutable admission-time box before other data gates. Even
        # when trend fields are incomplete, a known live price outside that box
        # must block immediate readmission of the same symbol/direction/zone.
        if not isinstance(asset, dict):
            continue
        current_price = _number(asset.get("last_price")) or _number(asset.get("last_closed_price"))
        if current_price is None or current_price <= 0:
            continue
        live_swing = _swing_persistence_setup(asset, old_direction, old.get("swing_setup"))
        if live_swing is None:
            # Block only when the current discovery pass still proposes the
            # same symbol/direction (same old zone); otherwise just remove it.
            if key in current_keys:
                blocked[key] = {
                    "candidate_id": cid, "blocked_at": now.isoformat(),
                    "reason": "swing_box_exit",
                    "swing_setup": dict(old.get("swing_setup") or {}),
                }
            else:
                blocked.pop(key, None)
            continue

        # Retention never overrides the coin's own 1H/4H direction alignment
        # or its directional fatigue guard; BTC lifecycle stage is report-only.
        if asset.get("data_status") != "ok":
            continue
        asset_tfs = asset.get("timeframes") or {}
        asset_1h = asset_tfs.get("1h") or {}
        asset_4h = asset_tfs.get("4h") or {}
        if (
            asset_1h.get("status") != "ok"
            or asset_4h.get("status") != "ok"
            or str(asset_1h.get("direction") or "").lower() != old_direction
            or str(asset_4h.get("direction") or "").lower() != old_direction
        ):
            continue
        fresh_item = raw_evaluations_by_key.get(key)
        fatigue = (
            (fresh_item or {}).get("hourly_fatigue_guard")
            or evaluate_hourly_fatigue(_hourly_candles(asset), old_direction)
        )
        if fatigue.get("blocked") is True:
            continue
        # Refresh ranking and fatigue metrics for an incumbent even when the
        # newly rebuilt box differs. The immutable admission box is preserved,
        # but live price, asset 1H/4H direction and fatigue are rechecked each cycle.
        if fresh_item:
            for field in (
                "source_key", "score", "phase", "daily", "hourly", "entry_setup",
                "evidence", "components", "technical_rating", "hourly_fatigue_guard",
                "quote_volume_24h",
                "daily_return_24h_pct", "daily_leader", "daily_mover_top10_aligned",
                "daily_adx_er_top10", "priority_bonus", "score_before_priority_bonus", "wave2_review",
            ):
                if field in fresh_item:
                    kept[field] = fresh_item[field]
            kept["latest_evaluation_eligible"] = bool(fresh_item.get("eligible"))
            kept["latest_rejection_reasons"] = list(fresh_item.get("rejection_reasons") or [])
            kept["retention_override"] = not bool(fresh_item.get("eligible"))
        kept["swing_setup"] = live_swing
        kept["last_selected_at"] = now.isoformat()
        kept.pop("expires_at", None)
        kept["retained"] = True
        kept["rank"] = len(active) + 1
        active.append(kept)
        active_keys.add(key)

    # Expired trigger windows may be reconsidered after a newer Engine 1
    # snapshot. A swing-box exit requires a genuinely new multi-day 1h zone before the
    # same symbol/direction can re-enter; a signal-issued ID is never retained.
    source_snapshot_at = parse_time(context.get("generated_at"))
    for item in raw_selected:
        key = _candidate_key(item)
        if key in active_keys or len(active) >= MAX_ACTIVE_CANDIDATES:
            continue
        block = blocked.get(key)
        if block:
            if not block_can_reconsider(block, item):
                continue
            blocked.pop(key, None)
        candidate = dict(item)
        candidate["candidate_id"] = str(uuid.uuid4())
        candidate["retained"] = False
        candidate["selected_at"] = now.isoformat()
        candidate["last_selected_at"] = now.isoformat()
        candidate.pop("expires_at", None)
        candidate["rank"] = len(active) + 1
        candidate["source_engine1_generated_at"] = context.get("generated_at")
        candidate["btc_direction"] = (raw_result.get("btc_gate") or {}).get("direction")
        active.append(candidate)
        active_keys.add(key)

    active = _rank_active_candidates(active)[:MAX_ACTIVE_CANDIDATES]
    active_candidate_ids = {str(item.get("candidate_id")) for item in active if item.get("candidate_id")}
    candidate_windows = {
        cid: window for cid, window in candidate_windows.items()
        if cid in active_candidate_ids
    }

    gate = dict(raw_result.get("btc_gate") or {})
    filter_report = _build_engine2_filter_report(raw_result, active, utc_now().isoformat())
    save_json(
        ENGINE2_FILTER_REPORT_PATH, filter_report, token, repository,
        "Publish NEXUS Engine 2 per-asset filter diagnostics",
    )
    document = {
        "schema_version": "nexus.engine2.candidates.v2",
        "engine": "engine2_btc_gated_multi_day_1h_swing_zone_selector",
        "generated_at": utc_now().isoformat(),
        "source_engine1_generated_at": context.get("generated_at"),
        "source_engine1_fresh": fresh,
        "btc_gate": gate,
        "btc_timing_alarm": raw_result.get("btc_timing_alarm") or {
            "role": "soft_timing_and_ranking_only",
            "blocks_coin_scanning": False,
            "near_level": False,
            "trigger_confirmed": False,
            "reason": "btc_timing_unavailable",
        },
        "force_reselect": force_reselect,
        "btc_hourly_direction": hourly_direction,
        "market_context": {
            "btc": context.get("btc") or {},
            "assets": {
                "PF_XAUTUSD": (context.get("assets") or {}).get("PF_XAUTUSD") or {},
            },
        },
        "active_candidates": active[:MAX_ACTIVE_CANDIDATES],
        # The button and Engine 3 must consume the exact same final ten-asset handoff.
        "selected_top_20": active[:MAX_ACTIVE_CANDIDATES],
        "selected_count": len(active[:MAX_ACTIVE_CANDIDATES]),
        "newly_selected_count": sum(1 for x in active if not x.get("retained")),
        "resolved_blocks": blocked,
        "universe_count": raw_result.get("universe_count", len(context.get("assets") or {})),
        "raw_eligible_count": raw_result.get("eligible_count", 0),
        "selection_diagnostics": raw_result.get("selection_diagnostics") or {},
        "filter_report_summary": {
            key: value for key, value in filter_report.items()
            if key not in ("per_asset", "diagnostics")
        },
        "futures_fallback": raw_result.get("futures_fallback") or context.get("futures_fallback") or {},
        "candidate_set_hash": _candidate_set_hash(active[:MAX_ACTIVE_CANDIDATES], gate),
        "policy": "New selection is owned by Engine 2: BTC 1H direction only (lifecycle stage is informational); asset 1H and 4H directions must both match BTC 1H, live price must be inside the asset's own 1H support/resistance box, and the directional 1H fatigue guard must not block. Closed 1H turn evidence is a ranking feature; daily/1H ADX-ER, aligned 24h change and zone quality rank eligible assets. Incumbents are revalidated on every fresh Engine 1 snapshot for current asset 1H/4H direction, fatigue and price inside the immutable admission-time 1H box. Engine 3 requires a sequential MACD histogram color transition: 15M, then 5M, then 1M; BUY stays below zero with light-red to dark-red, SELL stays above zero with light-green to dark-green. Each transition must occur within the last five closed candles, and the 90-minute deadline starts when 15M passes.",
    }
    # Engine 2 silently publishes the current list for Engine 3 and for
    # on-demand Telegram button reads. Never push cycle/list reports to Telegram.
    document["automatic_telegram_report"] = "disabled"
    save_json(ENGINE2_PATH, document, token, repository,
              "Publish silent NEXUS Engine 2 BTC-aligned candidate handoff")
    print(json.dumps({
        "engine": "engine2", "status": "ok", "btc_gate": gate,
        "active_candidates": len(active), "new_candidates": document["newly_selected_count"],
        "symbols": [x.get("symbol") for x in active[:MAX_ACTIVE_CANDIDATES]],
    }, ensure_ascii=False), flush=True)


def live_entry_confirmed(plan: dict[str, Any], live_price: float | None = None) -> bool:
    """Confirm entry from the three agreed timeframe triggers at the current live quote.

    The calculated entry zone is a planning reference, not a limit-order touch gate;
    legacy setup flags must not veto an otherwise complete 15M/5M/1M trigger chain.
    """
    technical = all(
        isinstance(plan.get(key), dict) and plan[key].get("confirmed") is True
        for key in ("15m_trigger", "5m_alignment", "1m_macd_alignment")
    )
    valid_price = (
        isinstance(live_price, (int, float)) and not isinstance(live_price, bool)
        and isfinite(float(live_price)) and float(live_price) > 0
    )
    return bool(technical and valid_price)

def _final_signal_geometry(
    plan: dict[str, Any], live_price: float | None, direction: str
) -> dict[str, Any]:
    """Calculate optional structural SL/TP diagnostics without adding signal veto conditions."""
    if (not isinstance(live_price, (int, float)) or isinstance(live_price, bool)
            or not isfinite(float(live_price)) or live_price <= 0):
        return {"valid": False, "reason": "قیمت زنده معتبر برای ورود نهایی در دسترس نیست."}
    side = "long" if direction == "bullish" else "short" if direction == "bearish" else None
    if side is None:
        return {"valid": False, "reason": "جهت سیگنال نهایی معتبر نیست."}

    entry = float(live_price)
    raw_stop = plan.get("stop_loss")
    stop = None
    if (isinstance(raw_stop, (int, float)) and not isinstance(raw_stop, bool)
            and isfinite(float(raw_stop)) and raw_stop > 0):
        candidate_stop = float(raw_stop)
        if candidate_stop < entry if side == "long" else candidate_stop > entry:
            stop = candidate_stop
    # Re-anchor the protective stop to the original 15M swing structure when
    # the provisional stop has been crossed by price before final confirmation.
    if stop is None:
        swing_key = "swing_low_15m" if side == "long" else "swing_high_15m"
        swing = plan.get(swing_key)
        buffer = plan.get("stop_atr_buffer_15m")
        if (isinstance(swing, (int, float)) and not isinstance(swing, bool)
                and isfinite(float(swing)) and float(swing) > 0
                and isinstance(buffer, (int, float)) and not isinstance(buffer, bool)
                and isfinite(float(buffer)) and float(buffer) >= 0):
            candidate_stop = float(swing) - float(buffer) if side == "long" else float(swing) + float(buffer)
            if candidate_stop > 0 and (candidate_stop < entry if side == "long" else candidate_stop > entry):
                stop = candidate_stop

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

    targets = event.get("targets") or {}
    target_text = " | ".join(
        f"TP{i}: {fmt_number(targets.get(key))}"
        for i, key in enumerate(("tp1", "tp2", "tp3", "tp4"), 1)
        if isinstance(targets.get(key), (int, float))
    )
    display_item = {
        "symbol": event.get("symbol"), "direction": event.get("direction"),
        "technical_rating": event.get("technical_rating"),
        "daily_mover_top10_aligned": event.get("daily_mover_top10_aligned", False),
        "daily_adx_er_top10": event.get("daily_adx_er_top10", False),
        "hourly_fatigue_guard": event.get("hourly_fatigue_guard") or {},
        "hourly": event.get("hourly") or {},
        "daily_return_24h_pct": event.get("daily_return_24h_pct"),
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
        "🚨 NEXUS FUTURES | سیگنال خودکار نهایی موتور سوم",

        format_asset_summary(display_item),
        f"وضعیت سیگنال: نهایی | جهت: {side}",
        f"زمان تأیید نهایی (تهران): {event.get('signal_at_tehran') or tehran_signal_time}",
        f"مدت سپری‌شده از تأیید نهایی تا ارسال: {signal_age_text}",
        f"قیمت زنده هنگام تأیید: {fmt_number(event.get('live_price'))}",
        f"قیمت ورود: {fmt_number(event.get('entry_price'))}",
        (f"محدوده ورود: {fmt_number((event.get('entry_zone') or {}).get('low'))} تا {fmt_number((event.get('entry_zone') or {}).get('high'))}"
         if event.get("entry_zone") else "نوع ورود: قیمت بازار در لحظه تکمیل تمام شروط"),
        f"برنامه ورود اولیه: {event.get('planned_entry', 'ناموجود')} | محدوده مرجع اولیه: {planned_zone_text} (صرفاً مرجع؛ نه سفارش Limit)",

        f"کف/سقف محاسبه‌شده 5M: کف {fmt_number(event.get('swing_low_5m'), fallback='ناموجود')} | سقف {fmt_number(event.get('swing_high_5m'), fallback='ناموجود')}",
        f"کف/سقف ساختاری 1H: کف {fmt_number(event.get('hourly_structural_floor_1h'))} | سقف {fmt_number(event.get('hourly_structural_ceiling_1h'))}",
        f"قیمت ورود نهایی: {fmt_number(event.get('entry_price'))} | مبنای ورود: قیمت بازار هنگام تکمیل شروط",
        (f"حد ضرر پشت ساختار 15M: {fmt_number(event.get('stop_loss'))} | کف/سقف مبنا: {fmt_number(event.get('stop_structure_level_15m'))}"
         if event.get("stop_structure_timeframe") == "15m"
         else f"حد ضرر ساختاری 1H: {fmt_number(event.get('stop_loss'))} | سطح مبنا: {fmt_number(event.get('stop_structure_level_1h'))}"),
        f"اهداف ساختاری 1H: {target_text}",
        f"ریسک قیمتی تا حد ضرر: {fmt_number(event.get('risk_pct_price'), '.2f')}%",
        f"نسبت سود به ریسک هدف‌ها: {risk_reward_text or 'ناموجود'} | نزدیک‌ترین هدف: {nearest_rr if nearest_rr is not None else 'ناموجود'}R",
        f"اهرم محاسباتی: {fmt_number(event.get('recommended_leverage'), '.1f', 'ناموجود')}x | زیان مارجین برآوردی تا SL: {fmt_number(event.get('margin_loss_pct_at_recommended_leverage'), '.1f')}%",
        f"تغییر رنگ MACD 15M: {((event.get('15m_trigger') or {}).get('color_transition') or 'نامشخص')}",
        f"تغییر رنگ MACD 5M: {((event.get('5m_alignment') or {}).get('color_transition') or 'نامشخص')}",
        f"تغییر رنگ MACD 1M: {((event.get('1m_macd_alignment') or {}).get('color_transition') or 'نامشخص')}",
        f"وضعیت تأیید ستاپ موتور سوم: {'تکمیل شده' if event.get('entry_setup_confirmed', True) else 'در انتظار تکمیل'}",
        f"مجوز نهایی BTC بر اساس جهت یک‌ساعته: {'تأیید شد' if event.get('btc_final_check', {}).get('allowed') else 'تأیید نشد'} | جهت BTC: {event.get('btc_final_check', {}).get('btc_1h_direction', 'نامشخص')} | مرحله: {event.get('btc_final_check', {}).get('btc_1h_stage', 'نامشخص')}",
    ]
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
    """Deliver BTC, XAUT and the signalled asset; retry only missing photos."""
    token = os.environ.get("TELEGRAM_BOT_TOKEN", "")
    chat_id = os.environ.get("TELEGRAM_CHAT_ID", "")
    if not token or not chat_id:
        # The text sender already gates delivery on credentials; keep this helper
        # a no-op success in credential-free unit/test contexts.
        return True
    from .telegram_charts import fetch_asset_charts
    candidate = event.get("candidate") if isinstance(event.get("candidate"), dict) else {}
    asset = event.get("asset") if isinstance(event.get("asset"), dict) else {}
    signal_symbol = str(
        event.get("symbol") or event.get("asset_symbol")
        or candidate.get("symbol") or asset.get("symbol") or ""
    ).strip().upper()
    if not signal_symbol:
        print("signal delivery: signal symbol is missing; chart delivery remains pending.", flush=True)
        return False
    symbols = list(dict.fromkeys(
        [item for item in (BTC_SYMBOL, "PF_XAUTUSD") if item != signal_symbol] + [signal_symbol]
    ))
    delivered = set(str(item).upper() for item in (event.get("chart_delivered_symbols") or []))
    remaining = [symbol for symbol in symbols if symbol not in delivered]
    if not remaining:
        return signal_symbol in delivered
    images, failures = fetch_asset_charts(remaining)
    available = [symbol for symbol in remaining if images.get(symbol)]
    upload_failures: dict[str, str] = {}
    for index, symbol in enumerate(available):
        payload = images[symbol]
        data = {"chat_id": chat_id, "caption": f"NEXUS FUTURES | سیگنال {signal_symbol} | {symbol}"}
        # The keyboard stays on the last report part; if any upload fails, the
        # final warning message below carries it instead.
        if not failures and not upload_failures and index == len(available) - 1:
            data["reply_markup"] = json.dumps(_telegram_inline_keyboard(), ensure_ascii=False)
        try:
            response = requests.post(
                f"{API}/bot{token}/sendPhoto",
                data=data,
                files={"photo": (f"{symbol}.png", BytesIO(payload), "image/png")},
                timeout=90,
            )
            response.raise_for_status()
            result = response.json()
            if not result.get("ok"):
                raise RuntimeError(f"Telegram sendPhoto failed for {symbol}: {result}")
            archive_telegram_delivery(
                kind="photo", caption=str(data.get("caption") or ""),
                telegram_result=result.get("result") or {},
                image_bytes=payload, image_name=f"{symbol}.png",
                source="independent_runner",
            )
            delivered.add(symbol)
            event["chart_delivered_symbols"] = [item for item in symbols if item in delivered]
        except Exception as exc:
            upload_failures[symbol] = f"{type(exc).__name__}: {exc}"
    all_failures = {**failures, **upload_failures}
    signal_photo_delivered = signal_symbol in delivered
    if all_failures or not signal_photo_delivered:
        if not signal_photo_delivered and signal_symbol not in all_failures:
            all_failures[signal_symbol] = "تصویر ارز سیگنال دریافت یا ارسال نشد"
        failed_text = " | ".join(f"{symbol}: {reason}" for symbol, reason in all_failures.items())
        print("signal chart delivery remains pending: " + failed_text, flush=True)
        return False
    if not available and remaining:
        print("signal chart delivery remains pending; chart generation will be retried.", flush=True)
        return False
    return True

def _signal_archive_record(event: dict[str, Any]) -> dict[str, Any]:
    """Create the permanent archive row; follow-up prices are filled asynchronously."""
    return {
        "symbol": str(event.get("symbol") or event.get("asset_symbol") or "").upper(),
        "direction": str(event.get("direction") or "").lower(),
        "signal_at": event.get("signal_at"),
        "signal_price": event.get("live_price", event.get("signal_price")),
                "price_after_1h": None, "price_after_1h_at": None, "price_after_1h_status": "pending",
        "price_after_6h": None, "price_after_6h_at": None, "price_after_6h_status": "pending",
        "price_after_12h": None, "price_after_12h_at": None, "price_after_12h_status": "pending",
        "price_after_24h": None, "price_after_24h_at": None, "price_after_24h_status": "pending",
    }


def _update_signal_archive_price_checkpoints(
    archive_events: list[dict[str, Any]], client: KrakenPublicClient,
    token: str, repository: str, cleared_at: str | None = None,
) -> bool:
    """Capture the first closed 1m candle at/after each target, retrying each cycle for up to 10m.

    The cycle runs the lookup as soon as the target time has passed. If the target
    candle is not yet available (or the API temporarily fails), the checkpoint
    stays pending for the next Engine 3 cycle, but never beyond 10 minutes.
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
            ENGINE3_ARCHIVE_PATH,
            {"schema_version": "nexus.engine3.signals.v2", "events": archive_events,
             **({"cleared_at": cleared_at} if cleared_at else {})},
            token, repository, "Update NEXUS archived signal performance checkpoints", compress=True,
        )
    return changed
def _deliver_pending_signal_events(
    events: list[dict[str, Any]], token: str, repository: str,
    cleared_at: str | None = None,
) -> int:
    """Deliver signal text once, then retry its three required chart images independently."""
    delivered_count = 0
    changed = False
    for event in events:
        delivery_status = event.get("delivery_status")
        if delivery_status == "pending":
            try:
                if not send_telegram(_signal_message(event), include_menu=False):
                    continue
                event["delivery_status"] = "charts_pending"
                event["text_delivered_at"] = utc_now().isoformat()
                changed = True
                delivery_status = "charts_pending"
            except Exception as exc:
                print(
                    f"engine3: signal text delivery remains pending: {type(exc).__name__}: {exc}",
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
                    f"engine3: signal charts remain pending: {type(exc).__name__}: {exc}",
                    flush=True,
                )
    if changed:
        events[:] = [event for event in events if event.get("delivery_status") != "delivered"]
        save_json(
            ENGINE3_PENDING_DELIVERY_PATH,
            {"schema_version": "nexus.engine3.pending-deliveries.v1", "events": events},
            token, repository, "Update pending NEXUS signal delivery queue", compress=True,
        )
    return delivered_count


def _btc_final_signal_gate(client: KrakenPublicClient, direction: str) -> dict[str, Any]:
    """Recheck BTC's latest closed 1H regime immediately before a final signal."""
    checked_at = utc_now().isoformat()
    try:
        now_ms = int(utc_now().timestamp() * 1000)
        raw_1h = client.get_candles(BTC_SYMBOL, "1h", lookback_hours=240)
        raw_4h = client.get_candles(BTC_SYMBOL, "4h", lookback_hours=960)
        closed_1h = _closed_candles(raw_1h, 3600, now_ms)
        closed_4h = _closed_candles(raw_4h, 4 * 3600, now_ms)
        if len(closed_1h) < 80:
            return {"allowed": False, "reason": "btc_1h_candles_unavailable", "checked_at": checked_at}
        if now_ms - int(closed_1h[-1].get("time") or 0) > 2 * 3600 * 1000:
            return {"allowed": False, "reason": "btc_1h_data_stale", "checked_at": checked_at}
        from .btc_regime import analyze_btc_market_regime
        from .fatigue_guard import evaluate_hourly_fatigue
        fatigue = evaluate_hourly_fatigue(closed_1h, direction)
        regime = analyze_btc_market_regime(
            closed_1h, closed_4h, previous_accepted_direction=direction
        )
        hourly = (regime.get("timeframes") or {}).get("1h") or {}
        btc_direction = hourly.get("direction", "unknown")
        stage = hourly.get("stage", "unknown")
        # As before, the final gate checks direction only; lifecycle stage is
        # informational here because the candidate has already passed admission.
        direction_confirmed = (
            regime.get("status") == "ok" and hourly.get("status") == "ok"
            and btc_direction == direction
        )
        fatigue_ok = fatigue.get("status") != "unknown" and not fatigue.get("blocked")
        allowed = direction_confirmed and fatigue_ok
        reason = (
            "btc_1h_directional_fatigue_data_unavailable" if fatigue.get("status") == "unknown"
            else "btc_1h_directional_fatigue_blocked" if fatigue.get("blocked")
            else "btc_1h_direction_confirmed" if direction_confirmed
            else "btc_1h_direction_changed_or_unconfirmed"
        )
        return {"allowed": allowed, "reason": reason, "btc_1h_direction": btc_direction,
                "btc_1h_stage": stage, "hourly_fatigue_guard": fatigue,
                "checked_at": checked_at}
    except Exception as exc:
        return {"allowed": False, "reason": f"btc_final_check_failed:{type(exc).__name__}", "checked_at": checked_at}


def run_engine3_cycle(token: str, repository: str) -> None:
    document, _ = load_json(ENGINE2_PATH, token, repository, default={})
    document = document if isinstance(document, dict) else {}
    # Engine 2 publishes one canonical twenty-candidate handoff for both
    # the Telegram list button and this setup planner.
    candidates = list(document.get("selected_top_20") or [])
    archive, _ = load_json(ENGINE3_ARCHIVE_PATH, token, repository, default={"events": []})
    archive = archive if isinstance(archive, dict) else {"events": []}
    archive_cleared_at = archive.get("cleared_at")
    archive_events = list(archive.get("events") or [])
    pending_doc, _ = load_json(ENGINE3_PENDING_DELIVERY_PATH, token, repository, default={"events": []})
    pending_doc = pending_doc if isinstance(pending_doc, dict) else {"events": []}
    events = list(pending_doc.get("events") or [])
    pending_ids = {str(item.get("signal_id") or "") for item in events}
    for legacy_event in archive_events:
        if legacy_event.get("delivery_status") in ("pending", "charts_pending"):
            legacy_id = str(legacy_event.get("signal_id") or "")
            if legacy_id not in pending_ids:
                events.append(dict(legacy_event))
                pending_ids.add(legacy_id)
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
    if len(archive_events) != len(archive.get("events") or []):
        save_json(ENGINE3_ARCHIVE_PATH,
                  {"schema_version": "nexus.engine3.signals.v2", "events": archive_events,
                   **({"cleared_at": archive_cleared_at} if archive_cleared_at else {})},
                  token, repository, "Reconcile NEXUS final-signal archive", compress=True)
    _update_signal_archive_price_checkpoints(
        archive_events, KrakenPublicClient(), token, repository, archive_cleared_at
    )
    _deliver_pending_signal_events(events, token, repository)
    btc_gate = document.get("btc_gate") or {}
    if not engine2_handoff_is_fresh(document):
        paused_status = {
            "schema_version": "nexus.engine3.status.v1",
            "checked_at": utc_now().isoformat(),
            "report_freshness": {
                "status": "source_stale", "max_age_seconds": 300,
                "checked_at": utc_now().isoformat(),
                "expected_candidate_count": len(candidates),
                "published_plan_count": 0, "complete": False,
            },
            "candidate_count": 0,
            "paused_candidate_count": len(candidates),
            "signal_count": 0,
            "pending_delivery_count": sum(
                1 for event in events if event.get("delivery_status") in ("pending", "charts_pending")
            ),
            "plans": [],
            "btc_gate": btc_gate,
            "market_context": document.get("market_context") or {},
            "source_engine2_generated_at": document.get("generated_at"),
            "source_engine1_generated_at": document.get("source_engine1_generated_at"),
            "reason": "engine2_handoff_stale",
        }
        _save_engine3_status_if_due(
            paused_status, token, repository,
            "Pause NEXUS Engine 3 when the Engine 2 handoff is stale",
        )
        print(json.dumps({
            "engine": "engine3", "status": "paused",
            "reason": "engine2_handoff_stale",
            "paused_candidates": len(candidates),
        }, ensure_ascii=False), flush=True)
        return
    handoff_btc_direction = str(document.get("btc_hourly_direction") or
                                (document.get("btc_gate") or {}).get("direction") or "").lower()
    handoff_candidate_count = len(candidates)
    signalled_ids = {str(x.get("candidate_id")) for x in [*archive_events, *events] if x.get("candidate_id")}
    state, _ = load_json(ENGINE3_STATE_PATH, token, repository, default={})
    state = state if isinstance(state, dict) else {}
    previous_state_document = json.loads(json.dumps(state))
    resolved = state.get("resolved_candidates") or {}
    if isinstance(resolved, list):
        resolved = {str(x): {"reason": "legacy_resolved"} for x in resolved}
    resolved = dict(resolved)
    signalled_ids.update(str(cid) for cid, item in resolved.items()
                         if isinstance(item, dict) and item.get("reason") in ("signal_issued", "signal_already_archived"))
    previous_candidate_windows = dict(state.get("candidate_windows") or {})
    candidate_windows = {}
    now = utc_now()
    now_ts = now.timestamp()
    # Engine 3 is strictly scoped to the current Engine 2 handoff.
    # Removed assets are pruned immediately; still-listed candidates retain
    # only their one-hour 15M confirmation state.
    merged_candidates = []
    for incoming in candidates:
        candidate = dict(incoming)
        cid = str(candidate.get("candidate_id") or "")
        symbol = str(candidate.get("symbol") or "").strip().upper()
        direction = str(candidate.get("direction") or "").strip().lower()
        if not cid or not symbol or direction not in ("bullish", "bearish"):
            continue
        candidate.pop("expires_at", None)
        if cid in resolved:
            # Resolved IDs remain visible in the report/archive, but their
            # trigger baskets are no longer active and must not be recreated.
            merged_candidates.append(candidate)
            continue
        previous_window = previous_candidate_windows.get(cid) or {}
        previous_symbol = str(previous_window.get("symbol") or "").strip().upper()
        previous_direction = str(previous_window.get("direction") or "").strip().lower()
        # Older persisted windows may not carry identity fields; adopt them
        # rather than discarding their still-live one-hour trigger basket.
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
    # A non-neutral, confirmed BTC 1H direction is the sole market-level
    # prerequisite for list planning and final signal direction.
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
            "candidate_windows": candidate_windows,
        }
        _save_engine3_state_if_changed(
            empty_state, previous_state_document, token, repository,
            "Persist empty NEXUS Engine 3 watchlist",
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
            "reason": ("no_active_engine2_candidates" if not candidates else "btc_1h_direction_neutral_or_unconfirmed"),
        }
        _save_engine3_status_if_due(
            empty_status, token, repository,
            "Publish empty NEXUS Engine 3 candidate status",
        )
        return

    planner = EntryTradePlanner()
    ranked = {"selected_top_20": candidates, "generated_at": document.get("generated_at")}
    result = planner.run(ranked)
    # Ordered MACD filter chain: 15M -> 5M -> 1M. Each pass is latched.
    # The 90-minute deadline begins when the 15M filter first passes.
    for candidate, plan in zip(candidates, result.get("plans") or []):
        cid = str(candidate.get("candidate_id") or "")
        if not cid:
            continue
        window = candidate_windows.get(cid) or {}
        if plan.get("status") == "invalidated":
            continue
        trigger15 = plan.get("15m_trigger") or {}
        trigger5 = plan.get("5m_alignment") or {}
        trigger1 = plan.get("1m_macd_alignment") or {}
        window.pop("pending_15m_trigger", None)  # discard legacy pre-MACD trigger latch
        sequence = dict(window.get("macd_sequence") or {})
        stage = str(sequence.get("stage") or "waiting_15m")
        now = utc_now()
        started_at = parse_time(sequence.get("started_at"))
        if stage in ("waiting_5m", "waiting_1m") and started_at is not None:
            elapsed = (now - started_at).total_seconds()
            if elapsed >= 5400:
                sequence.update({"stage": "expired", "expired_at": now.isoformat(),
                                 "elapsed_seconds": int(elapsed),
                                 "reason": "90_minute_sequence_deadline_exceeded"})
                window["macd_sequence"] = sequence
                plan["macd_sequence"] = sequence
                plan.update({"status": "invalidated", "signal_gate_status": "macd_sequence_expired",
                             "plan_status": "macd_sequence_expired", "entry_setup_confirmed": False,
                             "reason": "مهلت ۹۰ دقیقه‌ای از عبور فیلتر ۱۵ دقیقه گذشت و زنجیره MACD تا فیلتر یک‌دقیقه کامل نشد؛ نامزد و سیگنال باطل شد."})
                candidate_windows.pop(cid, None)
                resolved[cid] = {
                    "symbol": str(candidate.get("symbol") or ""),
                    "direction": str(candidate.get("direction") or ""),
                    "reason": "macd_sequence_expired",
                    "resolved_at": now.isoformat(),
                    "macd_sequence": dict(sequence),
                }
                continue

        event15_ms = _trigger_event_time_ms(trigger15)
        event5_ms = _trigger_event_time_ms(trigger5)
        event1_ms = _trigger_event_time_ms(trigger1)
        if stage == "waiting_15m" and trigger15.get("confirmed") and event15_ms is not None:
            sequence = {
                "stage": "waiting_5m", "started_at": now.isoformat(),
                "started_at_ms": int(now.timestamp() * 1000),
                "15m_passed_at": now.isoformat(), "15m_event_candle_time_ms": event15_ms,
                "deadline_at": (now + __import__("datetime").timedelta(minutes=90)).isoformat(),
                "deadline_seconds": 5400, "policy": "latched_15m_then_5m_then_1m_no_backtracking",
            }
            stage = "waiting_5m"
        if stage == "waiting_5m" and trigger5.get("confirmed") and event5_ms is not None:
            first_ms = sequence.get("15m_event_candle_time_ms")
            if isinstance(first_ms, (int, float)) and event5_ms > int(first_ms):
                sequence.update({"stage": "waiting_1m", "5m_passed_at": now.isoformat(),
                                 "5m_event_candle_time_ms": event5_ms})
                stage = "waiting_1m"
        if stage == "waiting_1m" and trigger1.get("confirmed") and event1_ms is not None:
            second_ms = sequence.get("5m_event_candle_time_ms")
            if isinstance(second_ms, (int, float)) and event1_ms > int(second_ms):
                sequence.update({"stage": "complete", "1m_passed_at": now.isoformat(),
                                 "1m_event_candle_time_ms": event1_ms, "completed_at": now.isoformat()})
                stage = "complete"

        trigger15["confirmed"] = stage in ("waiting_5m", "waiting_1m", "complete")
        trigger5["confirmed"] = stage in ("waiting_1m", "complete")
        trigger1["confirmed"] = stage == "complete"
        plan["15m_trigger"], plan["5m_alignment"] = trigger15, trigger5
        plan["1m_macd_alignment"] = trigger1
        plan["1m_trend_alignment"] = trigger1
        plan["macd_sequence"] = sequence
        plan["macd_sequence_stage"] = stage
        plan["macd_sequence_deadline_at"] = sequence.get("deadline_at")
        sequence_started = parse_time(sequence.get("started_at"))
        plan["macd_sequence_remaining_seconds"] = (
            max(0, int(5400 - (now - sequence_started).total_seconds()))
            if sequence_started is not None and stage != "complete"
            else 0 if stage == "complete" else None
        )
        plan["trigger_window_policy"] = {
            "15m_filter": "BUY: MACD histogram below zero, light red to dark red; SELL: above zero, light green to dark green",
            "5m_filter": "same direction-specific transition in last five closed candles, only after 15m pass",
            "1m_filter": "same direction-specific transition in last five closed candles, only after 5m pass",
            "sequence": ["15m", "5m", "1m"], "no_backtracking": True,
            "deadline_seconds_from_15m_pass": 5400,
        }
        plan["entry_setup_confirmed"] = stage == "complete"
        if plan.get("asset_1h_trend_aligned") is False:
            plan.update({"status": "waiting_confirmation", "signal_gate_status": "waiting_for_asset_1h_trend_alignment",
                         "reason": "روند زنده یک‌ساعته ارز با جهت نامزد هم‌جهت نیست؛ تا تأیید هم‌جهتی، صدور سیگنال متوقف است."})
        elif plan.get("asset_4h_trend_aligned") is False:
            plan.update({"status": "waiting_confirmation", "signal_gate_status": "waiting_for_asset_4h_trend_alignment",
                         "reason": "روند چهارساعته ارز با جهت نامزد هم‌جهت نیست؛ تأیید ورود متوقف است."})
        elif stage == "waiting_15m":
            plan.update({"status": "waiting_confirmation", "signal_gate_status": "waiting_for_15m_macd_color_transition",
                         "reason": "در انتظار تغییر رنگ میله‌های MACD در ۱۵ دقیقه با شرط خط صفر و ترتیب رنگ مخصوص جهت سیگنال."})
        elif stage == "waiting_5m":
            plan.update({"status": "waiting_confirmation", "signal_gate_status": "waiting_for_5m_macd_color_transition",
                         "reason": "فیلتر ۱۵ دقیقه پاس و قفل شده است؛ فقط تغییر رنگ MACD در پنج کندل بسته‌شده اخیر ۵ دقیقه بررسی می‌شود."})
        elif stage == "waiting_1m":
            plan.update({"status": "waiting_confirmation", "signal_gate_status": "waiting_for_1m_macd_color_transition",
                         "reason": "فیلترهای ۱۵ و ۵ دقیقه پاس و قفل شده‌اند؛ فقط تغییر رنگ MACD در پنج کندل بسته‌شده اخیر یک‌دقیقه بررسی می‌شود."})
        elif stage == "complete":
            plan.update({"status": "waiting_confirmation", "signal_gate_status": "waiting_for_final_btc_gate",
                         "plan_status": "ordered_macd_sequence_complete_waiting_btc",
                         "entry_setup_confirmed": True,
                         "reason": "زنجیره ترتیبی MACD در ۱۵، ۵ و ۱ دقیقه کامل شده است؛ کنترل نهایی جهت یک‌ساعته BTC باقی است."})
        window["macd_sequence"] = sequence

    current_state_document = {
        "schema_version": "nexus.engine3.state.v1", "updated_at": utc_now().isoformat(),
        "resolved_candidates": resolved, "candidate_windows": candidate_windows,
    }
    _save_engine3_state_if_changed(
        current_state_document, previous_state_document, token, repository,
        "Persist ordered NEXUS Engine 3 MACD sequence state",
    )
    symbols = [str(x.get("symbol")) for x in candidates if x.get("symbol")]
    prices = _load_ticker_prices(planner.client, symbols + [BTC_SYMBOL, "PF_XAUTUSD"])
    new_events = []
    for candidate, plan in zip(candidates, result.get("plans") or []):
        symbol = str(plan.get("symbol") or "")
        candidate_id = str(candidate.get("candidate_id") or "")
        if not candidate_id:
            continue
        if candidate_id in resolved:
            # Keep resolved candidates in the manual twenty-plan report, but
            # never reopen their automatic signal lifecycle.
            continue
        candidate_window = candidate_windows.get(candidate_id) or {}
        if plan.get("direction") != candidate.get("direction"):
            continue
        fatigue_guard = plan.get("hourly_fatigue_guard") or candidate.get("hourly_fatigue_guard") or {}
        if fatigue_guard.get("blocked") is True:
            plan.update({
                "status": "blocked_fatigue",
                "signal_gate_status": "hourly_fatigue_guard_blocked",
                "plan_status": "hourly_fatigue_or_reversal_detected",
                "reason": "محافظ خستگی/برگشت یک‌ساعته در آخرین بررسی موتور سوم فعال است؛ صدور سیگنال ممنوع شد.",
            })
            continue
        if plan.get("status") == "invalidated":
            resolved[candidate_id] = {
                "symbol": symbol, "direction": candidate.get("direction"),
                "reason": "engine3_invalidated", "resolved_at": utc_now().isoformat(),
            }
            candidate_windows.pop(candidate_id, None)
            continue
        if candidate_id in resolved or candidate_id in signalled_ids:
            resolved[candidate_id] = {
                "symbol": symbol, "direction": candidate.get("direction"),
                "reason": "signal_already_archived", "resolved_at": utc_now().isoformat(),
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
        if swing_box_status is False:
            position_state = plan["level_position"].get("state")
            reason = ("قیمت بیش از حد از سطح فاصله گرفته است؛ ورود دیرهنگام حذف شد."
                      if position_state == "overextended" else
                      "حرکت وارد اصلاح خلاف جهت شده یا خروج هم‌جهت معتبر نیست؛ نامزد حذف شد.")
            plan.update({
                "status": "invalidated", "signal_gate_status": "level_departure_invalid",
                "plan_status": "level_departure_invalid",
                "reason": reason,
            })
            window = candidate_windows.get(candidate_id) or {}
            window.pop("pending_15m_trigger", None)
            window.pop("15m_trigger_latched", None)
            candidate_windows.pop(candidate_id, None)
            resolved[candidate_id] = {
                "symbol": symbol, "direction": direction,
                "reason": "level_departure_invalid", "resolved_at": utc_now().isoformat(),
                "live_price": live_price, "swing_setup": dict(candidate.get("swing_setup") or {}),
            }
            continue
        if plan.get("asset_1h_trend_aligned") is False:
            plan.update({
                "status": "waiting_confirmation",
                "signal_gate_status": "waiting_for_asset_1h_trend_alignment",
                "reason": "روند زنده یک‌ساعته ارز با جهت نامزد هم‌جهت نیست؛ صدور سیگنال مجاز نیست.",
            })
            continue
        if plan.get("asset_4h_trend_aligned") is False:
            plan.update({
                "status": "waiting_confirmation",
                "signal_gate_status": "waiting_for_asset_4h_trend_alignment",
                "reason": "روند چهارساعته ارز با جهت نامزد هم‌جهت نیست؛ صدور سیگنال مجاز نیست.",
            })
            continue
        # The ordered MACD sequence is already latched above; no legacy
        # rolling-window, follow-through, volume, SMC or EMA trigger may veto it.
        entry_confirmed_live = live_entry_confirmed(plan, live_price)
        plan["live_entry_confirmed"] = entry_confirmed_live
        plan["live_price_inside_entry_zone"] = bool(
            live_price is not None and
            isinstance((plan.get("entry_zone") or {}).get("low"), (int, float)) and
            isinstance((plan.get("entry_zone") or {}).get("high"), (int, float)) and
            (plan.get("entry_zone") or {})["low"] <= live_price <= (plan.get("entry_zone") or {})["high"]
        )
        if not entry_confirmed_live:
            stage = str(plan.get("macd_sequence_stage") or "waiting_15m")
            if stage == "waiting_15m":
                plan["signal_gate_status"] = "waiting_for_15m_macd_color_transition"
                plan["reason"] = "در انتظار تغییر رنگ MACD در ۱۵ دقیقه طبق شرط خط صفر."
            elif stage == "waiting_5m":
                plan["signal_gate_status"] = "waiting_for_5m_macd_color_transition"
                plan["reason"] = "فیلتر ۱۵ دقیقه قفل شده؛ در انتظار تغییر رنگ MACD در پنج کندل بسته‌شده اخیر ۵ دقیقه."
            elif stage == "waiting_1m":
                plan["signal_gate_status"] = "waiting_for_1m_macd_color_transition"
                plan["reason"] = "فیلترهای ۱۵ و ۵ دقیقه قفل شده‌اند؛ در انتظار تغییر رنگ MACD در پنج کندل بسته‌شده اخیر یک‌دقیقه."
            else:
                plan["signal_gate_status"] = "waiting_for_live_price"
                plan["reason"] = "زنجیره سه‌مرحله‌ای MACD کامل شده؛ در انتظار قیمت زنده معتبر."
            continue
        # Enforce the one-hour same-symbol + same-direction cooldown against
        # the permanent archive, independent of candidate ID or source row.
        if _signal_cooldown_active(archive_events, symbol, direction):
            plan["status"] = "waiting_confirmation"
            plan["signal_gate_status"] = "one_hour_duplicate_signal_cooldown"
            plan["plan_status"] = "one_hour_duplicate_signal_cooldown"
            plan["reason"] = (
                "برای همین ارز و همین جهت در یک ساعت گذشته سیگنال نهایی ثبت شده؛ "
                "تا پایان مهلت یک‌ساعته از صدور تکراری جلوگیری شد."
            )
            continue
        # The three technical confirmations are complete. BTC 1H direction
        # is the sole final gate. A mismatch waits within the one-hour basket.
        if direction != handoff_btc_direction:
            plan["status"] = "waiting_confirmation"
            plan["signal_gate_status"] = "btc_1h_direction_mismatch"
            plan["plan_status"] = "waiting_for_btc_1h_direction_alignment"
            plan["entry_setup_confirmed"] = False
            plan["reason"] = "جهت نامزد با روند معتبر یک‌ساعته BTC هم‌جهت نیست؛ صدور سیگنال متوقف شد."
            continue
        btc_check = _btc_final_signal_gate(planner.client, direction)
        plan["btc_final_check"] = btc_check
        if not btc_check.get("allowed"):
            plan["status"] = "waiting_confirmation"
            plan["signal_gate_status"] = "waiting_for_btc_1h_direction"
            plan["plan_status"] = "technical_conditions_confirmed_waiting_btc_1h_alignment"
            plan["entry_setup_confirmed"] = True
            plan["reason"] = (
                "سه تأیید تکنیکال کامل است؛ منتظر هم‌جهتی روند یک‌ساعته BTC هستیم: "
                + str(btc_check.get("reason") or "داده روزانه تأیید نشد")
            )
            continue
        # Entry geometry is diagnostic only: a formed setup with all technical
        # confirmations and both asset/BTC fatigue plus direction gates passed must issue a signal even
        # when a protective stop or structural target cannot be calculated.
        geometry = _final_signal_geometry(plan, live_price, direction)
        plan["live_entry_geometry"] = geometry
        plan.update({
            "live_entry_risk_reward": geometry.get("risk_reward") or {},
            "nearest_target_reward_risk": geometry.get("nearest_target_reward_risk"),
            "risk_pct_price": geometry.get("risk_pct_price"),
            "margin_loss_pct_at_recommended_leverage": geometry.get("margin_loss_pct_at_recommended_leverage"),
        })
        # Publish only levels that remain valid relative to the live entry.
        # Missing SL/TP is diagnostic and must not veto an otherwise valid signal.
        plan["entry"] = live_price
        plan["live_entry_price"] = live_price
        plan["stop_loss"] = geometry.get("stop_loss")
        plan["targets"] = geometry.get("targets") or {}
        if not geometry.get("valid"):
            plan["entry_geometry_note"] = geometry.get("reason") or "سطوح ساختاری معتبر نسبت به قیمت لحظه صدور کامل نبودند."
        plan["status"] = "setup_ready"
        plan["signal_gate_status"] = "three_technical_confirmations_and_btc_1h_alignment"
        plan["plan_status"] = "three_technical_confirmations_and_btc_1h_alignment"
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
            "daily_mover_top10_aligned": candidate.get("daily_mover_top10_aligned", False),
            "daily_adx_er_top10": candidate.get("daily_adx_er_top10", False),
            "priority_bonus": candidate.get("priority_bonus", 0),
            "technical_rating": candidate.get("technical_rating") or {},
            "hourly": candidate.get("hourly") or {},
            "daily_return_24h_pct": candidate.get("daily_return_24h_pct"),
            "hourly_fatigue_guard": plan.get("hourly_fatigue_guard") or candidate.get("hourly_fatigue_guard") or {},
            "signal_at": signal_issued_at.isoformat(),
            "signal_at_tehran": signal_issued_at.astimezone(ZoneInfo("Asia/Tehran")).strftime("%Y-%m-%d %H:%M:%S"),
            "btc_direction_current": handoff_btc_direction,
            "live_price": live_price,
            "entry_price": geometry.get("entry_price") or live_price,
            "entry_zone": plan.get("entry_zone"),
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
            "trigger": plan.get("trigger"),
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
            "btc_final_check": btc_check,
            "btc_market": _market_snapshot(document.get("market_context") or {}, BTC_SYMBOL, prices),
            "gold_market": _market_snapshot(document.get("market_context") or {}, "PF_XAUTUSD", prices),
            "asset_market": _candidate_market_snapshot(candidate, live_price),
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
        new_events.append(event)
        signalled_ids.add(candidate_id)
        resolved[candidate_id] = {
            "symbol": symbol, "direction": candidate.get("direction"),
            "reason": "signal_issued", "resolved_at": event["signal_at"],
        }
        candidate_windows.pop(candidate_id, None)

    if new_events:
        events.extend(new_events)
        save_json(ENGINE3_PENDING_DELIVERY_PATH,
                  {"schema_version": "nexus.engine3.pending-deliveries.v1", "events": events},
                  token, repository, "Queue new NEXUS final-signal deliveries", compress=True)
        latest_archive, _ = load_json(ENGINE3_ARCHIVE_PATH, token, repository, default={"events": []})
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
        save_json(ENGINE3_ARCHIVE_PATH,
                  {"schema_version": "nexus.engine3.signals.v2", "events": latest_events,
                   **({"cleared_at": archive_cleared_at} if archive_cleared_at else {})},
                  token, repository, "Archive compact NEXUS final signals", compress=True)
        archive_events = latest_events
        _deliver_pending_signal_events(events, token, repository)

    # Resolve any candidate whose signal was already archived before this cycle.
    for candidate in candidates:
        cid = str(candidate.get("candidate_id") or "")
        if cid and cid in signalled_ids and cid not in resolved:
            resolved[cid] = {
                "symbol": candidate.get("symbol"), "direction": candidate.get("direction"),
                "reason": "signal_already_archived", "resolved_at": utc_now().isoformat(),
            }
            candidate_windows.pop(cid, None)

    state = {
        "schema_version": "nexus.engine3.state.v1",
        "updated_at": utc_now().isoformat(),
        "resolved_candidates": resolved,
        "candidate_windows": candidate_windows,
        "last_engine2_refill_request_at": state.get("last_engine2_refill_request_at"),
    }
    save_json(ENGINE3_STATE_PATH, state, token, repository,
              "Persist NEXUS Engine 3 candidate resolution state")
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
        if plan.get("signal_gate_status") == "one_hour_duplicate_signal_cooldown":
            signal_gate_status = "one_hour_duplicate_signal_cooldown"
            signal_gate_reason = plan.get("reason") or "برای همین ارز و جهت در یک ساعت اخیر سیگنال صادر شده است."
        elif live_price is None or live_price <= 0:
            signal_gate_status = "live_ticker_unavailable"
            signal_gate_reason = "قیمت زنده از Kraken دریافت نشده است."
        elif plan.get("entry_basis") == "live_market_price_when_all_conditions_confirmed" and plan.get("status") == "setup_ready":
            signal_gate_status = "live_market_entry_checking_btc"
            signal_gate_reason = "زنجیره تغییر رنگ MACD در ۱۵M، سپس ۵M و سپس ۱M کامل شده است؛ قیمت زنده برای ورود بررسی می‌شود."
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
            "waiting_for_1m_trend_alignment", "waiting_for_asset_1h_trend_alignment",
            "waiting_for_asset_4h_trend_alignment", "waiting_for_final_btc_gate",
            "waiting_for_btc_1h_direction",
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
        candidate_window = candidate_windows.get(str(candidate.get("candidate_id") or "")) or {}
        candidate_deadline = candidate.get("expires_at")
        published.update({
            "candidate_id": candidate.get("candidate_id"),
            "source_engine2_generated_at": document.get("generated_at"),
            "condition_status": {
                "checked_at": utc_now().isoformat(),
                "15m_trigger": bool((plan.get("15m_trigger") or {}).get("confirmed")),
                "5m_alignment": bool((plan.get("5m_alignment") or {}).get("confirmed")),
                "1m_macd_alignment": bool((plan.get("1m_macd_alignment") or {}).get("confirmed")),
                "btc_1h_gate_active": bool(btc_gate.get("active")),
                "btc_1h_gate_direction": btc_gate.get("direction"),
                "asset_1h_trend_aligned": plan.get("asset_1h_trend_aligned"),
                "asset_4h_trend_aligned": plan.get("asset_4h_trend_aligned"),
                "asset_4h_context_supports_direction": plan.get("four_hour_context_supports_direction"),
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
                "candidate_expires_at": datetime.fromtimestamp(float(candidate_deadline), timezone.utc).isoformat()
                    if isinstance(candidate_deadline, (int, float)) else None,
                "candidate_seconds_remaining": max(0, int(float(candidate_deadline) - utc_now().timestamp()))
                    if isinstance(candidate_deadline, (int, float)) else None,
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
                published["status"] = "signal_issued"
                published["signal_gate_status"] = "signal_issued"
                published["signal_gate_reason"] = "تمام شروط ورود و مجوز نهایی برقرار شد؛ سیگنال در آرشیو ثبت شده است."
                published["reason"] = "سیگنال نهایی صادر و در آرشیو دائمی ثبت شد."
                # A previously issued candidate is deliberately skipped by the
                # live evaluator. Rehydrate its final execution facts from the
                # immutable archive so the report does not show a fresh
                # provisional plan as if it were the issued signal.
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
                        "btc_1h_gate_active": bool(archived_btc_gate.get("active")),
                        "btc_1h_gate_direction": archived_btc_gate.get("direction"),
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
            elif resolution_reason in ("engine3_invalidated", "swing_box_exit", "level_departure_invalid"):
                published["status"] = "invalidated"
                if resolution_reason == "swing_box_exit":
                    published["signal_gate_status"] = "swing_box_exit"
                    published["signal_gate_reason"] = (
                        "قیمت زنده از باکس ثابت سویینگ ۱ساعته خارج شده؛ نامزد از پایش فعال موتور سوم حذف شد."
                    )
            else:
                published["status"] = "resolved"
            published["resolution_reason"] = resolution_reason
        published_plans.append(published)
    # Engine 3's planner may internally sort by setup readiness. The persisted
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
    signal_count = sum(1 for plan in published_plans if plan.get("status") == "signal_issued")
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
            "refresh_interval_seconds": INTERVALS.get("engine3", 60),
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
    _save_engine3_status_if_due(
        status, token, repository, "Publish NEXUS Engine 3 monitoring status",
    )
    print(json.dumps({
        "engine": "engine3", "status": "ok", "candidates": len(candidates),
        "signals_created": len(new_events),
        "signal_symbols": [x.get("symbol") for x in new_events],
        "invalidated": sum(1 for x in result.get("plans", []) if x.get("status") == "invalidated"),
    }, ensure_ascii=False), flush=True)


def run_once(engine: str, token: str, repository: str) -> None:
    if engine == "engine1":
        run_engine1_cycle(token, repository)
    elif engine == "engine2":
        run_engine2_cycle(token, repository)
    elif engine == "engine3":
        run_engine3_cycle(token, repository)
    else:
        raise ValueError(f"Unsupported engine: {engine}")


def main() -> int:
    parser = argparse.ArgumentParser(description="Independent continuous NEXUS engine runner")
    parser.add_argument("--engine", choices=("engine1", "engine2", "engine3"), required=True)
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
            if observed_generation is None or observed_generation == last_engine2_source_generation:
                should_run = False
                print("engine2: waiting for a new Engine 1 snapshot; no stale/repeated selection cycle.", flush=True)
        try:
            if should_run:
                run_once(args.engine, token, repository)
                if args.engine == "engine2" and observed_generation is not None:
                    last_engine2_source_generation = observed_generation
        except Exception as exc:
            print(
                f"{args.engine} cycle #{cycle_number} failed: {type(exc).__name__}: {exc}",
                flush=True,
            )

        # Engine 1 publishes every ten minutes. Engine 2 is a persistent
        # consumer and evaluates only a newly published Engine 1 snapshot.
        # Engine 3 remains an independent continuous monitor.
        if args.once or time.monotonic() - session_started >= session_limit:
            break
        elapsed = time.monotonic() - started
        time.sleep(max(5.0, interval - elapsed))
    print(f"{args.engine} session ended after {cycle_number} cycle(s).", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
