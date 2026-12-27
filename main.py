from __future__ import annotations

from datetime import datetime, timezone
from zoneinfo import ZoneInfo
from typing import Any





TECHNICAL_TIMEFRAMES = ("5m", "15m", "30m", "1h", "4h", "1d")


def tehran_timestamp(value: str | None) -> str:
    if not value:
        return "نامشخص"
    try:
        stamp = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        if stamp.tzinfo is None:
            stamp = stamp.replace(tzinfo=timezone.utc)
        return stamp.astimezone(ZoneInfo("Asia/Tehran")).strftime("%Y-%m-%d %H:%M:%S")
    except (TypeError, ValueError):
        return "نامشخص"

def selected_list_age_minutes(scan_at: str | None, now: datetime | None = None) -> float | None:
    if not scan_at:
        return None
    try:
        formed = datetime.fromisoformat(str(scan_at).replace("Z", "+00:00"))
        if formed.tzinfo is None:
            formed = formed.replace(tzinfo=timezone.utc)
    except (TypeError, ValueError):
        return None
    current = now or datetime.now(timezone.utc)
    if current.tzinfo is None:
        current = current.replace(tzinfo=timezone.utc)
    return max(0.0, (current - formed).total_seconds() / 60.0)


def format_six_alignment_line(
    item: dict[str, Any], six_tf: dict[str, dict[str, Any]] | None = None,
) -> str:
    """Six dots show raw Technical Rating ALL direction: bullish green, bearish red."""
    symbol = str(item.get("symbol") or "")
    ratings = item.get("technical_rating") or {}
    if isinstance(ratings.get("ratings"), dict):
        ratings = ratings["ratings"]
    if not ratings and (six_tf or {}).get(symbol):
        ratings = {
            tf: ((six_tf or {}).get(symbol, {}).get(tf) or {}).get("all_rating")
            for tf in TECHNICAL_TIMEFRAMES
        }
    # Raw Technical Rating ALL direction: BUY/BULLISH=green, SELL/BEARISH=red.
    labels = {"BULLISH": "🟢", "BEARISH": "🔴", "NEUTRAL": "🟡"}
    output = [
        labels.get(str(ratings.get(timeframe) or "").upper(), "⚪")
        for timeframe in TECHNICAL_TIMEFRAMES
    ]
    return "".join(output)


def format_asset_marker(item: dict[str, Any]) -> str:
    """Canonical leading marker: doubled on the wrong side of LogReg; purple only for directional daily top 10."""
    direction = str(item.get("direction") or "").lower()
    base_circle = "🟢" if direction == "bullish" else "🔴" if direction == "bearish" else "⚪"
    log_regression = item.get("asset_1h_log_regression_midline")
    candle_position = log_regression.get("candle_position") if isinstance(log_regression, dict) else None
    opposite_side = (
        (direction == "bullish" and candle_position == "below")
        or (direction == "bearish" and candle_position == "above")
    )
    direction_marker = base_circle * 2 if opposite_side else base_circle
    priority_badge = "🟣" if item.get("daily_directional_top_10") is True else ""
    symbol = str(item.get("symbol") or "نامشخص")
    return f"{direction_marker}{priority_badge} {symbol}"


def format_asset_summary(
    item: dict[str, Any], six_tf: dict[str, dict[str, Any]] | None = None,
    include_level: bool = True,
) -> str:
    """Canonical row: direction, markers, symbol, score, fatigue, daily/hourly change and six TR-ALL dots."""
    direction = item.get("direction")
    marker = format_asset_marker(item)
    symbol = item.get("symbol", "نامشخص")
    hourly = item.get("hourly") or {}
    daily = item.get("daily") or {}
    hour_change = hourly.get("return_1h_pct")
    day_change = item.get("daily_return_24h_pct", daily.get("return_24h_pct"))
    def pct(value: Any) -> str:
        return f"{float(value):+.2f}%" if isinstance(value, (int, float)) else "ناموجود"
    dots = format_six_alignment_line(item, six_tf)
    score = item.get("score")
    score_text = f" | امتیاز: {float(score):.1f}" if isinstance(score, (int, float)) else ""
    # Engine 2 candidates persist this field under asset_1h_fatigue_guard;
    # entry plans and older snapshots use hourly_fatigue_guard.
    fatigue = item.get("hourly_fatigue_guard") or item.get("asset_1h_fatigue_guard") or {}
    fatigue_score = fatigue.get("score")
    fatigue_status = {"healthy": "سالم", "caution": "احتیاط/خارج از فهرست", "blocked": "مسدود", "unknown": "نامشخص"}.get(fatigue.get("status"), "نامشخص")
    fatigue_text = (f" | خستگی ۱H: {fatigue_score}/100 ({fatigue_status})" if isinstance(fatigue_score, (int, float)) else " | خستگی ۱H: نامشخص")
    log_regression = item.get("asset_1h_log_regression_midline")
    log_regression_text = ""
    if isinstance(log_regression, dict):
        candle_position = log_regression.get("candle_position")
        position_label = {
            "above": "بالای محور وسط",
            "below": "زیر محور وسط",
            "on": "روی محور وسط",
        }.get(candle_position, "نامشخص")
        slope_label = {
            "bullish": "مثبت و رو به بالا ↗️",
            "bearish": "منفی و رو به پایین ↘️",
            "neutral": "تقریباً افقی",
        }.get(log_regression.get("direction"), "نامشخص")
        log_regression_text = (
            f" | کندل ۱H نسبت به محور وسط Log Reg: {position_label}"
            f" | شیب خط میانی Log Reg: {slope_label}"
        )
    swing = item.get("swing_setup") or {}
    position = item.get("level_position") or swing.get("level_position") or {}
    position_labels = {
        "inside_box_range": "داخل باکس سطح/رنج",
        "inside_box_directional_start": "داخل باکس/آغاز حرکت هم‌جهت",
        "initial_directional_move": "حرکت آغازین هم‌جهت با سطح",
        "early_directional_exit": "خروج اولیه هم‌جهت از سطح",
        "counter_correction": "اصلاح خلاف جهت",
        "overextended": "بیش‌ازحد دور از سطح",
        "wrong_side": "شکست سمت مخالف سطح",
        "weak_departure": "خروج بدون حرکت هم‌جهت معتبر",
    }
    position_state = position_labels.get(position.get("state"))
    if not position_state:
        position_state = position_labels.get(swing.get("price_position"))
    level_text = f" | موقعیت نسبت به سطح ۱H: {position_state}" if include_level and position_state else ""
    extension = position.get("extension_atr", swing.get("distance_atr"))
    extension_text = (
        f" ({float(extension):.2f} ATR)"
        if include_level and isinstance(extension, (int, float)) and extension > 0 else ""
    )
    return (f"{marker}{score_text}{fatigue_text}{level_text}{extension_text} | رشد روزانه: {pct(day_change)} | "
            f"رشد ساعتی: {pct(hour_change)}{log_regression_text} | Technical Rating ALL [5m,15m,30m,1h,4h,1d]: {dots}")


def format_market_asset_summary(
    symbol: str, snapshot: dict[str, Any] | None,
    six_tf: dict[str, dict[str, Any]] | None = None,
) -> str:
    """BTC row uses the 1H regime; XAUT keeps its daily trend phase."""
    snapshot = snapshot or {}
    daily = snapshot.get("daily_trend") or {}
    frames = snapshot.get("timeframes") or {}
    h1 = frames.get("1h") or {}
    btc_hourly = ((snapshot.get("regime_analysis") or {}).get("timeframes") or {}).get("1h") or {}
    is_btc = symbol.upper() == "PF_XBTUSD"
    direction = (btc_hourly.get("direction") or h1.get("direction")) if is_btc else daily.get("direction")
    direction = {"صعودی": "bullish", "نزولی": "bearish", "خنثی": "neutral"}.get(direction, direction)
    item = {
        "symbol": symbol, "direction": direction,
        "technical_rating": snapshot.get("technical_rating") or {},
        "hourly": {"return_1h_pct": (h1.get("momentum_pct") or {}).get("1bar")},
        "daily_return_24h_pct": daily.get("return_24h_pct"),
        "hourly_fatigue_guard": snapshot.get("hourly_fatigue_guard"),
    }
    raw_stage = (btc_hourly.get("stage") or h1.get("trend_lifecycle_stage") or h1.get("trend_stage")) if is_btc else daily.get("trend_stage")
    stage_fa = {
        "developing": "ابتدای روند", "early": "ابتدای روند", "ابتدا": "ابتدای روند",
        "persistent": "میانه روند سالم", "middle": "میانه روند سالم", "میانه روند": "میانه روند سالم",
        "late_or_extended": "انتهای روند/کشیده", "late": "انتهای روند/کشیده",
        "range_or_choppy": "رنج", "range": "رنج", "neutral": "خنثی",
    }.get(raw_stage, "نامشخص")
    direction_fa = {"bullish": "صعودی", "bearish": "نزولی", "neutral": "خنثی"}.get(direction, "نامشخص")
    timeframe_label = "یک‌ساعته" if is_btc else "روزانه"
    return f"{format_asset_summary(item, six_tf)} | روند {timeframe_label}: {direction_fa} | مرحله: {stage_fa}"


def _btc_report_frame(btc: dict[str, Any], timeframe: str) -> dict[str, Any]:
    """Resolve the canonical BTC trend frame across both Nexus snapshot schemas."""
    regime = btc.get("regime") or btc.get("regime_analysis") or {}
    if timeframe == "1d":
        return btc.get("daily_trend") or btc.get("daily") or {}
    if timeframe == "4h":
        # Nexus 4H publishes its actual permission-stage assessment separately.
        return (btc.get("four_hour_trend") or btc.get("four_hour")
                or regime.get("4h") or (regime.get("timeframes") or {}).get("4h")
                or (btc.get("timeframes") or {}).get("4h") or {})
    return (regime.get("1h") or (regime.get("timeframes") or {}).get("1h")
            or (btc.get("timeframes") or {}).get("1h") or {})


def _btc_report_direction(frame: dict[str, Any]) -> str:
    raw = frame.get("direction_fa") or frame.get("direction")
    return {"bullish": "صعودی", "bearish": "نزولی", "neutral": "خنثی",
            "صعودی": "صعودی", "نزولی": "نزولی", "خنثی": "خنثی"}.get(raw, "نامشخص")


def _btc_report_stage(frame: dict[str, Any]) -> str:
    raw = (frame.get("stage") or frame.get("trend_stage")
           or frame.get("trend_lifecycle_stage"))
    normalized = {
        "developing": "ابتدای روند", "early": "ابتدای روند", "early_trend": "ابتدای روند",
        "persistent": "میانهٔ روند", "middle": "میانهٔ روند", "mid": "میانهٔ روند",
        "late_or_extended": "انتهای روند", "late": "انتهای روند",
        "range_or_choppy": "رنج", "range": "رنج", "neutral": "رنج",
        "transition": "رنج", "mixed": "رنج", "strong_trend": "میانهٔ روند",
    }
    if raw in normalized:
        return normalized[raw]
    for key in ("trend_stage_fa", "stage_fa", "trend_lifecycle_stage_fa"):
        value = frame.get(key)
        if isinstance(value, str) and value:
            return value
    return "رنج"


def format_btc_regime_report_lines(btc: dict[str, Any] | None, include_smc: bool = False) -> list[str]:
    """Always show BTC daily, 4H and 1H direction plus lifecycle stage, in that order."""
    btc_data = btc or {}
    lines = []
    for timeframe, label in (("1d", "روزانه"), ("4h", "چهارساعته"), ("1h", "یک‌ساعته")):
        frame = _btc_report_frame(btc_data, timeframe)
        lines.append(
            f"روند {label} BTC: {_btc_report_direction(frame)} | مرحله: {_btc_report_stage(frame)}"
        )
    return lines


def format_final_direction_permission_lines(
    gate: dict[str, Any] | None,
) -> list[str]:
    """Show the actual scanner BTC gate, not a direction inferred from a different timeframe."""
    gate = gate or {}
    active = gate.get("active")
    direction = (
        {"bullish": "صعودی", "bearish": "نزولی"}.get(gate.get("direction"), "بدون جهت مجاز")
        if active is True else "بدون جهت مجاز"
    )
    timeframe = str(gate.get("timeframe") or "").lower()
    timeframe_label = {"30m": "نیم‌ساعته", "1h": "یک‌ساعته", "4h": "چهارساعته", "1d": "روزانه"}.get(timeframe, "نامشخص")
    status = "فعال" if active is True and direction != "بدون جهت مجاز" else "بسته" if active is False else "نامشخص"
    stage = gate.get("stage_fa") or _btc_report_stage({"stage": gate.get("stage")})
    return [
        f"جهت مجاز نهایی برای کل فهرست: {direction} | مجوز {timeframe_label} BTC: {status} | مرحله مجوز: {stage}"
    ]


def build_market_context_header(
    context: dict[str, Any] | None,
    six_tf: dict[str, dict[str, Any]] | None = None,
    btc_gate: dict[str, Any] | None = None,
) -> list[str]:
    """Shared report header: final list permission, then BTC 1D/4H/1H context."""
    context = context or {}
    market = context.get("market") or {}
    btc = context.get("btc") or {}
    gate = btc_gate or context.get("btc_gate") or {}
    state = market.get("market_state", market.get("regime", "range"))
    state_label = {
        "strong_bullish": "صعودی قدرتمند",
        "strong_bearish": "نزولی قدرتمند",
        "range": "رنج بازار؛ مجوز جهت‌دار فقط با روند معتبر BTC",
    }.get(state, "رنج بازار؛ مجوز جهت‌دار فقط با روند معتبر BTC")
    return [
        *format_final_direction_permission_lines(gate),
        *format_btc_regime_report_lines(btc),
        "🌍 وضعیت بازار و روند غالب",
        f"بازار: {state_label} | پهنا: صعودی {market.get('bullish_count', 0)} "
        f"({market.get('bullish_pct', 0)}%)، نزولی {market.get('bearish_count', 0)} "
        f"({market.get('bearish_pct', 0)}%)، خنثی {market.get('neutral_count', 0)}",
        "━━ وضعیت بیت‌کوین (BTC) ━━",
        format_market_asset_summary("PF_XBTUSD", btc, six_tf),
        "━━ وضعیت طلا (XAUT) ━━",
        format_market_asset_summary("PF_XAUTUSD", (context.get("assets") or {}).get("PF_XAUTUSD"), six_tf),
        "",
    ]


def build_engine1_report(
    context: dict[str, Any],
    six_tf: dict[str, dict[str, Any]] | None = None,
    btc_gate: dict[str, Any] | None = None,
) -> str:
    market = context.get("market") or {}
    btc = context.get("btc") or {}
    lines = [
        *format_final_direction_permission_lines(btc_gate or context.get("btc_gate")),
        *format_btc_regime_report_lines(btc),
        "🌐 NEXUS FUTURES | موتور اول: گزارش هوشمندی بازار",
        "✅ اسکن موتور اول کامل شد.",
        f"زمان تولید: {context.get('generated_at', 'نامشخص')}",
        f"تعداد قراردادهای دائمی: {market.get('perpetual_universe_count', 0)}",
        f"داده 1H معتبر: {market.get('contracts_with_sufficient_1h_data', 0)} | داده ناکافی: {market.get('contracts_without_sufficient_1h_data', 0)}",
        f"جهت غالب بازار: {('صعودی قدرتمند' if market.get('market_state', market.get('regime')) == 'strong_bullish' else 'نزولی قدرتمند' if market.get('market_state', market.get('regime')) == 'strong_bearish' else 'بدون جهت غالب / رنج')}",
        f"مرحله روند بازار: {('روند صعودی قدرتمند' if market.get('market_phase') == 'strong_bullish_trend' else 'روند نزولی قدرتمند' if market.get('market_phase') == 'strong_bearish_trend' else 'رنج یا گذار')}",
        f"پهنای بازار: صعودی {market.get('bullish_count', 0)} ({market.get('bullish_pct', 0)}%) | نزولی {market.get('bearish_count', 0)} ({market.get('bearish_pct', 0)}%) | خنثی {market.get('neutral_count', 0)}",
        "",
        "BTC:",
        format_market_asset_summary("PF_XBTUSD", btc, six_tf),
        "طلا XAUT:",
        format_market_asset_summary("PF_XAUTUSD", (context.get("assets") or {}).get("PF_XAUTUSD"), six_tf),
        "",
        "رهبران قدرت نسبی در برابر BTC:",
    ]
    for item in (context.get("leaders") or [])[:15]:
        lines.append(format_asset_summary(item, six_tf))
    lines.extend(["", "این موتور فقط وضعیت و زمینه بازار را تحلیل می‌کند و سیگنال ورود صادر نمی‌کند."])
    return "\n".join(lines)


def build_market_state_change_report(
    previous_state: str,
    context: dict[str, Any],
    six_tf: dict[str, dict[str, Any]],
    btc_gate: dict[str, Any] | None = None,
) -> str:
    market = context.get("market") or {}
    current_state = market.get("market_state", market.get("regime", "range"))
    labels = {
        "strong_bullish": "صعودی قدرتمند",
        "strong_bearish": "نزولی قدرتمند",
        "range": "رنج / بدون جهت غالب",
    }
    btc = context.get("btc") or {}
    xaut = (context.get("assets") or {}).get("PF_XAUTUSD") or {}
    bullish_pct = float(market.get("bullish_pct") or 0.0)
    bearish_pct = float(market.get("bearish_pct") or 0.0)
    net_breadth = bullish_pct - bearish_pct
    universe_count = market.get("perpetual_universe_count", 0)
    return "\n".join([
        *format_final_direction_permission_lines(btc_gate or context.get("btc_gate")),
        *format_btc_regime_report_lines(btc),
        "🔔 NEXUS FUTURES | تغییر وضعیت رژیم بازار",
        f"وضعیت قبلی: {labels.get(previous_state, previous_state)}",
        f"وضعیت جدید: {labels.get(current_state, current_state)}",
        f"زمان تشخیص: {context.get('generated_at', 'نامشخص')}",
        "",
        "📊 شاخص‌های عددی بازار:",
        f"تعداد قراردادهای بررسی‌شده: {universe_count}",
        f"پهنای صعودی: {market.get('bullish_count', 0)} ({bullish_pct:.1f}%) | پهنای نزولی: {market.get('bearish_count', 0)} ({bearish_pct:.1f}%) | خنثی: {market.get('neutral_count', 0)}",
        f"شاخص خالص پهنای بازار (صعودی منهای نزولی): {net_breadth:+.1f} واحد درصد",
        "",
        "بیت‌کوین (BTC):",
        format_market_asset_summary("PF_XBTUSD", btc, six_tf),
        "",
        "طلا (XAUT):",
        format_market_asset_summary("PF_XAUTUSD", xaut, six_tf),
        "",
        "این پیام فقط هنگام تغییر واقعی یکی از سه وضعیت بازار ارسال می‌شود.",
    ])


def build_telegram_report(
    ranked: dict[str, Any],
    six_tf: dict[str, dict[str, Any]] | None = None,
    market_context: dict[str, Any] | None = None,
    previous_scan_at: str | None = None,
) -> str:
    """Create the Engine 2 report with the actual permission followed by BTC 1D/4H/1H context."""
    selected = ranked.get("selected_top_10") or ranked.get("selected_top_20") or []
    market = (market_context or {}).get("market") or {}
    btc = (market_context or {}).get("btc") or {}
    gate = ranked.get("btc_gate") or (market_context or {}).get("btc_gate") or {}
    timeframe = str(gate.get("timeframe") or "30m").lower()
    permitted_direction = gate.get("direction") if gate.get("active") is True else None
    permitted_direction = {"صعودی": "bullish", "نزولی": "bearish"}.get(
        permitted_direction, permitted_direction
    )
    if permitted_direction in ("bullish", "bearish"):
        selected = [item for item in selected if item.get("direction") == permitted_direction]
    else:
        selected = []
    xaut = ((market_context or {}).get("assets") or {}).get("PF_XAUTUSD") or {}
    previous_age = selected_list_age_minutes(previous_scan_at)
    if previous_age is not None and previous_age > 30:
        previous_scan_text = (
            f"⚠️ فهرست قبلی {previous_age:.0f} دقیقه عمر داشت و از حد ۳۰ دقیقه عبور کرده بود؛ "
            "در این چرخه از نو اسکن و جایگزین شد."
        )
    elif previous_age is not None:
        previous_scan_text = f"فهرست قبلی در این چرخه به‌روزرسانی شد؛ عمر پیش از بازسازی: {previous_age:.0f} دقیقه."
    else:
        previous_scan_text = "این نخستین فهرست ثبت‌شده است یا زمان فهرست قبلی موجود نیست."
    permission_timeframe = {"30m": "نیم‌ساعته", "1h": "یک‌ساعته", "4h": "چهارساعته", "1d": "روزانه"}.get(timeframe, "نامشخص")
    lines = [
        *format_final_direction_permission_lines(gate),
        *format_btc_regime_report_lines(btc),
        "🧠 NEXUS FUTURES | گزارش مغز روند",
        "━━ بیت‌کوین (BTC) ━━",
        format_market_asset_summary("PF_XBTUSD", btc, six_tf),
        "━━ طلا (XAUT) ━━",
        format_market_asset_summary("PF_XAUTUSD", xaut, six_tf),
        "🌍 نمای کلی بازار",
        f"جهت غالب بازار: {('صعودی قدرتمند' if market.get('market_state', market.get('regime')) == 'strong_bullish' else 'نزولی قدرتمند' if market.get('market_state', market.get('regime')) == 'strong_bearish' else 'بدون جهت غالب / رنج')}",
        f"مرحله روند بازار: {('روند صعودی قدرتمند' if market.get('market_phase') == 'strong_bullish_trend' else 'روند نزولی قدرتمند' if market.get('market_phase') == 'strong_bearish_trend' else 'رنج یا گذار')}",
        f"پهنای بازار: صعودی {market.get('bullish_count', 0)} ({market.get('bullish_pct', 0)}%) | نزولی {market.get('bearish_count', 0)} ({market.get('bearish_pct', 0)}%) | خنثی {market.get('neutral_count', 0)}",
        f"زمان تشکیل فهرست جدید (تهران): {tehran_timestamp(ranked.get('generated_at'))}",
        previous_scan_text,
        "",
        f"ارزیابی کل بازار: {ranked.get('universe_count', 0)} ارز | واجد شرایط: {ranked.get('eligible_count', 0)} | انتخاب نهایی: {len(selected)} از ۱۰",
        "مجوز اصلی انتخاب فهرست فقط بر اساس پنجرهٔ معتبر نیم‌ساعتهٔ BTC و دو کنترل تأییدی یک‌ساعته است؛ روند Model B در 1H/4H/1D صرفاً برای گزارش نگهداری می‌شود. بسته‌بودن هر شرط، دادهٔ قدیمی یا جهت نامشخص، انتخاب را متوقف می‌کند. همهٔ ارزهای منتخب باید دقیقاً هم‌جهت با مجوز BTC باشند.",
        "توجه: این فهرست نامزد بررسی ورود است، نه دستور معامله.",
        "",
        "📋 فهرست ده ارز منتخب:",
    ]
    if not selected:
        lines.append("امروز ارزی واجد شرایط انتخاب نشد؛ برای تکمیل فهرست، ارز رنج یا فرسوده اضافه نشده است.")
    for item in selected:
        lines.append(format_asset_summary(item, six_tf))
    lines.extend([
        "Technical Rating ALL فقط با شش دایره جهت‌دار نمایش داده می‌شود: 5m، 15m، 30m، 1h، 4h، 1d.",
        "موتور دوم فهرست نامزدها را انتخاب می‌کند؛ برنامه ورود هر نامزد در دکمه مستقل «نقطه ورود» ارائه می‌شود.",
    ])
    return "\n".join(lines)


def build_entry_report(
    result: dict[str, Any],
    six_tf: dict[str, dict[str, Any]] | None = None,
    market_context: dict[str, Any] | None = None,
    compact: bool = False,
) -> str:
    plans = list(result.get("plans") or [])
    btc_hourly = (((((market_context or {}).get("btc") or {}).get("regime_analysis") or {}).get("timeframes") or {}).get("1h") or {})
    hourly_direction = {"bullish": "صعودی", "bearish": "نزولی",
                        "neutral": "خنثی", "صعودی": "صعودی", "نزولی": "نزولی"}.get(
                            btc_hourly.get("direction"), "نامشخص")
    btc_permission = (result.get("btc_gate") or {}).get("direction")
    permission_label = {"bullish": "صعودی", "bearish": "نزولی"}.get(btc_permission, "بسته/نامشخص")
    lines = build_market_context_header(market_context, six_tf, result.get("btc_gate")) + [
        "🎯 NEXUS FUTURES | موتور دوم: ستاپ معاملاتی همه نامزدها",
        f"زمان محاسبه و به‌روزرسانی ستاپ‌ها (تهران): {result.get('checked_at_tehran') or tehran_timestamp(result.get('checked_at'))}",
    ]
    # Final entry is ordered: a closed-candle 15m MACD trigger, then a
    # closed-candle 5m MACD confirmation. 1m is diagnostic only.
    if plans:
        lines.extend([
            "📊 وضعیت تریگر ۱۵ دقیقه و تأیید نهایی ۵ دقیقه هر ارز",
            "ابتدا شیب دو نوک آخر هیستوگرام MACD در ۱۵M و سپس در ۵M باید هم‌جهت شود.",
        ])
        for index, plan in enumerate(plans, 1):
            passed_15m = bool((plan.get("15m_trigger") or {}).get("confirmed", False))
            passed_5m = bool((plan.get("5m_alignment") or {}).get("confirmed", False))
            lines.append(f"{index}) {format_asset_summary(plan, six_tf, include_level=not compact)}")
            lines.append(
                f"تریگر ۱۵M: {'✓' if passed_15m else '✗'}"
                f" | تأیید نهایی ۵M: {'✓ تأیید شد' if passed_5m and passed_15m else '✗ در انتظار'}"
            )
        lines.append("")
    if compact:
        return "\n".join(lines)
    lines.extend([
        f"نامزدهای بررسی‌شده: {result.get('candidate_count', len(plans))} | ردیف‌های برنامه: {len(plans)} | ورود+حدضرر: {result.get('planned_level_count', 0)}/{len(plans)} | هدف ساختاری: {result.get('structural_target_count', 0)}/{len(plans)} | برنامه کامل: {result.get('fully_planned_count', 0)}/{len(plans)} | ستاپ‌های آماده نهایی: {result.get('setup_ready_count', 0)}",
        f"روند روزانه و ۴H هم‌جهت شرط ورود ارز به فهرست است؛ هنگام صدور نیز RSI و خستگی یک‌ساعتهٔ ارز با داده تازه دوباره کنترل می‌شوند.",
        "برای هر نامزد، نقطه ورود بهینه، محدوده برنامه‌ریزی، حد ضرر ساختاری ۱۵ دقیقه و اهداف ساختاری ۱ ساعته پیش از تریگر محاسبه می‌شوند.",
        *(["تریگر ورود به‌ترتیب با شیب دو نوک آخر هیستوگرام MACD در کندل بسته‌شدهٔ ۱۵ دقیقه آغاز می‌شود و فقط پس از تأیید هم‌جهت کندل بسته‌شدهٔ ۵ دقیقه سیگنال صادر می‌شود؛ ۱M شرط ورود نیست. مجوز زنده BTC و خستگی یک‌ساعتهٔ ارز نیز باید برقرار باشد."] if plans else []),
        "حد ضرر معتبر باید پشت سویینگ ۱۵M و دست‌کم یک هدف معتبر باید از سقف/کف ساختاری واقعی ۱H باشد؛ نبود یا نامعتبر بودن هرکدام صدور نهایی را متوقف می‌کند. نسبت سود به ریسک و زیان مارجین در 10x اطلاعاتی‌اند؛ لمس محدوده برنامه‌ریزی شرط ورود نیست.",
        "ترتیب ارزها دقیقاً مطابق فهرست موتور دوم است؛ اگر کمتر از ۱۰ ارز واجد شرایط باشند، فهرست با ارز نامعتبر پُر نمی‌شود.",
        "",
    ])

    final_signal_plan = next(
        (item for item in plans if item.get("status") in ("setup_ready", "signal_issued")
         or item.get("signal_gate_status") == "signal_issued"),
        None,
    )
    if final_signal_plan:
        current_btc_direction = {"bullish": "صعودی", "bearish": "نزولی"}.get(
            final_signal_plan.get("btc_direction_current")
            or (final_signal_plan.get("btc_gate") or {}).get("direction"), hourly_direction
        )
        lines.insert(0, f"جهت فعلی BTC هنگام صدور سیگنال: {current_btc_direction}")
    if not plans:
        lines.append("در آخرین snapshot موتور دوم برنامه‌ای برای نمایش وجود ندارد؛ وضعیت مجوز BTC و تازگی handoff موتور دوم را بررسی کنید.")
        return "\n".join(lines)

    lines.append("📋 برنامه معاملاتی اولیه و وضعیت تأیید هر ارز")
    status_labels = {
        "setup_ready": "سیگنال نهایی صادر شده",
        "waiting_confirmation": "در انتظار مرحله بعدی تأیید",
        "insufficient_data": "داده ناکافی",
        "data_fetch_failed": "خطای دریافت داده از Kraken",
        "invalidated": "شرط ساختاری/جهتی نامعتبر",
        "blocked_fatigue": "مسدود توسط محافظ خستگی/برگشت ۱H",
        "expired": "منقضی",
        "signal_issued": "سیگنال نهایی صادر شده",
        "no_setup": "ستاپ تشکیل نشده",
    }
    gate_labels = {
        "waiting_for_15m_trigger": "منتظر شیب هم‌جهت دو نوک آخر هیستوگرام MACD پانزده‌دقیقه",
        "waiting_for_5m_trigger": "منتظر شیب هم‌جهت دو نوک آخر هیستوگرام MACD پنج‌دقیقه",
        "waiting_for_5m_alignment": "منتظر شیب هم‌جهت دو نوک آخر هیستوگرام MACD پنج‌دقیقه",
        "waiting_for_1m_trend_alignment": "۱۵ و ۵ دقیقه تأیید؛ منتظر شیب هم‌جهت دو نوک آخر هیستوگرام MACD یک‌دقیقه",
        "waiting_for_asset_1h_trend_alignment": "منتظر کنترل زندهٔ یک‌ساعتهٔ ارز و ماندن قیمت در باکس اصلی 1H",
        "waiting_for_asset_4h_trend_alignment": "وضعیت قدیمی؛ شرط فعال صدور نیست",
        "waiting_for_final_btc_gate": "تمام شروط فنی تکمیل؛ منتظر مجوز زندهٔ BTC از SMC نیم‌ساعته و دو کنترل یک‌ساعته",
        "waiting_for_btc_1h_direction": "وضعیت قدیمی؛ مجوز نهایی از SMC نیم‌ساعته و دو کنترل 1H می‌آید",
        "waiting_for_valid_live_risk_geometry": "سه تأیید فنی و مجوز BTC کامل؛ حد ضرر ۱۵M یا هدف ساختاری ۱H معتبر نیست",
        "swing_box_exit": "قیمت از محدوده ثابت باکس خارج شده است",
        "level_departure_invalid": "قیمت بیش از حد از سطح دور شده یا حرکت وارد اصلاح خلاف جهت شده؛ نامزد حذف شد",
        "hourly_fatigue_guard_blocked": "خستگی/نشانه برگشت یک‌ساعته؛ صدور سیگنال متوقف شد",
        "three_technical_confirmations_and_btc_1h_alignment": "وضعیت قدیمی؛ سیگنال فقط با مجوز زندهٔ BTC صادر می‌شود",
        "waiting_for_structural_target": "هدف ساختاری معتبر هنوز پیدا نشده",
        "waiting_for_15m_swing": "کف/سقف حفاظتی معتبر ۱۵ دقیقه هنوز در دسترس نیست",
        "waiting_for_valid_live_entry_price": "قیمت زنده خارج از محدوده معتبر بین حد ضرر و هدف است؛ ورود بازار فعلاً معتبر نیست",
        "live_ticker_unavailable": "قیمت زنده از Kraken در دسترس نیست",
        "invalidated": "شرط ساختاری یا جهت بازار نقض شده",
        "signal_issued": "سیگنال نهایی صادر شده",
        "one_hour_duplicate_signal_cooldown": "سیگنال مشابه همین ارز و جهت در یک ساعت اخیر صادر شده؛ نامزد و برنامه ورود حفظ شده و فقط صدور مجدد موقتاً متوقف است",
    }
    for index, plan in enumerate(plans, 1):
        status = str(plan.get("status") or "unknown")
        side = "خرید (BUY)" if plan.get("side") == "long" else "فروش (SELL)" if plan.get("side") == "short" else "بدون جهت"
        lines.append("")
        lines.append(f"{index}) {format_asset_summary(plan, six_tf)}")
        signal_direction = {"bullish": "صعودی", "bearish": "نزولی"}.get(
            plan.get("direction"), "خنثی"
        )
        lines.append(
            f"جهت سیگنال: {signal_direction} ({side}) | "
            f"جهت مجاز BTC از SMC 30M: {permission_label} | "
            f"روند Model B یک‌ساعته BTC: {hourly_direction} | مرحله: {_btc_report_stage(btc_hourly)}"
        )
        lines.append(f"وضعیت: {status_labels.get(status, 'در حال پایش')}")
        planned_entry = plan.get("planned_entry", plan.get("entry"))
        zone = plan.get("planned_entry_zone") or plan.get("entry_zone") or {}
        if isinstance(planned_entry, (int, float)):
            zone_low = zone.get("low", planned_entry)
            zone_high = zone.get("high", planned_entry)
            lines.append(f"ورود بهینه اولیه: {planned_entry:.8g} | محدوده برنامه‌ریزی: {zone_low:.8g} تا {zone_high:.8g}")
        reference = plan.get("current_reference_price")
        live = plan.get("live_price")
        if isinstance(reference, (int, float)):
            lines.append(f"قیمت مرجع فعلی محاسبه: {reference:.8g}" +
                         (f" | قیمت زنده فعلی: {live:.8g}" if isinstance(live, (int, float)) else ""))
        stop = plan.get("stop_loss")
        stop_level = plan.get("stop_structure_level_15m")
        if isinstance(stop, (int, float)):
            lines.append(f"حد ضرر ساختاری ۱۵M: {stop:.8g}" +
                         (f" | سطح کف/سقف مبنا: {stop_level:.8g}" if isinstance(stop_level, (int, float)) else ""))
        else:
            lines.append("حد ضرر: هنوز کف/سقف معتبر ۱۵ دقیقه قابل محاسبه نیست.")
        targets = plan.get("targets") or {}
        target_text = " | ".join(
            f"TP{i}: {targets[key]:.8g}" for i, key in enumerate(("tp1", "tp2", "tp3", "tp4"), 1)
            if isinstance(targets.get(key), (int, float))
        )
        lines.append(f"اهداف ساختاری ۱H: {target_text or 'مقاومت/حمایت ساختاری معتبر در سمت معامله هنوز شناسایی نشده است.'}")
        if isinstance(plan.get("risk_pct_price"), (int, float)):
            lines.append(f"ریسک تا حد ضرر: {plan['risk_pct_price']:.3f}% قیمت | زیان مارجین در 10x: {plan.get('margin_loss_pct_at_recommended_leverage', 0):.2f}%")
        rr = plan.get("risk_reward") or {}
        if rr:
            lines.append("نسبت سود به ریسک: " + " | ".join(f"{key.upper()} {value:.2f}R" for key, value in rr.items()))
        lines.append(f"وضعیت تریگر: {gate_labels.get(str(plan.get('signal_gate_status')), str(plan.get('signal_gate_status') or plan.get('reason') or 'در انتظار بررسی'))}")
        checks = plan.get("condition_status") or {}
        signal_is_final = status == "signal_issued" or plan.get("signal_gate_status") == "signal_issued"
        trigger_data = plan.get("15m_trigger") or {}
        align5_data = plan.get("5m_alignment") or {}
        trigger_ok = bool(trigger_data.get("confirmed", signal_is_final))
        align5_ok = bool(align5_data.get("confirmed", signal_is_final))
        lines.append(
            "تأییدهای مرحله‌ای: تریگر ۱۵M " + ("✓" if trigger_ok else "…")
            + " | تأیید نهایی ۵M " + ("✓" if align5_ok and trigger_ok else "…")
        )
        lines.append(
            "آخرین وضعیت تحقق: "
            + ("تریگر ۱۵M ✓" if trigger_ok else "عدم تریگر ۱۵M ✗")
            + " | " + ("تأیید نهایی ۵M ✓" if align5_ok and trigger_ok else "عدم تأیید نهایی ۵M ✗")
        )
        lines.append(
            "اعتبار ورود بازار: "
            + ("✓ قیمت زنده معتبر" if checks.get("live_market_entry_validated", plan.get("live_entry_confirmed", signal_is_final))
               else "✗ هنوز تأیید نشده")
            + " | هدف ساختاری: "
            + ("✓" if checks.get("structural_target_available", bool(plan.get("targets"))) else "✗")
            + " | حد ضرر: "
            + ("✓" if checks.get("protective_stop_available", isinstance(plan.get("stop_loss"), (int, float))) else "✗")
        )
        lines.append(
            "مجوز نهایی BTC: "
            + ("فعال و هم‌جهت ✓" if checks.get("btc_direction_matches", signal_is_final) else
               "بسته/ناهم‌جهت ✗")
        )
        if plan.get("entry_status") == "live_market_entry_confirmed":
            lines.append(f"قیمت ورود نهایی بازار: {plan.get('live_entry_price', plan.get('entry'))}")
        if status == "insufficient_data":
            lines.append("دادهٔ کافی برای محاسبهٔ معتبر سطوح ورود موجود نیست.")
        elif status == "data_fetch_failed":
            lines.append("داده کندل از Kraken دریافت نشد؛ در این چرخه ستاپ محاسبه نشده است.")
        if plan.get("reason"):
            reason_fa = {
                "The provisional entry is not safely beyond the 15M protective stop.": "ورود برنامه‌ریزی‌شده در سمت امن حد ضرر ساختاری ۱۵ دقیقه قرار ندارد؛ ستاپ رد شد.",
                "No intact 1H structural target exists beyond the provisional entry.": "هدف ساختاری معتبر ۱ ساعته در سمت معامله پیدا نشد؛ تا تعیین هدف، سیگنال صادر نمی‌شود.",
                "15M structural stop exceeds the 30% margin-risk ceiling at 10x.": "وضعیت قدیمی؛ سقف ۳۰٪ مارجین شرط فعال صدور نهایی نیست و فاصله ریسک فقط گزارش می‌شود.",
                "1H trend or inherited 4H context no longer supports this direction.": "وضعیت قدیمی؛ روند ۱H/۴H خود ارز شرط مستقل پذیرش یا صدور نهایی نیست.",
            }.get(str(plan["reason"]), str(plan["reason"]))
            lines.append(f"توضیح: {reason_fa}")
        if plan.get("signal_gate_reason") and plan.get("signal_gate_reason") != plan.get("reason"):
            lines.append(f"توضیح وضعیت دروازه: {plan['signal_gate_reason']}")
    return "\n".join(lines)
