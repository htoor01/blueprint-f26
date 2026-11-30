"""
Authentication helpers.

There are no accounts. Access works like a meeting room:
  * A room may have a password (stored only as a bcrypt hash).
  * Joining a room gives you a random session token. That token says
    "this is person X in room Y" and is sent with every later request.

Authentication = proving who you are (room password, then token).
Authorization  = deciding what you may do (edit only your own messages,
                 close the room only if you created it).
"""

import secrets

import bcrypt
from fastapi import Depends
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer

from . import db
from .models import ApiError


def new_token() -> str:
    """A random, unguessable session token (about 43 URL-safe characters)."""
    return secrets.token_urlsafe(32)


def hash_password(password: str) -> str:
    # bcrypt adds a random salt and is deliberately slow, which makes
    # guessing passwords from a stolen database very expensive.
    return bcrypt.hashpw(password.encode("utf-8"), bcrypt.gensalt()).decode("utf-8")


def check_password(password: str, password_hash: str) -> bool:
    return bcrypt.checkpw(password.encode("utf-8"), password_hash.encode("utf-8"))


# HTTPBearer reads the "Authorization: Bearer <token>" header for us.
# It also adds an "Authorize" button to the /docs page.
# auto_error=False lets us send our own error shape when the header is missing.
bearer = HTTPBearer(auto_error=False)


def lookup_token(token: str):
    """Return the room_users row (joined with its room) if the token may be used.

    A token is valid when it exists and its owner hasn't left the room.
    Returns None otherwise. Shared by HTTP routes and the WebSocket endpoint.
    """
    with db.get_db() as conn:
        user = db.get_user_by_token(conn, token)
    if user is None or user["left_at"] is not None:
        return None
    return user


def current_user(credentials: HTTPAuthorizationCredentials | None = Depends(bearer)):
    """FastAPI dependency: who is making this request?

    Add `user = Depends(current_user)` to a route to require a valid token.
    """
    if credentials is None:
        raise ApiError(401, "missing_token", "Send your token as 'Authorization: Bearer <token>'.")
    user = lookup_token(credentials.credentials)
    if user is None:
        raise ApiError(401, "invalid_token", "This token is not valid (or you already left the room).")
    if not user["is_open"]:
        raise ApiError(404, "room_closed", "This room is no longer available.")
    return user


def require_member(user, room_id: int) -> None:
    """Authorization check: a token only works for the room it was issued in."""
    if user["room_id"] != room_id:
        raise ApiError(403, "not_member", "Your token belongs to a different room.")
