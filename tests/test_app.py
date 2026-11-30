"""
Tests using FastAPI's TestClient (no real server or browser needed).

Run with:  pytest
"""

from datetime import datetime, timedelta, timezone

import pytest
from fastapi.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

from app import db, ws
from app.main import app


@pytest.fixture
def client(tmp_path, monkeypatch):
    # Every test gets a brand new database file and empty in-memory state.
    monkeypatch.setattr(db, "DB_PATH", str(tmp_path / "test.db"))
    ws.manager.rooms.clear()
    ws._recent_sends.clear()
    with TestClient(app) as c:
        yield c


def auth(token):
    return {"Authorization": f"Bearer {token}"}


def make_room(client, name="Lounge", username="alice", **extra):
    res = client.post("/rooms", json={"name": name, "username": username, **extra})
    assert res.status_code == 201, res.json()
    return res.json()


def join(client, room_id, **body):
    return client.post(f"/rooms/{room_id}/join", json=body)


# ------------------------------------------------------------------ HTTP


def test_create_and_list_rooms(client):
    make_room(client, "Open")
    make_room(client, "Locked", password="secret")
    rooms = {r["name"]: r for r in client.get("/rooms").json()}
    assert rooms["Open"]["has_password"] is False
    assert rooms["Locked"]["has_password"] is True
    assert "password_hash" not in rooms["Locked"]


def test_duplicate_open_room_name(client):
    make_room(client, "Lounge")
    res = client.post("/rooms", json={"name": "Lounge", "guest": True})
    assert res.status_code == 409
    assert res.json()["error"] == "room_exists"


def test_password_check(client):
    room = make_room(client, password="secret")["room"]
    assert join(client, room["id"], username="bob", password="nope").status_code == 401
    assert join(client, room["id"], username="bob").status_code == 401
    assert join(client, room["id"], username="bob", password="secret").status_code == 200


def test_duplicate_username_suggests_guest(client):
    room = make_room(client)["room"]
    res = join(client, room["id"], username="ALICE")  # case-insensitive
    assert res.status_code == 409
    assert res.json() == {"error": "name_taken", "detail": "That name is taken.", "suggestion": "guest#1"}
    res = join(client, room["id"], guest=True)
    assert res.json()["display_name"] == "guest#1"
    assert join(client, room["id"], guest=True).json()["display_name"] == "guest#2"


def test_guest_prefix_reserved(client):
    room = make_room(client)["room"]
    res = join(client, room["id"], username="guest#7")
    assert res.status_code == 400


def test_history_rules(client):
    alice = make_room(client)
    room_id = alice["room"]["id"]
    client.post(f"/rooms/{room_id}/messages", json={"body": "early"}, headers=auth(alice["token"]))

    bob = join(client, room_id, username="bob").json()
    guest = join(client, room_id, guest=True).json()
    client.post(f"/rooms/{room_id}/messages", json={"body": "late"}, headers=auth(alice["token"]))

    named_view = client.get(f"/rooms/{room_id}/messages", headers=auth(bob["token"])).json()
    guest_view = client.get(f"/rooms/{room_id}/messages", headers=auth(guest["token"])).json()
    assert [m["body"] for m in named_view] == ["early", "late"]
    assert [m["body"] for m in guest_view] == ["late"]


def test_token_required_and_room_scoped(client):
    a = make_room(client, "A")
    b = make_room(client, "B")
    assert client.get(f"/rooms/{a['room']['id']}/messages").status_code == 401
    assert client.get(f"/rooms/{a['room']['id']}/messages", headers=auth("bogus")).status_code == 401
    assert client.get(f"/rooms/{a['room']['id']}/messages", headers=auth(b["token"])).status_code == 403


def test_edit_and_delete_permissions(client):
    alice = make_room(client)
    room_id = alice["room"]["id"]
    bob = join(client, room_id, username="bob").json()
    msg = client.post(f"/rooms/{room_id}/messages", json={"body": "hi"}, headers=auth(alice["token"])).json()

    # Bob may not touch Alice's message.
    assert client.put(f"/messages/{msg['id']}", json={"body": "x"}, headers=auth(bob["token"])).status_code == 403
    assert client.delete(f"/messages/{msg['id']}", headers=auth(bob["token"])).status_code == 403

    edited = client.put(f"/messages/{msg['id']}", json={"body": "hello"}, headers=auth(alice["token"])).json()
    assert edited["body"] == "hello" and edited["edited_at"] is not None
    assert client.delete(f"/messages/{msg['id']}", headers=auth(alice["token"])).status_code == 200
    assert client.get(f"/rooms/{room_id}/messages", headers=auth(alice["token"])).json() == []


def test_leave_invalidates_token(client):
    alice = make_room(client)
    room_id = alice["room"]["id"]
    bob = join(client, room_id, username="bob").json()
    assert client.post(f"/rooms/{room_id}/leave", headers=auth(bob["token"])).status_code == 200
    assert client.get(f"/rooms/{room_id}/users", headers=auth(bob["token"])).status_code == 401
    names = [u["name"] for u in client.get(f"/rooms/{room_id}/users", headers=auth(alice["token"])).json()]
    assert names == ["alice"]


def test_close_room(client):
    alice = make_room(client)
    room_id = alice["room"]["id"]
    bob = join(client, room_id, username="bob").json()
    assert client.delete(f"/rooms/{room_id}", headers=auth(bob["token"])).status_code == 403
    assert client.delete(f"/rooms/{room_id}", headers=auth(alice["token"])).status_code == 200
    assert client.get("/rooms").json() == []
    assert join(client, room_id, username="carol").status_code == 404
    # The name can be reused once the old room is closed.
    make_room(client, "Lounge")


def test_empty_room_expires_after_five_minutes(client):
    room_id = make_room(client)["room"]["id"]
    assert len(client.get("/rooms").json()) == 1
    old = db.iso(datetime.now(timezone.utc) - timedelta(minutes=6))
    with db.get_db() as conn:
        conn.execute("UPDATE rooms SET empty_since = ? WHERE id = ?", (old, room_id))
    assert client.get("/rooms").json() == []
    assert join(client, room_id, username="bob").status_code == 404


# ------------------------------------------------------------------ WebSocket


def test_websocket_rejects_bad_token(client):
    room_id = make_room(client)["room"]["id"]
    with client.websocket_connect(f"/ws/rooms/{room_id}?token=bogus") as sock:
        with pytest.raises(WebSocketDisconnect) as info:
            sock.receive_json()
    assert info.value.code == 1008


def test_live_chat_and_presence(client):
    alice = make_room(client)
    room_id = alice["room"]["id"]
    bob = join(client, room_id, username="bob").json()

    with client.websocket_connect(f"/ws/rooms/{room_id}?token={alice['token']}") as a:
        assert a.receive_json()["type"] == "user_joined"
        assert client.get("/rooms").json()[0]["active_users"] == 1

        with client.websocket_connect(f"/ws/rooms/{room_id}?token={bob['token']}") as b:
            joined = a.receive_json()
            assert joined["type"] == "user_joined" and joined["data"]["user"] == "bob"
            assert [u["name"] for u in joined["data"]["users"]] == ["alice", "bob"]
            b.receive_json()  # bob's own user_joined

            # Socket -> everyone
            b.send_json({"type": "send_message", "data": {"body": "<b>hi</b>"}})
            assert a.receive_json()["data"]["body"] == "<b>hi</b>"
            assert b.receive_json()["type"] == "message"

            # HTTP (e.g. Postman) -> everyone's socket
            client.post(f"/rooms/{room_id}/messages", json={"body": "from http"}, headers=auth(alice["token"]))
            assert a.receive_json()["data"]["body"] == "from http"
            msg = b.receive_json()["data"]

            client.put(f"/messages/{msg['id']}", json={"body": "edited"}, headers=auth(alice["token"]))
            assert b.receive_json()["type"] == "message_edited"
            a.receive_json()
            client.delete(f"/messages/{msg['id']}", headers=auth(alice["token"]))
            assert b.receive_json() == {"type": "message_deleted", "data": {"id": msg["id"]}}
            a.receive_json()

        left = a.receive_json()
        assert left["type"] == "user_left" and left["data"]["user"] == "bob"

    with db.get_db() as conn:
        assert db.get_room(conn, room_id)["empty_since"] is not None


def test_close_room_notifies_sockets(client):
    alice = make_room(client)
    room_id = alice["room"]["id"]
    bob = join(client, room_id, username="bob").json()
    with client.websocket_connect(f"/ws/rooms/{room_id}?token={bob['token']}") as b:
        b.receive_json()
        client.delete(f"/rooms/{room_id}", headers=auth(alice["token"]))
        assert b.receive_json()["type"] == "room_closed"


def test_rate_limit(client):
    alice = make_room(client)
    room_id = alice["room"]["id"]
    codes = [
        client.post(f"/rooms/{room_id}/messages", json={"body": str(i)}, headers=auth(alice["token"])).status_code
        for i in range(6)
    ]
    assert codes == [201] * 5 + [429]
