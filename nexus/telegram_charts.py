"""Telegram chart images for NEXUS reports: price + four compact indicator panels."""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timezone
from io import BytesIO
from math import exp, isfinite, log
from typing import Any

from PIL import Image, ImageDraw, ImageFont

from .market_data import KrakenPublicClient
from .smc_breakout import (
    candles_from_rows, build_all_smc_boxes, ob_price_bounds,
    first_post_creation_breakout,
)

WIDTH, HEIGHT = 1200, 1860
TRADINGVIEW_VISIBLE_CANDLES = 20
TRADINGVIEW_PANEL_HEIGHT = 235
BTC_SYMBOL = "PF_XBTUSD"
LEVEL_BOX_CANDLES = 15
SMC_BOX_CANDLES = 10
SMC_15M_BOX_CANDLES = 7
BG = (13, 19, 30)
PANEL = (20, 29, 43)
GRID = (48, 61, 78)
TEXT = (225, 233, 243)
MUTED = (145, 160, 179)
GREEN = (42, 205, 132)
RED = (239, 91, 103)
BLUE = (83, 163, 245)
YELLOW = (242, 190, 83)
LEVEL_RANGE = (42, 205, 220)


def _font(size: int):
    try:
        return ImageFont.truetype("DejaVuSans.ttf", size)
    except OSError:
        return ImageFont.load_default()


def _num(c: dict[str, Any], key: str) -> float | None:
    try:
        value = float(c.get(key))
        return value if isfinite(value) else None
    except (TypeError, ValueError, OverflowError):
        return None


def _ema(values: list[float], period: int) -> list[float]:
    if not values:
        return []
    alpha = 2.0 / (period + 1.0)
    out = [values[0]]
    for value in values[1:]:
        out.append(alpha * value + (1 - alpha) * out[-1])
    return out


def _sma(values: list[float], period: int) -> list[float]:
    out = []
    for i in range(len(values)):
        window = values[max(0, i - period + 1):i + 1]
        out.append(sum(window) / len(window))
    return out


def _smma(values: list[float], period: int) -> list[float]:
    if not values:
        return []
    out = [values[0]]
    for value in values[1:]:
        out.append((out[-1] * (period - 1) + value) / period)
    return out


def _zlema(values: list[float], period: int) -> list[float]:
    lag = max(0, (period - 1) // 2)
    adjusted = [v + (v - values[max(0, i - lag)]) for i, v in enumerate(values)]
    return _ema(adjusted, period)


def _impulse_pair(candles: list[dict[str, Any]]) -> tuple[list[float], list[float]]:
    closes = [_num(c, "close") for c in candles]
    highs = [_num(c, "high") for c in candles]
    lows = [_num(c, "low") for c in candles]
    if not closes or any(v is None for v in closes + highs + lows):
        return [], []
    source = [(float(h) + float(l) + float(c)) / 3 for h, l, c in zip(highs, lows, closes)]
    line = [a - b for a, b in zip(_zlema(source, 34), _smma(source, 34))]
    return line, _sma(line, 9)


def _rsi_pair(candles: list[dict[str, Any]]) -> tuple[list[float], list[float]]:
    closes = [_num(c, "close") for c in candles]
    if len(closes) < 2 or any(v is None for v in closes):
        return [], []
    gains, losses = [0.0], [0.0]
    for a, b in zip(closes, closes[1:]):
        change = float(b) - float(a)
        gains.append(max(change, 0.0))
        losses.append(max(-change, 0.0))
    avg_gain, avg_loss = _smma(gains, 14), _smma(losses, 14)
    rsi = [50.0 if g + l == 0 else 100.0 if l == 0 else 100 - 100 / (1 + g / l)
           for g, l in zip(avg_gain, avg_loss)]
    return rsi, _sma(rsi, 9)



def _wavetrend_pair(candles: list[dict[str, Any]]) -> tuple[list[float], list[float]]:
    """WaveTrend WT_X core: EMA(HLC3,10), CI, EMA(CI,21), signal SMA(4)."""
    highs = [_num(c, "high") for c in candles]
    lows = [_num(c, "low") for c in candles]
    closes = [_num(c, "close") for c in candles]
    if not candles or any(v is None for v in highs + lows + closes):
        return [], []
    ap = [
        (float(h) + float(l) + float(cl)) / 3.0
        for h, l, cl in zip(highs, lows, closes)
    ]
    esa = _ema(ap, 10)
    deviation = _ema([abs(value - average) for value, average in zip(ap, esa)], 10)
    ci = [
        (value - average) / (0.015 * dev) if dev > 1e-12 else 0.0
        for value, average, dev in zip(ap, esa, deviation)
    ]
    wt1 = _ema(ci, 21)
    return wt1, _sma(wt1, 4)



def _log_regression_channel(
    candles: list[dict[str, Any]], length: int = 300, width: float = 1.5,
) -> tuple[list[float], list[float], list[float], list[float], list[float]]:
    """BigBeluga-style log regression channel with RSI(14) mapped onto price."""
    sample = candles[-length:]
    closes = [_num(c, "close") for c in sample]
    if len(closes) < 3 or any(value is None or value <= 0 for value in closes):
        return [], [], [], [], []
    logs = [log(float(value)) for value in closes]
    n = len(logs)
    xs = list(range(n))
    mean_x = sum(xs) / n
    mean_y = sum(logs) / n
    denom = sum((x - mean_x) ** 2 for x in xs)
    slope = sum((x - mean_x) * (y - mean_y) for x, y in zip(xs, logs)) / denom if denom else 0.0
    intercept = mean_y - slope * mean_x
    fitted = [intercept + slope * x for x in xs]
    residual_std = (sum((y - fit) ** 2 for y, fit in zip(logs, fitted)) / n) ** 0.5
    upper = [exp(value + width * residual_std) for value in fitted]
    middle = [exp(value) for value in fitted]
    lower = [exp(value - width * residual_std) for value in fitted]
    rsi, _ = _rsi_pair(sample)
    rsi_signal = _sma(rsi, 14)
    oscillator = [
        lo + (hi - lo) * (value - 30.0) / 40.0
        for lo, hi, value in zip(lower, upper, rsi)
    ]
    signal = [
        lo + (hi - lo) * (value - 30.0) / 40.0
        for lo, hi, value in zip(lower, upper, rsi_signal)
    ]
    return upper, middle, lower, oscillator, signal

def _recent_smc_breakouts(
    candles: list[dict[str, Any]], now_ms: int, limit: int = 1,
    timeframe_seconds: int = 30 * 60,
) -> list[dict[str, Any]]:
    """Return the newest first-close breakout from the symbol's own timeframe SMC boxes."""
    smc_candles = candles_from_rows(candles, timeframe_seconds, now_ms)
    if len(smc_candles) < 202:
        return []
    history_blocks = []
    build_all_smc_boxes(smc_candles, history_blocks=history_blocks)
    events = []
    for kind, block in history_blocks:
        breakout = first_post_creation_breakout(block, smc_candles)
        if breakout is None:
            continue
        index, direction = breakout
        low, high = ob_price_bounds(block)
        candle = smc_candles[index]
        events.append({
            "kind": kind,
            "direction": direction,
            "low": low,
            "high": high,
            "close": candle.close,
            "candle_time": candle.time,
            "creation_time": smc_candles[block.created_index].time,
            "source_time": smc_candles[block.source_index].time,
        })
    events.sort(key=lambda item: (
        -item["candle_time"], -item["creation_time"], item["low"],
    ))
    return events[:max(1, int(limit))]


def _latest_calculated_level_range(
    candles_1h: list[dict[str, Any]], candles_15m: list[dict[str, Any]],
) -> dict[str, Any] | None:
    """Reuse Engine 2's exact 15m box discovery for BTC/XAUT and any symbol without a saved box."""
    if len(candles_1h) < 55 or len(candles_15m) < 80:
        return None
    price = _num(candles_15m[-1], "close")
    if price is None or price <= 0:
        return None
    try:
        from .engine2 import _hourly_trend_direction, _quarter_hour_swing_zone
        direction = _hourly_trend_direction(candles_1h)
        directions = [direction] if direction in ("bullish", "bearish") else ["bullish", "bearish"]
        asset = {"discovery_15m_candles": candles_15m, "last_price": price}
        zones = []
        for candidate_direction in directions:
            zone = _quarter_hour_swing_zone(
                asset, candidate_direction, require_price_inside=False,
            )
            if zone.get("qualified") is True:
                zones.append(zone)
        if not zones:
            return None
        chosen = max(zones, key=lambda item: float(item.get("selection_score") or 0.0))
        return {
            "low": float(chosen["zone_low"]),
            "high": float(chosen["zone_high"]),
            "direction": "BUY" if chosen.get("location") == "15m_support" else "SELL",
            "source": "latest_engine2_15m_level_discovery",
            "price_inside_box": bool(chosen.get("level_position", {}).get("eligible")),
        }
    except Exception:
        return None


def _draw_smc_breakout_boxes(
    image: Image.Image, events: list[dict[str, Any]], chart_x_for_time: Any,
    price_to_y: Any, pmin: float, pmax: float,
    x0: int, x1: int, y0: int, y1: int, step: float,
    box_length_hours: float = 5.0, timeframe_label: str = "30M",
) -> tuple[Image.Image, int]:
    """Draw the latest symbol-specific SMC box; preserve it even after price leaves the zone."""
    drawn = 0
    for number, event in enumerate(events, start=1):
        low, high = float(event["low"]), float(event["high"])
        if high < pmin:
            top_box, bottom_box = y1 - 14, y1 - 2
        elif low > pmax:
            top_box, bottom_box = y0 + 2, y0 + 14
        else:
            top_box = max(y0, min(y1, price_to_y(high)))
            bottom_box = max(y0, min(y1, price_to_y(low)))
            if bottom_box - top_box < 8:
                center = (top_box + bottom_box) // 2
                top_box = max(y0, center - 4)
                bottom_box = min(y1, top_box + 8)
                top_box = max(y0, bottom_box - 8)

        bullish = str(event.get("direction") or "").upper() == "BUY"
        color = GREEN if bullish else RED
        left = max(x0, min(x1, chart_x_for_time(int(event["creation_time"]))))
        breakout_x = max(x0, min(x1, chart_x_for_time(int(event["candle_time"]))))
        if breakout_x < left:
            left, breakout_x = breakout_x, left
        right_edge = min(x1, max(left + 4, int(left + box_length_hours * step)))
        box_layer = Image.new("RGBA", image.size, (0, 0, 0, 0))
        box_draw = ImageDraw.Draw(box_layer)
        box_draw.rectangle(
            (left, top_box, right_edge, bottom_box),
            fill=(*color, 34), outline=(*color, 245), width=4,
        )
        image = Image.alpha_composite(image.convert("RGBA"), box_layer).convert("RGB")
        draw = ImageDraw.Draw(image)
        label_y = max(y0, min(y1 - 16, top_box + 2))
        draw.text((left + 5, label_y), f"{timeframe_label} {'BUY' if bullish else 'SELL'}",
                  font=_font(12), fill=color)
        drawn += 1
    return image, drawn


def _draw_wavetrend_two_lines(
    draw: ImageDraw.ImageDraw, wt1: list[float], wt2: list[float],
    x0: int, x1: int, y0: int, y1: int, low: float, high: float,
) -> None:
    """Draw exactly two continuous, thick WaveTrend lines: WT1 green and WT2 red."""
    def points(values: list[float]) -> list[tuple[int, int]]:
        return [
            (int(x0 + i * (x1 - x0) / max(len(values) - 1, 1)),
             int(y1 - (value - low) / max(high - low, 1e-9) * (y1 - y0)))
            for i, value in enumerate(values)
        ]
    draw.line(points(wt1), fill=GREEN, width=5)
    draw.line(points(wt2), fill=RED, width=5)


def _valid(candles: list[dict[str, Any]]) -> list[dict[str, Any]]:
    result = []
    for candle in candles if isinstance(candles, list) else []:
        if all(_num(candle, key) is not None for key in ("open", "high", "low", "close")):
            result.append(candle)
    return result


def _chart_candle_windows(
    candles_1h: list[dict[str, Any]], candles_30m: list[dict[str, Any]],
    candles_15m: list[dict[str, Any]],
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], list[dict[str, Any]]]:
    """Return image windows: 120x1H, 240x30M and 50x15M."""
    return _valid(candles_1h)[-120:], _valid(candles_30m)[-240:], _valid(candles_15m)[-50:]


def _fallback_tradingview_chart_png(
    bars: list[dict[str, Any]], symbol: str, width: int, height: int,
) -> bytes:
    """Draw a readable local candlestick + close-line chart if TradingView JS fails."""
    canvas = Image.new("RGB", (width, height), (20, 29, 43))
    draw = ImageDraw.Draw(canvas)
    left, right, top, bottom = 54, width - 58, 24, height - 28
    highs = [bar["high"] for bar in bars]
    lows = [bar["low"] for bar in bars]
    pmin, pmax = min(lows), max(highs)
    padding = max((pmax - pmin) * 0.08, abs(pmax) * 0.0005, 1e-12)
    pmin, pmax = pmin - padding, pmax + padding
    def y(value: float) -> int:
        return int(bottom - (value - pmin) / max(pmax - pmin, 1e-12) * (bottom - top))
    for i in range(5):
        gy = top + i * (bottom - top) // 4
        draw.line((left, gy, right, gy), fill=(48, 61, 78), width=1)
    step = (right - left) / max(len(bars), 1)
    body_width = max(3, int(step * 0.62))
    close_points = []
    for i, bar in enumerate(bars):
        cx = int(left + (i + 0.5) * step)
        color = (42, 205, 132) if bar["close"] >= bar["open"] else (239, 91, 103)
        draw.line((cx, y(bar["high"]), cx, y(bar["low"])), fill=color, width=2)
        upper, lower = sorted((y(bar["open"]), y(bar["close"])))
        draw.rectangle((cx - body_width // 2, upper, cx + body_width // 2, max(upper + 2, lower)), fill=color)
        close_points.append((cx, y(bar["close"])))
    if len(close_points) > 1:
        draw.line(close_points, fill=(83, 163, 245), width=2)
    draw.text((left, 4), f"{symbol} | 1H | LAST {len(bars)} CLOSED CANDLES", fill=(225, 233, 243), font=_font(12))
    output = BytesIO()
    canvas.save(output, format="PNG", optimize=True)
    return output.getvalue()


def _tradingview_chart_png(
    candles: list[dict[str, Any]], symbol: str,
    width: int = 1110, height: int = 187,
) -> bytes:
    """Render exactly the last 20 closed 1H candles with TradingView; fall back locally if CDN fails."""
    sample = _valid(candles)[-TRADINGVIEW_VISIBLE_CANDLES:]
    bars = []
    previous_time = None
    for candle in sample:
        stamp = _num(candle, "time")
        if stamp is None:
            continue
        stamp = int(stamp / 1000) if stamp > 10_000_000_000 else int(stamp)
        if previous_time is not None and stamp <= previous_time:
            continue
        values = {key: _num(candle, key) for key in ("open", "high", "low", "close")}
        if any(value is None for value in values.values()):
            continue
        bars.append({"time": stamp, **{key: float(value) for key, value in values.items()}})
        previous_time = stamp
    if len(bars) < TRADINGVIEW_VISIBLE_CANDLES:
        raise ValueError(
            f"برای نمودار TradingView نماد {symbol} دقیقاً {TRADINGVIEW_VISIBLE_CANDLES} کندل بسته‌شده لازم است؛ "
            f"فقط {len(bars)} کندل معتبر موجود است."
        )

    import json
    from playwright.sync_api import sync_playwright
    data = json.dumps(bars, separators=(",", ":"))
    safe_symbol = json.dumps(str(symbol))
    html = f"""<!doctype html>
<html><head><meta charset="utf-8"><style>
html,body{{margin:0;padding:0;width:{width}px;height:{height}px;overflow:hidden;background:#141d2b}}
#chart{{position:relative;width:{width}px;height:{height}px;background:#141d2b}}
#caption{{position:absolute;right:8px;top:3px;z-index:5;color:#91a0b3;font:11px Arial,sans-serif;background:rgba(20,29,43,.85);padding:3px 6px}}
</style></head><body>
<div id="chart"><div id="caption">TradingView Lightweight Charts™ · <span id="symbol"></span></div></div>
<script src="https://unpkg.com/lightweight-charts@4.2.2/dist/lightweight-charts.standalone.production.js"></script>
<script>
window.__chartReady = false;
const data = {data};
document.getElementById("symbol").textContent = {safe_symbol};
if (window.LightweightCharts) {{
 const chart = LightweightCharts.createChart(document.getElementById("chart"), {{
  width:{width},height:{height},layout:{{background:{{color:"#141d2b"}},textColor:"#91a0b3",fontFamily:"Arial"}},
  grid:{{vertLines:{{color:"#303d4e"}},horzLines:{{color:"#303d4e"}}}},
  rightPriceScale:{{borderColor:"#303d4e",scaleMargins:{{top:0.12,bottom:0.12}}}},
  timeScale:{{borderColor:"#303d4e",timeVisible:true,secondsVisible:false,rightOffset:2,barSpacing:15,minBarSpacing:8}},
  crosshair:{{vertLine:{{color:"#60758b"}},horzLine:{{color:"#60758b"}}}},handleScroll:false,handleScale:false
 }});
 const series=chart.addCandlestickSeries({{upColor:"#2acd84",downColor:"#ef5b67",borderUpColor:"#2acd84",borderDownColor:"#ef5b67",wickUpColor:"#2acd84",wickDownColor:"#ef5b67"}});
 series.setData(data);
 const closeLine=chart.addLineSeries({{color:"#53a3f5",lineWidth:2,lastValueVisible:true,priceLineVisible:false}});
 closeLine.setData(data.map(item=>({{time:item.time,value:item.close}})));
 chart.timeScale().fitContent();
 window.__chartReady=true;
}}
</script></body></html>"""
    try:
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch(headless=True, args=["--no-sandbox"])
            try:
                page = browser.new_page(viewport={"width": width, "height": height}, device_scale_factor=1)
                page.set_content(html, wait_until="load", timeout=45000)
                page.wait_for_function("window.__chartReady === true", timeout=12000)
                page.evaluate("""() => new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve)))""")
                png = page.locator("#chart").screenshot(type="png", timeout=15000)
                rendered = Image.open(BytesIO(png)).convert("RGB")
                if rendered.width != width or rendered.height != height or len(set(rendered.getdata())) < 8:
                    raise RuntimeError("TradingView chart rendered blank or incomplete")
                return png
            finally:
                browser.close()
    except Exception:
        return _fallback_tradingview_chart_png(bars, symbol, width, height)


def render_asset_chart(
    symbol: str, candles_1h: list[dict[str, Any]],
    candles_30m: list[dict[str, Any]], candles_15m: list[dict[str, Any]],
    level_range: dict[str, Any] | None = None,
    btc_candles_1h: list[dict[str, Any]] | None = None,
    btc_candles_30m: list[dict[str, Any]] | None = None,
) -> bytes:
    """Render only 1H Trend View panels: BTC and this asset, each with 20 closed candles."""
    # All other chart panels are intentionally excluded from Telegram signal images.
    h1_all = _valid(candles_1h)
    is_btc = str(symbol).upper() == BTC_SYMBOL
    btc_h1_all = h1_all if is_btc else _valid(btc_candles_1h or [])
    if len(h1_all) < TRADINGVIEW_VISIBLE_CANDLES:
        raise ValueError(
            f"کندل یک‌ساعته کافی برای نمودار {symbol} موجود نیست؛ "
            f"حداقل {TRADINGVIEW_VISIBLE_CANDLES} کندل بسته‌شده لازم است."
        )
    if not is_btc and len(btc_h1_all) < TRADINGVIEW_VISIBLE_CANDLES:
        raise ValueError("کندل یک‌ساعته کافی برای نمودار TradingView بیت‌کوین موجود نیست")

    image_height = 480 if is_btc else 900
    image = Image.new("RGB", (WIDTH, image_height), BG)
    draw = ImageDraw.Draw(image)
    title_font, label_font, small_font = _font(32), _font(22), _font(16)
    draw.text((42, 20), f"NEXUS TREND VIEW  |  {symbol}", font=title_font, fill=TEXT)
    draw.text((44, 62), "ONLY 1H TREND VIEWS  •  LAST 20 CLOSED CANDLES", font=small_font, fill=MUTED)

    def trend_view_panel(top: int, bottom: int, chart_symbol: str,
                         candles_for_chart: list[dict[str, Any]]) -> None:
        draw.rounded_rectangle((28, top, WIDTH - 24, bottom), radius=18, fill=PANEL)
        draw.text((48, top + 12),
                  f"{chart_symbol}  •  TREND VIEW 1H  •  LAST 20 CANDLES",
                  font=label_font, fill=TEXT)

        chart_height = 205
        chart_bytes = _tradingview_chart_png(
            candles_for_chart[-TRADINGVIEW_VISIBLE_CANDLES:],
            chart_symbol, width=1110, height=chart_height,
        )
        chart_image = Image.open(BytesIO(chart_bytes)).convert("RGB")
        image.paste(chart_image, (45, top + 48))

        # WT_X is part of the Trend View: calculate on full 1H history,
        # but plot exactly the same last 20 closed candles as the price chart.
        wt1_all, wt2_all = _wavetrend_pair(candles_for_chart)
        wt1, wt2 = wt1_all[-TRADINGVIEW_VISIBLE_CANDLES:], wt2_all[-TRADINGVIEW_VISIBLE_CANDLES:]
        wt_title_y = top + 265
        draw.text((48, wt_title_y),
                  f"{chart_symbol}  •  WT_X  •  WT1 / WT2  •  LAST 20",
                  font=small_font, fill=TEXT)
        osc_left, osc_right = 62, WIDTH - 42
        osc_top, osc_bottom = top + 292, bottom - 24
        if len(wt1) < 2 or len(wt2) < 2:
            draw.text((osc_left, osc_top + 8), "WaveTrend data unavailable",
                      font=small_font, fill=MUTED)
            return
        lo = min(wt1 + wt2 + [-53.0, 0.0, 53.0])
        hi = max(wt1 + wt2 + [-53.0, 0.0, 53.0])
        pad = max((hi - lo) * 0.08, 1.0)
        lo, hi = lo - pad, hi + pad
        def wy(value: float) -> int:
            return int(osc_bottom - (value - lo) / max(hi - lo, 1e-9) * (osc_bottom - osc_top))
        for level, color in ((53.0, RED), (0.0, GRID), (-53.0, GREEN)):
            yy = wy(level)
            if osc_top <= yy <= osc_bottom:
                draw.line((osc_left, yy, osc_right, yy), fill=color, width=1)
        _draw_wavetrend_two_lines(
            draw, wt1, wt2, osc_left, osc_right, osc_top, osc_bottom, lo, hi,
        )

    if is_btc:
        trend_view_panel(82, 455, BTC_SYMBOL, btc_h1_all)
    else:
        trend_view_panel(82, 455, BTC_SYMBOL, btc_h1_all)
        trend_view_panel(495, 868, str(symbol).upper(), h1_all)

    output = BytesIO()
    image.save(output, format="PNG", optimize=True)
    return output.getvalue()

def fetch_asset_chart(
    symbol: str, client: KrakenPublicClient | None = None,
    level_range: dict[str, Any] | None = None,
) -> bytes:
    client = client or KrakenPublicClient(timeout=20, workers=3)
    from .engine1 import _closed_candles
    now_ms = int(datetime.now(timezone.utc).timestamp() * 1000)
    h1 = _closed_candles(client.get_candles(symbol, "1h", 480), 3600, now_ms)
    btc_h1 = None
    if str(symbol).upper() != BTC_SYMBOL:
        btc_h1 = _closed_candles(client.get_candles(BTC_SYMBOL, "1h", 480), 3600, now_ms)
    # Signal images contain only the asset/BTC 1H Trend Views; no lower-TF chart data is fetched.
    return render_asset_chart(
        symbol, h1, [], [], btc_candles_1h=btc_h1,
    )


def fetch_asset_charts(
    symbols: list[str], level_ranges: dict[str, dict[str, Any]] | None = None,
) -> tuple[dict[str, bytes], dict[str, str]]:
    """Fetch and render one chart per unique symbol with bounded parallelism."""
    unique = list(dict.fromkeys(str(s).upper() for s in symbols if s))
    images: dict[str, bytes] = {}
    failures: dict[str, str] = {}
    level_ranges = level_ranges or {}
    def build(symbol: str):
        return symbol, fetch_asset_chart(symbol, level_range=level_ranges.get(symbol))
    with ThreadPoolExecutor(max_workers=6) as pool:
        futures = {pool.submit(build, symbol): symbol for symbol in unique}
        for future in as_completed(futures):
            symbol = futures[future]
            try:
                key, payload = future.result()
                images[key] = payload
            except Exception as exc:
                failures[symbol] = f"{type(exc).__name__}: {str(exc)[:180]}"
    return images, failures
