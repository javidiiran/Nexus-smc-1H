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

WIDTH, HEIGHT = 1200, 1660
BG = (13, 19, 30)
PANEL = (20, 29, 43)
GRID = (48, 61, 78)
TEXT = (225, 233, 243)
MUTED = (145, 160, 179)
GREEN = (42, 205, 132)
RED = (239, 91, 103)
BLUE = (83, 163, 245)
YELLOW = (242, 190, 83)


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


def _macd_histogram(candles: list[dict[str, Any]]) -> list[float]:
    """Standard MACD(12,26,9) histogram, matching Engine 3's closed-candle logic."""
    closes = [_num(c, "close") for c in candles]
    if len(closes) < 36 or any(value is None for value in closes):
        return []
    fast, slow = _ema([float(v) for v in closes], 12), _ema([float(v) for v in closes], 26)
    line = [a - b for a, b in zip(fast[-len(slow):], slow)]
    signal = _ema(line, 9)
    offset = len(line) - len(signal)
    return [line[offset + i] - signal[i] for i in range(len(signal))]


LIGHT_GREEN = (116, 224, 169)
LIGHT_RED = (255, 145, 153)


def _macd_histogram_color(value: float, previous: float) -> tuple[int, int, int]:
    """Four-color MACD histogram palette identical to Engine 3 trigger semantics."""
    if value > 0 and value > previous:
        return GREEN
    if value > 0 and value < previous:
        return LIGHT_GREEN
    if value < 0 and value < previous:
        return RED
    if value < 0 and value > previous:
        return LIGHT_RED
    return MUTED


def render_asset_chart(
    symbol: str, candles_1h: list[dict[str, Any]],
    candles_15m: list[dict[str, Any]], candles_5m: list[dict[str, Any]],
    candles_1m: list[dict[str, Any]],
) -> bytes:
    """Render 1h price/indicators, five SMC boxes, and 15m/5m/1m MACD histograms."""
    h1 = _valid(candles_1h)[-50:]
    m15_history = _valid(candles_15m)
    m15 = m15_history[-50:]
    m5 = _valid(candles_5m)
    m1 = _valid(candles_1m)
    if len(h1) < 20 or min(len(m15), len(m5), len(m1)) < 36:
        raise ValueError(f"کندل کافی برای نمودار {symbol} موجود نیست")
    # Use the exact LuxAlgo SMC box builder used by Engine 1/2, not a
    # separate chart-only approximation. Select the five newest created boxes
    # across internal and swing structures from the full fetched 7-day history.
    now_ms = int(datetime.now(timezone.utc).timestamp() * 1000)
    smc_candles = candles_from_rows(m15_history, 15 * 60, now_ms)
    active_blocks = []
    historical_blocks = []
    active_blocks = build_all_smc_boxes(
        smc_candles, history_blocks=historical_blocks,
    )
    # Charts show the five most recently CREATED SMC boxes, not only boxes
    # that remain active today. A later mitigation must not make BTC's chart
    # appear to have no SMC history.
    source_blocks = historical_blocks or active_blocks
    blocks = []
    for kind, block in source_blocks:
        low, high = ob_price_bounds(block)
        source_time = smc_candles[block.source_index].time
        creation_time = smc_candles[block.created_index].time
        blocks.append({
            "time": source_time, "source_time": source_time,
            "creation_time": creation_time, "side": "bullish" if block.bias == 1 else "bearish",
            "kind": kind, "low": low, "high": high,
        })
    blocks.sort(
        key=lambda item: (item["creation_time"], item["source_time"]),
        reverse=True,
    )
    blocks = blocks[:5]
    image = Image.new("RGB", (WIDTH, HEIGHT), BG)
    draw = ImageDraw.Draw(image)
    title_font, label_font, small_font = _font(34), _font(22), _font(17)
    draw.text((42, 24), f"NEXUS FUTURES  |  {symbol}", font=title_font, fill=TEXT)
    draw.text((44, 72), "50 closed 1H candles  •  latest 5 SMC 15M boxes  •  MACD histogram 15M / 5M / 1M", font=small_font, fill=MUTED)

    # Price panel
    x0, x1, y0, y1 = 62, WIDTH - 38, 125, 600
    draw.rounded_rectangle((28, 108, WIDTH - 24, 620), radius=18, fill=PANEL)
    highs = [float(_num(c, "high")) for c in h1]
    lows = [float(_num(c, "low")) for c in h1]
    box_lows = [float(block["low"]) for block in blocks]
    box_highs = [float(block["high"]) for block in blocks]
    pmin = min(lows + box_lows) if box_lows else min(lows)
    pmax = max(highs + box_highs) if box_highs else max(highs)
    pad = max((pmax - pmin) * 0.08, abs(pmax) * 0.001)
    pmin, pmax = pmin - pad, pmax + pad
    def py(value: float) -> int:
        return int(y1 - (value - pmin) / max(pmax - pmin, 1e-12) * (y1 - y0))
    for k in range(5):
        y = y0 + k * (y1 - y0) // 4
        draw.line((x0, y, x1, y), fill=GRID, width=1)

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

    # Overlay the five newest confirmed 15m SMC order blocks on the 1h price pane.
    first_time = _num(h1[0], "time")
    last_time = _num(h1[-1], "time")
    if first_time is not None and last_time is not None:
        if first_time > 100_000_000_000:
            first_time /= 1000.0
        if last_time > 100_000_000_000:
            last_time /= 1000.0
    else:
        first_time = last_time = None
    for rank, block in enumerate(blocks, 1):
        lo, hi = float(block["low"]), float(block["high"])
        if hi < pmin or lo > pmax:
            continue
        source_time = _num(block, "source_time")
        if source_time is None:
            source_time = _num(block, "time")
        if source_time is not None and source_time > 100_000_000_000:
            source_time /= 1000.0
        if source_time is not None and first_time is not None and last_time is not None and last_time > first_time:
            start_x = int(x0 + max(0.0, min(1.0, (source_time - first_time) / (last_time - first_time + 3600.0))) * (x1 - x0))
        else:
            start_x = x0
        box_top, box_bottom = py(min(hi, pmax)), py(max(lo, pmin))
        bullish = str(block.get("side") or "").lower() == "bullish"
        box_color = GREEN if bullish else RED
        shade = Image.new("RGBA", image.size, (0, 0, 0, 0))
        shade_draw = ImageDraw.Draw(shade)
        shade_draw.rectangle((start_x, box_top, x1, box_bottom),
                             fill=(*box_color, 24), outline=(*box_color, 175), width=2)
        image = Image.alpha_composite(image.convert("RGBA"), shade).convert("RGB")
        draw = ImageDraw.Draw(image)
        draw.rectangle((start_x, box_top, x1, box_bottom), outline=box_color, width=2)
        label_y = min(y1 - 20, max(y0, box_top - 21 + (rank - 1) * 18))
        label_x = min(x1 - 210, max(x0 + 4, start_x + 5))
        side_label = "BUY" if bullish else "SELL"
        draw.text((label_x, label_y),
                  f"SMC 15M #{rank} {side_label}  {lo:.6g}-{hi:.6g}",
                  font=small_font, fill=box_color)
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

    def histogram_panel(top: int, bottom: int, title: str, candles: list[dict[str, Any]]):
        draw.rounded_rectangle((28, top - 8, WIDTH - 24, bottom + 8), radius=16, fill=PANEL)
        draw.text((48, top), title, font=label_font, fill=TEXT)
        values = _macd_histogram(candles)[-50:]
        px0, px1 = 62, WIDTH - 42
        chart_top, chart_bottom = top + 34, bottom - 10
        if len(values) < 3:
            draw.text((px0, chart_top + 20), "MACD data unavailable", font=small_font, fill=MUTED)
            return
        max_abs = max(max(abs(v) for v in values), 1e-12)
        zero_y = (chart_top + chart_bottom) // 2
        draw.line((px0, zero_y, px1, zero_y), fill=TEXT, width=1)
        step = (px1 - px0) / len(values)
        bar_w = max(3, int(step * 0.66))
        for i, value in enumerate(values):
            previous = values[i - 1] if i else value
            color = _macd_histogram_color(value, previous)
            height = int(abs(value) / max_abs * ((chart_bottom - chart_top) * 0.43))
            cx = int(px0 + (i + 0.5) * step)
            y = zero_y - height if value >= 0 else zero_y + height
            draw.rectangle((cx - bar_w // 2, min(y, zero_y), cx + bar_w // 2,
                            max(y, zero_y) + (1 if height == 0 else 0)), fill=color)

    h1_line, h1_signal = _impulse_pair(h1)
    rsi, rsi_signal = _rsi_pair(h1)
    panel(650, 825, "1H  •  IMPULSE MACD  (line / signal)", h1_line, h1_signal)
    panel(855, 1030, "1H  •  RSI 14  (RSI / signal)", rsi, rsi_signal, (0, 100))
    histogram_panel(1050, 1220, "15M  •  MACD HISTOGRAM  (12, 26, 9)", m15)
    histogram_panel(1235, 1405, "5M  •  MACD HISTOGRAM  (12, 26, 9)", m5)
    histogram_panel(1420, 1590, "1M  •  MACD HISTOGRAM  (12, 26, 9)", m1)
    draw.text((44, 1625), "MACD histogram: EMA(12) - EMA(26) - EMA(9) signal  |  four colors show zero-line side and momentum direction",
              font=small_font, fill=MUTED)
    output = BytesIO()
    image.save(output, format="PNG", optimize=True)
    return output.getvalue()


def fetch_asset_chart(
    symbol: str, client: KrakenPublicClient | None = None,
) -> bytes:
    client = client or KrakenPublicClient(timeout=20, workers=3)
    from .engine1 import _closed_candles
    now_ms = int(datetime.now(timezone.utc).timestamp() * 1000)
    h1 = _closed_candles(client.get_candles(symbol, "1h", 72), 3600, now_ms)
    # Seven days of closed 15m candles provide enough ATR warm-up and
    # structure history to select the five newest SMC boxes consistently.
    m15 = _closed_candles(client.get_candles(symbol, "15m", 168), 900, now_ms)
    m5 = _closed_candles(client.get_candles(symbol, "5m", 36), 300, now_ms)
    m1 = _closed_candles(client.get_candles(symbol, "1m", 12), 60, now_ms)
    return render_asset_chart(symbol, h1, m15, m5, m1)


def fetch_asset_charts(
    symbols: list[str],
) -> tuple[dict[str, bytes], dict[str, str]]:
    """Fetch and render one chart per unique symbol with bounded parallelism."""
    unique = list(dict.fromkeys(str(s).upper() for s in symbols if s))
    images: dict[str, bytes] = {}
    failures: dict[str, str] = {}
    def build(symbol: str):
        return symbol, fetch_asset_chart(symbol)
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
