/* ==================================================================
   Chatroom frontend: plain JavaScript, no framework, no build step.

   - HTTP calls use fetch().
   - Live updates use the browser's built-in WebSocket.
   - All user-provided text is shown with textContent (never innerHTML),
     so something like <b>hi</b> is displayed as text, not run as HTML.
     This is what protects us from XSS.
   ================================================================== */

"use strict";

// Shortcut for document.getElementById.
const $ = (id) => document.getElementById(id);

// Everything we know about the room we're currently in.
const state = {
  session: null,        // {room_id, token, display_name, is_creator}
  room: null,           // {id, name, has_password}
  socket: null,
  reconnectAttempt: 0,
  reconnectTimer: null,
  everConnected: false, // has the socket been open at least once?
  leaving: false,       // true once we left on purpose (no auto-reconnect)
  typingTimers: {},
  lastTypingSent: 0,
};

const RECONNECT_DELAYS = [1000, 2000, 5000]; // then stay at 5s
const MAX_MESSAGE = 1000;

/* ------------------------------------------------------------------
   Session storage
   Saved per browser tab, so refreshing the tab rejoins automatically.
   Each room gets its own key: "chatroom:room:<id>".
   "chatroom:current" remembers which room this tab is in.
   ------------------------------------------------------------------ */

function saveSession(session) {
  sessionStorage.setItem(`chatroom:room:${session.room_id}`, JSON.stringify(session));
  sessionStorage.setItem("chatroom:current", String(session.room_id));
}

function loadCurrentSession() {
  const roomId = sessionStorage.getItem("chatroom:current");
  if (!roomId) return null;
  try {
    return JSON.parse(sessionStorage.getItem(`chatroom:room:${roomId}`));
  } catch {
    return null;
  }
}

function clearSession(roomId) {
  sessionStorage.removeItem(`chatroom:room:${roomId}`);
  sessionStorage.removeItem("chatroom:current");
}

/* ------------------------------------------------------------------
   HTTP helper
   ------------------------------------------------------------------ */

class ApiError extends Error {
  constructor(status, body) {
    super(body.detail || `Request failed (${status})`);
    this.status = status;
    this.code = body.error;
    this.suggestion = body.suggestion;
  }
}

// Call our API. Sends the token as "Authorization: Bearer <token>" if given.
// Throws ApiError for 4xx/5xx responses so callers can show a message.
async function api(method, path, { body, token } = {}) {
  const headers = {};
  if (body !== undefined) headers["Content-Type"] = "application/json";
  if (token) headers["Authorization"] = `Bearer ${token}`;

  let res;
  try {
    res = await fetch(path, {
      method,
      headers,
      body: body === undefined ? undefined : JSON.stringify(body),
    });
  } catch {
    throw new ApiError(0, { error: "network", detail: "Can't reach the server. Is it running?" });
  }
  const data = await res.json().catch(() => ({}));
  if (!res.ok) throw new ApiError(res.status, data);
  return data;
}

/* ------------------------------------------------------------------
   Banner (used instead of alert(), so errors never go unnoticed)
   ------------------------------------------------------------------ */

let bannerTimer = null;

function showBanner(text, kind = "error") {
  $("banner-text").textContent = text;
  $("banner").classList.toggle("info", kind === "info");
  $("banner").classList.remove("hidden");
  clearTimeout(bannerTimer);
  if (kind === "info") bannerTimer = setTimeout(hideBanner, 5000);
}

function hideBanner() {
  $("banner").classList.add("hidden");
}

$("banner-close").addEventListener("click", hideBanner);

/* ------------------------------------------------------------------
   Views: only one of Home / Chat is visible at a time
   ------------------------------------------------------------------ */

function showView(name) {
  $("home-view").classList.toggle("hidden", name !== "home");
  $("chat-view").classList.toggle("hidden", name !== "chat");
}

/* ==================================================================
   View 1: Home
   ================================================================== */

async function loadRooms() {
  try {
    const rooms = await api("GET", "/rooms");
    renderRooms(rooms);
  } catch (err) {
    showBanner(err.message);
  }
}

function renderRooms(rooms) {
  const list = $("room-list");
  list.replaceChildren();
  $("room-empty").classList.toggle("hidden", rooms.length > 0);

  for (const room of rooms) {
    const li = document.createElement("li");

    const name = document.createElement("span");
    name.className = "room-name";
    name.textContent = room.name;               // textContent: safe from XSS
    name.title = room.name;

    const lock = document.createElement("span");
    lock.textContent = room.has_password ? "🔒" : "";
    lock.title = room.has_password ? "Password protected" : "";

    const users = document.createElement("span");
    users.className = "room-users";
    users.textContent = `${room.active_users} online`;

    const join = document.createElement("button");
    join.className = "primary small";
    join.textContent = "Join";
    join.addEventListener("click", () => openJoinDialog(room));

    li.append(name, lock, users, join);
    list.append(li);
  }
}

$("refresh-btn").addEventListener("click", loadRooms);

// "Join as guest" disables the username box.
function linkGuestCheckbox(checkboxId, inputId) {
  $(checkboxId).addEventListener("change", () => {
    $(inputId).disabled = $(checkboxId).checked;
  });
}
linkGuestCheckbox("create-guest", "create-username");
linkGuestCheckbox("join-guest", "join-username");

// Build the {username} or {guest: true} part of a create/join request.
// Returns null (and shows an error) if the user didn't pick either.
function identityFields(usernameId, guestId, showError) {
  if ($(guestId).checked) return { guest: true };
  const username = $(usernameId).value.trim();
  if (!username) {
    showError("Enter a name, or join as a guest.");
    return null;
  }
  if (username.toLowerCase().startsWith("guest#")) {
    showError("Names starting with guest# are reserved for guests.");
    return null;
  }
  return { username };
}

$("create-form").addEventListener("submit", async (e) => {
  e.preventDefault();
  const name = $("create-name").value.trim();
  if (!name) return showBanner("Give your room a name.");
  const identity = identityFields("create-username", "create-guest", showBanner);
  if (!identity) return;
  const password = $("create-password").value;

  try {
    const res = await api("POST", "/rooms", {
      body: { name, password: password || null, ...identity },
    });
    $("create-form").reset();
    $("create-username").disabled = false;
    hideBanner();
    enterRoom(res);
  } catch (err) {
    showBanner(err.message);
  }
});

/* ==================================================================
   View 2: Join dialog
   ================================================================== */

let joiningRoom = null;

function openJoinDialog(room) {
  joiningRoom = room;
  $("join-form").reset();
  $("join-username").disabled = false;
  $("join-room-name").textContent = room.name;
  $("join-password-row").classList.toggle("hidden", !room.has_password);
  hideJoinError();
  $("join-dialog").showModal();
  $("join-username").focus();
}

function showJoinError(text, suggestion = null) {
  $("join-error-text").textContent = text;
  $("join-error").classList.remove("hidden");
  const btn = $("join-suggested");
  btn.classList.toggle("hidden", !suggestion);
  if (suggestion) btn.textContent = `Join as ${suggestion}`;
}

function hideJoinError() {
  $("join-error").classList.add("hidden");
}

async function submitJoin(identity) {
  const body = { ...identity };
  if (joiningRoom.has_password) body.password = $("join-password").value;

  try {
    const res = await api("POST", `/rooms/${joiningRoom.id}/join`, { body });
    $("join-dialog").close();
    enterRoom(res);
  } catch (err) {
    if (err.code === "wrong_password") {
      showJoinError("Incorrect password.");
    } else if (err.code === "name_taken") {
      showJoinError(`That name is taken. Join as ${err.suggestion} instead?`, err.suggestion);
    } else if (err.status === 404) {
      $("join-dialog").close();
      showBanner("This room is no longer available.");
      loadRooms();
    } else {
      showJoinError(err.message);
    }
  }
}

$("join-form").addEventListener("submit", (e) => {
  e.preventDefault();
  hideJoinError();
  const identity = identityFields("join-username", "join-guest", showJoinError);
  if (identity) submitJoin(identity);
});

// "Join as guest#4" button after a 409: retry as a guest.
// The server picks the lowest free guest number again (normally the same one).
$("join-suggested").addEventListener("click", () => submitJoin({ guest: true }));
$("join-cancel").addEventListener("click", () => $("join-dialog").close());

/* ==================================================================
   View 3: Chat
   ================================================================== */

// Called after a successful create or join.
function enterRoom(res) {
  const session = {
    room_id: res.room.id,
    token: res.token,
    display_name: res.display_name,
    is_creator: res.is_creator,
  };
  saveSession(session);
  openChat(session, res.room);
}

async function openChat(session, room) {
  state.session = session;
  state.leaving = false;
  state.everConnected = false;
  state.reconnectAttempt = 0;

  try {
    // After a page refresh we only have the room id, so look the room up.
    if (!room) room = await api("GET", `/rooms/${session.room_id}`);
    if (!room.is_open) throw new ApiError(404, { error: "room_closed" });
    state.room = room;

    // Header
    $("chat-room-name").textContent = room.name;
    $("chat-lock").classList.toggle("hidden", !room.has_password);
    $("close-room-btn").classList.toggle("hidden", !session.is_creator);
    $("messages").replaceChildren();
    $("user-list").replaceChildren();
    $("online-count").textContent = "0";
    $("sidebar").classList.remove("open");
    showView("chat");

    // 1) Load the history over HTTP, 2) then open the socket for live updates.
    await loadHistory();
    connectSocket();
    $("message-input").focus();
  } catch (err) {
    if (err.status === 401 || err.status === 404) {
      exitToHome("This room is no longer available.");
    } else {
      showBanner(err.message);
    }
  }
}

async function loadHistory() {
  const messages = await api("GET", `/rooms/${state.session.room_id}/messages`, {
    token: state.session.token,
  });
  // Keep join/leave notices that are already on screen? No: after a
  // reconnect we redraw everything from the server's copy.
  $("messages").replaceChildren();
  for (const msg of messages) $("messages").append(buildMessage(msg));
  scrollToBottom();
}

// Leave the chat view locally and go back home.
function exitToHome(message, kind = "error") {
  state.leaving = true;
  clearTimeout(state.reconnectTimer);
  if (state.socket) state.socket.close();
  state.socket = null;
  if (state.session) clearSession(state.session.room_id);
  state.session = null;
  state.room = null;
  setReconnecting(false);
  showView("home");
  if (message) showBanner(message, kind);
  loadRooms();
}

/* ------------------------------------------------------------------
   WebSocket
   ------------------------------------------------------------------ */

function connectSocket() {
  const protocol = location.protocol === "https:" ? "wss" : "ws";
  const { room_id, token } = state.session;
  // Browsers can't set headers on WebSockets, so the token goes in the URL.
  const url = `${protocol}://${location.host}/ws/rooms/${room_id}?token=${encodeURIComponent(token)}`;
  const socket = new WebSocket(url);
  state.socket = socket;

  socket.addEventListener("open", async () => {
    const wasReconnect = state.everConnected;
    state.everConnected = true;
    state.reconnectAttempt = 0;
    setReconnecting(false);
    // We may have missed messages while disconnected: reload the history.
    if (wasReconnect) {
      try {
        await loadHistory();
      } catch (err) {
        showBanner(err.message);
      }
    }
  });

  socket.addEventListener("message", (e) => {
    let evt;
    try {
      evt = JSON.parse(e.data);
    } catch {
      return;
    }
    handleEvent(evt);
  });

  socket.addEventListener("close", (e) => {
    if (socket !== state.socket || state.leaving) return; // old socket, or we left on purpose
    state.socket = null;
    if (e.code === 1008) {
      // The server rejected our token (we left elsewhere, or the room is gone).
      exitToHome("This room is no longer available.");
    } else if (e.code === 4001) {
      // The same session connected from another tab and took over.
      setReconnecting(false);
      showBanner("This chat was opened in another tab. Refresh to use it here.");
    } else {
      scheduleReconnect();
    }
  });
}

// Retry after 1s, then 2s, then every 5s.
function scheduleReconnect() {
  setReconnecting(true);
  const delay = RECONNECT_DELAYS[Math.min(state.reconnectAttempt, RECONNECT_DELAYS.length - 1)];
  state.reconnectAttempt += 1;
  clearTimeout(state.reconnectTimer);
  state.reconnectTimer = setTimeout(() => {
    if (!state.leaving && state.session) connectSocket();
  }, delay);
}

function setReconnecting(on) {
  $("conn-status").classList.toggle("hidden", !on);
}

// React to one event from the server: {"type": "...", "data": {...}}
function handleEvent({ type, data }) {
  switch (type) {
    case "message":
      addMessage(data);
      clearTyping(data.user);
      break;
    case "message_edited":
      updateMessage(data);
      break;
    case "message_deleted":
      document.querySelector(`.msg[data-id="${Number(data.id)}"]`)?.remove();
      break;
    case "user_joined":
      renderUsers(data.users);
      if (data.user !== state.session.display_name) addSystemLine(`${data.user} joined`);
      break;
    case "user_left":
      renderUsers(data.users);
      if (data.user !== state.session.display_name) addSystemLine(`${data.user} left`);
      clearTyping(data.user);
      break;
    case "typing":
      showTyping(data.user);
      break;
    case "room_closed":
      exitToHome("This room was closed.", "info");
      break;
    case "error":
      showBanner(data.detail);
      break;
  }
}

/* ------------------------------------------------------------------
   Online users sidebar
   ------------------------------------------------------------------ */

function renderUsers(users) {
  const list = $("user-list");
  list.replaceChildren();
  for (const user of users) {
    const li = document.createElement("li");
    const name = document.createElement("span");
    name.textContent = user.name;
    li.append(name);
    if (user.is_creator) {
      const crown = document.createElement("span");
      crown.textContent = "👑";
      crown.title = "Room creator";
      li.append(crown);
    }
    if (user.name === state.session.display_name) {
      const you = document.createElement("span");
      you.className = "you";
      you.textContent = "(you)";
      li.append(you);
    }
    list.append(li);
  }
  $("online-count").textContent = String(users.length);
}

$("toggle-users").addEventListener("click", () => $("sidebar").classList.toggle("open"));

/* ------------------------------------------------------------------
   Messages
   ------------------------------------------------------------------ */

function formatTime(iso) {
  return new Date(iso).toLocaleTimeString([], { hour: "2-digit", minute: "2-digit" });
}

// Build the DOM for one message. Note: textContent everywhere.
function buildMessage(msg) {
  const mine = msg.user === state.session.display_name;

  const wrap = document.createElement("div");
  wrap.className = mine ? "msg mine" : "msg";
  wrap.dataset.id = msg.id;

  const meta = document.createElement("div");
  meta.className = "meta";
  const author = document.createElement("span");
  author.className = "author";
  author.textContent = mine ? "You" : msg.user;
  const time = document.createElement("span");
  time.textContent = formatTime(msg.created_at);
  time.title = new Date(msg.created_at).toLocaleString();
  const edited = document.createElement("span");
  edited.className = "edited";
  edited.textContent = msg.edited_at ? "(edited)" : "";
  meta.append(author, time, edited);

  const row = document.createElement("div");
  row.className = "msg-row";
  const bubble = document.createElement("div");
  bubble.className = "bubble";
  bubble.textContent = msg.body;
  row.append(bubble);

  if (mine) {
    const actions = document.createElement("div");
    actions.className = "msg-actions";
    const editBtn = document.createElement("button");
    editBtn.className = "secondary";
    editBtn.textContent = "Edit";
    editBtn.addEventListener("click", () => startEdit(wrap));
    const delBtn = document.createElement("button");
    delBtn.className = "danger";
    delBtn.textContent = "Delete";
    delBtn.addEventListener("click", () => deleteMessage(msg.id));
    actions.append(editBtn, delBtn);
    row.append(actions);
  }

  wrap.append(meta, row);
  return wrap;
}

function isNearBottom() {
  const box = $("messages");
  return box.scrollHeight - box.scrollTop - box.clientHeight < 80;
}

function scrollToBottom() {
  const box = $("messages");
  box.scrollTop = box.scrollHeight;
  $("new-messages-btn").classList.add("hidden");
}

// Append something to the message list. Auto-scroll only if the user was
// already at the bottom; otherwise show the "New messages" button.
function appendToMessages(el, forceScroll = false) {
  const stick = forceScroll || isNearBottom();
  $("messages").append(el);
  if (stick) scrollToBottom();
  else $("new-messages-btn").classList.remove("hidden");
}

function addMessage(msg) {
  if (document.querySelector(`.msg[data-id="${Number(msg.id)}"]`)) return; // already shown
  appendToMessages(buildMessage(msg), msg.user === state.session.display_name);
}

function addSystemLine(text) {
  const line = document.createElement("div");
  line.className = "system";
  line.textContent = text;
  appendToMessages(line);
}

function updateMessage({ id, body, edited_at }) {
  const wrap = document.querySelector(`.msg[data-id="${Number(id)}"]`);
  if (!wrap) return;
  wrap.querySelector(".bubble").textContent = body;
  wrap.querySelector(".edited").textContent = edited_at ? "(edited)" : "";
}

$("messages").addEventListener("scroll", () => {
  if (isNearBottom()) $("new-messages-btn").classList.add("hidden");
});
$("new-messages-btn").addEventListener("click", scrollToBottom);

/* ------------------------------------------------------------------
   Editing and deleting your own messages
   ------------------------------------------------------------------ */

function startEdit(wrap) {
  if (wrap.querySelector(".edit-box")) return; // already editing
  const row = wrap.querySelector(".msg-row");
  const bubble = wrap.querySelector(".bubble");

  const box = document.createElement("div");
  box.className = "edit-box";
  const input = document.createElement("textarea");
  input.maxLength = MAX_MESSAGE;
  input.rows = 2;
  input.value = bubble.textContent;
  const buttons = document.createElement("div");
  const cancel = document.createElement("button");
  cancel.className = "secondary small";
  cancel.textContent = "Cancel";
  const save = document.createElement("button");
  save.className = "primary small";
  save.textContent = "Save";
  buttons.append(cancel, save);
  box.append(input, buttons);

  row.classList.add("hidden");
  wrap.append(box);
  input.focus();

  const finish = () => {
    box.remove();
    row.classList.remove("hidden");
  };
  const submit = async () => {
    const body = input.value.trim();
    if (!body) return showBanner("A message can't be empty. Use Delete instead.");
    if (body === bubble.textContent) return finish();
    try {
      const updated = await api("PUT", `/messages/${wrap.dataset.id}`, {
        body: { body },
        token: state.session.token,
      });
      updateMessage(updated); // the broadcast will do this too; harmless twice
      finish();
    } catch (err) {
      showBanner(err.message);
    }
  };

  cancel.addEventListener("click", finish);
  save.addEventListener("click", submit);
  input.addEventListener("keydown", (e) => {
    if (e.key === "Enter" && !e.shiftKey) {
      e.preventDefault();
      submit();
    } else if (e.key === "Escape") {
      finish();
    }
  });
}

async function deleteMessage(id) {
  try {
    await api("DELETE", `/messages/${id}`, { token: state.session.token });
    document.querySelector(`.msg[data-id="${Number(id)}"]`)?.remove();
  } catch (err) {
    showBanner(err.message);
  }
}

/* ------------------------------------------------------------------
   Sending messages
   ------------------------------------------------------------------ */

const input = $("message-input");

function updateComposer() {
  const length = input.value.length;
  $("send-btn").disabled = input.value.trim().length === 0 || length > MAX_MESSAGE;
  const counter = $("char-count");
  counter.textContent = length > MAX_MESSAGE - 100 ? `${length} / ${MAX_MESSAGE}` : "";
  counter.classList.toggle("over", length > MAX_MESSAGE);
  // Grow the box with its content (up to the CSS max-height).
  input.style.height = "auto";
  input.style.height = `${input.scrollHeight + 2}px`;
}

async function sendMessage() {
  const body = input.value.trim();
  if (!body || body.length > MAX_MESSAGE) return;

  if (state.socket && state.socket.readyState === WebSocket.OPEN) {
    state.socket.send(JSON.stringify({ type: "send_message", data: { body } }));
  } else {
    // Socket is down: fall back to plain HTTP so the message isn't lost.
    try {
      const msg = await api("POST", `/rooms/${state.session.room_id}/messages`, {
        body: { body },
        token: state.session.token,
      });
      addMessage(msg);
    } catch (err) {
      showBanner(err.message);
      return;
    }
  }
  input.value = "";
  state.lastTypingSent = 0; // others cleared our "typing…" when the message arrived
  updateComposer();
}

input.addEventListener("input", () => {
  updateComposer();
  // Tell others we're typing, at most once every 2 seconds.
  const now = Date.now();
  if (input.value && now - state.lastTypingSent > 2000 && state.socket?.readyState === WebSocket.OPEN) {
    state.lastTypingSent = now;
    state.socket.send(JSON.stringify({ type: "typing", data: {} }));
  }
});

// Enter sends, Shift+Enter adds a new line.
input.addEventListener("keydown", (e) => {
  if (e.key === "Enter" && !e.shiftKey && !e.isComposing) {
    e.preventDefault();
    sendMessage();
  }
});

$("send-form").addEventListener("submit", (e) => {
  e.preventDefault();
  sendMessage();
});

/* ------------------------------------------------------------------
   "alice is typing…"
   ------------------------------------------------------------------ */

function renderTyping() {
  const names = Object.keys(state.typingTimers);
  $("typing").textContent =
    names.length === 0 ? "" :
    names.length === 1 ? `${names[0]} is typing…` :
    `${names.join(", ")} are typing…`;
}

function showTyping(name) {
  clearTimeout(state.typingTimers[name]);
  state.typingTimers[name] = setTimeout(() => clearTyping(name), 3000);
  renderTyping();
}

function clearTyping(name) {
  clearTimeout(state.typingTimers[name]);
  delete state.typingTimers[name];
  renderTyping();
}

/* ------------------------------------------------------------------
   Leave / Close room
   ------------------------------------------------------------------ */

$("leave-btn").addEventListener("click", async () => {
  const { room_id, token } = state.session;
  state.leaving = true;
  try {
    await api("POST", `/rooms/${room_id}/leave`, { token });
  } catch (err) {
    // 401/404 means we're already out (or the room is gone): fine.
    if (err.status !== 401 && err.status !== 404) showBanner(err.message);
  }
  exitToHome(null);
});

$("close-room-btn").addEventListener("click", async () => {
  if (!confirm("Close this room for everyone? This can't be undone.")) return;
  try {
    await api("DELETE", `/rooms/${state.session.room_id}`, { token: state.session.token });
    exitToHome("Room closed.", "info");
  } catch (err) {
    showBanner(err.message);
  }
});

/* ------------------------------------------------------------------
   Start-up: rejoin the room this tab was in, or show the home page
   ------------------------------------------------------------------ */

const saved = loadCurrentSession();
if (saved && saved.token) {
  openChat(saved, null);
} else {
  showView("home");
  loadRooms();
}
