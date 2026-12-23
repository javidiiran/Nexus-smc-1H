"""Telegram chart images for NEXUS reports: price + four compact indicator panels."""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timezone
from io import BytesIO
from math import isfinite
from typing import Any

from PIL import Image, ImageDraw, ImageFont

from .market_data import KrakenPublicClient
from .smc_breakout import candles_from_rows, build_all_smc_boxes, ob_price_bounds

WIDTH, HEIGHT = 1200, 1540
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


def _valid(candles: list[dict[str, Any]]) -> list[dict[str, Any]]:
    result = []
    for candle in candles if isinstance(candles, list) else []:
        if all(_num(candle, key) is not None for key in ("open", "high", "low", "close")):
            result.append(candle)
    return result


def render_asset_chart(
    symbol: str, candles_1h: list[dict[str, Any]],
    candles_30m: list[dict[str, Any]], candles_15m: list[dict[str, Any]],
    level_range: dict[str, Any] | None = None,
) -> bytes:
    """Render 50 hourly candles and 1h/30m/15m indicator panels into one PNG."""
    h1, m30, m15 = _valid(candles_1h)[-50:], _valid(candles_30m)[-50:], _valid(candles_15m)[-50:]
    if len(h1) < 20 or len(m30) < 15 or len(m15) < 15:
        raise ValueError(f"کندل کافی برای نمودار {symbol} موجود نیست")
    image = Image.new("RGB", (WIDTH, HEIGHT), BG)
    draw = ImageDraw.Draw(image)
    title_font, label_font, small_font = _font(34), _font(22), _font(17)
    draw.text((42, 24), f"NEXUS FUTURES  |  {symbol}", font=title_font, fill=TEXT)
    draw.text((44, 72), "50 closed 1H candles  •  SMC 15M box  •  Impulse MACD / RSI", font=small_font, fill=MUTED)

    # Price panel
    x0, x1, y0, y1 = 62, WIDTH - 38, 125, 600
    draw.rounded_rectangle((28, 108, WIDTH - 24, 620), radius=18, fill=PANEL)
    highs = [float(_num(c, "high")) for c in h1]
    lows = [float(_num(c, "low")) for c in h1]
    pmin, pmax = min(lows), max(highs)
    range_low = _num(level_range or {}, "low")
    range_high = _num(level_range or {}, "high")
    has_level_range = (
        range_low is not None and range_high is not None
        and range_low > 0 and range_high > range_low
    )
    if has_level_range:
        pmin, pmax = min(pmin, range_low), max(pmax, range_high)
    pad = max((pmax - pmin) * 0.08, abs(pmax) * 0.001)
    pmin, pmax = pmin - pad, pmax + pad
    def py(value: float) -> int:
        return int(y1 - (value - pmin) / max(pmax - pmin, 1e-12) * (y1 - y0))
    for k in range(5):
        y = y0 + k * (y1 - y0) // 4
        draw.line((x0, y, x1, y), fill=GRID, width=1)
    if has_level_range:
        range_top, range_bottom = py(range_high), py(range_low)
        shade = Image.new("RGBA", image.size, (0, 0, 0, 0))
        shade_draw = ImageDraw.Draw(shade)
        shade_draw.rectangle((x0, range_top, x1, range_bottom),
                             fill=(42, 205, 220, 28))
        image = Image.alpha_composite(image.convert("RGBA"), shade).convert("RGB")
        draw = ImageDraw.Draw(image)

    step = (x1 - x0) / len(h1)
    body_w = max(5, int(step * 0.58))
    for i, c in enumerate(h1):
        cx = int(x0 + (i + 0.5) * step)
        op, cl = float(_num(c, "open")), float(_num(c, "close"))
        hi, lo = float(_num(c, "high")), float(_num(c, "low"))
        color = GREEN if cl >= op else RED
        draw.line((cx, py(hi), cx, py(lo)), fill=color, width=2)
        top, bottom = sorted((py(op), py(cl)))
        draw.rectangle((cx - body_w // 2, top, cx + body_w // 2, max(top + 2, bottom)), fill=color)

    if has_level_range:
        range_top, range_bottom = py(range_high), py(range_low)
        draw.line((x0, range_top, x1, range_top), fill=LEVEL_RANGE, width=3)
        draw.line((x0, range_bottom, x1, range_bottom), fill=LEVEL_RANGE, width=3)
        side = str((level_range or {}).get("direction") or "").upper()
        draw.text((x0 + 8, max(y0, range_top - 23)),
                  f"ALLOWED {side} LEVEL RANGE | HIGH {range_high:.8g}",
                  font=small_font, fill=LEVEL_RANGE)
        draw.text((x0 + 8, min(y1 - 20, range_bottom + 4)),
                  f"LOW {range_low:.8g}", font=small_font, fill=LEVEL_RANGE)

    # Use the same LuxAlgo SMC box builder as Engine 1/2; display the newest
    # created 15m box without adding any SMC condition to asset selection.
    now_ms = int(datetime.now(timezone.utc).timestamp() * 1000)
    smc_candles = candles_from_rows(m15, 15 * 60, now_ms)
    historical_blocks = []
    active_blocks = build_all_smc_boxes(smc_candles, history_blocks=historical_blocks)
    source_blocks = historical_blocks or active_blocks
    blocks = []
    for kind, smc_block in source_blocks:
        low, high = ob_price_bounds(smc_block)
        blocks.append({
            "low": low, "high": high,
            "side": "bullish" if smc_block.bias == 1 else "bearish",
            "created_index": smc_block.created_index,
        })
    blocks.sort(key=lambda item: item["created_index"], reverse=True)
    if blocks:
        block = blocks[0]
        lo, hi = float(block["low"]), float(block["high"])
        if hi >= pmin and lo <= pmax:
            by1, by2 = py(min(hi, pmax)), py(max(lo, pmin))
            draw.rectangle((x0, by1, x1, by2), outline=YELLOW, width=3)
            draw.text((x0 + 8, max(y0, by1 - 24)), f"SMC 15M {block['side'].upper()} BOX", font=small_font, fill=YELLOW)
    last = float(_num(h1[-1], "close"))
    draw.text((x0, 575), f"Last 1H close: {last:.8g}   |   candles: {len(h1)}", font=small_font, fill=MUTED)

    def panel(top: int, bottom: int, title: str, left: list[float], right: list[float],
              bounds: tuple[float, float] | None = None):
        draw.rounded_rectangle((28, top - 12, WIDTH - 24, bottom + 12), radius=16, fill=PANEL)
        draw.text((48, top - 4), title, font=label_font, fill=TEXT)
        px0, px1 = 62, WIDTH - 42
        chart_top, chart_bottom = top + 36, bottom - 12
        if not left or not right:
            draw.text((px0, chart_top + 20), "Indicator data unavailable", font=small_font, fill=MUTED)
            return
        values = left[-50:] + right[-50:]
        low, high = bounds if bounds else (min(values), max(values))
        if bounds is None:
            span = max(high - low, 1e-9)
            low, high = low - span * .12, high + span * .12
        for frac in (0.25, 0.5, 0.75):
            y = int(chart_top + frac * (chart_bottom - chart_top))
            draw.line((px0, y, px1, y), fill=GRID, width=1)
        if bounds:
            for level in (30, 50, 70):
                y = int(chart_bottom - (level - low) / (high - low) * (chart_bottom - chart_top))
                if chart_top <= y <= chart_bottom:
                    draw.line((px0, y, px1, y), fill=GRID, width=1)
        def points(values):
            n = len(values[-50:])
            return [(int(px0 + i * (px1 - px0) / max(n - 1, 1)),
                     int(chart_bottom - (v - low) / max(high - low, 1e-9) * (chart_bottom - chart_top)))
                    for i, v in enumerate(values[-50:])]
        draw.line(points(left), fill=BLUE, width=3)
        draw.line(points(right), fill=YELLOW, width=3)
        draw.text((px1 - 230, top + 2), "━ line   ━ signal", font=small_font, fill=MUTED)

    h1_line, h1_signal = _impulse_pair(h1)
    rsi, rsi_signal = _rsi_pair(h1)
    m30_line, m30_signal = _impulse_pair(m30)
    m15_line, m15_signal = _impulse_pair(m15)
    panel(650, 825, "1H  •  IMPULSE MACD  (line / signal)", h1_line, h1_signal)
    panel(855, 1030, "1H  •  RSI 14  (RSI / signal)", rsi, rsi_signal, (0, 100))
    panel(1060, 1235, "30M  •  IMPULSE MACD  (line / signal)", m30_line, m30_signal)
    panel(1265, 1440, "15M  •  IMPULSE MACD  (line / signal)", m15_line, m15_signal)
    draw.text((44, 1490), "Impulse MACD: ZLEMA(34) - SMMA(34), signal SMA(9)  |  RSI: 14, signal SMA(9)",
              font=small_font, fill=MUTED)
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
    h1 = _closed_candles(client.get_candles(symbol, "1h", 72), 3600, now_ms)
    m30 = _closed_candles(client.get_candles(symbol, "30m", 36), 1800, now_ms)
    m15 = _closed_candles(client.get_candles(symbol, "15m", 18), 900, now_ms)
    return render_asset_chart(symbol, h1, m30, m15, level_range=level_range)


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
