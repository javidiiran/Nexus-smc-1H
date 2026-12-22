"""Causal 1h support/resistance level replay for NEXUS Engine 2 (research only).

Replays the current Engine 2 level qualification on the fixed prior universe.
The removed 1h reversal trigger is deliberately NOT called: every structurally
qualified level is counted as a pass into the discovery/watchlist stage.
"""
from __future__ import annotations

import csv
import json
import os
import sys
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path
from statistics import median
from typing import Any

# Make the repository root importable when this file is executed as a script.
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from nexus.engine2 import _hourly_swing_zone, _e2_atr
from nexus.market_data import KrakenPublicClient

SAMPLE_10 = ("ETH", "BNB", "SOL", "XRP", "ADA", "LINK", "LTC", "BCH", "DOGE", "AVAX")
# Exact 50-contract Kraken Futures universe from the preceding event-study run.
# Keep this fixed so a re-test compares the same coins rather than today's top-50.
PRIOR_TOP50 = (
    "PF_ETHUSD", "PF_SOLUSD", "PF_HYPEUSD", "PF_ZECUSD", "PF_XRPUSD",
    "PF_NEARUSD", "PF_ADAUSD", "PF_TAOUSD", "PF_LTCUSD", "PF_XMRUSD",
    "PF_ENAUSD", "PF_RIVERUSD", "PF_STRKUSD", "PF_DOTUSD", "PF_SUIUSD",
    "PF_PEPEUSD", "PF_LINKUSD", "PF_AAVEUSD", "PF_NOTUSD", "PF_XAUTUSD",
    "PF_PUMPUSD", "PF_ALGOUSD", "PF_TRUMPUSD", "PF_ICPUSD", "PF_QNTUSD",
    "PF_INJUSD", "PF_FARTCOINUSD", "PF_ARBUSD", "PF_UNIUSD", "PF_AVAXUSD",
    "PF_XLMUSD", "PF_FILUSD", "PF_FETUSD", "PF_WLDUSD", "PF_WIFUSD",
    "PF_PENGUUSD", "PF_TRXUSD", "PF_APTUSD", "PF_DASHUSD", "PF_ONDOUSD",
    "PF_BCHUSD", "PF_ZROUSD", "PF_CRVUSD", "PF_SEIUSD", "PF_NIGHTUSD",
    "PF_ETCUSD", "PF_LDOUSD", "PF_OPUSD", "PF_RAYUSD", "PF_PONSUSD",
)
BTC = "PF_XBTUSD"
LOOKBACK_HOURS = int(os.getenv("STUDY_LOOKBACK_HOURS", "240"))
DIRECTIONS = ("bullish", "bearish")
OUT = Path(os.getenv("STUDY_OUTPUT_DIR", "artifacts/engine2-event-study"))
OUT.mkdir(parents=True, exist_ok=True)


def num(value: Any) -> float | None:
    try:
        result = float(value)
        return result if result == result and abs(result) != float("inf") else None
    except (TypeError, ValueError):
        return None


def base_asset(ticker: dict[str, Any]) -> str:
    return KrakenPublicClient._perpetual_base_asset(ticker)


def quote_turnover(ticker: dict[str, Any]) -> float:
    last = num(ticker.get("last")) or num(ticker.get("markPrice")) or 0.0
    volume = (num(ticker.get("vol24h")) or num(ticker.get("volume24h"))
              or num(ticker.get("volume")) or 0.0)
    explicit = num(ticker.get("volumeQuote24h")) or num(ticker.get("quoteVolume24h"))
    return max(0.0, explicit if explicit is not None else last * volume)


def normalize_candles(raw: list[dict[str, Any]]) -> list[dict[str, Any]]:
    rows = []
    for item in raw:
        stamp = num(item.get("time"))
        values = {key: num(item.get(key)) for key in ("open", "high", "low", "close", "volume")}
        if stamp is None or any(values[k] is None for k in ("open", "high", "low", "close")):
            continue
        stamp_ms = int(stamp if stamp >= 10_000_000_000 else stamp * 1000)
        if values["high"] < max(values["open"], values["close"], values["low"]):
            continue
        if values["low"] > min(values["open"], values["close"], values["high"]):
            continue
        # Exclude the currently forming 1h candle; all event timestamps must
        # refer to bars whose close was available at decision time.
        if stamp_ms + 3_600_000 > int(datetime.now(timezone.utc).timestamp() * 1000):
            continue
        rows.append({"time": stamp_ms, **values})
    unique = {row["time"]: row for row in rows}
    return [unique[key] for key in sorted(unique)]


def select_universe(client: KrakenPublicClient) -> tuple[list[str], list[str], dict[str, float]]:
    tickers = client.get_perpetual_tickers()
    by_base: dict[str, dict[str, Any]] = {}
    for ticker in tickers:
        symbol = str(ticker.get("symbol") or "").upper()
        if not symbol or symbol == BTC:
            continue
        base = base_asset(ticker)
        if base and (
            base not in by_base
            or quote_turnover(ticker) > quote_turnover(by_base[base])
        ):
            by_base[base] = ticker
    available = {str(t.get("symbol") or "").upper(): t for t in tickers}
    top50 = [symbol for symbol in PRIOR_TOP50 if symbol in available]
    # Replay exactly the fixed 50-coin universe; BTC is fetched separately
    # as the market-regime reference and is not counted among the 50 alts.
    symbols = list(dict.fromkeys([BTC] + top50))
    volumes = {str(t.get("symbol")).upper(): quote_turnover(t) for t in tickers}
    return symbols, top50, volumes


def replay_symbol(symbol: str, raw: list[dict[str, Any]]) -> tuple[list[dict[str, Any]], dict[str, int]]:
    candles = normalize_candles(raw)
    events: list[dict[str, Any]] = []
    counts = Counter()
    # Start with sufficient warm-up for 7-day zones, ATR and the correction window.
    for end in range(72, len(candles) + 1):
        history = candles[:end]
        latest = history[-1]
        atr = _e2_atr(history, 14)
        if atr is None or atr <= 0:
            continue
        asset = {
            "symbol": symbol,
            "last_price": latest["close"],
            "last_closed_price": latest["close"],
            "discovery_1h_candles": history,
            "timeframes": {"1h": {"status": "ok", "atr14": atr}},
        }
        for direction in DIRECTIONS:
            zone = _hourly_swing_zone(asset, direction)
            if zone.get("qualified") is not True:
                counts[f"{direction}:no_active_zone"] += 1
                continue
            counts[f"{direction}:active_zone_tests"] += 1
            level_time = int(latest["time"])
            # One accepted level episode per symbol/direction in each 6h window.
            previous_same_direction = next(
                (event for event in reversed(events) if event["direction"] == direction),
                None,
            )
            if previous_same_direction and (
                level_time - previous_same_direction["level_time_ms"] < 6 * 3_600_000
            ):
                continue
            pivot_index = zone.get("last_pivot_index")
            pivot_time = (
                int(history[int(pivot_index)]["time"])
                if isinstance(pivot_index, int) and 0 <= pivot_index < len(history)
                else None
            )
            events.append({
                "symbol": symbol,
                "direction": direction,
                "level_time_ms": level_time,
                "pivot_time_ms": pivot_time,
                "level": zone.get("level"),
                "zone_low": zone.get("zone_low"),
                "zone_high": zone.get("zone_high"),
                "zone_distance_atr": zone.get("distance_atr"),
                "zone_age_bars": zone.get("age_bars"),
                "zone_touches": zone.get("touch_count"),
                "rejection_atr": zone.get("average_rejection_atr"),
                "pivot_shape": zone.get("pivot_shape"),
                "event_kind": "qualified_1h_support_resistance_zone_no_local_trigger",
            })
            counts[f"{direction}:zone_passed_without_trigger"] += 1
    return events, dict(counts)


def iso(ms: int | None) -> str | None:
    if ms is None:
        return None
    return datetime.fromtimestamp(ms / 1000, tz=timezone.utc).isoformat()


def main() -> None:
    client = KrakenPublicClient(timeout=25, workers=8)
    symbols, top50, volumes = select_universe(client)
    raw, failures = client.get_many_1h(symbols, lookback_hours=LOOKBACK_HOURS)
    all_events: list[dict[str, Any]] = []
    per_symbol: dict[str, Any] = {}
    for symbol in symbols:
        if symbol not in raw:
            per_symbol[symbol] = {"status": "fetch_failed", "events": 0}
            continue
        events, counts = replay_symbol(symbol, raw[symbol])
        all_events.extend(events)
        per_symbol[symbol] = {
            "status": "ok",
            "candles": len(normalize_candles(raw[symbol])),
            "events": len(events),
            "checks": counts,
            "quote_turnover_24h_estimate": round(volumes.get(symbol, 0.0), 2),
        }

    btc_events = [e for e in all_events if e["symbol"] == BTC]
    alt_events = [e for e in all_events if e["symbol"] != BTC]
    lag_hours = []
    paired = []
    for btc_event in btc_events:
        for alt_event in alt_events:
            if alt_event["direction"] != btc_event["direction"]:
                continue
            lag = (alt_event["level_time_ms"] - btc_event["level_time_ms"]) / 3_600_000
            if -12 <= lag <= 12:
                lag_hours.append(lag)
                paired.append({
                    "btc_level_time_utc": iso(btc_event["level_time_ms"]),
                    "alt_symbol": alt_event["symbol"],
                    "direction": alt_event["direction"],
                    "alt_level_time_utc": iso(alt_event["level_time_ms"]),
                    "alt_minus_btc_hours": round(lag, 2),
                })

    summary = {
        "study": "NEXUS Engine 2 causal 1h S/R level-only replay after local trigger removal",
        "generated_at_utc": datetime.now(timezone.utc).isoformat(),
        "data_source": "Kraken Futures public 1h candles",
        "lookback_hours_requested": LOOKBACK_HOURS,
        "lookback_days_requested": round(LOOKBACK_HOURS / 24, 2),
        "btc_symbol": BTC,
        "top50_symbols": top50,
        "prior_top50_symbols_missing": [symbol for symbol in PRIOR_TOP50 if symbol not in top50],
        "prior_10_coin_sample_available": [s for s in symbols if any(s.startswith(f"PF_{b}") for b in SAMPLE_10)],
        "symbols_requested": len(symbols),
        "symbols_fetched": len(raw),
        "fetch_failures": failures,
        "btc_zone_event_count": len(btc_events),
        "altcoin_zone_event_count": len(alt_events),
        "same_direction_event_pairs_within_12h": len(paired),
        "lead_lag_hours": {
            "median": round(median(lag_hours), 2) if lag_hours else None,
            "altcoin_led_btc_count": sum(x < 0 for x in lag_hours),
            "same_hour_count": sum(x == 0 for x in lag_hours),
            "altcoin_lagged_btc_count": sum(x > 0 for x in lag_hours),
            "sample_size": len(lag_hours),
        },
        "methodology_limits": [
            "This is a causal replay of closed 1h candles using the current Engine 2 zone qualification only; local 1h reversal trigger is intentionally bypassed.",
            "Both directions are studied independently; historical BTC daily regime is not reconstructed in this first pass.",
            "A BTC/alt zone-event pair is a timing coincidence within 12 hours, not proof BTC caused the altcoin move.",
            "The prior 50 Kraken Futures contracts are held fixed for comparability; unavailable symbols are reported separately.",
            "No profitability, win-rate or forward-return claim is made; those require a separate outcome study.",
        ],
        "per_symbol": per_symbol,
    }
    for event in all_events:
        event["level_time_utc"] = iso(event["level_time_ms"])
        event["pivot_time_utc"] = iso(event["pivot_time_ms"])
    (OUT / "summary.json").write_text(json.dumps(summary, indent=2), encoding="utf-8")
    (OUT / "events.json").write_text(json.dumps(all_events, indent=2), encoding="utf-8")
    with (OUT / "events.csv").open("w", newline="", encoding="utf-8") as handle:
        fields = list(all_events[0].keys()) if all_events else [
            "symbol", "direction", "level_time_utc", "pivot_time_utc", "level"
        ]
        writer = csv.DictWriter(handle, fieldnames=fields, extrasaction="ignore")
        writer.writeheader()
        writer.writerows(all_events)
    (OUT / "btc_alt_lead_lag_pairs.json").write_text(json.dumps(paired, indent=2), encoding="utf-8")
    print(json.dumps({
        "summary": str(OUT / "summary.json"),
        "events": str(OUT / "events.csv"),
        "symbols_fetched": len(raw),
        "btc_qualified_level_episodes": len(btc_events),
        "altcoin_qualified_level_episodes": len(alt_events),
        "lead_lag_sample": len(lag_hours),
    }, indent=2), flush=True)


if __name__ == "__main__":
    main()
