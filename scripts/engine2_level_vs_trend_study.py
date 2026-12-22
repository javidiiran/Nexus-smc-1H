"""Causal 1h replay: compare the production zone gate with trend-only ranking.

This is research-only. It uses closed Kraken Futures candles and never changes
live candidate state. The historical BTC permission is approximated from BTC
1h EMA20/EMA50 direction; it is not a reconstruction of Engine 1's lifecycle
stage classifier.
"""
from __future__ import annotations

import csv
import json
import os
import sys
from datetime import datetime, timezone
from pathlib import Path
from statistics import median
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from nexus.engine2 import _e2_atr, _e2_dmi_adx, _e2_efficiency_ratio, _hourly_swing_zone
from nexus.market_data import KrakenPublicClient

BTC = "PF_XBTUSD"
SYMBOLS = """PF_ETHUSD PF_SOLUSD PF_HYPEUSD PF_ZECUSD PF_XRPUSD PF_NEARUSD PF_ADAUSD PF_TAOUSD PF_LTCUSD PF_XMRUSD PF_ENAUSD PF_RIVERUSD PF_STRKUSD PF_DOTUSD PF_SUIUSD PF_PEPEUSD PF_LINKUSD PF_AAVEUSD PF_NOTUSD PF_XAUTUSD PF_PUMPUSD PF_ALGOUSD PF_TRUMPUSD PF_ICPUSD PF_QNTUSD PF_INJUSD PF_FARTCOINUSD PF_ARBUSD PF_UNIUSD PF_AVAXUSD PF_XLMUSD PF_FILUSD PF_FETUSD PF_WLDUSD PF_WIFUSD PF_PENGUUSD PF_TRXUSD PF_APTUSD PF_DASHUSD PF_ONDOUSD PF_BCHUSD PF_ZROUSD PF_CRVUSD PF_SEIUSD PF_NIGHTUSD PF_ETCUSD PF_LDOUSD PF_OPUSD PF_RAYUSD PF_PONSUSD""".split()
OUT = Path(os.getenv("STUDY_OUTPUT_DIR", "artifacts/engine2-comparison"))
OUT.mkdir(parents=True, exist_ok=True)
H1_MS, D1_MS = 3_600_000, 86_400_000


def normalize(raw: list[dict[str, Any]], interval_ms: int) -> list[dict[str, Any]]:
    rows = []
    now_ms = int(datetime.now(timezone.utc).timestamp() * 1000)
    for item in raw:
        try:
            stamp = int(float(item["time"]))
            stamp = stamp if stamp >= 10_000_000_000 else stamp * 1000
            row = {
                "time": stamp,
                **{key: float(item[key]) for key in ("open", "high", "low", "close")},
                "volume": float(item.get("volume") or 0.0),
            }
            if stamp + interval_ms > now_ms:
                continue
            if row["high"] < max(row["open"], row["close"], row["low"]):
                continue
            if row["low"] > min(row["open"], row["close"], row["high"]):
                continue
            rows.append(row)
        except (KeyError, TypeError, ValueError, OverflowError):
            continue
    return [value for _, value in sorted({row["time"]: row for row in rows}.items())]


def ema(values: list[float], period: int) -> float | None:
    if len(values) < period:
        return None
    result = sum(values[:period]) / period
    alpha = 2.0 / (period + 1.0)
    for value in values[period:]:
        result = alpha * value + (1.0 - alpha) * result
    return result


def btc_1h_direction(rows: list[dict[str, Any]], asof_ms: int) -> str | None:
    closed = [row for row in rows if row["time"] + H1_MS <= asof_ms]
    if len(closed) < 55:
        return None
    closes = [row["close"] for row in closed]
    e20, e50 = ema(closes, 20), ema(closes, 50)
    if e20 is None or e50 is None:
        return None
    if closes[-1] > e20 > e50:
        return "bullish"
    if closes[-1] < e20 < e50:
        return "bearish"
    return None


def daily_metrics(rows: list[dict[str, Any]], asof_ms: int, direction: str) -> dict[str, Any]:
    closed = [row for row in rows if row["time"] + D1_MS <= asof_ms]
    if len(closed) < 29:
        return {"return_24h_pct": None, "adx_er_priority": 0.0, "di_aligned": None}
    closes = [row["close"] for row in closed]
    daily_return = (closes[-1] / closes[-2] - 1.0) * 100.0 if closes[-2] else None
    dmi = _e2_dmi_adx(closed, 14)
    er = _e2_efficiency_ratio(closes, 14)
    plus_di, minus_di = dmi.get("plus_di"), dmi.get("minus_di")
    aligned = None if plus_di is None or minus_di is None else (
        plus_di > minus_di if direction == "bullish" else minus_di > plus_di
    )
    aligned_er = (er or 0.0) * (1.0 if aligned is True else 0.0 if aligned is False else 0.5)
    priority = 50.0 * min(1.0, (dmi.get("adx") or 0.0) / 40.0) + 50.0 * min(1.0, aligned_er)
    return {
        "return_24h_pct": round(daily_return, 5) if daily_return is not None else None,
        "adx": dmi.get("adx"),
        "er": er,
        "di_aligned": aligned,
        "adx_er_priority": round(priority, 3),
    }


def forward_outcome(rows: list[dict[str, Any]], index: int, direction: str, atr: float) -> dict[str, Any]:
    result: dict[str, Any] = {}
    base = rows[index]["close"]
    sign = 1.0 if direction == "bullish" else -1.0
    for horizon in (6, 12, 24):
        future = rows[index + 1:index + horizon + 1]
        if len(future) < horizon or base <= 0:
            result[f"ret{horizon}"] = None
            result[f"mfe{horizon}_atr"] = None
            result[f"mae{horizon}_atr"] = None
            continue
        result[f"ret{horizon}"] = round((future[-1]["close"] / base - 1.0) * sign * 100.0, 4)
        favorable = max(
            (row["high"] - base) * sign if direction == "bullish" else (base - row["low"])
            for row in future
        )
        adverse = max(
            (base - row["low"]) if direction == "bullish" else (row["high"] - base)
            for row in future
        )
        result[f"mfe{horizon}_atr"] = round(favorable / atr, 3)
        result[f"mae{horizon}_atr"] = round(adverse / atr, 3)
    return result


def main() -> None:
    lookback = max(240, int(os.getenv("STUDY_LOOKBACK_HOURS", "240")))
    client = KrakenPublicClient(timeout=25, workers=8)
    symbols = [BTC] + SYMBOLS
    h1_raw, h1_fail = client.get_many_1h(symbols, lookback)
    daily_raw, daily_fail = client.get_many_1d(symbols, 90)
    h1 = {symbol: normalize(h1_raw.get(symbol, []), H1_MS) for symbol in symbols}
    daily = {symbol: normalize(daily_raw.get(symbol, []), D1_MS) for symbol in symbols}

    if not h1.get(BTC):
        raise RuntimeError("BTC 1h history unavailable for historical permission replay")

    observations: list[dict[str, Any]] = []
    snapshot_count = 0
    zone_qualified_checks = 0
    for btc_index, btc_bar in enumerate(h1[BTC]):
        if btc_index % 6:
            continue
        asof_ms = btc_bar["time"] + H1_MS
        market_direction = btc_1h_direction(h1[BTC][:btc_index + 1], asof_ms)
        if market_direction is None:
            continue

        rows: list[dict[str, Any]] = []
        for symbol in SYMBOLS:
            bars = h1.get(symbol, [])
            index = next(
                (j for j in range(len(bars) - 1, -1, -1) if bars[j]["time"] + H1_MS == asof_ms),
                None,
            )
            if index is None or index + 24 >= len(bars):
                continue
            history = bars[:index + 1]
            atr = _e2_atr(history, 14)
            if atr is None or atr <= 0 or len(history) < 72:
                continue
            daily_data = daily_metrics(daily.get(symbol, []), asof_ms, market_direction)
            zone_asset = {
                "symbol": symbol,
                "last_price": history[-1]["close"],
                "last_closed_price": history[-1]["close"],
                "discovery_1h_candles": history,
            }
            zone = _hourly_swing_zone(zone_asset, market_direction)
            zone_ok = zone.get("qualified") is True
            zone_qualified_checks += int(zone_ok)
            quote_turnover = sum(row["close"] * row["volume"] for row in history[-24:])
            rows.append({
                "time_utc": datetime.fromtimestamp(asof_ms / 1000, tz=timezone.utc).isoformat(),
                "symbol": symbol,
                "direction": market_direction,
                "price": history[-1]["close"],
                "daily_return_24h_pct": daily_data.get("return_24h_pct"),
                "daily_adx_er_priority": daily_data.get("adx_er_priority", 0.0),
                "daily_di_aligned": daily_data.get("di_aligned"),
                "zone_qualified": zone_ok,
                "zone_score": zone.get("zone_score"),
                "zone_distance_atr": zone.get("distance_atr"),
                "zone_age_bars": zone.get("age_bars"),
                "zone_touch_count": zone.get("touch_count"),
                "zone_shape": zone.get("pivot_shape"),
                "zone_level": zone.get("level"),
                "zone_low": zone.get("zone_low"),
                "zone_high": zone.get("zone_high"),
                "zone_reason": zone.get("reason"),
                "quote_turnover_24h_estimate": round(quote_turnover, 2),
                **forward_outcome(bars, index, market_direction, atr),
            })

        if not rows:
            continue
        snapshot_count += 1
        # The top-10 daily return list is formed across the full universe first.
        # Only candidates that also pass the 1h location gate can be admitted.
        valid_returns = [row for row in rows if row["daily_return_24h_pct"] is not None]
        if market_direction == "bullish":
            daily_leaders = {
                row["symbol"] for row in sorted(
                    (row for row in valid_returns if row["daily_return_24h_pct"] > 0),
                    key=lambda row: row["daily_return_24h_pct"], reverse=True,
                )[:10]
            }
        else:
            daily_leaders = {
                row["symbol"] for row in sorted(
                    (row for row in valid_returns if row["daily_return_24h_pct"] < 0),
                    key=lambda row: row["daily_return_24h_pct"],
                )[:10]
            }

        zone_rows = [row for row in rows if row["zone_qualified"]]
        daily_adx_er_top10 = {
            row["symbol"] for row in sorted(
                zone_rows, key=lambda row: row["daily_adx_er_priority"], reverse=True
            )[:10]
        }
        for row in rows:
            row["daily_mover_top10_aligned"] = row["symbol"] in daily_leaders
            row["daily_adx_er_top10"] = row["symbol"] in daily_adx_er_top10

        def rank_key(row: dict[str, Any]) -> tuple[Any, ...]:
            return (
                row["daily_mover_top10_aligned"],
                row["daily_adx_er_priority"],
                row["zone_score"] or 0.0,
                -(row["zone_distance_atr"] if row["zone_distance_atr"] is not None else 99.0),
                -(row["zone_age_bars"] if row["zone_age_bars"] is not None else 999.0),
                row["quote_turnover_24h_estimate"],
            )

        zone_selected = sorted(zone_rows, key=rank_key, reverse=True)[:20]
        trend_selected = sorted(rows, key=rank_key, reverse=True)[:20]
        for model, chosen in (
            ("new_1h_zone_gate", zone_selected),
            ("daily_rank_without_zone_gate", trend_selected),
        ):
            for rank, row in enumerate(chosen, 1):
                observations.append({
                    "model": model,
                    "rank": rank,
                    **row,
                })

    def summarize(model: str) -> dict[str, Any]:
        chosen = [row for row in observations if row["model"] == model]

        def average(key: str) -> float | None:
            values = [row[key] for row in chosen if row.get(key) is not None]
            return round(sum(values) / len(values), 4) if values else None

        def positive_pct(key: str) -> float | None:
            values = [row[key] for row in chosen if row.get(key) is not None]
            return round(100.0 * sum(value > 0 for value in values) / len(values), 2) if values else None

        def med(key: str) -> float | None:
            values = [row[key] for row in chosen if row.get(key) is not None]
            return round(median(values), 3) if values else None

        return {
            "selected_observations": len(chosen),
            "unique_symbols": len({row["symbol"] for row in chosen}),
            "avg_per_snapshot": round(len(chosen) / max(1, snapshot_count), 2),
            "avg_directional_return_pct": {
                "6h": average("ret6"), "12h": average("ret12"), "24h": average("ret24"),
            },
            "positive_directional_return_pct": {
                "6h": positive_pct("ret6"), "12h": positive_pct("ret12"), "24h": positive_pct("ret24"),
            },
            "median_mfe_24h_atr": med("mfe24_atr"),
            "median_mae_24h_atr": med("mae24_atr"),
        }

    summary = {
        "study": "new Engine 2 1h zone gate vs daily-priority trend-only",
        "generated_at_utc": datetime.now(timezone.utc).isoformat(),
        "data_source": "Kraken Futures public closed 1h and 1d candles",
        "universe_size": len(SYMBOLS),
        "symbols_requested": len(symbols),
        "h1_fetched": len(h1_raw),
        "daily_fetched": len(daily_raw),
        "fetch_failures": {"1h": h1_fail, "1d": daily_fail},
        "lookback": {"1h_hours": lookback, "daily_days": 90, "snapshot_step_hours": 6},
        "btc_permission_proxy": "closed BTC 1h close>EMA20>EMA50 bullish; close<EMA20<EMA50 bearish; neutral states skipped",
        "daily_priority": "same-direction daily return top-10 first; daily ADX plus directionally aligned ER second, calculated only after the 1h zone gate for purple top-10 membership",
        "zone_policy": "current production _hourly_swing_zone; primary 1h multi-day support in bullish BTC or resistance in bearish BTC; within 0.85 ATR; score >=28; no 15m/30m or local reversal trigger",
        "snapshots": snapshot_count,
        "zone_qualified_asset_snapshot_checks": zone_qualified_checks,
        "models": {
            "new_1h_zone_gate": summarize("new_1h_zone_gate"),
            "daily_rank_without_zone_gate": summarize("daily_rank_without_zone_gate"),
        },
        "limitations": [
            "BTC 1h EMA20/EMA50 is a historical direction proxy, not Engine 1's exact direction and lifecycle-stage classifier.",
            "The historical sample is a 50-contract Kraken Futures universe over the requested lookback; it is not a full-cycle multi-market validation.",
            "Forward returns start at the selection-hour close; they are not Engine 3 fills and exclude fees, slippage and funding.",
            "The comparison is descriptive and does not establish profitability or causal effects.",
        ],
    }
    (OUT / "summary.json").write_text(json.dumps(summary, indent=2), encoding="utf-8")
    with (OUT / "observations.csv").open("w", newline="", encoding="utf-8") as handle:
        writer = csv.DictWriter(handle, fieldnames=list(observations[0]) if observations else ["model", "time_utc", "symbol"])
        writer.writeheader()
        writer.writerows(observations)
    print(json.dumps(summary, indent=2), flush=True)


if __name__ == "__main__":
    main()
