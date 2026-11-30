"""
WebSockets: live updates for everyone in a room.

HTTP is "ask, then get an answer". A WebSocket is a connection that stays
open, so the server can push events (new message, someone joined, ...) to
browsers the moment they happen.

ConnectionManager keeps every open socket in memory, grouped by room:

    rooms = {room_id: {token: Connection}}

Because it's in memory, the server must run as a single process
(uvicorn's default). HTTP routes in main.py use the same `manager`
object, so a message sent from Postman is pushed to browsers too.

Every event is JSON shaped like {"type": "...", "data": {...}}.
"""

import time
from collections import deque
from dataclasses import dataclass

from fastapi import APIRouter, WebSocket, WebSocketDisconnect
from pydantic import ValidationError

from . import db
from .auth import lookup_token
from .models import MessageIn, message_out

# Custom close code (4000-4999 are free for apps to use).
CLOSE_REPLACED = 4001  # the same token connected again, e.g. from a duplicated tab


def event(type_: str, **data) -> dict:
    """Build an event in our standard {"type", "data"} shape."""
    return {"type": type_, "data": data}


@dataclass
class Connection:
    websocket: WebSocket
    name: str
    is_guest: bool
    is_creator: bool


class ConnectionManager:
    def __init__(self):
        self.rooms: dict[int, dict[str, Connection]] = {}

    async def connect(self, room_id: int, token: str, conn: Connection) -> None:
        """Register an (already accepted) socket. One socket per token:
        if this token already had one, the old one is closed."""
        room = self.rooms.setdefault(room_id, {})
        old = room.get(token)
        room[token] = conn
        if old is not None:
            try:
                await old.websocket.close(code=CLOSE_REPLACED)
            except Exception:
                pass

    def disconnect(self, room_id: int, token: str, websocket: WebSocket | None = None) -> bool:
        """Forget a socket. Returns True if it was actually removed.

        If `websocket` is given, only remove it if it's still the current
        socket for that token (it may already have been replaced).
        """
        room = self.rooms.get(room_id, {})
        conn = room.get(token)
        if conn is None or (websocket is not None and conn.websocket is not websocket):
            return False
        del room[token]
        if not room:
            self.rooms.pop(room_id, None)
        return True

    async def broadcast(self, room_id: int, evt: dict, exclude: str | None = None) -> None:
        """Send an event to everyone in a room (optionally skipping one token).

        A socket can die at any moment. Each send is wrapped in try/except
        so one broken connection can't stop everyone else from getting
        the event. Dead sockets are dropped.
        """
        for token, conn in list(self.rooms.get(room_id, {}).items()):
            if token == exclude:
                continue
            try:
                await conn.websocket.send_json(evt)
            except Exception:
                self.disconnect(room_id, token, conn.websocket)

    async def send_to(self, token: str, evt: dict) -> None:
        """Send an event to one person only."""
        for room_id, room in list(self.rooms.items()):
            conn = room.get(token)
            if conn is not None:
                try:
                    await conn.websocket.send_json(evt)
                except Exception:
                    self.disconnect(room_id, token, conn.websocket)

    def active_users(self, room_id: int) -> list[dict]:
        """Who is online in a room right now, sorted by name."""
        users = [
            {"name": c.name, "is_guest": c.is_guest, "is_creator": c.is_creator}
            for c in self.rooms.get(room_id, {}).values()
        ]
        return sorted(users, key=lambda u: u["name"].lower())

    def remove(self, room_id: int, token: str) -> Connection | None:
        """Forget a token's socket and hand it back (so the caller can close it)."""
        conn = self.rooms.get(room_id, {}).get(token)
        if conn is not None:
            self.disconnect(room_id, token)
        return conn

    async def close_room(self, room_id: int) -> None:
        """Disconnect everyone in a room (used when the room is closed)."""
        for conn in list(self.rooms.pop(room_id, {}).values()):
            try:
                await conn.websocket.close(code=1000)
            except Exception:
                pass

    def count(self, room_id: int) -> int:
        return len(self.rooms.get(room_id, {}))

    def is_online(self, room_id: int, token: str) -> bool:
        return token in self.rooms.get(room_id, {})


# The one shared manager used by both the WebSocket endpoint and HTTP routes.
manager = ConnectionManager()


# ------------------------------------------------------------------ presence


async def announce_joined(room_id: int, name: str) -> None:
    """Someone came online: stop the empty-room timer and tell everyone."""
    with db.get_db() as conn:
        db.mark_room_occupied(conn, room_id)
    await manager.broadcast(room_id, event("user_joined", user=name, users=manager.active_users(room_id)))


async def announce_left(room_id: int, name: str) -> None:
    """Someone went offline or left: tell everyone, and if the room is now
    empty, start its 5-minute timer."""
    await manager.broadcast(room_id, event("user_left", user=name, users=manager.active_users(room_id)))
    if manager.count(room_id) == 0:
        with db.get_db() as conn:
            db.mark_room_empty(conn, room_id)


# ------------------------------------------------------------------ rate limit
# Optional extra: at most 5 messages per 3 seconds per token.

RATE_LIMIT = 5
RATE_WINDOW = 3.0  # seconds
_recent_sends: dict[str, deque] = {}


def allow_message(token: str) -> bool:
    """Return False if this token has sent too many messages recently."""
    stamps = _recent_sends.setdefault(token, deque())
    cutoff = time.monotonic() - RATE_WINDOW
    while stamps and stamps[0] < cutoff:
        stamps.popleft()
    if len(stamps) >= RATE_LIMIT:
        return False
    stamps.append(time.monotonic())
    return True


# ------------------------------------------------------------------ endpoint

router = APIRouter()


@router.websocket("/ws/rooms/{room_id}")
async def room_socket(websocket: WebSocket, room_id: int, token: str = ""):
    """Browsers can't set headers on WebSockets, so the token comes in the URL:
    ws://localhost:8000/ws/rooms/1?token=<token>
    """
    # Accept first, then close with code 1008 ("policy violation") if the
    # token is bad. Closing before accepting would only give the browser a
    # generic failure, and the frontend needs 1008 to know it should go home.
    await websocket.accept()
    user = lookup_token(token) if token else None
    if user is None or user["room_id"] != room_id or not user["is_open"]:
        await websocket.close(code=1008, reason="Invalid token")
        return

    conn = Connection(
        websocket=websocket,
        name=user["display_name"],
        is_guest=bool(user["is_guest"]),
        is_creator=user["token"] == user["creator_token"],
    )
    await manager.connect(room_id, token, conn)
    await announce_joined(room_id, conn.name)

    try:
        while True:
            try:
                incoming = await websocket.receive_json()
            except ValueError:  # not valid JSON
                await websocket.send_json(event("error", detail="Messages must be JSON."))
                continue
            await handle_client_event(room_id, user, incoming)
    except (WebSocketDisconnect, RuntimeError):
        # The browser went away (tab closed, network lost) or we closed it.
        pass
    finally:
        # A dropped connection is NOT the same as leaving: the person stays a
        # member and can reconnect with the same token, but is now offline.
        # disconnect() returns False if the socket was already removed
        # (by /leave, a room close, or a newer tab), so we don't announce twice.
        if manager.disconnect(room_id, token, websocket):
            await announce_left(room_id, conn.name)


async def handle_client_event(room_id: int, user, incoming) -> None:
    """React to one event sent by a browser."""
    token = user["token"]
    if not isinstance(incoming, dict):
        await manager.send_to(token, event("error", detail="Events must be JSON objects."))
        return
    kind = incoming.get("type")
    data = incoming.get("data") or {}

    if kind == "send_message":
        try:
            body = MessageIn.model_validate(data).body
        except ValidationError:
            await manager.send_to(token, event("error", detail="Messages must be 1 to 1000 characters."))
            return
        if not allow_message(token):
            await manager.send_to(token, event("error", detail="Slow down! Max 5 messages per 3 seconds."))
            return
        # Always save to SQLite first, then broadcast. If saving fails,
        # nobody sees a message that doesn't really exist.
        with db.get_db() as conn:
            row = db.add_message(conn, room_id, user["id"], body)
        await manager.broadcast(room_id, event("message", **message_out(row)))

    elif kind == "typing":
        # Optional extra: "alice is typing..." shown to everyone else.
        await manager.broadcast(room_id, event("typing", user=user["display_name"]), exclude=token)

    else:
        await manager.send_to(token, event("error", detail=f"Unknown event type: {kind!r}"))
