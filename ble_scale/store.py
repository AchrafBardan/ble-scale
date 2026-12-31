"""SQLite storage for readings and settings."""
from __future__ import annotations

import json
import os
import sqlite3
from pathlib import Path
from typing import Any, List, Optional

SCHEMA = """
CREATE TABLE IF NOT EXISTS readings (
    id INTEGER PRIMARY KEY,
    identity TEXT NOT NULL UNIQUE,
    time REAL NOT NULL,
    weight REAL NOT NULL,
    resistance REAL,
    note TEXT NOT NULL DEFAULT '',
    -- held: waits for the user; pending: will be sent; sent; failed: refused
    sync TEXT NOT NULL CHECK (sync IN ('held', 'pending', 'sent', 'failed')),
    sync_error TEXT NOT NULL DEFAULT '',
    deleted INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS settings (key TEXT PRIMARY KEY, value TEXT NOT NULL);
"""


class Store:
    def __init__(self, path: Path):
        path.parent.mkdir(parents=True, exist_ok=True)
        # Holds health data and the HealthLog token: private to this user.
        os.close(os.open(path, os.O_CREAT | os.O_RDWR, 0o600))
        self.db = sqlite3.connect(path, isolation_level=None)
        self.db.row_factory = sqlite3.Row
        self.db.executescript(SCHEMA)

    def get(self, key: str, default: Any = None) -> Any:
        row = self.db.execute("SELECT value FROM settings WHERE key = ?", (key,)).fetchone()
        return json.loads(row["value"]) if row else default

    def set(self, key: str, value: Any) -> None:
        self.db.execute(
            "INSERT INTO settings VALUES (?, ?) ON CONFLICT (key) DO UPDATE SET value = excluded.value",
            (key, json.dumps(value)),
        )

    def is_known(self, identity: str) -> bool:
        # Deleted rows count too, or a resent result would come back.
        return bool(self.db.execute("SELECT 1 FROM readings WHERE identity = ?", (identity,)).fetchone())

    def add(self, weighing, sync: str, note: str) -> int:
        return self.db.execute(
            "INSERT INTO readings (identity, time, weight, resistance, note, sync) VALUES (?, ?, ?, ?, ?, ?)",
            (weighing.identity, weighing.time, weighing.weight, weighing.resistance, note, sync),
        ).lastrowid

    def merge(self, weighing) -> bool:
        """True if this weighing is already stored under another identity.

        Happens when the live weight was used and the result came later.
        """
        row = self.db.execute(
            "SELECT id FROM readings WHERE NOT deleted AND abs(time - ?) <= 60 AND abs(weight - ?) <= 0.5",
            (weighing.time, weighing.weight),
        ).fetchone()
        if row and weighing.resistance:
            self.db.execute(
                "UPDATE readings SET resistance = coalesce(resistance, ?) WHERE id = ?",
                (weighing.resistance, row["id"]),
            )
        return bool(row)

    def readings(self, limit: int = 100) -> List[dict]:
        rows = self.db.execute(
            "SELECT * FROM readings WHERE NOT deleted ORDER BY time DESC, id DESC LIMIT ?", (limit,)
        )
        return [dict(r) for r in rows]

    def pending(self) -> List[dict]:
        return [dict(r) for r in self.db.execute(
            "SELECT * FROM readings WHERE sync = 'pending' AND NOT deleted ORDER BY time"
        )]

    def last_sent_weight(self) -> Optional[float]:
        row = self.db.execute(
            "SELECT weight FROM readings WHERE sync IN ('sent', 'pending') AND NOT deleted ORDER BY time DESC LIMIT 1"
        ).fetchone()
        return row["weight"] if row else None

    def mark(self, reading_id: int, sync: str, error: str = "") -> bool:
        return self.db.execute(
            "UPDATE readings SET sync = ?, sync_error = ? WHERE id = ? AND NOT deleted",
            (sync, error, reading_id),
        ).rowcount > 0

    def delete(self, reading_id: int) -> bool:
        return self.db.execute(
            "UPDATE readings SET deleted = 1 WHERE id = ? AND NOT deleted", (reading_id,)
        ).rowcount > 0
