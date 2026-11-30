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


def iso(moment: datetime) -> str:
    """Format a UTC time as an ISO string, e.g. 2026-11-30T16:35:00.123456+00:00.

    All timestamps use this exact format, so comparing them as strings
    in SQL gives the same result as comparing the actual times.
    Microseconds keep "sent before I joined" and "sent after" apart.
    """
    return moment.astimezone(timezone.utc).isoformat(timespec="microseconds")


def now() -> str:
    """Current UTC time as an ISO string."""
    return iso(datetime.now(timezone.utc))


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


# ---------------------------------------------------------------- rooms


def create_room(conn, name, password_hash, creator_token) -> int:
    """Insert a room and return its new id.

    Raises sqlite3.IntegrityError if an open room already has this name
    (enforced by the partial UNIQUE index idx_open_room_name).
    """
    ts = now()
    cur = conn.execute(
        "INSERT INTO rooms (name, password_hash, creator_token, created_at, empty_since) "
        "VALUES (?, ?, ?, ?, ?)",
        # empty_since starts as "now": nobody has connected over WebSocket yet.
        (name, password_hash, creator_token, ts, ts),
    )
    return cur.lastrowid


def get_room(conn, room_id):
    return conn.execute("SELECT * FROM rooms WHERE id = ?", (room_id,)).fetchone()


def list_open_rooms(conn):
    # "password_hash IS NOT NULL" gives 1 or 0, so we never send the hash itself.
    return conn.execute(
        "SELECT id, name, password_hash IS NOT NULL AS has_password "
        "FROM rooms WHERE is_open = 1 ORDER BY created_at DESC"
    ).fetchall()


# ---------------------------------------------------------------- room members


def add_user(conn, room_id, display_name, is_guest, token):
    """Add a person to a room and return their new room_users row."""
    cur = conn.execute(
        "INSERT INTO room_users (room_id, display_name, is_guest, token, joined_at) "
        "VALUES (?, ?, ?, ?, ?)",
        (room_id, display_name, int(is_guest), token, now()),
    )
    return conn.execute("SELECT * FROM room_users WHERE id = ?", (cur.lastrowid,)).fetchone()


def name_taken(conn, room_id, display_name) -> bool:
    """Is this name already used in the room? Case-insensitive ("Bob" == "bob")."""
    row = conn.execute(
        "SELECT 1 FROM room_users WHERE room_id = ? AND display_name = ? COLLATE NOCASE",
        (room_id, display_name),
    ).fetchone()
    return row is not None


def next_guest_name(conn, room_id) -> str:
    """Return guest#N, where N is the lowest positive number not used in this room."""
    rows = conn.execute(
        "SELECT display_name FROM room_users WHERE room_id = ? AND display_name LIKE 'guest#%'",
        (room_id,),
    ).fetchall()
    used = set()
    for row in rows:
        suffix = row["display_name"][len("guest#"):]
        if suffix.isdigit():
            used.add(int(suffix))
    n = 1
    while n in used:
        n += 1
    return f"guest#{n}"


def get_user_by_token(conn, token):
    """Look up a session token, together with its room (a JOIN).

    Returns None if the token doesn't exist. The caller still has to check
    left_at and is_open.
    """
    return conn.execute(
        "SELECT u.*, r.is_open, r.creator_token, r.name AS room_name "
        "FROM room_users u JOIN rooms r ON r.id = u.room_id "
        "WHERE u.token = ?",
        (token,),
    ).fetchone()


# ---------------------------------------------------------------- messages

# Every message query JOINs room_users so we can return the sender's name.
MESSAGE_COLUMNS = (
    "SELECT m.id, m.room_id, m.room_user_id, u.display_name AS user, "
    "m.body, m.created_at, m.edited_at "
    "FROM messages m JOIN room_users u ON u.id = m.room_user_id "
)


def add_message(conn, room_id, room_user_id, body):
    cur = conn.execute(
        "INSERT INTO messages (room_id, room_user_id, body, created_at) VALUES (?, ?, ?, ?)",
        (room_id, room_user_id, body, now()),
    )
    return get_message(conn, cur.lastrowid)


def get_message(conn, message_id):
    return conn.execute(MESSAGE_COLUMNS + "WHERE m.id = ?", (message_id,)).fetchone()


def get_history(conn, room_id, since=None):
    """All messages in a room, oldest first.

    since: if given (a guest's joined_at), only return messages created
    at or after that moment. Named users pass None and see everything.
    """
    if since is None:
        return conn.execute(
            MESSAGE_COLUMNS + "WHERE m.room_id = ? ORDER BY m.id", (room_id,)
        ).fetchall()
    return conn.execute(
        MESSAGE_COLUMNS + "WHERE m.room_id = ? AND m.created_at >= ? ORDER BY m.id",
        (room_id, since),
    ).fetchall()


def leave_room(conn, room_user_id) -> None:
    """Mark a member as gone. Their token stops working from now on."""
    conn.execute("UPDATE room_users SET left_at = ? WHERE id = ?", (now(), room_user_id))


def list_members(conn, room_id):
    """Current members of a room. JOIN rooms to work out who the creator is.

    The token is selected only so the server can check who is online;
    it is never sent to clients.
    """
    return conn.execute(
        "SELECT u.display_name, u.is_guest, u.joined_at, u.token, "
        "       (u.token = r.creator_token) AS is_creator "
        "FROM room_users u JOIN rooms r ON r.id = u.room_id "
        "WHERE u.room_id = ? AND u.left_at IS NULL "
        "ORDER BY u.joined_at",
        (room_id,),
    ).fetchall()


def update_message(conn, message_id, body):
    conn.execute(
        "UPDATE messages SET body = ?, edited_at = ? WHERE id = ?", (body, now(), message_id)
    )
    return get_message(conn, message_id)


def delete_message(conn, message_id) -> None:
    conn.execute("DELETE FROM messages WHERE id = ?", (message_id,))


# ---------------------------------------------------------------- room lifecycle


def mark_room_empty(conn, room_id) -> None:
    """The last live connection dropped: start the 5-minute timer."""
    conn.execute("UPDATE rooms SET empty_since = ? WHERE id = ? AND is_open = 1", (now(), room_id))


def mark_room_occupied(conn, room_id) -> None:
    """Someone connected: stop the timer."""
    conn.execute("UPDATE rooms SET empty_since = NULL WHERE id = ?", (room_id,))


def close_room(conn, room_id) -> None:
    conn.execute("UPDATE rooms SET is_open = 0 WHERE id = ?", (room_id,))


def expire_empty_rooms(conn) -> None:
    """Close every open room that has had nobody connected for 5+ minutes.

    There's no background job: this runs "lazily" whenever someone lists
    rooms or tries to join one, which is exactly when it matters.
    Because all timestamps share one ISO format, "<=" on the strings
    compares the actual times.
    """
    cutoff = iso(datetime.now(timezone.utc) - EMPTY_ROOM_TIMEOUT)
    conn.execute(
        "UPDATE rooms SET is_open = 0 "
        "WHERE is_open = 1 AND empty_since IS NOT NULL AND empty_since <= ?",
        (cutoff,),
    )


# ---------------------------------------------------------------- stats (optional extra)


def message_stats(conn) -> dict:
    """Message counts per open room and per user: JOIN + GROUP BY + ORDER BY."""
    per_room = conn.execute(
        "SELECT r.id, r.name, COUNT(m.id) AS message_count "
        "FROM rooms r LEFT JOIN messages m ON m.room_id = r.id "
        "WHERE r.is_open = 1 "
        "GROUP BY r.id "
        "ORDER BY message_count DESC, r.name"
    ).fetchall()
    per_user = conn.execute(
        "SELECT r.name AS room, u.display_name AS user, COUNT(m.id) AS message_count "
        "FROM messages m "
        "JOIN room_users u ON u.id = m.room_user_id "
        "JOIN rooms r ON r.id = m.room_id "
        "WHERE r.is_open = 1 "
        "GROUP BY u.id "
        "ORDER BY message_count DESC, u.display_name"
    ).fetchall()
    return {
        "per_room": [dict(row) for row in per_room],
        "per_user": [dict(row) for row in per_user],
    }
