"""
FastAPI application: routes, error handling, and static file serving.

Run with:  uvicorn app.main:app --reload
"""

import sqlite3
from contextlib import asynccontextmanager

from fastapi import Depends, FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from starlette.concurrency import run_in_threadpool
from starlette.exceptions import HTTPException as StarletteHTTPException

from . import db
from .auth import check_password, current_user, hash_password, new_token, require_member
from .models import ApiError, CreateRoom, JoinRoom, MessageIn


@asynccontextmanager
async def lifespan(app: FastAPI):
    # Runs once at startup: create tables and reset the empty-room timers.
    db.init_db()
    yield


app = FastAPI(title="Chatroom", lifespan=lifespan)


# ------------------------------------------------------------------ errors
# Every error leaves the server in the same JSON shape:
#   {"error": "<short_code>", "detail": "<human readable message>"}


@app.exception_handler(ApiError)
async def api_error_handler(request: Request, exc: ApiError):
    return JSONResponse(status_code=exc.status, content=exc.body)


@app.exception_handler(RequestValidationError)
async def validation_error_handler(request: Request, exc: RequestValidationError):
    # Pydantic found a problem with the request body. Report the first one.
    first = exc.errors()[0]
    loc = list(first["loc"])
    if loc and loc[0] == "body":
        loc = loc[1:]  # "body" here just means "the JSON request body"
    field = ".".join(str(part) for part in loc)
    message = first["msg"].removeprefix("Value error, ")
    detail = f"{field}: {message}" if field else message
    return JSONResponse(status_code=400, content={"error": "invalid_input", "detail": detail})


@app.exception_handler(StarletteHTTPException)
async def http_error_handler(request: Request, exc: StarletteHTTPException):
    # Covers things like unknown URLs (404) or wrong HTTP method (405).
    code = "not_found" if exc.status_code == 404 else "http_error"
    return JSONResponse(status_code=exc.status_code, content={"error": code, "detail": str(exc.detail)})


# ------------------------------------------------------------------ helpers


def room_info(room) -> dict:
    """The public view of a room. Never includes the password hash or tokens."""
    return {
        "id": room["id"],
        "name": room["name"],
        "has_password": room["password_hash"] is not None,
        "is_open": bool(room["is_open"]),
    }


def message_out(row) -> dict:
    """The JSON shape of a chat message (same over HTTP and WebSocket)."""
    return {
        "id": row["id"],
        "user": row["user"],
        "body": row["body"],
        "created_at": row["created_at"],
        "edited_at": row["edited_at"],
    }


# ------------------------------------------------------------------ rooms


@app.post("/rooms", status_code=201)
async def create_room(body: CreateRoom):
    """Create a room and join it as its creator."""
    # bcrypt is slow on purpose, so run it in a worker thread and keep
    # the server responsive to other requests meanwhile.
    password_hash = await run_in_threadpool(hash_password, body.password) if body.password else None
    token = new_token()
    display_name = "guest#1" if body.guest else body.username

    with db.get_db() as conn:
        try:
            room_id = db.create_room(conn, body.name, password_hash, token)
        except sqlite3.IntegrityError:
            raise ApiError(409, "room_exists", "An open room with that name already exists.")
        # The creator's token is both their session token and the room's creator_token.
        db.add_user(conn, room_id, display_name, body.guest, token)
        room = db.get_room(conn, room_id)

    return {
        "room": room_info(room),
        "token": token,
        "display_name": display_name,
        "is_guest": body.guest,
        "is_creator": True,
    }


@app.get("/rooms")
async def list_rooms():
    """List open rooms. Passwords are reported only as has_password."""
    with db.get_db() as conn:
        rows = db.list_open_rooms(conn)
    return [
        {
            "id": row["id"],
            "name": row["name"],
            "has_password": bool(row["has_password"]),
            "active_users": 0,  # filled in once WebSockets exist
        }
        for row in rows
    ]


@app.get("/rooms/{room_id}")
async def get_room(room_id: int):
    with db.get_db() as conn:
        room = db.get_room(conn, room_id)
    if room is None:
        raise ApiError(404, "room_not_found", "This room is no longer available.")
    return room_info(room)


@app.post("/rooms/{room_id}/join")
async def join_room(room_id: int, body: JoinRoom):
    """Join a room with a username, or as a guest. Returns a session token."""
    with db.get_db() as conn:
        room = db.get_room(conn, room_id)
    # Same answer for "never existed" and "closed", so we don't leak which.
    if room is None or not room["is_open"]:
        raise ApiError(404, "room_not_found", "This room is no longer available.")

    # Check the password before anything else, so people without it
    # can't even find out which usernames are taken.
    if room["password_hash"] is not None:
        if body.password is None or not await run_in_threadpool(
            check_password, body.password, room["password_hash"]
        ):
            raise ApiError(401, "wrong_password", "Incorrect password.")

    token = new_token()
    with db.get_db() as conn:
        if body.guest:
            display_name = db.next_guest_name(conn, room_id)
        else:
            display_name = body.username
            if db.name_taken(conn, room_id, display_name):
                raise ApiError(
                    409,
                    "name_taken",
                    "That name is taken.",
                    suggestion=db.next_guest_name(conn, room_id),
                )
        try:
            db.add_user(conn, room_id, display_name, body.guest, token)
        except sqlite3.IntegrityError:
            # Two people grabbed the same name at the same instant.
            raise ApiError(409, "name_taken", "That name is taken.",
                           suggestion=db.next_guest_name(conn, room_id))

    return {
        "room": room_info(room),
        "token": token,
        "display_name": display_name,
        "is_guest": body.guest,
        "is_creator": False,
    }


@app.post("/rooms/{room_id}/leave")
async def leave_room(room_id: int, user=Depends(current_user)):
    require_member(user, room_id)
    with db.get_db() as conn:
        db.leave_room(conn, user["id"])
    return {"detail": "You left the room."}


@app.get("/rooms/{room_id}/users")
async def list_users(room_id: int, user=Depends(current_user)):
    """Everyone who is still a member, with an "online" flag."""
    require_member(user, room_id)
    with db.get_db() as conn:
        rows = db.list_members(conn, room_id)
    return [
        {
            "name": row["display_name"],
            "is_guest": bool(row["is_guest"]),
            "is_creator": bool(row["is_creator"]),
            "joined_at": row["joined_at"],
            "online": False,  # filled in once WebSockets exist
        }
        for row in rows
    ]


# ------------------------------------------------------------------ messages


@app.get("/rooms/{room_id}/messages")
async def get_messages(room_id: int, user=Depends(current_user)):
    """Message history. Named users see everything; guests only what was
    sent after they joined. The rule lives here, on the server, so a guest
    can't get around it by editing the frontend."""
    require_member(user, room_id)
    since = user["joined_at"] if user["is_guest"] else None
    with db.get_db() as conn:
        rows = db.get_history(conn, room_id, since)
    return [message_out(row) for row in rows]


@app.post("/rooms/{room_id}/messages", status_code=201)
async def send_message(room_id: int, body: MessageIn, user=Depends(current_user)):
    require_member(user, room_id)
    with db.get_db() as conn:
        row = db.add_message(conn, room_id, user["id"], body.body)
    return message_out(row)
