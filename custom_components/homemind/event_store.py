"""HomeMind's own event history: a small SQLite file in the config folder.

Home Assistant's recorder usually keeps only 10 days; HomeMind keeps up to
90 days of state changes for the selected entities only, which is far
smaller. All methods are blocking: call them from an executor.
"""

from __future__ import annotations

from collections.abc import Iterable
from pathlib import Path
import sqlite3
import threading

from .patterns import Event

SCHEMA = """
CREATE TABLE IF NOT EXISTS events (
    ts REAL NOT NULL,
    entity_id TEXT NOT NULL,
    state TEXT NOT NULL,
    origin TEXT
);
CREATE INDEX IF NOT EXISTS events_ts ON events (ts);
CREATE TABLE IF NOT EXISTS backfilled (
    entity_id TEXT PRIMARY KEY
);
"""


class EventStore:
    """Thread-safe wrapper around the SQLite file."""

    def __init__(self, path: str | Path) -> None:
        """Remember where the file lives; open() creates it."""
        self.path = str(path)
        self._conn: sqlite3.Connection | None = None
        self._lock = threading.Lock()

    def open(self) -> None:
        """Open (and create if needed) the database."""
        with self._lock:
            if self._conn is None:
                self._conn = sqlite3.connect(self.path, check_same_thread=False)
                self._conn.executescript(SCHEMA)
                self._conn.commit()

    def close(self) -> None:
        """Close the database."""
        with self._lock:
            if self._conn is not None:
                self._conn.close()
                self._conn = None

    @property
    def _db(self) -> sqlite3.Connection:
        if self._conn is None:
            raise RuntimeError("EventStore is not open")
        return self._conn

    def add(self, events: Iterable[Event]) -> int:
        """Append events; returns how many were written."""
        rows = [(e.ts, e.entity_id, e.state, e.origin) for e in events]
        if not rows:
            return 0
        with self._lock:
            self._db.executemany("INSERT INTO events VALUES (?, ?, ?, ?)", rows)
            self._db.commit()
        return len(rows)

    def load(self, since: float, entity_ids: set[str] | None = None) -> list[Event]:
        """Events at or after `since`, oldest first."""
        with self._lock:
            rows = self._db.execute(
                "SELECT ts, entity_id, state, origin FROM events "
                "WHERE ts >= ? ORDER BY ts",
                (since,),
            ).fetchall()
        return [
            Event(ts, entity_id, state, origin)
            for ts, entity_id, state, origin in rows
            if entity_ids is None or entity_id in entity_ids
        ]

    def prune(self, before: float) -> int:
        """Delete events older than `before`; returns how many."""
        with self._lock:
            cur = self._db.execute("DELETE FROM events WHERE ts < ?", (before,))
            self._db.commit()
            return cur.rowcount

    def count(self) -> int:
        """Number of stored events."""
        with self._lock:
            return self._db.execute("SELECT COUNT(*) FROM events").fetchone()[0]

    def oldest(self) -> float | None:
        """Time of the oldest stored event."""
        with self._lock:
            return self._db.execute("SELECT MIN(ts) FROM events").fetchone()[0]

    def backfilled(self) -> set[str]:
        """Entities whose recorder history has already been imported."""
        with self._lock:
            rows = self._db.execute("SELECT entity_id FROM backfilled").fetchall()
        return {r[0] for r in rows}

    def mark_backfilled(self, entity_ids: Iterable[str]) -> None:
        """Remember that these entities' history was imported."""
        with self._lock:
            self._db.executemany(
                "INSERT OR IGNORE INTO backfilled VALUES (?)",
                [(e,) for e in entity_ids],
            )
            self._db.commit()
