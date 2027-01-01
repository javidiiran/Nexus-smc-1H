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
            db.execute("""CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT NOT NULL)""")
            db.execute("""CREATE TABLE IF NOT EXISTS signals (
                signal_id TEXT PRIMARY KEY, payload TEXT NOT NULL, created_at TEXT DEFAULT CURRENT_TIMESTAMP)""")
            db.execute("""CREATE TABLE IF NOT EXISTS portfolio_reports (
                report_id TEXT PRIMARY KEY, payload TEXT NOT NULL, created_at TEXT DEFAULT CURRENT_TIMESTAMP)""")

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
        with self._connect() as db:
            cursor = db.execute("INSERT OR IGNORE INTO signals(signal_id,payload) VALUES(?,?)",
                                (signal["signal_id"], json.dumps(signal, ensure_ascii=False)))
            return cursor.rowcount == 1

    def record_portfolio_report(self, report: dict[str, Any]) -> bool:
        with self._connect() as db:
            cursor = db.execute("INSERT OR IGNORE INTO portfolio_reports(report_id,payload) VALUES(?,?)",
                                (report["report_id"], json.dumps(report, ensure_ascii=False)))
            return cursor.rowcount == 1
