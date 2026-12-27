"""TradingView Technical Ratings using the exact Scanner 7.6 Recommend.All source."""
from __future__ import annotations
from typing import Any
import logging
import requests

TV_SCAN_URL = "https://scanner.tradingview.com/global/scan"
TV_INTERVAL_COLUMNS = {"5m": "5", "15m": "15", "30m": "30", "1h": "60", "4h": "240", "1d": ""}
TV_COLUMNS = ["Recommend.All" if not suffix else f"Recommend.All|{suffix}" for suffix in TV_INTERVAL_COLUMNS.values()]
LOG = logging.getLogger("nexus.technical_ratings")
SESSION = requests.Session()
SESSION.headers.update({"User-Agent": "Scanner7.6-Reporting-Extension/1.0", "Accept": "application/json"})


def classify_recommendation(value: Any) -> str | None:
    if value is None:
        return None
    try:
        score = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    if not (-float("inf") < score < float("inf")):
        return None
    return "BULLISH" if score > 0.1 else "BEARISH" if score < -0.1 else "NEUTRAL"


def tradingview_ticker_for_futures_symbol(symbol: str) -> str | None:
    value = str(symbol or "").strip().upper()
    for prefix in ("PF_", "PI_", "FI_", "FF_"):
        if value.startswith(prefix):
            value = value[len(prefix):]
            break
    return f"KRAKEN:{value}" if value.endswith(("USD", "USDT")) else None


def _parse_rows(rows: Any, requested: dict[str, str]) -> dict[str, list[Any]]:
    parsed: dict[str, list[Any]] = {}
    if not isinstance(rows, list):
        return parsed
    reverse = {ticker: symbol for symbol, ticker in requested.items()}
    for row in rows:
        if not isinstance(row, dict):
            continue
        symbol = reverse.get(str(row.get("s") or "").upper())
        values = row.get("d")
        if symbol is None and len(rows) == 1 and len(requested) == 1:
            symbol = next(iter(requested))
        if symbol and isinstance(values, list):
            parsed[symbol] = values
    return parsed


def _request_ratings(tickers: list[str]) -> Any:
    response = SESSION.post(
        TV_SCAN_URL,
        json={"symbols": {"tickers": tickers}, "columns": TV_COLUMNS},
        timeout=20,
    )
    response.raise_for_status()
    payload = response.json()
    return payload.get("data", []) if isinstance(payload, dict) else []


def fetch_technical_ratings(symbols: list[str]) -> dict[str, dict[str, Any]]:
    requested = {
        str(symbol).strip().upper(): tradingview_ticker_for_futures_symbol(symbol)
        for symbol in symbols if tradingview_ticker_for_futures_symbol(symbol)
    }
    output: dict[str, dict[str, Any]] = {
        str(symbol).strip().upper(): {
            "status": "unavailable", "source": "TradingView Recommend.All",
            "ticker": requested.get(str(symbol).strip().upper()),
            "ratings": {tf: None for tf in TV_INTERVAL_COLUMNS},
        } for symbol in symbols
    }
    if not requested:
        return output

    parsed: dict[str, list[Any]] = {}
    try:
        parsed = _parse_rows(_request_ratings(list(dict.fromkeys(requested.values()))), requested)
    except Exception as exc:
        LOG.warning("TradingView batch Technical Ratings request failed: %s", exc)

    for symbol, ticker in requested.items():
        values = parsed.get(symbol)
        expected_count = len(TV_INTERVAL_COLUMNS)
        # Some batch responses contain only a prefix of the requested columns.
        # Retry incomplete rows per ticker; this changes retrieval completeness,
        # never the Recommend.All source, timeframe order, or classification rule.
        def complete(row: list[Any] | None) -> bool:
            return bool(
                isinstance(row, list) and len(row) >= expected_count
                and all(value is not None for value in row[:expected_count])
            )

        if not complete(values):
            best_values = list(values) if isinstance(values, list) else []
            candidates = [ticker]
            if ticker == "KRAKEN:XBTUSD":
                candidates.append("KRAKEN:BTCUSD")
            for candidate in candidates:
                try:
                    rows = _request_ratings([candidate])
                    one = _parse_rows(rows, {symbol: candidate})
                    candidate_values = one.get(symbol)
                    if candidate_values is None and isinstance(rows, list) and len(rows) == 1:
                        row_values = rows[0].get("d") if isinstance(rows[0], dict) else None
                        candidate_values = row_values if isinstance(row_values, list) else None
                    if isinstance(candidate_values, list):
                        if len(candidate_values) > len(best_values):
                            best_values = list(candidate_values)
                        elif len(candidate_values) == len(best_values):
                            # Prefer non-null values if two responses have the same width.
                            best_values = [
                                new if old is None else old
                                for old, new in zip(best_values, candidate_values)
                            ]
                        if candidate_values and (candidate != ticker):
                            output[symbol]["ticker"] = candidate
                        if complete(best_values):
                            break
                except Exception as exc:
                    LOG.warning("TradingView Technical Ratings unavailable for %s: %s", candidate, exc)
            values = best_values or None
        if values is None:
            continue
        ratings = {}
        for index, timeframe in enumerate(TV_INTERVAL_COLUMNS):
            ratings[timeframe] = classify_recommendation(values[index] if index < len(values) else None)
        output[symbol]["ratings"] = ratings
        output[symbol]["status"] = "ok" if any(value is not None for value in ratings.values()) else "unavailable"
    return output


TV_MACD_COLUMNS = [
    column
    for suffix in TV_INTERVAL_COLUMNS.values()
    for column in (
        ("MACD.macd", "MACD.signal")
        if not suffix else (f"MACD.macd|{suffix}", f"MACD.signal|{suffix}")
    )
]


def fetch_technical_macd(symbol: str) -> dict[str, Any]:
    """Fetch BTC MACD line/signal for the same six reporting timeframes; no scan gates use this."""
    ticker = tradingview_ticker_for_futures_symbol(symbol)
    result: dict[str, Any] = {
        "status": "unavailable", "source": "TradingView MACD",
        "ticker": ticker, "timeframes": {
            timeframe: {"macd": None, "signal": None, "direction": None}
            for timeframe in TV_INTERVAL_COLUMNS
        },
    }
    if not ticker:
        return result
    try:
        response = SESSION.post(
            TV_SCAN_URL,
            json={"symbols": {"tickers": [ticker]}, "columns": TV_MACD_COLUMNS},
            timeout=20,
        )
        response.raise_for_status()
        payload = response.json()
        rows = payload.get("data", []) if isinstance(payload, dict) else []
        values = None
        if isinstance(rows, list):
            for row in rows:
                if isinstance(row, dict) and (
                    str(row.get("s") or "").upper() == ticker
                    or (len(rows) == 1 and isinstance(row.get("d"), list))
                ):
                    values = row.get("d")
                    break
        if not isinstance(values, list):
            return result
        available = 0
        for index, timeframe in enumerate(TV_INTERVAL_COLUMNS):
            macd_value = values[index * 2] if index * 2 < len(values) else None
            signal_value = values[index * 2 + 1] if index * 2 + 1 < len(values) else None
            try:
                macd_number, signal_number = float(macd_value), float(signal_value)
                if not (float("-inf") < macd_number < float("inf")
                        and float("-inf") < signal_number < float("inf")):
                    raise ValueError("non-finite MACD value")
                direction = (
                    "BULLISH" if macd_number > signal_number
                    else "BEARISH" if macd_number < signal_number else "NEUTRAL"
                )
                result["timeframes"][timeframe] = {
                    "macd": macd_number, "signal": signal_number,
                    "direction": direction,
                }
                available += 1
            except (TypeError, ValueError, OverflowError):
                continue
        result["status"] = "ok" if available else "unavailable"
    except Exception as exc:
        LOG.warning("TradingView MACD request failed for %s: %s", ticker, exc)
        result["error"] = str(exc)[:240]
    return result
