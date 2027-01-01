from __future__ import annotations

import json
import sqlite3
from pathlib import Path
from typing import Any


class SignalStore:
    def __init__(self, path: str = "trade_hub.sqlite3"):
        self.path = str(path)
        Path(self.path).parent.mkdir(parents=True, exist_ok=True) if Path(self.path).parent != Path(".") else None
        with self._connect() as db:
            db.execute("CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT NOT NULL)")
            db.execute("""CREATE TABLE IF NOT EXISTS signals (
                signal_id TEXT PRIMARY KEY, payload TEXT NOT NULL, created_at TEXT DEFAULT CURRENT_TIMESTAMP)""")
            db.execute("""CREATE TABLE IF NOT EXISTS portfolio_reports (
                report_id TEXT PRIMARY KEY, payload TEXT NOT NULL, created_at TEXT DEFAULT CURRENT_TIMESTAMP)""")
            db.execute("""CREATE TABLE IF NOT EXISTS exchange_snapshots (
                snapshot_id INTEGER PRIMARY KEY AUTOINCREMENT,
                kind TEXT NOT NULL, payload TEXT NOT NULL,
                created_at TEXT DEFAULT CURRENT_TIMESTAMP)""")

    def _connect(self):
        return sqlite3.connect(self.path)

    def get_offset(self) -> int:
        with self._connect() as db:
            row = db.execute("SELECT value FROM meta WHERE key='telegram_offset'").fetchone()
            return int(row[0]) if row else 0

    def set_offset(self, offset: int) -> None:
        with self._connect() as db:
            db.execute("INSERT INTO meta(key,value) VALUES('telegram_offset',?) "
                       "ON CONFLICT(key) DO UPDATE SET value=excluded.value", (str(offset),))

    def insert_signal(self, signal: dict[str, Any]) -> bool:
        payload = dict(signal)
        payload.setdefault("status", "received")
        payload.setdefault("execution", "not_submitted")
        with self._connect() as db:
            cursor = db.execute("INSERT OR IGNORE INTO signals(signal_id,payload) VALUES(?,?)",
                                (payload["signal_id"], json.dumps(payload, ensure_ascii=False)))
            return cursor.rowcount == 1

    def update_signal(self, signal_id: str, **changes: Any) -> bool:
        with self._connect() as db:
            row = db.execute("SELECT payload FROM signals WHERE signal_id=?", (signal_id,)).fetchone()
            if not row:
                return False
            payload = json.loads(row[0])
            payload.update(changes)
            db.execute("UPDATE signals SET payload=? WHERE signal_id=?",
                       (json.dumps(payload, ensure_ascii=False), signal_id))
            return True

    def list_signals(self, limit: int = 20) -> list[dict[str, Any]]:
        with self._connect() as db:
            rows = db.execute(
                "SELECT payload FROM signals ORDER BY created_at DESC LIMIT ?", (max(1, min(limit, 100)),)
            ).fetchall()
        result = []
        for (raw,) in rows:
            item = json.loads(raw)
            item.setdefault("status", "received")
            item.setdefault("execution", "not_submitted")
            result.append(item)
        return result

    def record_exchange_snapshot(self, kind: str, payload: dict[str, Any]) -> None:
        with self._connect() as db:
            db.execute("INSERT INTO exchange_snapshots(kind,payload) VALUES(?,?)",
                       (kind, json.dumps(payload, ensure_ascii=False)))

    def latest_exchange_snapshot(self, kind: str) -> dict[str, Any] | None:
        with self._connect() as db:
            row = db.execute(
                "SELECT payload FROM exchange_snapshots WHERE kind=? ORDER BY snapshot_id DESC LIMIT 1",
                (kind,),
            ).fetchone()
        return json.loads(row[0]) if row else None

    def record_portfolio_report(self, report: dict[str, Any]) -> bool:
        with self._connect() as db:
            cursor = db.execute("INSERT OR IGNORE INTO portfolio_reports(report_id,payload) VALUES(?,?)",
                                (report["report_id"], json.dumps(report, ensure_ascii=False)))
            return cursor.rowcount == 1
