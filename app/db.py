"""SQLite database connection, schema initialization, and transaction helpers."""

from __future__ import annotations

import sqlite3
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Iterator


SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS app_meta (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS users (
    id TEXT PRIMARY KEY,
    username TEXT NOT NULL UNIQUE COLLATE NOCASE,
    password_hash TEXT NOT NULL,
    created_at_ms INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS events (
    id TEXT PRIMARY KEY,
    organiser_id TEXT NOT NULL REFERENCES users(id),
    name TEXT NOT NULL,
    description TEXT NOT NULL DEFAULT '',
    capacity INTEGER NOT NULL CHECK (capacity > 0),
    available_seats INTEGER NOT NULL CHECK (available_seats >= 0 AND available_seats <= capacity),
    created_at_ms INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS holds (
    id TEXT PRIMARY KEY,
    event_id TEXT NOT NULL REFERENCES events(id),
    user_id TEXT NOT NULL REFERENCES users(id),
    quantity INTEGER NOT NULL CHECK (quantity > 0),
    status TEXT NOT NULL CHECK (status IN ('ACTIVE', 'CONFIRMED', 'CANCELLED', 'EXPIRED')),
    expires_at_ms INTEGER NOT NULL,
    created_at_ms INTEGER NOT NULL,
    updated_at_ms INTEGER NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_holds_active_expiry
    ON holds (status, expires_at_ms);

CREATE INDEX IF NOT EXISTS idx_holds_event_status
    ON holds (event_id, status);

CREATE INDEX IF NOT EXISTS idx_holds_user
    ON holds (user_id, created_at_ms DESC);

CREATE TABLE IF NOT EXISTS bookings (
    id TEXT PRIMARY KEY,
    hold_id TEXT NOT NULL UNIQUE REFERENCES holds(id),
    event_id TEXT NOT NULL REFERENCES events(id),
    user_id TEXT NOT NULL REFERENCES users(id),
    quantity INTEGER NOT NULL CHECK (quantity > 0),
    status TEXT NOT NULL CHECK (status IN ('CONFIRMED', 'CANCELLED')),
    idempotency_key TEXT NOT NULL,
    created_at_ms INTEGER NOT NULL,
    cancelled_at_ms INTEGER,
    UNIQUE (user_id, idempotency_key)
);

CREATE INDEX IF NOT EXISTS idx_bookings_event_status
    ON bookings (event_id, status);

CREATE INDEX IF NOT EXISTS idx_bookings_user
    ON bookings (user_id, created_at_ms DESC);

CREATE TABLE IF NOT EXISTS idempotency_records (
    user_id TEXT NOT NULL REFERENCES users(id),
    idempotency_key TEXT NOT NULL,
    hold_id TEXT NOT NULL,
    status_code INTEGER NOT NULL,
    response_json TEXT NOT NULL,
    created_at_ms INTEGER NOT NULL,
    PRIMARY KEY (user_id, idempotency_key)
);
"""


def get_connection(db_path: str) -> sqlite3.Connection:
    """Open a SQLite connection configured for explicit transactions and concurrency."""
    conn = sqlite3.connect(
        db_path,
        timeout=30.0,
        isolation_level=None,
        check_same_thread=False,
    )
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON;")
    conn.execute("PRAGMA busy_timeout = 10000;")
    return conn


def init_db(db_path: str) -> None:
    """Create parent directories, enable WAL mode, and ensure schema exists."""
    if db_path != ":memory:":
        Path(db_path).expanduser().resolve().parent.mkdir(parents=True, exist_ok=True)
    conn = get_connection(db_path)
    try:
        conn.execute("PRAGMA journal_mode = WAL;")
        conn.execute("PRAGMA synchronous = NORMAL;")
        conn.executescript(SCHEMA_SQL)
    finally:
        conn.close()


@contextmanager
def immediate_transaction(conn: sqlite3.Connection, max_retries: int = 8) -> Iterator[sqlite3.Connection]:
    """Acquire a SQLite write lock up front via BEGIN IMMEDIATE with transient lock retry."""
    attempt = 0
    while True:
        try:
            conn.execute("BEGIN IMMEDIATE;")
            break
        except sqlite3.OperationalError as exc:
            if "locked" in str(exc).lower() and attempt < max_retries:
                attempt += 1
                time.sleep(0.01 * (2 ** min(attempt, 5)))
                continue
            raise

    try:
        yield conn
        conn.execute("COMMIT;")
    except BaseException:
        try:
            conn.execute("ROLLBACK;")
        except sqlite3.Error:
            pass
        raise
