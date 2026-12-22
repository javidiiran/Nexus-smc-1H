from __future__ import annotations

import json
import os
import time
from datetime import datetime, timezone
from pathlib import Path

import requests

import sys
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from nexus.btc_regime import _classify_timeframe

BASE = "https://futures.kraken.com/api/charts/v1/trade/PF_XBTUSD"
NOW = int(time.time())
LOOKBACK_DAYS = 30
WARMUP_DAYS = 42
START = NOW - (LOOKBACK_DAYS + WARMUP_DAYS) * 86400
OUT = Path("artifacts/btc-direction-gate-study")
OUT.mkdir(parents=True, exist_ok=True)


def fetch(resolution: str) -> list[dict]:
    response = requests.get(
        f"{BASE}/{resolution}",
        params={"from": START, "to": NOW},
        timeout=45,
        headers={"User-Agent": "NEXUS-BTC-regime-study/1.0"},
    )
    response.raise_for_status()
    payload = response.json()
    rows = payload.get("candles", payload if isinstance(payload, list) else [])
    result = []
    for row in rows:
        if not isinstance(row, dict):
            continue
        def pick(*keys):
            for key in keys:
                if key in row:
                    return row[key]
            raise KeyError(keys)
        ts = pick("time", "timestamp", "t")
        ts = float(ts)
        if ts > 10**12:
            ts /= 1000
        result.append({
            "time": int(ts),
            "open": float(pick("open", "o")),
            "high": float(pick("high", "h")),
            "low": float(pick("low", "l")),
            "close": float(pick("close", "c")),
            "volume": float(row.get("volume", row.get("v", 0)) or 0),
        })
    return sorted({x["time"]: x for x in result}.values(), key=lambda x: x["time"])


def closed_only(candles: list[dict], interval: int) -> list[dict]:
    # Exclude a candle until its full interval has elapsed.
    cutoff = NOW - interval
    return [c for c in candles if c["time"] + interval <= cutoff]


def direction_num(direction: str) -> int:
    return 1 if direction == "bullish" else -1 if direction == "bearish" else 0


def independent_confirmation(info: dict, proposed: str) -> bool:
    sign = direction_num(proposed)
    if not sign:
        return False
    structure = direction_num(info.get("structure_direction", "mixed"))
    breakout = direction_num(info.get("structure_breakout", "none"))
    ema = 1 if info.get("ema20_slope_atr_6bars", 0) > 0.025 else (
        -1 if info.get("ema20_slope_atr_6bars", 0) < -0.025 else 0)
    dmi = 1 if (info.get("plus_di14") or 0) > (info.get("minus_di14") or 0) + 2 and (info.get("adx14") or 0) >= 16 else (
        -1 if (info.get("minus_di14") or 0) > (info.get("plus_di14") or 0) + 2 and (info.get("adx14") or 0) >= 16 else 0)
    st = direction_num(info.get("supertrend_direction", "neutral"))
    structure_ok = structure == sign or breakout == sign
    technical_votes = sum(x == sign for x in (ema, dmi, st))
    return structure_ok and technical_votes >= 1


def classify_pair(one: list[dict], four: list[dict], index: int):
    t = one[index]["time"]
    four_closed = [c for c in four if c["time"] + 4 * 3600 <= t + 3600]
    # Current 1H candle is closed at t+1h; 4H data is only used after its close.
    one_closed = one[: index + 1]
    if len(one_closed) < 220 or len(four_closed) < 220:
        return None
    h4 = _classify_timeframe(four_closed)
    h1 = _classify_timeframe(one_closed, h4.get("direction"))
    return h1


def evaluate(rows: list[dict], name: str):
    scored = [x for x in rows if x.get(name) in ("bullish", "bearish")]
    flips = sum(1 for a, b in zip(rows, rows[1:]) if a.get(name) != b.get(name))
    result = {"observations": len(rows), "directional_observations": len(scored),
              "neutral_pct": round(100 * (len(rows)-len(scored))/max(len(rows),1), 2),
              "direction_changes": flips}
    for horizon in (6, 12, 24):
        samples = []
        for x in rows:
            d = direction_num(x.get(name, "neutral"))
            future = x.get(f"forward_return_{horizon}h")
            if d and future is not None:
                samples.append((d, future))
        if samples:
            result[f"{horizon}h_directional_hit_rate_pct"] = round(
                100 * sum(1 for d, r in samples if d * r > 0) / len(samples), 2)
            result[f"{horizon}h_mean_signed_return_pct"] = round(
                100 * sum(d * r for d, r in samples) / len(samples), 4)
            result[f"{horizon}h_samples"] = len(samples)
    return result


def main():
    raw1 = closed_only(fetch("1h"), 3600)
    raw4 = closed_only(fetch("4h"), 4 * 3600)
    if len(raw1) < 220 + 24 or len(raw4) < 220:
        raise RuntimeError(f"Insufficient Kraken history: 1h={len(raw1)}, 4h={len(raw4)}")

    replay = []
    accepted = "neutral"
    for i in range(219, len(raw1)):
        info = classify_pair(raw1, raw4, i)
        if not info or info.get("status") != "ok":
            continue
        t = raw1[i]["time"] + 3600
        if t < NOW - LOOKBACK_DAYS * 86400:
            continue
        candidate = info["direction"]
        confidence = info.get("confidence")
        base = candidate

        # B: confidence >= 50 is necessary, never sufficient; independent
        # structure plus at least one technical family must also confirm a flip.
        gated = accepted
        if candidate == "neutral":
            gated = "neutral"
        elif candidate == accepted:
            gated = accepted
        elif confidence is not None and confidence >= 50 and independent_confirmation(info, candidate):
            gated = candidate
        accepted = gated

        # C: confidence below 50 forces neutral at every observation.
        low_conf_neutral = candidate if confidence is not None and confidence >= 50 else "neutral"

        row = {
            "time_utc": datetime.fromtimestamp(t, timezone.utc).isoformat(),
            "close": raw1[i]["close"],
            "base": base,
            "confidence": confidence,
            "gated": gated,
            "low_confidence_neutral": low_conf_neutral,
            "trend_score": info.get("trend_score"),
            "structure_direction": info.get("structure_direction"),
            "structure_breakout": info.get("structure_breakout"),
            "supertrend_direction": info.get("supertrend_direction"),
            "adx14": info.get("adx14"),
            "ema20_slope_atr_6bars": info.get("ema20_slope_atr_6bars"),
        }
        for h in (6, 12, 24):
            if i + h < len(raw1):
                row[f"forward_return_{h}h"] = raw1[i+h]["close"] / raw1[i]["close"] - 1
        replay.append(row)

    summary = {
        "source": "Kraken Futures PF_XBTUSD public trade candles",
        "lookback_days": LOOKBACK_DAYS,
        "evaluated_from_utc": replay[0]["time_utc"] if replay else None,
        "evaluated_to_utc": replay[-1]["time_utc"] if replay else None,
        "candles_1h_closed": len(raw1),
        "candles_4h_closed": len(raw4),
        "models": {
            "A_current": evaluate(replay, "base"),
            "B_confidence50_plus_independent_confirmation": evaluate(replay, "gated"),
            "C_all_confidence_below50_neutral": evaluate(replay, "low_confidence_neutral"),
        },
        "method_note": (
            "No lookahead in classifier inputs: each 1H observation uses closed 1H candles "
            "and only 4H candles closed by that observation. Forward returns are evaluation labels only. "
            "Model B retains the last accepted direction when a proposed reversal lacks either "
            "confidence>=50 or independent structure+technical confirmation; a neutral base state "
            "remains neutral. This is a diagnostic replay, not an execution backtest."
        ),
    }
    (OUT / "summary.json").write_text(json.dumps(summary, indent=2), encoding="utf-8")
    (OUT / "observations.json").write_text(json.dumps(replay, indent=2), encoding="utf-8")
    print(json.dumps(summary, indent=2))


if __name__ == "__main__":
    main()
