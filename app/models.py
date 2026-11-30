"""
Pydantic models: they describe and validate the JSON bodies of requests.

If a body doesn't match (missing field, too long, wrong type), FastAPI
rejects it before our route code runs, and main.py turns that into a
400 {"error": "invalid_input", "detail": "..."} response.
"""

from typing import Annotated, Optional

from pydantic import BaseModel, StringConstraints, field_validator, model_validator

# Reusable string types. strip_whitespace trims spaces before checking length.
RoomName = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=40)]
Username = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=20)]
# Passwords are NOT trimmed: a space is a valid password character.
Password = Annotated[str, StringConstraints(min_length=1, max_length=72)]
MessageBody = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=1000)]


class JoinFields(BaseModel):
    """Fields shared by "create a room" and "join a room".

    A person either picks a username or sets guest = true.
    """

    username: Optional[Username] = None
    guest: bool = False
    password: Optional[Password] = None

    @field_validator("username", "password", mode="before")
    @classmethod
    def empty_string_means_none(cls, value):
        # An empty form field ("") is treated the same as leaving it out.
        return None if value == "" else value

    @field_validator("password")
    @classmethod
    def password_fits_bcrypt(cls, value):
        # bcrypt only looks at the first 72 *bytes*. Emoji and accented
        # letters take several bytes each, so check the byte length too.
        if value is not None and len(value.encode("utf-8")) > 72:
            raise ValueError("Password must be at most 72 bytes")
        return value

    @model_validator(mode="after")
    def username_or_guest(self):
        if self.guest:
            self.username = None  # guests get a generated guest#N name
        elif self.username is None:
            raise ValueError("Pick a username or join as a guest")
        elif self.username.lower().startswith("guest#"):
            raise ValueError("Names starting with 'guest#' are reserved for guests")
        return self


class CreateRoom(JoinFields):
    name: RoomName


class JoinRoom(JoinFields):
    pass


class MessageIn(BaseModel):
    body: MessageBody


class ApiError(Exception):
    """Raise this from any route to send a JSON error in our standard shape:

        {"error": "<code>", "detail": "<message>", ...extra}
    """

    def __init__(self, status: int, error: str, detail: str, **extra):
        self.status = status
        self.body = {"error": error, "detail": detail, **extra}


def message_out(row) -> dict:
    """The JSON shape of a chat message (same over HTTP and WebSocket)."""
    return {
        "id": row["id"],
        "user": row["user"],
        "body": row["body"],
        "created_at": row["created_at"],
        "edited_at": row["edited_at"],
    }
