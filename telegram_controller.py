from __future__ import annotations

import base64
import gzip
import json
from io import BytesIO
import os
import time
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo
from typing import Any

import requests
import re

from nexus.telegram_archive import archive_telegram_delivery
from nexus.pipeline_store import save_json

API = "https://api.telegram.org"
GITHUB_API = "https://api.github.com"
REPO = os.environ.get("GITHUB_REPOSITORY", "javidiiran/nexus-futures")
BOT_TOKEN = os.environ.get("TELEGRAM_BOT_TOKEN", "")
CHAT_ID = str(os.environ.get("TELEGRAM_CHAT_ID", ""))
GITHUB_TOKEN = os.environ.get("GITHUB_TOKEN", "")
TIMEOUT = 35
# GitHub-hosted runners are finite. The listener runs for 5h40m, chains a new
# workflow_dispatch before exit, and is independently recovered by the guardian.
POLL_WINDOW_SECONDS = 5 * 60 * 60 + 40 * 60
LONG_POLL_SECONDS = 15
LISTENER_WORKFLOW = "nexus-futures.yml"


class TelegramAPIError(RuntimeError):
    def __init__(self, method: str, error_code: int, description: str):
        self.method = method
        self.error_code = error_code
        self.description = description
        super().__init__(f"Telegram {method} failed ({error_code}): {description}")


def _remember_telegram_menu_message(result: dict[str, Any], reply_markup: dict[str, Any] | None = None) -> None:
    if not result.get("message_id") or not GITHUB_TOKEN or not REPO:
        return
    try:
        rows = (reply_markup or {}).get("inline_keyboard", [])
        asset_buttons = [
            row[0] for row in rows
            if row and isinstance(row[0], dict)
            and str(row[0].get("callback_data") or "").startswith("asset_detail|")
        ]
        save_json(
            "data/telegram_menu_state.json",
            {"chat_id": CHAT_ID, "message_id": result["message_id"],
             "asset_buttons": asset_buttons,
             "updated_at": datetime.now(timezone.utc).isoformat()},
            GITHUB_TOKEN, REPO, "Remember latest NEXUS Telegram menu message and asset controls",
        )
    except Exception as exc:
        print(f"Could not persist Telegram menu message id: {type(exc).__name__}: {exc}", flush=True)


def telegram(method: str, payload: dict[str, Any]) -> dict[str, Any]:
    last_error: Exception | None = None
    for attempt in range(3):
        try:
            response = requests.post(
                f"{API}/bot{BOT_TOKEN}/{method}", json=payload, timeout=TIMEOUT
            )
            if response.status_code == 429 and attempt < 2:
                retry_after = response.json().get("parameters", {}).get("retry_after", 2)
                time.sleep(min(10, max(1, int(retry_after))))
                continue
            response.raise_for_status()
            data = response.json()
            if not data.get("ok"):
                raise TelegramAPIError(
                    method, int(data.get("error_code") or response.status_code or 0),
                    str(data.get("description") or data),
                )
            result = data["result"]
            markup = payload.get("reply_markup") or {}
            has_window_button = any(
                button.get("callback_data") == "market_window_status"
                for row in markup.get("inline_keyboard", [])
                for button in row
            ) if isinstance(markup, dict) else False
            if method == "sendMessage" and has_window_button:
                _remember_telegram_menu_message(result, markup)
            if method == "sendMessage":
                archive_telegram_delivery(
                    kind="text", text=str(payload.get("text") or ""),
                    telegram_result=result, source="telegram_controller",
                )
            return result
        except requests.RequestException as exc:
            last_error = exc
            if attempt < 2:
                time.sleep(2 ** attempt)
    if last_error:
        raise last_error
    raise RuntimeError(f"Telegram {method} failed after retries")


def github_get(path: str) -> dict[str, Any]:
    response = requests.get(
        f"{GITHUB_API}{path}",
        headers={"Authorization": f"Bearer {GITHUB_TOKEN}", "Accept": "application/vnd.github+json"},
        timeout=TIMEOUT,
    )
    response.raise_for_status()
    return response.json()

def github_read_json(path: str) -> Any:
    """Read a repository JSON file, falling back to its Git blob above the 1 MB Contents API limit."""
    payload = github_get(f"/repos/{REPO}/contents/{path}?ref=main")
    encoded = "".join(str(payload.get("content") or "").split())
    if not encoded:
        blob_sha = payload.get("sha")
        if not blob_sha:
            raise RuntimeError(f"GitHub returned no inline content or blob SHA for {path}.")
        blob = github_get(f"/repos/{REPO}/git/blobs/{blob_sha}")
        encoded = "".join(str(blob.get("content") or "").split())
    if not encoded:
        raise RuntimeError(f"GitHub returned no content for {path}.")
    stored = json.loads(base64.b64decode(encoded).decode("utf-8"))
    if isinstance(stored, dict) and stored.get("_nexus_storage_encoding") == "gzip+base64":
        return json.loads(gzip.decompress(
            base64.b64decode(stored.get("data") or "", validate=True)
        ).decode("utf-8"))
    return stored


def asset_buttons(symbols: list[str]) -> dict[str, Any]:
    """One inline button per listed asset; details and chart are lazy-loaded on click."""
    rows = []
    for symbol in dict.fromkeys(str(value).upper() for value in symbols if value):
        callback_data = f"asset_detail|{symbol}"
        if len(callback_data.encode("utf-8")) <= 64:
            rows.append([{"text": f"📈 ارز | {symbol}", "callback_data": callback_data}])
    return {"inline_keyboard": rows}


def _chart_level_ranges_for_symbols(symbols: list[str]) -> dict[str, dict[str, Any]]:
    """Resolve each chart's original immutable 1H support/resistance box."""
    wanted = {str(symbol).upper() for symbol in symbols if symbol}
    ranges: dict[str, dict[str, Any]] = {}
    if not wanted:
        return ranges
    sources = (
        ("data/engine2_candidates.json", ("selected_top_20", "active_candidates")),
        ("data/engine3_status.json", ("plans",)),
        ("data/engine3_signal_archive.json", ("events",)),
    )
    for path, collections in sources:
        try:
            document = github_read_json(path)
        except Exception:
            continue
        for collection in collections:
            for row in document.get(collection) or []:
                if not isinstance(row, dict):
                    continue
                symbol = str(row.get("symbol") or "").upper()
                if symbol not in wanted:
                    continue
                candidate = row.get("candidate") if isinstance(row.get("candidate"), dict) else {}
                setup = row.get("swing_setup") or candidate.get("swing_setup") or {}
                low = setup.get("allowed_price_box_low", setup.get("zone_low"))
                high = setup.get("allowed_price_box_high", setup.get("zone_high"))
                try:
                    low, high = float(low), float(high)
                except (TypeError, ValueError):
                    continue
                if not (0 < low < high):
                    continue
                direction = str(row.get("direction") or row.get("side") or "").lower()
                ranges[symbol] = {
                    "low": low, "high": high,
                    "direction": "BUY" if direction in ("bullish", "buy", "long") else "SELL",
                }
    return ranges


def send_asset_chart_photos(
    symbols: list[str], title: str = "گزارش نموداری", include_menu: bool = True,
    reply_markup: dict[str, Any] | None = None,
) -> None:
    """Never send charts automatically; publish per-asset buttons for explicit retrieval."""
    if not BOT_TOKEN or not CHAT_ID:
        return
    unique = list(dict.fromkeys(str(symbol).upper() for symbol in symbols if symbol))
    final_markup = reply_markup if reply_markup is not None else (keyboard() if include_menu else None)
    if unique:
        asset_markup = asset_buttons(unique)
        if final_markup:
            asset_markup = {
                "inline_keyboard": asset_markup["inline_keyboard"] + final_markup.get("inline_keyboard", [])
            }
        send_report(
            f"{title}\nبرای مشاهدهٔ نمودار هر نماد، دکمهٔ همان ارز را بزنید. هیچ تصویری به‌صورت خودکار ارسال نمی‌شود.",
            include_menu=False, reply_markup=asset_markup,
        )
    elif final_markup:
        send_report(title, include_menu=False, reply_markup=final_markup)


def _report_asset_symbols(text: str) -> list[str]:
    """Find every Kraken futures symbol named in a report, including BTC and gold aliases."""
    symbols = re.findall(r"\bPF_[A-Z0-9]{2,24}\b", str(text or "").upper())
    upper = str(text or "").upper()
    if "BTC" in upper or "بیت‌کوین" in upper or "بیت کوین" in upper:
        symbols.append("PF_XBTUSD")
    if "XAUT" in upper or "GOLD" in upper or "طلا" in upper:
        symbols.append("PF_XAUTUSD")
    return list(dict.fromkeys(symbols))


def _merge_report_controls(text: str, include_menu: bool,
                           reply_markup: dict[str, Any] | None) -> dict[str, Any]:
    """Keep the filter-report control available and add a detail button for every named asset."""
    rows: list[list[dict[str, str]]] = []
    for row in (reply_markup or {}).get("inline_keyboard", []):
        rows.append([button for button in row if isinstance(button, dict)])
    present = {button.get("callback_data") for row in rows for button in row}
    for row in asset_buttons(_report_asset_symbols(text)).get("inline_keyboard", []):
        callback = row[0].get("callback_data")
        if callback not in present:
            rows.append(row)
            present.add(callback)
    if include_menu:
        for row in keyboard().get("inline_keyboard", []):
            callback = row[0].get("callback_data") if row else None
            if callback not in present:
                rows.append(row)
                present.add(callback)
    elif "engine2_filter_report" not in present:
        rows.append([{"text": "🔎 گزارش فیلترهای موتور دوم", "callback_data": "engine2_filter_report"}])
    return {"inline_keyboard": rows}


def send_report(text: str, include_menu: bool = True, reply_markup: dict[str, Any] | None = None) -> None:
    """Send a report with persistent filter access and a button for every named asset."""
    chunks = []
    remaining = text
    while len(remaining) > 3800:
        split = remaining.rfind("\n\n", 0, 3800)
        if split < 1000:
            split = remaining.rfind("\n", 0, 3800)
        if split < 1:
            split = 3800
        chunks.append(remaining[:split])
        remaining = remaining[split:].lstrip()
    if remaining:
        chunks.append(remaining)
    markup = _merge_report_controls(text, include_menu, reply_markup)
    for index, chunk in enumerate(chunks):
        payload = {"chat_id": CHAT_ID, "text": chunk, "disable_web_page_preview": True}
        if index == len(chunks) - 1:
            payload["reply_markup"] = markup
        telegram("sendMessage", payload)


def _market_window_button_state() -> tuple[str, str, str]:
    """Return a fail-closed color and label from the latest Engine 2 decision."""
    try:
        if not GITHUB_TOKEN or not os.environ.get("GITHUB_REPOSITORY"):
            return "⚪", "پنجره بسته | وضعیت نامشخص", "دسترسی خواندن snapshot موتور دوم موجود نیست؛ پنجره برای ایمنی بسته است."
        status = github_read_json("data/engine2_candidates.json")
        age = _timestamp_age_seconds(status.get("generated_at"))
        if age is None or age < -5 * 60 or age > 15 * 60:
            return "⚪", "پنجره بسته | داده نامعتبر/قدیمی", "آخرین snapshot موتور دوم قدیمی/نامعتبر است؛ مجوز بازار بسته در نظر گرفته می‌شود."
        gate = status.get("btc_gate") or {}
        direction = str(gate.get("direction") or "").lower()
        if (status.get("source_engine1_fresh") is True
                and gate.get("active") is True and direction == "bullish"):
            return "🟢", "پنجره باز | BUY مجاز", "هر چهار شرط مجوز BTC در آخرین چرخه موتور دوم تأیید شده‌اند؛ جهت مجاز BUY است."
        if (status.get("source_engine1_fresh") is True
                and gate.get("active") is True and direction == "bearish"):
            return "🔴", "پنجره باز | SELL مجاز", "هر چهار شرط مجوز BTC در آخرین چرخه موتور دوم تأیید شده‌اند؛ جهت مجاز SELL است."
        reason_labels = {
            "btc_30m_smc_breakout_unavailable": "شکست معتبر SMC نیم‌ساعته بیت‌کوین مشخص/تأیید نشده",
            "btc_15m_smc_breakout_missing_or_misaligned_with_30m": "آخرین شکست SMC پانزده‌دقیقه‌ای BTC با شکست نیم‌ساعته هم‌جهت نیست",
            "btc_30m_smc_direction_unavailable": "جهت شکست SMC نیم‌ساعته بیت‌کوین مشخص نیست",
            "btc_30m_smc_data_unavailable": "دادهٔ شکست SMC نیم‌ساعته بیت‌کوین موجود نیست",
            "btc_30m_smc_data_stale": "دادهٔ شکست SMC نیم‌ساعته بیت‌کوین قدیمی است",
            "btc_30m_smc_direction_mismatch": "جهت شکست زندهٔ SMC نیم‌ساعته با جهت مجاز هم‌خوان نیست",
            "btc_30m_smc_color_mismatch": "رنگ شکست SMC نیم‌ساعته با جهت آن هم‌خوان نیست",
            "btc_hourly_fatigue_blocked_or_unknown": "شرط عدم خستگی یک‌ساعته بیت‌کوین برقرار نیست یا داده آن نامشخص است",
            "btc_hourly_fatigue_blocked": "خستگی یک‌ساعتهٔ بیت‌کوین تأیید شده است",
            "btc_hourly_fatigue_data_unavailable": "دادهٔ خستگی یک‌ساعتهٔ بیت‌کوین موجود نیست",
            "btc_hourly_fatigue_data_stale": "دادهٔ خستگی یک‌ساعتهٔ بیت‌کوین قدیمی است",
            "btc_hourly_rsi_signal_misaligned_or_unknown": "شرط هم‌جهتی RSI یک‌ساعته بیت‌کوین با خط سیگنال برقرار نیست یا داده آن نامشخص است",
            "btc_hourly_rsi_signal_misaligned": "RSI یک‌ساعتهٔ بیت‌کوین با خط سیگنال هم‌جهت نیست",
            "btc_hourly_rsi_signal_unavailable": "دادهٔ RSI یک‌ساعتهٔ بیت‌کوین موجود نیست",
            "btc_hourly_rsi_at_breakout_unavailable": "داده RSI یک‌ساعته در زمان شکست موجود نیست",
            "btc_hourly_rsi_not_on_required_side_of_50_at_breakout": "RSI یک‌ساعته هنگام شکست در سمت مجاز سطح ۵۰ نیست",
            "btc_30m_smc_seven_hour_window_expired_or_unknown": "پنجره هفت‌ساعته شکست SMC بیت‌کوین منقضی یا نامشخص است",
            "engine1_snapshot_missing": "snapshot موتور اول موجود نیست",
            "engine1_snapshot_stale": "snapshot موتور اول قدیمی است",
            "engine2_handoff_stale": "اطلاعات تحویلی موتور دوم قدیمی است",
            "engine2_btc_market_window_closed": "مجوز پنجرهٔ BTC بسته است",
            "btc_live_direction_changed_since_engine2_handoff": "جهت زندهٔ BTC تغییر کرده است",
        }
        reasons = gate.get("rejection_reasons") or []
        if not reasons and status.get("engine2_signal_closed_reason"):
            reasons = [status.get("engine2_signal_closed_reason") or status["engine3_closed_reason"]]
        readable = [reason_labels.get(str(item), str(item)) for item in reasons]
        if not readable:
            readable = ["علت بسته‌بودن در snapshot ثبت نشده است"]
        reason_text = "\n".join(f"• {item}" for item in readable)
        # Telegram inline-keyboard button text is limited to 64 characters.
        short_labels = {
            "btc_30m_smc_breakout_unavailable": "شکست 30m",
            "btc_15m_smc_breakout_missing_or_misaligned_with_30m": "شکست 15m",
            "btc_30m_smc_direction_unavailable": "شکست 30m",
            "btc_30m_smc_data_unavailable": "داده شکست 30m",
            "btc_30m_smc_data_stale": "داده شکست 30m قدیمی",
            "btc_30m_smc_direction_mismatch": "جهت شکست 30m",
            "btc_30m_smc_color_mismatch": "رنگ شکست 30m",
            "btc_hourly_fatigue_blocked_or_unknown": "خستگی 1h",
            "btc_hourly_fatigue_blocked": "خستگی 1h",
            "btc_hourly_fatigue_data_unavailable": "داده خستگی 1h",
            "btc_hourly_fatigue_data_stale": "داده خستگی 1h قدیمی",
            "btc_hourly_rsi_signal_misaligned_or_unknown": "RSI 1h",
            "btc_hourly_rsi_signal_misaligned": "RSI 1h",
            "btc_hourly_rsi_signal_unavailable": "داده RSI 1h",
            "engine1_snapshot_missing": "داده موتور 1",
            "engine1_snapshot_stale": "داده موتور 1 قدیمی",
            "engine2_handoff_stale": "داده موتور 2 قدیمی",
            "engine2_btc_market_window_closed": "مجوز BTC بسته",
            "btc_live_direction_changed_since_engine2_handoff": "تغییر جهت BTC",
        }
        compact = [short_labels.get(str(item), "علت نامشخص") for item in reasons]
        if not compact:
            compact = ["علت نامشخص"]
        label = f"پنجره بسته | {'، '.join(compact)}"[:64]
        return "⚪", label, f"علت‌های بسته‌بودن پنجره:\n{reason_text}"
    except Exception as exc:
        return "⚪", "پنجره بسته | وضعیت نامشخص", f"خواندن آخرین snapshot موتور دوم ناموفق بود؛ برای ایمنی پنجره بسته است. خطا: {type(exc).__name__}"


def send_market_window_status() -> None:
    icon, label, explanation = _market_window_button_state()
    send_report(
        "🔐 NEXUS SMC | وضعیت آخرین پنجره مجاز بازار\n"
        f"{icon} {label}\n{explanation}\n"
        "منبع: آخرین snapshot موتور دوم؛ داده قدیمی یا نامعتبر هرگز مجوز باز محسوب نمی‌شود."
    )


def _timestamp_age_seconds(value: str | None) -> float | None:
    if not value:
        return None
    try:
        stamp = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        if stamp.tzinfo is None:
            stamp = stamp.replace(tzinfo=timezone.utc)
        return (datetime.now(timezone.utc) - stamp.astimezone(timezone.utc)).total_seconds()
    except (TypeError, ValueError):
        return None


def _fresh_engine2_handoff(document: dict[str, Any]) -> bool:
    if document.get("source_engine1_fresh") is not True:
        return False
    for key in ("generated_at", "source_engine1_generated_at"):
        value = document.get(key)
        if not value:
            return False
        try:
            stamp = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
            if stamp.tzinfo is None:
                stamp = stamp.replace(tzinfo=timezone.utc)
            age = (datetime.now(timezone.utc) - stamp).total_seconds()
        except (TypeError, ValueError):
            return False
        if not -5 * 60 <= age <= 15 * 60:
            return False
    return True


def _load_engine1_snapshot() -> dict[str, Any]:
    return github_read_json("data/engine1_latest.json")


def _load_matching_engine1_context(document: dict[str, Any]) -> dict[str, Any] | None:
    embedded = document.get("market_context")
    if isinstance(embedded, dict) and isinstance(embedded.get("btc"), dict):
        return embedded
    return _load_engine1_snapshot()


def send_market_report() -> None:
    """Show the latest Engine 1 market/BTC snapshot without triggering a new scan."""
    try:
        context = _load_engine1_snapshot()
        stamp = datetime.fromisoformat(str(context.get("generated_at") or "").replace("Z", "+00:00"))
        if stamp.tzinfo is None:
            stamp = stamp.replace(tzinfo=timezone.utc)
        age_seconds = (datetime.now(timezone.utc) - stamp).total_seconds()
        try:
            engine2_snapshot = github_read_json("data/engine2_candidates.json")
            btc_gate = engine2_snapshot.get("btc_gate") or {}
        except Exception:
            btc_gate = {}
        context["btc_gate"] = btc_gate
        from main import build_engine1_report
        report = build_engine1_report(context, btc_gate=btc_gate)
        if age_seconds < -5 * 60 or age_seconds > 15 * 60:
            report = (
                "⚠️ snapshot موتور اول تازه نیست؛ گزارش زیر فقط آخرین داده ذخیره‌شده را نشان می‌دهد و برای تصمیم ورود لحظه‌ای معتبر نیست.\n\n"
                + report
            )
        send_report(report)
    except Exception as exc:
        send_report(
            "🌐 NEXUS FUTURES | گزارش وضعیت بازار\n"
            f"دریافت گزارش موتور اول ناموفق بود: {type(exc).__name__}: {str(exc)[:300]}"
        )


def send_current_assets_report() -> None:
    """Read the latest persisted BTC snapshot; never trigger or wait for a scan."""
    try:
        context = _load_engine1_snapshot()
        generated_at = context.get("generated_at")
        age_seconds = _timestamp_age_seconds(generated_at)
        from main import format_market_asset_summary, tehran_timestamp

        def breakout_lines(title: str, payload: dict[str, Any]) -> list[str]:
            payload = payload if isinstance(payload, dict) else {}
            event = payload.get("event") or {}
            status = payload.get("status") or "unavailable"
            status_fa = {
                "ok": "شکست معتبر ثبت شده",
                "no_valid_breakout": "شکست معتبر ثبت نشده",
                "no_recent_breakout": "شکست تازه‌ای ثبت نشده",
                "fetch_error": "خطا در دریافت داده",
                "unavailable": "داده موجود نیست",
            }.get(status, status)
            lines = [f"{title}: {status_fa}"]
            if event:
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
                lines.extend([
                    f"  جهت شکست: {direction} | زمان کندل: {local_time} (تهران)",
                    f"  باکس SMC: {event.get('low', 'نامشخص')} تا {event.get('high', 'نامشخص')} | قیمت بسته‌شدن: {event.get('close', 'نامشخص')}",
                    f"  شناسه شکست: {event.get('event_id', 'نامشخص')}",
                ])
            return lines

        age_text = (
            "نامشخص" if age_seconds is None
            else f"{max(0, int(age_seconds)) // 60} دقیقه و {max(0, int(age_seconds)) % 60} ثانیه"
        )
        btc = context.get("btc") or {}
        lines = [
            "₿ NEXUS SMC | گزارش وضعیت فعلی بیت‌کوین",
            f"زمان ثبت آخرین چرخه: {tehran_timestamp(generated_at)} (تهران)",
            f"سن snapshot: {age_text}",
            "منبع: آخرین خروجی ذخیره‌شده موتور اول؛ بدون اسکن جدید و بدون درخواست تازه از Kraken.",
        ]
        if age_seconds is None or age_seconds > 15 * 60 or age_seconds < -5 * 60:
            lines.append("⚠️ هشدار: snapshot قدیمی یا زمان آن نامعتبر است.")
        lines.extend([
            "",
            *breakout_lines(
                "آخرین شکست SMC نیم‌ساعته (مبنای جهت مجاز اسکن و سیگنال بازار)",
                btc.get("smc_30m_latest_breakout") or {},
            ),
            *breakout_lines(
                "آخرین شکست SMC پانزده‌دقیقه‌ای بیت‌کوین",
                btc.get("smc_15m_latest_breakout") or {},
            ),
        ])

        # Explicitly report all four mandatory BTC market-window conditions
        # for BOTH directions, using the same closed-candle calculations as Engine 2.
        from nexus.engine1 import _rsi_signal_pair
        from nexus.engine2 import _hourly_candles, _smc_breakout_time_ms, BTC_PERMISSION_WINDOW_MS, ONE_HOUR_MS
        from nexus.fatigue_guard import evaluate_hourly_fatigue

        smc30 = btc.get("smc_30m_latest_breakout") or {}
        smc_event = smc30.get("event") or {}
        smc_direction = str(smc30.get("direction") or smc_event.get("direction") or "").lower()
        smc_color = str(smc30.get("color") or smc_event.get("color") or "").lower()
        expected_smc_color = "green" if smc_direction == "bullish" else "red" if smc_direction == "bearish" else ""
        breakout_time_ms = _smc_breakout_time_ms(smc_event)
        now_ms = int(datetime.now(timezone.utc).timestamp() * 1000)
        breakout_age_ms = now_ms - breakout_time_ms if breakout_time_ms is not None else None
        window_time_valid = (
            breakout_age_ms is not None
            and -5 * 60 * 1000 <= breakout_age_ms <= BTC_PERMISSION_WINDOW_MS
        )
        smc_valid = (
            smc30.get("status") == "ok"
            and smc_direction in ("bullish", "bearish")
            and smc_color == expected_smc_color
            and window_time_valid
        )
        smc15 = btc.get("smc_15m_latest_breakout") or {}
        smc15_event = smc15.get("event") or {}
        smc15_direction = str(smc15.get("direction") or smc15_event.get("direction") or "").lower()
        smc15_valid = (
            smc15.get("status") == "ok"
            and smc15_direction in ("bullish", "bearish")
            and smc15_direction == smc_direction
        )
        box_color = "🟢 سبز" if smc_color == "green" else "🔴 قرمز" if smc_color == "red" else "نامشخص"
        candles_1h = _hourly_candles(btc)
        candles_at_break = (
            [row for row in candles_1h
             if int(row.get("time") or 0) + ONE_HOUR_MS <= breakout_time_ms]
            if breakout_time_ms is not None else []
        )
        rsi_value, rsi_signal = _rsi_signal_pair(candles_at_break)
        rsi_available = rsi_value is not None
        fatigue_buy = evaluate_hourly_fatigue(candles_at_break, "bullish")
        fatigue_sell = evaluate_hourly_fatigue(candles_at_break, "bearish")

        def fatigue_allowed(item: dict[str, Any]) -> bool:
            return item.get("status") != "unknown" and not item.get("blocked")

        smc_buy_ok = smc_valid and smc15_valid and smc_direction == "bullish"
        smc_sell_ok = smc_valid and smc15_valid and smc_direction == "bearish"
        rsi_buy_ok = bool(rsi_available and rsi_value < 50.0)
        rsi_sell_ok = bool(rsi_available and rsi_value > 50.0)
        fatigue_buy_ok = fatigue_allowed(fatigue_buy)
        fatigue_sell_ok = fatigue_allowed(fatigue_sell)
        snapshot_fresh = age_seconds is not None and -5 * 60 <= age_seconds <= 15 * 60
        buy_window = snapshot_fresh and smc_buy_ok and rsi_buy_ok and fatigue_buy_ok
        sell_window = snapshot_fresh and smc_sell_ok and rsi_sell_ok and fatigue_sell_ok

        # Historical contiguous open windows, recorded by Engine 2 across workflow restarts.
        try:
            history = github_read_json("data/btc_market_window_history.json")
            intervals = history.get("intervals") or []
            cutoff = datetime.now(timezone.utc) - timedelta(hours=24)
            visible = []
            for interval in intervals:
                start = datetime.fromisoformat(str(interval.get("start_at") or "").replace("Z", "+00:00"))
                if start.tzinfo is None:
                    start = start.replace(tzinfo=timezone.utc)
                end_raw = interval.get("end_at")
                end = datetime.fromisoformat(str(end_raw).replace("Z", "+00:00")) if end_raw else None
                if end is not None and end.tzinfo is None:
                    end = end.replace(tzinfo=timezone.utc)
                if (end or datetime.now(timezone.utc)) >= cutoff:
                    visible.append((interval, start, end))
            lines.extend(["", "━━━━━━━━━━━━━━━━━━", "🕒 تاریخچه بازبودن پنجره BTC در ۲۴ ساعت گذشته (تهران):"])
            if not visible:
                lines.append("در بازه ثبت‌شدهٔ موجود، پنجره بازی ثبت نشده است.")
            else:
                for index, (interval, start, end) in enumerate(visible, 1):
                    direction_label = "BUY 🟢" if interval.get("direction") == "bullish" else "SELL 🔴"
                    start_local = start.astimezone(ZoneInfo("Asia/Tehran")).strftime("%H:%M:%S")
                    end_local = end.astimezone(ZoneInfo("Asia/Tehran")).strftime("%H:%M:%S") if end else "همچنان باز"
                    lines.append(f"پنجره {index}: {start_local} تا {end_local} | {direction_label}")
            tracking_started = history.get("tracking_started_at")
            if tracking_started:
                tracked = datetime.fromisoformat(str(tracking_started).replace("Z", "+00:00"))
                if tracked.tzinfo is None:
                    tracked = tracked.replace(tzinfo=timezone.utc)
                lines.append("توجه: ثبت تاریخچه از " + tracked.astimezone(ZoneInfo("Asia/Tehran")).strftime("%Y-%m-%d %H:%M:%S") + " تهران آغاز شده؛ داده پیش از آن در دسترس نیست.")
        except Exception as history_exc:
            lines.extend(["", "🕒 تاریخچه پنجره‌های ۲۴ ساعت گذشته: در دسترس نیست (" + type(history_exc).__name__ + ")."])

        lines.extend([
            "",
            "━━━━━━━━━━━━━━━━━━",
            "🔐 کنترل چهارشرطی پنجره‌های بازار بیت‌کوین",
            f"۱) آخرین شکست SMC سی‌دقیقه: {box_color} | جهت: "
            + ("BUY" if smc_direction == "bullish" else "SELL" if smc_direction == "bearish" else "نامشخص")
            + f" | وضعیت: {'✅ معتبر' if smc_valid else '⛔ نامعتبر'}",
            f"۲) آخرین شکست SMC پانزده‌دقیقه: "
            + ("BUY" if smc15_direction == "bullish" else "SELL" if smc15_direction == "bearish" else "نامشخص")
            + f" | هم‌جهت با شکست ۳۰ دقیقه: {'✅ بله' if smc15_valid else '⛔ خیر'}",
        ])
        if rsi_available:
            lines.append(
                f"۳) RSI یک‌ساعته BTC در زمان شکست: {rsi_value:.2f}"
            )
            lines.append(
                f"   BUY: {'✅ RSI زیر ۵۰' if rsi_buy_ok else '⛔ RSI زیر ۵۰ نیست'} | "
                f"SELL: {'✅ RSI بالای ۵۰' if rsi_sell_ok else '⛔ RSI بالای ۵۰ نیست'}"
            )
        else:
            lines.append("۳) RSI یک‌ساعته در زمان شکست: ⚠️ داده نامعتبر/ناقص؛ پنجره باز نمی‌شود.")

        def fatigue_report(label: str, item: dict[str, Any], allowed: bool) -> str:
            status = str(item.get("status") or "unknown").lower()
            score = item.get("score")
            score_text = f" | امتیاز {score}/100" if score is not None else ""
            if status == "blocked" or item.get("blocked"):
                state = "⛔ خستگی در این جهت وجود دارد"
            elif status == "unknown":
                state = "⚠️ داده کافی نیست؛ شرط تأیید نشد"
            elif status == "caution":
                state = "✅ طبق آستانه فعلی، خستگی مسدودکننده نیست"
            else:
                state = "✅ خسته نیست"
            return f"   {label}: {state}{score_text}"

        lines.extend([
            "۴) خستگی یک‌ساعته بیت‌کوین:",
            fatigue_report("BUY / خستگی صعودی", fatigue_buy, fatigue_buy_ok),
            fatigue_report("SELL / خستگی نزولی", fatigue_sell, fatigue_sell_ok),
            "",
            f"🟢 پنجره BUY: {'باز است' if buy_window else 'بسته است'}"
            + ("" if buy_window else " | " + ", ".join(reason for ok, reason in (
                (snapshot_fresh, "snapshot قدیمی/نامعتبر"), (smc_buy_ok, "شکست سبز SMC لازم است"),
                (rsi_buy_ok, "RSI باید بالای خط سیگنال باشد"), (fatigue_buy_ok, "خستگی صعودی یا داده نامعتبر")
            ) if not ok)),
            f"🔴 پنجره SELL: {'باز است' if sell_window else 'بسته است'}"
            + ("" if sell_window else " | " + ", ".join(reason for ok, reason in (
                (snapshot_fresh, "snapshot قدیمی/نامعتبر"), (smc_sell_ok, "شکست قرمز SMC لازم است"),
                (rsi_sell_ok, "خط سیگنال باید بالای RSI باشد"), (fatigue_sell_ok, "خستگی نزولی یا داده نامعتبر")
            ) if not ok)),
        ])

        technical = btc.get("technical_rating") or {}
        ratings = technical.get("ratings") or {}
        frames = ("5m", "15m", "30m", "1h", "4h", "1d")
        icons = {"BULLISH": "🟢", "BEARISH": "🔴", "NEUTRAL": "🟡"}
        lines.extend([
            "",
            "Technical Rating ALL [5m,15m,30m,1h,4h,1d]: " +
            " | ".join(f"{tf}:{icons.get(str(ratings.get(tf) or '').upper(), '⚪')}" for tf in frames),
        ])

        macd = btc.get("technical_macd") or {}
        macd_frames = macd.get("timeframes") or {}
        macd_parts = []
        for tf in frames:
            item = macd_frames.get(tf) or {}
            direction = icons.get(str(item.get("direction") or "").upper(), "⚪")
            line_value, signal_value = item.get("macd"), item.get("signal")
            if isinstance(line_value, (int, float)) and isinstance(signal_value, (int, float)):
                macd_parts.append(f"{tf}:{direction} ({line_value:.4g}/{signal_value:.4g})")
            else:
                macd_parts.append(f"{tf}:{direction}")
        lines.append(
            "MACD [5m,15m,30m,1h,4h,1d] (MACD/Signal): " +
            (" | ".join(macd_parts) if macd_frames else "داده موجود نیست")
        )
        lines.extend(["", format_market_asset_summary("PF_XBTUSD", btc)])
        send_report("\n".join(lines))
    except Exception as exc:
        send_report(
            "₿ NEXUS SMC | گزارش وضعیت فعلی بیت‌کوین\n"
            f"دریافت snapshot بیت‌کوین ناموفق بود: {type(exc).__name__}: {str(exc)[:300]}"
        )

def _btc_fatigue_status_line(gate: dict[str, Any]) -> str:
    fatigue = gate.get("hourly_fatigue_guard") or {}
    status = str(fatigue.get("status") or "unknown").lower()
    direction = str(gate.get("direction") or "").lower()
    direction_text = "BUY/صعودی" if direction == "bullish" else "SELL/نزولی" if direction == "bearish" else "جهت نامشخص"
    score = fatigue.get("score")
    score_text = f" | امتیاز: {score}/100" if score is not None else ""
    if status == "blocked" or fatigue.get("blocked"):
        return f"⛔ خستگی یک‌ساعته بیت‌کوین در جهت مجاز {direction_text}؛ پنجره بازار بسته است." + score_text
    if status == "unknown":
        return f"⚠️ خستگی یک‌ساعته بیت‌کوین در جهت {direction_text} نامشخص است؛ پنجره بازار بسته است." + score_text
    if status == "healthy":
        return f"✅ بیت‌کوین در جهت مجاز {direction_text} خسته نیست؛ شرط خستگی تأیید شد." + score_text
    return f"⚠️ خستگی بیت‌کوین در جهت {direction_text} در وضعیت احتیاط است؛ این وضعیت به‌تنهایی مانع نیست." + score_text


def _btc_rsi_status_line(gate: dict[str, Any]) -> str:
    rsi = gate.get("rsi_1h") or {}
    value = rsi.get("value")
    if rsi.get("status") != "ok" or value is None:
        return "⚠️ RSI یک‌ساعته بیت‌کوین در زمان شکست در دسترس نیست؛ پنجره بازار بسته است."
    direction = str(gate.get("direction") or "").lower()
    aligned = (
        value < 50.0 if direction == "bullish" else
        value > 50.0 if direction == "bearish" else False
    )
    relation = "RSI زیر ۵۰ در زمان شکست" if direction == "bullish" else "RSI بالای ۵۰ در زمان شکست" if direction == "bearish" else "جهت نامشخص"
    state = "تأیید" if aligned and rsi.get("allowed") is True else "رد؛ پنجره بازار بسته است"
    return f"{'✅' if state == 'تأیید' else '⛔'} RSI یک‌ساعته BTC: {value:.2f} | {relation} | {state}"


def send_engine2_filter_report() -> None:
    """Show current Engine 2 admission diagnostics without rescanning or using obsolete gates."""
    report = github_read_json("data/engine2_filter_report.json")
    gate = report.get("btc_gate") or {}
    rows = [item for item in (report.get("per_asset") or []) if isinstance(item, dict)]
    diagnostics = report.get("selection_diagnostics") or {}
    scanned = len(rows)
    generated = _tehran_report_time(report.get("generated_at"))
    gate_active = gate.get("active") is True
    lines = [
        "🔎 NEXUS SMC | گزارش تفکیکی فیلترهای موتور دوم",
        f"زمان آخرین چرخه: {generated} (وقت تهران)",
        f"وضعیت پنجره BTC: {'باز' if gate_active else 'بسته / نامعتبر'}",
        f"تعداد ارزهای ارزیابی‌شده: {scanned}",
    ]
    if not gate_active:
        reasons = gate.get("rejection_reasons") or ["btc_market_window_closed"]
        labels = {
            "btc_30m_smc_breakout_unavailable": "شکست معتبر SMC سی‌دقیقه‌ای BTC موجود نیست",
            "btc_15m_smc_breakout_missing_or_misaligned_with_30m": "تأیید هم‌جهت SMC پانزده‌دقیقه‌ای BTC برقرار نیست",
            "btc_hourly_fatigue_blocked_or_unknown": "خستگی یک‌ساعته BTC مسدودکننده یا نامشخص است",
            "btc_hourly_rsi_signal_misaligned_or_unknown": "RSI یک‌ساعته BTC با خط سیگنال هم‌جهت نیست یا نامشخص است",
            "btc_hourly_rsi_not_on_required_side_of_50_at_breakout": "RSI یک‌ساعته BTC هنگام شکست در سمت مجاز سطح ۵۰ نیست",
            "btc_hourly_rsi_at_breakout_unavailable": "RSI یک‌ساعته BTC در زمان شکست در دسترس نیست",
            "btc_30m_smc_seven_hour_window_expired_or_unknown": "پنجره هفت‌ساعته شکست SMC منقضی یا نامشخص است",
            "btc_live_gate_closed": "کنترل نهایی زنده BTC مجوز را رد کرده است",
            "engine1_snapshot_stale": "داده ورودی موتور اول قدیمی است",
        }
        lines.append("⛔ ارزیابی ارزها انجام نشده؛ چون پنجره BTC بسته است.")
        lines.extend(f"علت: {labels.get(str(reason), str(reason))}" for reason in reasons)
        send_report("\n".join(lines))
        return

    # These are the four actual per-asset admission gates in the current Engine 2.
    gate_fields = [
        ("daily_trend_healthy", "روند روزانه سالم و هم‌جهت"),
        ("continuation_structure_1h", "ساختار اصلاح، کف/سقف و شروع برگشت در 1H"),
        ("rsi_1h", "هم‌جهتی RSI یک‌ساعته با خط سیگنال"),
        ("fatigue_1h", "معلوم و غیرمسدود بودن خستگی یک‌ساعته"),
    ]
    for field, label in gate_fields:
        passed = [item for item in rows if (item.get("asset_gate") or {}).get(field) is True]
        failed = [item for item in rows if (item.get("asset_gate") or {}).get(field) is not True]
        lines.append(f"\n{label}: عبور {len(passed)} | رد {len(failed)}")
        if failed:
            from main import format_asset_marker
            symbols = [format_asset_marker(item) for item in failed]
            lines.append("ردشده‌ها: " + "، ".join(symbols[:30]) +
                         (f" و {len(symbols) - 30} ارز دیگر" if len(symbols) > 30 else ""))

    # Support/resistance boxes are currently diagnostic only, not an admission gate.
    lines.extend([
        "",
        "بررسی سطوح 1H (تشخیصی؛ در نسخه فعلی شرط اجباری ورود به فهرست نیست):",
        f"باکس حمایت شناسایی‌شده: {diagnostics.get('support_box_count', 0)}",
        f"باکس مقاومت شناسایی‌شده: {diagnostics.get('resistance_box_count', 0)}",
        f"ارزهای دارای باکس حمایت/مقاومت: {diagnostics.get('support_resistance_box_1h_count', 0)}",
    ])

    rejection_counts = diagnostics.get("rejection_counts") or {}
    if rejection_counts:
        reason_labels = {
            "asset_1h_candles_stale_or_missing": "داده کندل یک‌ساعته قدیمی یا ناقص",
            "asset_hourly_rsi_signal_misaligned_or_unknown": "عدم هم‌جهتی RSI یک‌ساعته",
            "asset_hourly_fatigue_blocked_or_unknown": "خستگی یک‌ساعته مسدود یا نامشخص",
            "daily_trend_not_healthy_or_not_aligned": "روند روزانه سالم/هم‌جهت نیست یا امتداد بیش‌ازحد دارد",
            "no_recent_confirmed_base_pivot": "پیوت کف/سقف تأییدشده و تازه در 1H پیدا نشده",
            "pullback_base_or_initial_directional_response_not_confirmed": "پایان اصلاح، تشکیل پایه و شروع برگشت در 1H تأیید نشده",
            "btc_market_window_closed": "پنجره مجاز BTC بسته است",
        }
        lines.append("\nعلت‌های رد (آمار مستقل‌اند و ممکن است یک ارز چند بار شمرده شود):")
        for reason, count in sorted(rejection_counts.items(), key=lambda pair: (-pair[1], pair[0])):
            lines.append(f"• {reason_labels.get(reason, reason)}: {count}")

    lines.extend([
        "",
        f"عبور از شروط اجباری انتخاب پیش از رتبه‌بندی: {report.get('eligible_count', diagnostics.get('eligible_count', 0))}",
        f"نامزدهای دارای امتیاز کیفیت ساختاری (صرفاً تشخیصی): {diagnostics.get('opportunity_quality_passed_count', 0)}",
        f"نامزدهای فاقد کیفیت ساختاری (صرفاً تشخیصی، نه فیلتر حذف): {diagnostics.get('opportunity_quality_rejected_count', 0)}",
        f"حداکثر ظرفیت فهرست: {diagnostics.get('selection_cap', 10)}",
        f"تعداد نهایی فهرست پس از ماندگاری: {report.get('selected_count', 0)}",
        f"نامزدهای حفظ‌شده با قاعده ماندگاری: {diagnostics.get('persistent_quality_override_count', 0)}",
        "",
        "توجه: آمار رد هر فیلتر مستقل و هم‌پوشان است؛ جمع آن‌ها برابر تعداد کل ارزها نیست.",
    ])
    send_report("\n".join(lines))

def send_top10_candidates() -> None:
    """Render the canonical twenty-candidate Engine 2 ranking."""
    document = github_read_json("data/engine2_candidates.json")
    gate = document.get("btc_gate") or {}
    engine1_context = _load_matching_engine1_context(document)
    context_available = engine1_context is not None
    latest_engine1_at = None
    try:
        latest_engine1_at = _load_engine1_snapshot().get("generated_at")
    except Exception:
        pass
    consumed_engine1_at = document.get("source_engine1_generated_at")
    engine1_handoff_matches = bool(latest_engine1_at and consumed_engine1_at == latest_engine1_at)
    list_age_seconds = _timestamp_age_seconds(document.get("generated_at"))
    list_age_text = (
        f"{max(0, int(list_age_seconds))} ثانیه"
        if list_age_seconds is not None else "نامشخص"
    )
    if list_age_seconds is None or list_age_seconds > 30 * 60 or list_age_seconds < -5 * 60:
        send_report(
            "📊 NEXUS FUTURES | لیست ۲۰ ارز\n"
            + _btc_fatigue_status_line(gate) + "\n"
            + _btc_rsi_status_line(gate) + "\n"
            + f"آخرین فهرست معتبر نیست؛ سن آن {list_age_text} است و سقف مجاز ۳۰ دقیقه است. "
            "فهرست قدیمی به‌عنوان فهرست جاری نمایش داده نشد؛ پس از چرخه تازه موتور اول و دوم دوباره درخواست کنید."
        )
        return
    if engine1_context is None:
        # Keep the read-only list button responsive even if the matching Engine 1
        # context is temporarily unavailable; the warning below blocks actionability.
        engine1_context = {"btc": {}, "assets": {}}
    permitted_direction = gate.get("direction") if gate.get("direction") in ("bullish", "bearish") else None
    source_candidates = document.get("selected_top_20") or document.get("selected_top_10") or []
    # Do not re-rank, filter, or reconstruct this list in Telegram:
    # its order and membership must be byte-for-byte the canonical Engine 2 handoff.
    candidates = list(source_candidates)[:20]
    selected_identity = [
        (str(item.get("candidate_id") or ""), str(item.get("symbol") or "").upper(),
         str(item.get("direction") or ""))
        for item in candidates
    ]
    active_identity = [
        (str(item.get("candidate_id") or ""), str(item.get("symbol") or "").upper(),
         str(item.get("direction") or ""))
        for item in (document.get("active_candidates") or [])
    ]
    btc_snapshot = engine1_context.get("btc") or {}
    btc_smc = btc_snapshot.get("smc_30m_latest_breakout") or {}
    btc_smc_event = btc_smc.get("event") or {}
    btc_smc_direction = btc_smc.get("direction") or btc_smc_event.get("direction")
    btc_smc_15m = btc_snapshot.get("smc_15m_latest_breakout") or {}
    btc_smc_15m_event = btc_smc_15m.get("event") or {}
    btc_smc_15m_direction = btc_smc_15m.get("direction") or btc_smc_15m_event.get("direction")
    gate_open = (
        bool(gate.get("active")) and btc_smc.get("status") == "ok"
        and btc_smc_direction == permitted_direction
        and btc_smc_15m.get("status") == "ok"
        and btc_smc_15m_direction == permitted_direction
        and gate.get("fatigue_allowed") is True
        and (gate.get("rsi_1h") or {}).get("allowed") is True
    )
    # The complete four-condition BTC gate is the only list permission source.
    if not gate_open or permitted_direction not in ("bullish", "bearish") or btc_smc_direction != permitted_direction:
        send_report(
            "📊 NEXUS FUTURES | لیست ۲۰ ارز\n"
            + _btc_fatigue_status_line(gate) + "\n"
            + _btc_rsi_status_line(gate) + "\n"
            + "مجوز BTC بسته است: هر چهار شرط شکست SMC نیم‌ساعته، هم‌جهتی شکست ۱۵ دقیقه‌ای با ۳۰ دقیقه، نبود خستگی یک‌ساعته و موقعیت صحیح RSI نسبت به خط سیگنال باید هم‌زمان برقرار باشند."
        )
        return
    if (
        len(candidates) > 20
        or not document.get("generated_at")
        or document.get("selected_count") != len(candidates)
        or selected_identity != active_identity
        or any(not item[0] for item in selected_identity)
    ):
        send_report("📊 NEXUS FUTURES | لیست ۲۰ ارز\n" + _btc_fatigue_status_line(gate) + "\n" + _btc_rsi_status_line(gate) + "\nخروجی موتور دوم با قرارداد فهرست یگانهٔ ۲۰تایی یا مجوز BTC سازگار نیست؛ فهرست ناقص/بازسازی‌شده نمایش داده نشد.")
        return
    try:
        selected_at = datetime.fromisoformat(str(document.get("generated_at") or "").replace("Z", "+00:00"))
        if selected_at.tzinfo is None:
            selected_at = selected_at.replace(tzinfo=timezone.utc)
        selected_at_tehran = selected_at.astimezone(ZoneInfo("Asia/Tehran")).strftime("%Y-%m-%d %H:%M:%S")
    except (TypeError, ValueError):
        selected_at_tehran = "نامشخص"
    from main import (
        format_btc_regime_report_lines,
        format_final_direction_permission_lines,
        format_market_asset_summary,
    )
    btc_context = engine1_context.get("btc") or {}
    xaut_context = (engine1_context.get("assets") or {}).get("PF_XAUTUSD") or {}
    lines = [
        _btc_fatigue_status_line(gate),
        _btc_rsi_status_line(gate),
        *format_final_direction_permission_lines(gate),
        *format_btc_regime_report_lines(btc_context),
        "📊 NEXUS FUTURES | لیست ۲۰ ارز | آخرین انتخاب موتور دوم",
        f"زمان تشکیل فهرست و آماده‌سازی ستاپ‌ها: {selected_at_tehran} (وقت تهران)",
        "وضعیت بیت‌کوین:",
        format_market_asset_summary("PF_XBTUSD", btc_context),
        "روند طلا / XAUT:",
        format_market_asset_summary("PF_XAUTUSD", xaut_context),
        f"زمان ثبت UTC انتخاب: {document.get('generated_at', 'نامشخص')}",
        f"سن فهرست: {list_age_text} | سقف اعتبار درخواستی: ۳۰ دقیقه",
        f"تعداد نامزدهای نمایش‌داده‌شده: {len(candidates)} از حداکثر ۲۰",
        "چکر تازگی: " + (
            "تازه ✓" if (_fresh_engine2_handoff(document) and engine1_handoff_matches)
            else "قدیمی ✗؛ موتور دوم هنوز آخرین snapshot موتور اول را مصرف نکرده است یا داده منقضی است"
        ),
        "ترتیب ردیف ارزها: دایره جهت؛ دایره بنفش فقط برای ۱۰ نماد دارای بیشترین رشد مثبت ۲۴ساعته؛ سپس نام ارز، امتیاز فرصت ۱۲ساعته، خستگی ۱H، رشد روزانه، رشد ساعتی و شش دایره Technical Rating ALL. نشانگر بنفش صرفاً اطلاع‌رسانی است و در انتخاب/رتبه‌بندی دخالت ندارد.",
        "فهرست دقیقاً مطابق انتخاب ذخیره‌شده موتور دوم است؛ در صورت مغایرت مجوز BTC، هشدار عدم اعتبار جهت‌دار درج می‌شود.",
        "",
    ]
    if not context_available:
        lines.append("⚠️ snapshot منطبق موتور اول در دسترس نیست؛ فهرست زیر فقط آخرین انتخاب ذخیره‌شده است و هیچ مجوز سیگنال از آن استنباط نمی‌شود.")
    if not _fresh_engine2_handoff(document):
        lines.append("⚠️ snapshot موتور دوم/منبع موتور اول تازه نیست؛ فهرست زیر آخرین انتخاب ذخیره‌شده است و سیگنال قابل اقدام محسوب نمی‌شود.")
    if not engine1_handoff_matches:
        lines.append(
            "⚠️ موتور دوم هنوز آخرین snapshot موتور اول را مصرف نکرده است؛ "
            f"منبع انتخاب: {consumed_engine1_at or 'نامشخص'} | "
            f"آخرین snapshot موتور اول: {latest_engine1_at or 'نامشخص'}."
        )
    if (permitted_direction not in ("bullish", "bearish")
            or btc_smc_direction != permitted_direction
            or any(item.get("direction") != permitted_direction for item in candidates)):
        lines.append("⚠️ جهت آخرین شکست SMC نیم‌ساعته BTC با جهت فهرست منطبق نیست؛ این فهرست فقط برای مشاهده است و نباید سیگنال جهت‌دار صادر کند.")
    elif not gate_open:
        lines.append("⚠️ پذیرش نامزد جدید به‌علت برقرار نبودن هر چهار شرط پنجره BTC متوقف است.")
    if not candidates:
        lines.append("در آخرین بسته موتور دوم نامزد هم‌جهتی وجود ندارد یا مجوز یک‌ساعتهٔ BTC بسته است.")
    from main import format_asset_summary
    for item in candidates:
        lines.append(format_asset_summary(item))
    chart_symbols = ["PF_XAUTUSD"] + [str(item.get("symbol") or "").upper() for item in candidates if item.get("symbol")]
    # Keep every asset button attached to this report's final Telegram message.
    # Later reports are sent as new messages and must never replace this keyboard.
    report_markup = {
        "inline_keyboard": asset_buttons(chart_symbols)["inline_keyboard"] + keyboard()["inline_keyboard"]
    }
    # All asset-detail buttons (including BTC and XAUT) and the permanent
    # Engine 2 filter-report button are attached to this single list message.
    # Do not send a second BTC-only button message: it creates a duplicate row set.
    send_report("\n".join(lines), include_menu=False, reply_markup=report_markup)


def _tehran_report_time(value: Any) -> str:
    try:
        stamp = datetime.fromisoformat(str(value or "").replace("Z", "+00:00"))
        if stamp.tzinfo is None:
            stamp = stamp.replace(tzinfo=timezone.utc)
        return stamp.astimezone(ZoneInfo("Asia/Tehran")).strftime("%Y-%m-%d %H:%M:%S")
    except (TypeError, ValueError):
        return "نامشخص"


def send_asset_detail(symbol: str) -> None:
    """Send one asset's full saved entry plan and chart after an explicit button click."""
    symbol = str(symbol or "").strip().upper()
    if not symbol or len(symbol) > 32:
        raise ValueError("شناسه ارز برای نمایش جزئیات معتبر نیست.")
    # Match the exact canonical list used by the "لیست ۲۰ ارز" button.
    document = github_read_json("data/engine2_candidates.json")
    latest_candidates = list(document.get("selected_top_20") or document.get("selected_top_10") or [])
    candidate = next((p for p in latest_candidates if str(p.get("symbol") or "").upper() == symbol), None)
    archived_signal = False
    market_asset_known = symbol in ("PF_XBTUSD", "PF_XAUTUSD")
    if candidate is None and not market_asset_known:
        try:
            market_snapshot = _load_engine1_snapshot()
            market_asset_known = symbol in (market_snapshot.get("assets") or {})
        except Exception:
            market_asset_known = False
        try:
            archive = github_read_json("data/engine3_signal_archive.json")
            archived_signal = any(
                str(item.get("symbol") or "").upper() == symbol
                for item in (archive.get("events") or [])
            )
        except Exception:
            archived_signal = False
        if not (market_asset_known or archived_signal):
            raise ValueError(f"ارز {symbol} در آخرین فهرست بازار، فهرست موتور دوم یا آرشیو سیگنال‌ها پیدا نشد.")
    status = github_read_json("data/engine3_status.json")
    plan = next((p for p in (status.get("plans") or []) if str(p.get("symbol") or "").upper() == symbol), None)
    if plan is None and candidate is not None:
        plan = candidate
        from main import format_asset_summary
        send_report(f"📊 جزئیات {symbol}\n{format_asset_summary(plan)}\n\nبرای این ارز هنوز برنامهٔ ورود ذخیره‌شده‌ای در موتور دوم وجود ندارد.")
    elif plan is None:
        send_report(f"📊 جزئیات {symbol}\nاین نماد در گزارش بازار است؛ هنوز برنامهٔ ورود معاملاتی برای آن تعریف نشده است.")
    else:
        from main import build_entry_report
        context = status.get("market_context") or {}
        result = {
            "plans": [plan], "candidate_count": 1,
            "setup_ready_count": int(plan.get("status") in ("setup_ready", "signal_issued")),
            "planned_level_count": int(isinstance(plan.get("planned_entry", plan.get("entry")), (int, float)) and isinstance(plan.get("stop_loss"), (int, float))),
            "structural_target_count": int(bool(plan.get("targets"))),
            "fully_planned_count": int(isinstance(plan.get("planned_entry", plan.get("entry")), (int, float)) and isinstance(plan.get("stop_loss"), (int, float)) and bool(plan.get("targets"))),
            "btc_gate": status.get("btc_gate"), "checked_at": status.get("checked_at"),
        }
        send_report(build_entry_report(result, market_context=context))
    # A chart is generated and delivered only after the user presses this asset button.
    from nexus.telegram_charts import fetch_asset_charts
    images, failures = fetch_asset_charts([symbol], level_ranges=_chart_level_ranges_for_symbols([symbol]))
    payload = images.get(symbol)
    if not payload:
        reason = failures.get(symbol, "chart_unavailable")
        send_report(f"⚠️ ساخت نمودار {symbol} ناموفق بود: {reason}", include_menu=True)
        return
    response = requests.post(
        f"{API}/bot{BOT_TOKEN}/sendPhoto",
        data={"chat_id": CHAT_ID, "caption": f"نمودار درخواستی | {symbol}"},
        files={"photo": (f"{symbol}.png", BytesIO(payload), "image/png")},
        timeout=90,
    )
    response.raise_for_status()
    result = response.json()
    if not result.get("ok"):
        raise RuntimeError(f"Telegram sendPhoto failed: {result}")
    telegram_result = result.get("result") or {}
    archive_telegram_delivery(
        kind="photo", caption=f"نمودار درخواستی | {symbol}",
        telegram_result=telegram_result, image_bytes=payload,
        image_name=f"{symbol}.png", source="telegram_user_requested",
    )
    telegram("sendMessage", {"chat_id": CHAT_ID, "text": "برای بازگشت به کنترل‌ها:", "reply_markup": keyboard()})


def send_entry_points_report() -> None:
    """Render the latest complete Engine 2 plan snapshot; never start a scan from a report button."""
    try:
        status = github_read_json("data/engine3_status.json")
    except Exception as exc:
        send_report(
            "🎯 NEXUS FUTURES | گزارش دستی نقطه ورود ۲۰ ارز\n"
            f"دریافت snapshot موتور دوم ناموفق بود: {type(exc).__name__}: {str(exc)[:300]}"
        )
        return

    checked_at = status.get("checked_at")
    gate = status.get("btc_gate") or {}
    market_context_for_window = status.get("market_context") or {}
    btc_for_window = market_context_for_window.get("btc") or {}
    btc_profile = ((btc_for_window.get("regime_analysis") or {}).get("timeframes") or {}).get("1h") or {}
    btc_tf_fallback = (btc_for_window.get("timeframes") or {}).get("1h") or {}
    current_btc_direction = btc_profile.get("direction") or btc_tf_fallback.get("direction")
    # The 30M SMC permission is independent of Model B's 1H/4H trend report.
    permitted_direction = gate.get("direction")
    if (not gate.get("active")
            or permitted_direction not in ("bullish", "bearish")):
        send_report(
            "🎯 NEXUS FUTURES | نقطه ورود ارزها\n"
            "پنجرهٔ مجاز زندهٔ BTC بسته یا جهت آن نامشخص است؛ "
            "نمایش برنامه‌های ورود تا بازشدن مجدد پنجره متوقف است."
        )
        return
    age_seconds = float("inf")
    try:
        stamp = datetime.fromisoformat(str(checked_at).replace("Z", "+00:00"))
        if stamp.tzinfo is None:
            stamp = stamp.replace(tzinfo=timezone.utc)
        age_seconds = (datetime.now(timezone.utc) - stamp).total_seconds()
    except (TypeError, ValueError):
        pass

    if status.get("reason") == "engine2_handoff_stale":
        gate = status.get("btc_gate") or {}
        market_context = status.get("market_context") or {}
        from main import format_btc_regime_report_lines, format_final_direction_permission_lines
        report_header = "\n".join(
            format_final_direction_permission_lines(gate)
            + format_btc_regime_report_lines(market_context.get("btc") or {})
        )
        direction = {"bullish": "صعودی", "bearish": "نزولی"}.get(gate.get("direction"), "نامشخص")
        stage = gate.get("stage_fa", gate.get("stage", "نامشخص"))
        reason = ("خروجی موتور دوم قدیمی است" if status.get("reason") == "engine2_handoff_stale"
                  else "مجوز زندهٔ BTC بسته است")
        send_report(
            report_header + "\n"
            + "🎯 NEXUS FUTURES | وضعیت موتور دوم\n"
            + f"{reason} | جهت BTC: {direction} | مرحله: {stage}\n"
            f"آخرین بررسی: {checked_at or 'نامشخص'}\n"
            "چکر تازگی منبع: قدیمی ✗ | گزارش ورود تا دریافت handoff تازه قابل اقدام نیست.\n"
            "هیچ سیگنال جدیدی صادر نمی‌شود؛ پس از دریافت داده تازه، برنامه‌ها دوباره محاسبه می‌شوند."
        )
        return

    plans = list(status.get("plans") or [])
    expected_count = status.get("candidate_count")
    planned_level_count = status.get(
        "planned_level_count",
        sum(1 for plan in plans
            if isinstance(plan.get("entry"), (int, float))
            and isinstance(plan.get("stop_loss"), (int, float))),
    )
    structural_target_count = status.get(
        "structural_target_count",
        sum(1 for plan in plans if bool(plan.get("targets"))),
    )
    fully_planned_count = status.get(
        "fully_planned_count",
        sum(1 for plan in plans
            if isinstance(plan.get("entry"), (int, float))
            and isinstance(plan.get("stop_loss"), (int, float))
            and bool(plan.get("targets"))),
    )
    if not plans:
        market_context = status.get("market_context") or {}
        gate = status.get("btc_gate") or {}
        from main import format_btc_regime_report_lines, format_final_direction_permission_lines
        report_header = "\n".join(
            format_final_direction_permission_lines(gate)
            + format_btc_regime_report_lines(market_context.get("btc") or {})
        )
        send_report(
            report_header + "\n"
            + "🎯 NEXUS FUTURES | گزارش نقطه ورود ۲۰ ارز\n"
            + f"در آخرین snapshot موتور دوم برنامه‌ای ذخیره نشده است. تعداد اعلام‌شده: {expected_count or 0} | زمان بررسی: {checked_at or 'نامشخص'}\n"
            + ("چکر تازگی: تازه ✓" if age_seconds <= 300 and age_seconds >= -60 else "چکر تازگی: قدیمی ✗")
        )
        return

    warnings = []
    freshness = status.get("report_freshness") or {}
    freshness_limit = int(freshness.get("max_age_seconds") or 300)
    if age_seconds > freshness_limit or age_seconds < -60:
        warnings.append(
            f"⚠️ چکر تازگی: گزارش موتور دوم قدیمی است (سن {int(age_seconds)} ثانیه؛ حد مجاز {freshness_limit} ثانیه). "
            "اطلاعات فقط برای مشاهده است و مبنای ورود لحظه‌ای نیست."
        )
    else:
        warnings.append(f"چکر تازگی گزارش نقطه ورود: تازه ✓ | سن گزارش {max(0, int(age_seconds))} ثانیه")
    if freshness and freshness.get("complete") is False:
        warnings.append(
            f"⚠️ چکر تکمیل ردیف‌ها: فقط {freshness.get('published_plan_count', len(plans))} برنامه از "
            f"{freshness.get('expected_candidate_count', expected_count)} نامزد در snapshot ذخیره شده است."
        )
    levels_complete = freshness.get("levels_complete", fully_planned_count == len(plans))
    if not levels_complete:
        warnings.append(
            f"⚠️ پوشش سطوح هنوز کامل نیست: ورود+حدضرر {planned_level_count} از {len(plans)}، "
            f"هدف ساختاری {structural_target_count} از {len(plans)}، "
            f"برنامه کامل {fully_planned_count} از {len(plans)}. "
            "ردیف فاقد سطح با علت انتظار نمایش داده می‌شود و سیگنال برای آن صادر نمی‌شود."
        )
    if not isinstance(expected_count, int) or expected_count != len(plans):
        warnings.append(
            f"⚠️ snapshot ناقص است: {len(plans)} برنامه ذخیره شده از {expected_count if expected_count is not None else 'تعداد نامشخص'} نامزد."
        )

    engine2_document = None
    latest_engine1_at = None
    try:
        engine2_document = github_read_json("data/engine2_candidates.json")
    except Exception as exc:
        warnings.append(f"⚠️ دریافت فهرست جاری موتور دوم ممکن نشد ({type(exc).__name__})؛ ترتیب زیر مربوط به آخرین snapshot کامل موتور دوم است.")
    try:
        latest_engine1_at = _load_engine1_snapshot().get("generated_at")
    except Exception as exc:
        warnings.append(f"⚠️ زمان آخرین snapshot موتور اول قابل بررسی نیست ({type(exc).__name__}).")

    if engine2_document:
        source_engine1_at = engine2_document.get("source_engine1_generated_at")
        if not latest_engine1_at or source_engine1_at != latest_engine1_at:
            warnings.append(
                "⚠️ موتور دوم هنوز آخرین snapshot موتور اول را مصرف نکرده است؛ "
                f"منبع انتخاب: {source_engine1_at or 'نامشخص'} | "
                f"آخرین snapshot موتور اول: {latest_engine1_at or 'نامشخص'}."
            )
        if not _fresh_engine2_handoff(engine2_document):
            warnings.append("⚠️ منبع موتور اول/دوم قدیمی است؛ برنامه‌ها برای مشاهده نمایش داده می‌شوند و تا دریافت داده تازه نباید مبنای ورود باشند.")
        engine2_candidates = engine2_document.get("selected_top_20") or engine2_document.get("selected_top_10") or []
        identity = lambda items: [
            (str(item.get("candidate_id") or ""), str(item.get("symbol") or "").upper(),
             str(item.get("direction") or "")) for item in items
        ]
        latest_engine2_at = engine2_document.get("generated_at")
        consumed_engine2_at = status.get("source_engine2_generated_at")
        if not latest_engine2_at or consumed_engine2_at != latest_engine2_at:
            warnings.append(
                "⚠️ موتور دوم هنوز آخرین handoff موتور دوم را پردازش نکرده است؛ "
                f"منبع برنامه‌ها: {consumed_engine2_at or 'نامشخص'} | "
                f"آخرین انتخاب موتور دوم: {latest_engine2_at or 'نامشخص'}. "
                "برنامه‌های فعلی تا چرخه بعدی موتور دوم صرفاً snapshot قبلی هستند."
            )
        if (identity(engine2_candidates) != identity(plans)
                or engine2_document.get("selected_count") != len(engine2_candidates)
                or identity(engine2_candidates) != identity(engine2_document.get("active_candidates") or [])):
            warnings.append("⚠️ فهرست موتور دوم پس از snapshot موتور دوم تغییر کرده است؛ این گزارش آخرین برنامه‌های محاسبه‌شدهٔ موتور دوم را نشان می‌دهد، نه نامزدهای هنوز پردازش‌نشدهٔ چرخه جدید.")

    market_context = status.get("market_context") or {}
    btc_snapshot = market_context.get("btc") or {}
    btc_hourly = ((btc_snapshot.get("regime_analysis") or {}).get("timeframes") or {}).get("1h") or {}
    btc_h1 = (btc_snapshot.get("timeframes") or {}).get("1h") or {}
    btc_hourly_direction = btc_hourly.get("direction") or btc_h1.get("direction")
    gate = status.get("btc_gate") or {}
    permitted_direction = gate.get("direction") if gate.get("direction") in ("bullish", "bearish") else None
    if permitted_direction not in ("bullish", "bearish"):
        warnings.append("⚠️ پنجرهٔ مجاز زندهٔ BTC بسته یا نامشخص است؛ هیچ‌یک از برنامه‌ها مجوز سیگنال محسوب نمی‌شود.")
    elif any(plan.get("direction") != permitted_direction for plan in plans):
        warnings.append("⚠️ دست‌کم یک نامزد با جهت مجاز BTC هم‌جهت نیست؛ گزارش برای مشاهده حفظ شده ولی سیگنال صادر نمی‌شود.")

    from main import build_entry_report
    result = {
        "candidate_count": expected_count if isinstance(expected_count, int) else len(plans),
        "setup_ready_count": status.get("setup_ready_count", sum(1 for p in plans if p.get("status") == "setup_ready")),
        "waiting_confirmation_count": status.get("waiting_confirmation_count", sum(1 for p in plans if p.get("status") == "waiting_confirmation")),
        "planned_level_count": planned_level_count,
        "structural_target_count": structural_target_count,
        "fully_planned_count": fully_planned_count,
        "plans": plans,
        "btc_gate": gate,
    }
    report = build_entry_report(result, six_tf=None, market_context=market_context, compact=True)
    prefix = (
        "این برنامه‌ها بر پایه همان خروجی ۱۰تایی موتور دوم در snapshot موتور دوم محاسبه شده‌اند؛ هشدارهای همگام‌سازی نسخه در ادامه آمده‌اند.\n"
        f"زمان تهیه اطلاعات ستاپ و آخرین محاسبه موتور دوم: {_tehran_report_time(checked_at)} (وقت تهران)\n"
        f"زمان انتخاب فهرست موتور دوم: {_tehran_report_time(status.get('source_engine2_generated_at'))} (وقت تهران)\n"
        f"آخرین snapshot موتور اول: {_tehran_report_time(latest_engine1_at)} (وقت تهران)\n"
        f"تعداد ردیف‌های ذخیره‌شده: {len(plans)} از {expected_count if expected_count is not None else 'نامشخص'}\n"
        f"ورود+حدضرر: {planned_level_count} از {len(plans)} | هدف ساختاری: {structural_target_count} از {len(plans)} | برنامه کامل: {fully_planned_count} از {len(plans)}\n"
        f"چکر تازگی: {'تازه ✓' if age_seconds <= freshness_limit and age_seconds >= -60 else 'قدیمی ✗'} | "
        f"وضعیت تکمیل: {'کامل ✓' if len(plans) == expected_count else 'ناقص ✗'}\n"
    )
    if warnings:
        prefix += "\n".join(warnings) + "\n"
    symbols = ["PF_XAUTUSD"] + [str(p.get("symbol") or "").upper() for p in plans if p.get("symbol")]
    # Attach the coin-name buttons directly to this report's final message so
    # subsequent reports cannot overwrite or detach the original keyboard.
    report_markup = {
        "inline_keyboard": asset_buttons(symbols)["inline_keyboard"] + keyboard()["inline_keyboard"]
    }
    send_report(prefix + "\n" + report, include_menu=False, reply_markup=report_markup)
    send_asset_chart_photos(
        ["PF_XBTUSD"], "نقطه ورود ۲۰ ارز | وضعیت بیت‌کوین | پنج باکس آخر شکست نیم‌ساعته",
        include_menu=False, reply_markup=keyboard(),
    )


def send_signal_archive_report() -> None:
    try:
        archive = github_read_json("data/engine3_signal_archive.json")
    except requests.HTTPError as exc:
        if exc.response is None or exc.response.status_code != 404:
            raise
        archive = {"events": []}
    events = sorted(archive.get("events") or [], key=lambda x: x.get("signal_at") or "")

    def price_text(value: Any) -> str:
        if isinstance(value, (int, float)) and not isinstance(value, bool):
            return f"{float(value):.10g}"
        return "—"

    lines = []
    for event in events:
        direction = str(event.get("direction") or "").strip().lower()
        if direction in ("bullish", "long", "buy"):
            normalized_direction = "bullish"
        elif direction in ("bearish", "short", "sell"):
            normalized_direction = "bearish"
        else:
            continue
        symbol = str(event.get("symbol") or "").strip().upper()
        if not symbol:
            continue
        from main import format_asset_marker
        marker = format_asset_marker({
            **event, "symbol": symbol, "direction": normalized_direction,
        })
        signal_price = event.get("signal_price")
        if signal_price is None:
            signal_price = event.get("live_price")
        price_24h = event.get("price_after_24h")
        change_24h_text = "—"
        if (
            isinstance(signal_price, (int, float)) and not isinstance(signal_price, bool)
            and signal_price > 0
            and isinstance(price_24h, (int, float)) and not isinstance(price_24h, bool)
            and price_24h > 0
        ):
            change_24h_pct = (float(price_24h) / float(signal_price) - 1.0) * 100.0
            if change_24h_pct == 0:
                change_square = "⬜"
            elif (
                (direction in ("bullish", "long", "buy") and change_24h_pct > 0)
                or (direction in ("bearish", "short", "sell") and change_24h_pct < 0)
            ):
                change_square = "🟩"
            else:
                change_square = "🟥"
            change_24h_text = f"{change_square} {price_text(price_24h)} ({change_24h_pct:+.2f}%)"
        touch = str(event.get("setup_first_touch") or "").lower()
        if touch == "tp":
            touch_text = "🟩 TP (حد سود زودتر لمس شد)"
        elif touch == "sl":
            touch_text = "🟥 SL (حد ضرر زودتر لمس شد)"
        elif touch == "tp_after_history_gap":
            touch_text = "🟩 TP لمس شد؛ ترتیب قبل از شروع پایش نامشخص"
        elif touch == "sl_after_history_gap":
            touch_text = "🟥 SL لمس شد؛ ترتیب قبل از شروع پایش نامشخص"
        elif touch == "ambiguous_same_1m_candle":
            touch_text = "⚠️ هر دو حد در یک کندل یک‌دقیقه‌ای؛ ترتیب دقیق نامشخص"
        elif event.get("setup_tracking_history_gap"):
            touch_text = "⏳ در حال پایش؛ سابقه پیش از شروع این قابلیت کامل نیست"
        else:
            touch_text = "⏳ هنوز هیچ‌کدام لمس نشده"
        setup_sl = price_text(event.get("setup_stop_loss_6h"))
        setup_tp = price_text(event.get("setup_take_profit_24h"))
        lines.append(
            f"{marker} | صدور: {price_text(signal_price)}"
            f" | SL: {setup_sl} | TP: {setup_tp}"
            f" | ۱ساعت: {price_text(event.get('price_after_1h'))}"
            f" | ۶ساعت: {price_text(event.get('price_after_6h'))}"
            f" | ۱۲ساعت: {price_text(event.get('price_after_12h'))}"
            f" | ۲۴ساعت: {change_24h_text}"
            f" | اولین برخورد: {touch_text}"
        )
    if not lines:
        lines.append("هنوز سیگنال نهایی در آرشیو ثبت نشده است.")
    elif events:
        latest = events[-1]
        latest_touch = str(latest.get("setup_first_touch") or "").lower()
        latest_status = "🟩 TP؛ اولین برخورد تأییدشده" if latest_touch == "tp" else "🟥 SL؛ اولین برخورد تأییدشده" if latest_touch == "sl" else "🟩 TP؛ سابقه قبل از پایش نامشخص" if latest_touch == "tp_after_history_gap" else "🟥 SL؛ سابقه قبل از پایش نامشخص" if latest_touch == "sl_after_history_gap" else "⚠️ مبهم" if latest_touch == "ambiguous_same_1m_candle" else "⏳ پایش با سابقه ناقص" if latest.get("setup_tracking_history_gap") else "⏳ باز"
        from main import format_asset_marker
        latest_marker = format_asset_marker(latest)
        lines.extend([
            "", "آخرین سیگنال ذخیره‌شده:",
            f"{latest_marker} | SL: {price_text(latest.get('setup_stop_loss_6h'))} | TP: {price_text(latest.get('setup_take_profit_24h'))} | نتیجه اولین برخورد: {latest_status}",
        ])
    send_report("\n".join(lines))


def clear_final_signal_archive() -> int:
    """Atomically replace the final-signal archive with an empty, timestamped archive."""
    path = "data/engine3_signal_archive.json"
    url = f"{GITHUB_API}/repos/{REPO}/contents/{path}"
    headers = {
        "Authorization": f"Bearer {GITHUB_TOKEN}",
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28",
    }
    for attempt in range(6):
        current = requests.get(url, headers=headers, params={"ref": "main"}, timeout=TIMEOUT)
        if current.status_code == 404:
            previous_events = []
            sha = None
        else:
            current.raise_for_status()
            payload = current.json()
            sha = payload.get("sha")
            encoded = "".join(str(payload.get("content") or "").split())
            if not encoded and sha:
                blob = github_get(f"/repos/{REPO}/git/blobs/{sha}")
                encoded = "".join(str(blob.get("content") or "").split())
            previous = json.loads(base64.b64decode(encoded).decode("utf-8")) if encoded else {}
            if isinstance(previous, dict) and previous.get("_nexus_storage_encoding") == "gzip+base64":
                packed = base64.b64decode(previous.get("data") or "", validate=True)
                previous = json.loads(gzip.decompress(packed).decode("utf-8"))
            previous_events = list(previous.get("events") or []) if isinstance(previous, dict) else []
        cleared_at = datetime.now(timezone.utc).isoformat()
        empty_archive = {
            "schema_version": "nexus.engine3.signals.v2",
            "events": [],
            "cleared_at": cleared_at,
        }
        body = {
            "message": "Clear all saved NEXUS Engine 2 final signals",
            "content": base64.b64encode(
                json.dumps(empty_archive, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
            ).decode("ascii"),
            "branch": "main",
        }
        if sha:
            body["sha"] = sha
        saved = requests.put(url, headers=headers, json=body, timeout=TIMEOUT)
        if saved.status_code in (409, 422) and attempt < 5:
            time.sleep(0.5 * (attempt + 1))
            continue
        saved.raise_for_status()
        if not (saved.json().get("content") or {}).get("sha"):
            raise RuntimeError("GitHub پاک‌سازی آرشیو را تأیید نکرد.")
        # Cancel queued signal texts/photos as part of the same user-visible clear.
        pending_path = "data/engine3_pending_signal_deliveries.json"
        pending_url = f"{GITHUB_API}/repos/{REPO}/contents/{pending_path}"
        pending_current = requests.get(
            pending_url, headers=headers, params={"ref": "main"}, timeout=TIMEOUT
        )
        if pending_current.status_code != 404:
            pending_current.raise_for_status()
            pending_payload = pending_current.json()
            pending_sha = pending_payload.get("sha")
            empty_pending = {
                "schema_version": "nexus.engine3.pending-deliveries.v1",
                "events": [],
                "cleared_at": cleared_at,
            }
            pending_body = {
                "message": "Cancel pending NEXUS signal deliveries after archive clear",
                "content": base64.b64encode(
                    json.dumps(empty_pending, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
                ).decode("ascii"),
                "branch": "main",
            }
            if pending_sha:
                pending_body["sha"] = pending_sha
            pending_saved = requests.put(
                pending_url, headers=headers, json=pending_body, timeout=TIMEOUT
            )
            pending_saved.raise_for_status()
            if not (pending_saved.json().get("content") or {}).get("sha"):
                raise RuntimeError("پاک‌سازی صف تحویل سیگنال‌های معوق تأیید نشد.")
        return len(previous_events)
    raise RuntimeError("پاک‌سازی آرشیو به‌دلیل تغییر هم‌زمان فایل انجام نشد؛ دوباره تلاش کنید.")


def trigger_full_scan() -> None:
    # Engine 1 is a long-lived 10-minute publisher. Dispatching another Engine 1
    # run queues behind that session, so the existing Market Scan button must
    # request Engine 2's immediate full reselection from the latest fresh snapshot.
    engine1 = github_read_json("data/engine1_latest.json")
    generated_at = engine1.get("generated_at") if isinstance(engine1, dict) else None
    try:
        snapshot_time = datetime.fromisoformat(str(generated_at).replace("Z", "+00:00"))
        if snapshot_time.tzinfo is None:
            snapshot_time = snapshot_time.replace(tzinfo=timezone.utc)
        age_seconds = (datetime.now(timezone.utc) - snapshot_time.astimezone(timezone.utc)).total_seconds()
    except (TypeError, ValueError):
        raise RuntimeError("بازانتخاب انجام نشد: زمان snapshot موتور اول معتبر نیست.")
    if age_seconds < -300 or age_seconds > 15 * 60:
        raise RuntimeError(
            f"بازانتخاب انجام نشد: snapshot موتور اول تازه نیست ({int(age_seconds)} ثانیه). "
            "فهرست قبلی پاک نشد؛ پس از انتشار داده تازه دوباره اسکن بازار را بزنید."
        )
    response = requests.post(
        f"{GITHUB_API}/repos/{REPO}/actions/workflows/nexus-engine2.yml/dispatches",
        headers={
            "Authorization": f"Bearer {GITHUB_TOKEN}",
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28",
        },
        json={"ref": "main", "inputs": {"force_reselect": "true"}},
        timeout=TIMEOUT,
    )
    if response.status_code not in (201, 204):
        raise RuntimeError(f"GitHub workflow dispatch failed: {response.status_code} {response.text[:500]}")
    # Engine 2 checks Engine 1 snapshot freshness before clearing/rebuilding the list.


def _answer_callback(callback: dict[str, Any], message: str = "درخواست دریافت شد.") -> None:
    try:
        telegram("answerCallbackQuery", {
            "callback_query_id": callback["id"], "text": message[:190],
        })
    except Exception:
        # The callback token may have expired; the user-facing sendMessage below remains authoritative.
        pass


def handle_update(update: dict[str, Any]) -> bool:
    """Handle one update; acknowledge it to Telegram only after a user-visible response succeeds."""
    message_update = update.get("message") or {}
    if message_update:
        chat_id = str((message_update.get("chat") or {}).get("id", ""))
        command = (message_update.get("text") or "").strip().split(" ", 1)[0].lower()
        if chat_id == CHAT_ID and command in ("/start", "/menu"):
            telegram("sendMessage", {
                "chat_id": CHAT_ID,
                "text": "NEXUS FUTURES | کنترل اسکنر\nیکی از فرمان‌های زیر را انتخاب کنید:",
                "reply_markup": keyboard(),
            })
        return True

    callback = update.get("callback_query")
    if not callback:
        return True
    message = callback.get("message") or {}
    chat_id = str((message.get("chat") or {}).get("id", ""))
    if chat_id != CHAT_ID:
        _answer_callback(callback, "این دکمه برای این گفتگو مجاز نیست.")
        return True

    action = callback.get("data")
    # Report buttons only read the latest persisted engine snapshots. They never
    # start a scan or emit a misleading "processing" chat message.
    report_actions = {"show_top10", "engine2_filter_report", "entry_points", "signal_archive", "market_report", "current_assets", "market_window_status"}
    is_asset_detail = isinstance(action, str) and action.startswith("asset_detail|")
    _answer_callback(
        callback,
        "گزارش ذخیره‌شده در حال ارسال است." if action in report_actions
        else "درخواست بازانتخاب کامل به موتور دوم ارسال می‌شود." if action == "full_scan"
        else "تصویر و جزئیات ارز در حال ارسال است." if is_asset_detail
        else "درخواست دریافت شد.",
    )
    try:
        if is_asset_detail:
            send_asset_detail(action.split("|", 1)[1])
        elif action in ("show_top10", "show_top20"):
            send_top10_candidates()
        elif action == "engine2_filter_report":
            send_engine2_filter_report()
        elif action == "market_report":
            send_market_report()
        elif action == "current_assets":
            send_current_assets_report()
        elif action == "market_window_status":
            send_market_window_status()
        elif action == "full_scan":
            telegram("sendMessage", {"chat_id": CHAT_ID, "text": "⏳ بازانتخاب کامل فهرست ۲۰ ارز به موتور دوم سپرده شد."})
            trigger_full_scan()
            telegram("sendMessage", {
                "chat_id": CHAT_ID,
                "text": "🔄 درخواست بازانتخاب کامل فهرست ۲۰ ارز به موتور دوم ارسال شد. موتور دوم فقط از snapshot تازهٔ موتور اول استفاده می‌کند و پیش از اسکن، مجوز زندهٔ BTC را بررسی می‌کند. شرط اجباری ورود هر ارز، تشکیل ساختار ۱ساعته پس از اصلاح است: برای BUY تشکیل کف و کف‌های بالاتر همراه با شروع اولیهٔ حرکت صعودی؛ برای SELL تشکیل سقف و سقف‌های پایین‌تر همراه با شروع حرکت نزولی و تریگر هم‌جهت SQZMOM در ۱۵دقیقه. باکس حمایت/مقاومت و RSI ارز شرط اجباری ورود نیستند؛ خستگی ۱ساعتهٔ ارز همچنان در کنترل نهایی سیگنال بررسی می‌شود. ADX و ER روزانه، ۶ساعته و ۱ساعته فقط برای امتیازدهی و رتبه‌بندی‌اند و حداقل اجباری ندارند. حداکثر ۲۰ ارز برتر وارد فهرست می‌شوند و هر ارز از زمان نخستین ورود ۶۰ دقیقه فرصت صدور سیگنال دارد؛ در صورت ابطال ساختار زودتر حذف می‌شود. پایش ورود هر ۳۰ ثانیه تریگر MACD پانزده‌دقیقه و تأیید MACD پنج‌دقیقه را بررسی می‌کند؛ با عبور هر دو مرحله و کنترل نهایی BTC، خستگی ارز، حد ضرر و هدف ساختاری، سیگنال را مستقیم صادر می‌کند. پردازشگر جداگانه‌ای وجود ندارد و هیچ سفارشی اجرا نمی‌شود. پایش ورود هر ۳۰ ثانیه ابتدا تریگر MACD پانزده‌دقیقه و سپس تأیید نهایی MACD پنج‌دقیقه را بررسی می‌کند؛ با عبور هر دو مرحله و کنترل نهایی BTC، خستگی ارز، حد ضرر و هدف ساختاری، سیگنال را مستقیم صادر می‌کند. پردازشگر جداگانه‌ای وجود ندارد و هیچ سفارشی اجرا نمی‌شود.",
                "reply_markup": keyboard(),
            })
        elif action == "entry_points":
            send_entry_points_report()
        elif action == "signal_archive":
            send_signal_archive_report()
        elif action == "clear_signal_archive":
            telegram("sendMessage", {
                "chat_id": CHAT_ID,
                "text": "⚠️ تأیید پاک‌سازی آرشیو سیگنال‌های نهایی\nبا تأیید، تمام سیگنال‌های ذخیره‌شده در آرشیو حذف می‌شوند. این کار قابل بازگشت نیست و روی منطق اسکن، فهرست ارزها یا وضعیت موتورها اثری ندارد.",
                "reply_markup": {"inline_keyboard": [
                    [{"text": "بله، همه سیگنال‌ها پاک شوند", "callback_data": "confirm_clear_signal_archive"}],
                    [{"text": "انصراف", "callback_data": "cancel_clear_signal_archive"}],
                ]},
            })
        elif action == "confirm_clear_signal_archive":
            removed = clear_final_signal_archive()
            telegram("sendMessage", {
                "chat_id": CHAT_ID,
                "text": f"🗑 آرشیو سیگنال‌های نهایی پاک شد. تعداد سیگنال‌های حذف‌شده: {removed}",
                "reply_markup": keyboard(),
            })
        elif action == "cancel_clear_signal_archive":
            telegram("sendMessage", {
                "chat_id": CHAT_ID, "text": "پاک‌سازی لغو شد؛ هیچ سیگنالی حذف نشد.",
                "reply_markup": keyboard(),
            })
        else:
            telegram("sendMessage", {
                "chat_id": CHAT_ID, "text": "فرمان ناشناخته است؛ از منوی زیر استفاده کنید.",
                "reply_markup": keyboard(),
            })
        return True
    except Exception as exc:
        # Do not silently lose a click: report the actual failure and leave the update unacked if that fails.
        telegram("sendMessage", {
            "chat_id": CHAT_ID,
            "text": f"⚠️ اجرای درخواست ناموفق بود. خطا: {str(exc)[:700]}\nلطفاً دوباره دکمه را بزنید.",
            "reply_markup": keyboard(),
        })
        return True


def keyboard() -> dict[str, Any]:
    icon, label, _ = _market_window_button_state()
    return {"inline_keyboard": [
        [{"text": "₿ گزارش وضعیت فعلی بیت‌کوین", "callback_data": "current_assets"}],
        [{"text": "🌐 گزارش وضعیت بازار", "callback_data": "market_report"}],
        [{"text": "📊 لیست ۲۰ ارز", "callback_data": "show_top10"}],
        [{"text": "🔎 گزارش فیلترهای موتور دوم", "callback_data": "engine2_filter_report"}],
        [{"text": "🎯 نقطه ورود ۲۰ ارز", "callback_data": "entry_points"}],
        [{"text": "🔄 اسکن بازار / انتخاب مجدد ۲۰ ارز", "callback_data": "full_scan"}],
        [{"text": "📚 آرشیو سیگنال‌های نهایی", "callback_data": "signal_archive"}],
        [{"text": "🗑 پاک کردن سیگنال‌های نهایی", "callback_data": "clear_signal_archive"}],
        [{"text": f"{icon} {label}", "callback_data": "market_window_status"}],
    ]}



def dispatch_listener_restart() -> None:
    """Chain the next bounded GitHub Actions listener before this runner exits."""
    url = f"{GITHUB_API}/repos/{REPO}/actions/workflows/{LISTENER_WORKFLOW}/dispatches"
    headers = {
        "Authorization": f"Bearer {GITHUB_TOKEN}",
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28",
    }
    last_error: Exception | None = None
    for attempt in range(5):
        try:
            response = requests.post(
                url, headers=headers, json={"ref": "main"}, timeout=TIMEOUT,
            )
            if response.status_code in (201, 204):
                print("Telegram listener: next runner dispatched successfully.", flush=True)
                return
            if response.status_code >= 500 or response.status_code == 429:
                last_error = RuntimeError(
                    f"GitHub workflow dispatch returned HTTP {response.status_code}: {response.text[:300]}"
                )
            else:
                response.raise_for_status()
                raise RuntimeError(
                    f"GitHub workflow dispatch returned unexpected HTTP {response.status_code}: {response.text[:300]}"
                )
        except requests.RequestException as exc:
            last_error = exc
        if attempt < 4:
            delay = min(30, 2 ** (attempt + 1))
            print(f"Telegram listener: restart dispatch retry in {delay}s: {last_error}", flush=True)
            time.sleep(delay)
    raise RuntimeError(f"Could not chain the next Telegram listener runner: {last_error}")


def main() -> None:
    if not BOT_TOKEN or not CHAT_ID or not GITHUB_TOKEN:
        raise RuntimeError("Missing TELEGRAM_BOT_TOKEN, TELEGRAM_CHAT_ID, or GITHUB_TOKEN")
    allowed_updates = ["callback_query", "message"]
    # GitHub Actions uses Telegram long polling; remove any stale webhook registration
    # without discarding pending button clicks.
    telegram("deleteWebhook", {"drop_pending_updates": False})
    # Publish the controls as soon as the listener starts. Inline keyboards only
    # appear on messages that carry reply_markup; they are not a persistent bot menu.
    telegram("sendMessage", {
        "chat_id": CHAT_ID,
        "text": "NEXUS SMC | منوی کنترل ربات\\nبرای گزارش وضعیت فعلی بیت‌کوین، دکمه اول را انتخاب کنید:",
        "reply_markup": keyboard(),
        "disable_web_page_preview": True,
    })
    offset = 0
    deadline = time.monotonic() + POLL_WINDOW_SECONDS
    print("Telegram long-poll listener started; live button validation enabled", flush=True)
    # Keep a real long-poll listener alive for most of the five-minute schedule interval.
    # A zero-timeout one-shot poll exits before most users can click the Telegram menu.
    consecutive_errors = 0
    while time.monotonic() < deadline:
        try:
            pending = telegram("getUpdates", {
                "offset": offset, "timeout": LONG_POLL_SECONDS,
                "allowed_updates": allowed_updates,
            })
            consecutive_errors = 0
        except TelegramAPIError as exc:
            # Telegram returns HTTP 200 with ok=false for API conflicts. In
            # particular, error 409 means another getUpdates poller owns this bot.
            # Do not terminate the listener: back off and reclaim polling when it exits.
            if exc.method != "getUpdates" or exc.error_code not in (409, 429, 500, 502, 503, 504):
                raise
            consecutive_errors += 1
            delay = 5 if exc.error_code == 409 else min(30, 2 ** min(consecutive_errors, 5))
            print(
                f"Telegram getUpdates API error ({consecutive_errors}, {exc.error_code}); "
                f"retrying in {delay}s: {exc.description}",
                flush=True,
            )
            time.sleep(delay)
            continue
        except requests.RequestException as exc:
            consecutive_errors += 1
            delay = min(30, 2 ** min(consecutive_errors, 5))
            print(
                f"Telegram getUpdates network error ({consecutive_errors}); "
                f"retrying in {delay}s: {type(exc).__name__}: {exc}",
                flush=True,
            )
            time.sleep(delay)
            continue
        for item in sorted(pending, key=lambda value: value["update_id"]):
            try:
                handled = handle_update(item)
            except Exception as exc:
                # Keep this update pending; the next scheduled listener can retry it.
                print(
                    f"Telegram update {item.get('update_id')} failed and remains pending: "
                    f"{type(exc).__name__}: {exc}",
                    flush=True,
                )
                break
            if not handled:
                break
            offset = item["update_id"] + 1

    # Confirm the last successfully handled update before this short-lived Actions
    # listener exits. Any newer update remains pending for the next five-minute run.
    try:
        telegram("getUpdates", {
            "offset": offset, "timeout": 0, "allowed_updates": allowed_updates,
        })
    except (requests.RequestException, TelegramAPIError) as exc:
        print(f"Telegram final offset confirmation failed: {exc}", flush=True)

    # A successful bounded run always schedules its successor. If dispatch fails,
    # exit non-zero; the independent five-minute guardian will repair the gap.
    dispatch_listener_restart()


if __name__ == "__main__":
    main()
