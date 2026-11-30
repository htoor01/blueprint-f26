"""
Database layer: SQLite connection, schema creation, and query helpers.

We use Python's built-in sqlite3 module with raw SQL (no ORM).
Every query uses "?" placeholders, so user input is never pasted into SQL
text. This is what protects us from SQL injection.
"""

import os
import sqlite3
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone

# The database file lives next to wherever the server is started.
# Tests point this at a temporary file through the CHATROOM_DB variable.
DB_PATH = os.environ.get("CHATROOM_DB", "chatroom.db")

# A room with no live connections for this long gets closed.
EMPTY_ROOM_TIMEOUT = timedelta(minutes=5)

SCHEMA = """
CREATE TABLE IF NOT EXISTS rooms (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  name TEXT NOT NULL,
  password_hash TEXT,                 -- NULL = no password
  creator_token TEXT NOT NULL,
  is_open INTEGER NOT NULL DEFAULT 1,
  created_at TEXT NOT NULL,           -- ISO timestamps in UTC
  empty_since TEXT                    -- NULL while someone is connected
);
-- names must be unique only among open rooms (allows reuse after closing)
CREATE UNIQUE INDEX IF NOT EXISTS idx_open_room_name ON rooms(name) WHERE is_open = 1;

CREATE TABLE IF NOT EXISTS room_users (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  room_id INTEGER NOT NULL REFERENCES rooms(id) ON DELETE CASCADE,
  display_name TEXT NOT NULL,
  is_guest INTEGER NOT NULL DEFAULT 0,
  token TEXT NOT NULL UNIQUE,
  joined_at TEXT NOT NULL,
  left_at TEXT,                       -- NULL while still a member
  UNIQUE(room_id, display_name)
);

CREATE TABLE IF NOT EXISTS messages (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  room_id INTEGER NOT NULL REFERENCES rooms(id) ON DELETE CASCADE,
  room_user_id INTEGER NOT NULL REFERENCES room_users(id) ON DELETE CASCADE,
  body TEXT NOT NULL,
  created_at TEXT NOT NULL,
  edited_at TEXT
);
"""


def now() -> str:
    """Current UTC time as an ISO string, e.g. 2026-11-30T16:35:00.123+00:00.

    All timestamps use this exact format, so comparing them as strings
    in SQL gives the same result as comparing the actual times.
    """
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds")


def _connect() -> sqlite3.Connection:
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row  # rows behave like dicts: row["name"]
    # SQLite turns foreign key checks off by default, per connection.
    conn.execute("PRAGMA foreign_keys = ON")
    return conn


@contextmanager
def get_db():
    """Open a connection, commit if everything worked, roll back on error.

    Usage:
        with get_db() as conn:
            conn.execute(...)
    """
    conn = _connect()
    try:
        yield conn
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def init_db() -> None:
    """Create the tables if needed. Called once when the server starts."""
    with get_db() as conn:
        conn.executescript(SCHEMA)
        # Live WebSocket connections are kept in memory, so after a restart
        # nobody is connected. Start every open room's 5-minute empty timer.
        conn.execute("UPDATE rooms SET empty_since = ? WHERE is_open = 1", (now(),))
