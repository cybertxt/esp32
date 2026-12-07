#!/usr/bin/env python3
"""Local status bridge for the AgentLamp.

Hooks POST events to 127.0.0.1:8765. This process keeps one BLE link to the
ESP32-S3 and writes three state bytes. A menu bar is used when rumps is
installed; otherwise the same loop runs in the terminal.
"""

import asyncio
import datetime
import glob
import json
import os
import re
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

CHAR_UUID = "6f4c0002-8b3a-4c1e-9a2d-5e7b1c0a4d10"
APPS = ("cursor", "codebuddy", "codex")
RANK = {"idle": 0, "working": 1, "error": 2, "attention": 3}
BYTE = {name: value for value, name in enumerate(("idle", "working", "error", "attention"))}
TIMEOUT_S = 15 * 60
# A "working" session with no events for this long falls back to idle.
# Stop events can be lost, and a background command can finish after its
# turn ended; neither may pin the lamp for the full TIMEOUT_S. A live turn
# survives the TTL through heartbeat refreshes. Attention keeps the long
# TTL: a question can legitimately wait on the user for a long time.
# While that card is still the latest log line, the watcher re-posts it.
WORKING_TIMEOUT_S = int(os.environ.get("AGENTLAMP_WORKING_TTL_S", "180"))
ATTENTION_REFRESH_S = 25
# A card whose close line never arrives must not hold attention forever.
ATTENTION_HOLD_S = 12 * 60 * 60
BLE_RESEND_S = 2.0
STATE_TTL = {
    "idle": 0,
    "working": WORKING_TIMEOUT_S,
    "error": TIMEOUT_S,
    "attention": TIMEOUT_S,
}
HOST = os.environ.get("AGENTLAMP_HOST", "127.0.0.1")
PORT = 8765
CURSOR_LOG_GLOB = os.path.expanduser(
    "~/Library/Application Support/Cursor/logs/*/window*/renderer.log"
)
# More specific reasons come first. reason="agent-loop" does not match
# reason="agent-loop-resumed" because the patterns require the closing quote.
CURSOR_LOG_RULES = (
    (
        re.compile(
            r'Released wakelock .* reason="user-approval-requested" '
            r"composerId=([A-Za-z0-9-]+)"
        ),
        "attention",
    ),
    (
        re.compile(
            r'Acquired wakelock .* reason="agent-loop-resumed" '
            r"composerId=([A-Za-z0-9-]+)"
        ),
        "working",
    ),
    (
        re.compile(
            r'Acquired wakelock .* reason="agent-loop" '
            r"composerId=([A-Za-z0-9-]+)"
        ),
        "working",
    ),
    (
        re.compile(
            r'Released wakelock .* reason="generation-ended" '
            r"composerId=([A-Za-z0-9-]+)"
        ),
        "idle",
    ),
)
LOG_TS_RE = re.compile(r"^(\d{4}-\d{2}-\d{2} [0-9:.]+)")
# Remote agents release the generation wakelock and then keep saving.
# Those saves are the only working signal until they stop.
CURSOR_CHECKPOINT_RE = re.compile(
    r"renderer conversation root write session=([A-Za-z0-9-]+) "
    r"reason=agent_checkpoint\b"
)


class LampState:
    def __init__(self):
        self._lock = threading.Lock()
        self._sessions = {app: {} for app in APPS}
        self._override = {app: None for app in APPS}
        # Monotonic time of the last accepted hook event, per app. Used to
        # show how long since each app last reported (visible in the menu).
        self._last_event = {app: None for app in APPS}
        # Wall time of an explicit idle, so a late event from that turn
        # cannot reopen it. Wildcard idle also seals heartbeats for the app.
        self._closed_wall = {app: {} for app in APPS}
        self._app_closed_wall = {app: None for app in APPS}
        self._hb_block = {app: set() for app in APPS}
        self._hb_open = {app: set() for app in APPS}
        self._sealed = {app: False for app in APPS}
        # Approval cards seen in the renderer log, session -> log timestamp.
        # A hook stop can race the log line; it must not hide a card the log
        # still has open.
        self._cards = {app: {} for app in APPS}
        self._log_wall = {app: {} for app in APPS}
        self._seq = 0
        self.linked = False
        self.echo = b""

    def event(self, app, session, state, heartbeat=False, refresh=False, activity=False, ts=None, log=False):
        """Record one session transition.

        ``ts`` is the wall time the event happened, not when it arrived.
        An event older than the session's last explicit transition is
        ignored. Three soft modes do not blindly assign ``state``:

        - ``heartbeat`` refreshes a live session, may raise its rank, and
          may recreate a session that expired. It does not recreate a
          session that was explicitly closed.
        - ``refresh`` bumps the TTL of a session that still exists. It
          never creates one and never downgrades attention or error.
        - ``activity`` reports that a tool is running. It may open a
          closed session when ``ts`` is newer (a child that kept going)
          but it does not downgrade attention or error.
        """
        if app not in APPS or state not in RANK or not session:
            return False
        modes = (heartbeat, refresh, activity)
        if sum(bool(mode) for mode in modes) > 1:
            return False
        if any(modes) and (state == "idle" or session == "*"):
            return False
        if session == "*" and state != "idle":
            return False
        now = time.monotonic()
        with self._lock:
            wall = self._coerce_wall(ts)
            self._apply(app, session, state, now, wall, heartbeat, refresh, activity, log)
            self._expire(now)
        return True

    def _coerce_wall(self, ts):
        if ts is not None:
            try:
                wall = float(ts)
            except (TypeError, ValueError):
                wall = None
            else:
                if wall == wall and wall not in (float("inf"), float("-inf")):
                    return wall
        # Calls without a timestamp stay ordered inside this process.
        self._seq += 1
        return time.time() + self._seq * 1e-6

    def _apply(self, app, session, state, now, wall, heartbeat, refresh, activity, log):
        bucket = self._sessions[app]
        if log:
            self._apply_log(app, session, state, bucket, now, wall)
            return
        if self._card_open(app, session) and state != "attention":
            # The approval card is still the latest log line. Hook stop,
            # shell, and working heartbeats must not cover it.
            self._touch(app, session, bucket, now)
            return
        if state == "idle":
            self._apply_idle(app, session, bucket, now, wall)
            return
        if self._is_stale(app, session, wall):
            return
        if refresh:
            self._refresh(app, session, bucket, now)
            return
        if heartbeat:
            self._heartbeat(app, session, state, bucket, now, wall)
            return
        if activity:
            self._activity(app, session, state, bucket, now, wall)
            return
        self._assign(app, session, state, now, wall)

    def _apply_log(self, app, session, state, bucket, now, wall):
        """Apply one renderer-log transition, ordered only against the log."""
        prev = self._log_wall[app].get(session)
        if prev is not None and wall < prev:
            return
        self._log_wall[app][session] = wall
        if state == "attention":
            self._cards[app][session] = wall
            self._assign(app, session, state, now, wall)
            return
        self._cards[app].pop(session, None)
        if state == "idle":
            # Log order already won, so a hook wall stamped a moment later
            # must not keep the finished generation alive.
            bucket.pop(session, None)
            prev = self._closed_wall[app].get(session)
            self._closed_wall[app][session] = wall if prev is None else max(prev, wall)
            self._hb_block[app].add(session)
            self._hb_open[app].discard(session)
            self._last_event[app] = now
            return
        self._assign(app, session, state, now, wall)

    def _card_open(self, app, session):
        return session in self._cards[app]

    def _touch(self, app, session, bucket, now):
        current = bucket.get(session)
        if current is None:
            return
        state, _seen, wall = _parts(current)
        bucket[session] = (state, now, wall)
        self._last_event[app] = now

    def _apply_idle(self, app, session, bucket, now, wall):
        if session == "*":
            prev = self._app_closed_wall[app]
            if prev is not None and wall < prev:
                return
            self._app_closed_wall[app] = wall
            for key in bucket:
                self._closed_wall[app][key] = wall
            self._cards[app].clear()
            bucket.clear()
            self._sealed[app] = True
            self._hb_open[app].clear()
            self._hb_block[app].clear()
            self._last_event[app] = now
            return
        current = bucket.get(session)
        if current is not None and wall < _wall_of(current):
            return
        prev = self._closed_wall[app].get(session)
        if current is None and prev is not None and wall <= prev:
            return
        bucket.pop(session, None)
        self._closed_wall[app][session] = wall
        self._hb_block[app].add(session)
        self._hb_open[app].discard(session)
        self._last_event[app] = now

    def _is_stale(self, app, session, wall):
        closed = self._closed_wall[app].get(session)
        if closed is not None and wall <= closed:
            return True
        app_closed = self._app_closed_wall[app]
        if app_closed is not None and wall <= app_closed:
            return True
        current = self._sessions[app].get(session)
        if current is not None and wall < _wall_of(current):
            return True
        return False

    def _refresh(self, app, session, bucket, now):
        current = bucket.get(session)
        if current is None:
            return
        state, _seen, wall = _parts(current)
        bucket[session] = (state, now, wall)
        self._last_event[app] = now

    def _heartbeat(self, app, session, state, bucket, now, wall):
        current = bucket.get(session)
        if current is not None:
            if wall < _wall_of(current):
                return
            held, _seen, held_wall = _parts(current)
            if RANK[state] > RANK[held]:
                held = state
            # Leave the explicit-transition wall alone so a log line that
            # happened before this refresh can still clear the session.
            bucket[session] = (held, now, held_wall)
            self._last_event[app] = now
            return
        if not self._heartbeat_may_create(app, session):
            return
        self._assign(app, session, state, now, wall)

    def _heartbeat_may_create(self, app, session):
        if session in self._hb_block[app]:
            return False
        if self._sealed[app] and session not in self._hb_open[app]:
            return False
        return True

    def _activity(self, app, session, state, bucket, now, wall):
        current = bucket.get(session)
        if current is not None and RANK[_parts(current)[0]] > RANK[state]:
            held, _seen, held_wall = _parts(current)
            bucket[session] = (held, now, held_wall)
            self._last_event[app] = now
            return
        self._assign(app, session, state, now, wall)

    def _assign(self, app, session, state, now, wall):
        self._sessions[app][session] = (state, now, wall)
        self._hb_block[app].discard(session)
        self._hb_open[app].add(session)
        self._last_event[app] = now

    def note_cursor_checkpoint(self, session, ts):
        """A composer saved again after its generation wakelock was released.

        That save means the turn is still working. An open approval card,
        an error, or a newer explicit close stays as it is.
        """
        if not session:
            return False
        now = time.monotonic()
        with self._lock:
            wall = self._coerce_wall(ts)
            app = "cursor"
            prev = self._log_wall[app].get(session)
            if prev is not None and wall < prev:
                return True
            closed = self._closed_wall[app].get(session)
            if closed is not None and wall <= closed:
                return True
            app_closed = self._app_closed_wall[app]
            if app_closed is not None and wall <= app_closed:
                return True
            self._log_wall[app][session] = wall
            bucket = self._sessions[app]
            current = bucket.get(session)
            if self._card_open(app, session) or (
                current is not None and RANK[_parts(current)[0]] > RANK["working"]
            ):
                self._touch(app, session, bucket, now)
            else:
                self._assign(app, session, "working", now, wall)
            self._expire(now)
        return True

    def set_override(self, app, state):
        if app not in APPS:
            return False
        if state is not None and state not in RANK:
            return False
        with self._lock:
            self._override[app] = state
        return True

    def payload(self):
        now = time.monotonic()
        with self._lock:
            self._expire(now)
            return bytes(BYTE[self._app_state(app)] for app in APPS)

    def snapshot(self):
        now = time.monotonic()
        with self._lock:
            self._expire(now)
            return {
                "linked": self.linked,
                "apps": {app: self._app_state(app) for app in APPS},
                "override": dict(self._override),
                # Seconds since each app's last accepted hook event, or None.
                "ages": {
                    app: (
                        round(now - self._last_event[app], 1)
                        if self._last_event[app] is not None
                        else None
                    )
                    for app in APPS
                },
                # Live sessions per app, so a stale one is visible at a
                # glance instead of hiding inside the aggregate state.
                "sessions": {
                    app: [
                        {
                            "session": key[:12],
                            "state": state,
                            "age_s": round(now - seen, 1),
                        }
                        for key, item in sorted(self._sessions[app].items())
                        for state, seen, _wall in [_parts(item)]
                    ]
                    for app in APPS
                },
                # The three bytes the board last echoed back, for diagnostics.
                "echo": list(self.echo),
            }

    def set_linked(self, linked):
        with self._lock:
            self.linked = linked

    def note_echo(self, data):
        with self._lock:
            self.echo = bytes(data)

    def echoed(self):
        with self._lock:
            return self.echo

    def _expire(self, now):
        for bucket in self._sessions.values():
            stale = [
                key
                for key, item in bucket.items()
                if now - _parts(item)[1] > STATE_TTL.get(_parts(item)[0], TIMEOUT_S)
            ]
            for key in stale:
                del bucket[key]

    def _app_state(self, app):
        if self._override[app] is not None:
            return self._override[app]
        best = "idle"
        for item in self._sessions[app].values():
            state = _parts(item)[0]
            if RANK[state] > RANK[best]:
                best = state
        return best


def _parts(item):
    """Return ``(state, monotonic_seen, wall)`` for a stored session."""
    wall = item[2] if len(item) > 2 else 0.0
    return item[0], item[1], wall


def _wall_of(item):
    return _parts(item)[2]


LAMP = LampState()


def log_line_epoch(line):
    """Parse a leading ``YYYY-MM-DD HH:MM:SS.mmm`` as a local-time epoch."""
    match = LOG_TS_RE.match(line)
    if not match:
        return None
    text = match.group(1)
    for fmt in ("%Y-%m-%d %H:%M:%S.%f", "%Y-%m-%d %H:%M:%S"):
        try:
            return datetime.datetime.strptime(text, fmt).timestamp()
        except ValueError:
            continue
    return None


def cursor_checkpoint(line):
    """Return ``(session, wall_ts)`` for one renderer checkpoint line."""
    match = CURSOR_CHECKPOINT_RE.search(line)
    if not match:
        return None
    return match.group(1), log_line_epoch(line)


def fold_cursor_snapshot(lines, now_wall):
    """One action per composer from a backlog of renderer lines.

    Each action is ``(session, state, wall, kind)``. ``kind`` is ``"log"``
    for a wakelock line, or ``"checkpoint"`` when a remote turn kept saving
    after ``generation-ended``. An approval card wins over a later
    checkpoint. A checkpoint older than the working TTL is not restored.
    A working or attention line older than the 12-hour hold is not
    restored either: a generation that never logged its end must not
    keep the lamp on for another 12 hours.
    """
    order = []
    lifecycle = {}
    checkpoint = {}
    for line in lines:
        event = cursor_log_event(line)
        if event is not None and event[2] is not None:
            session, state, ts = event
            if session not in lifecycle and session not in checkpoint:
                order.append(session)
            lifecycle[session] = (state, ts)
            continue
        found = cursor_checkpoint(line)
        if found is None or found[1] is None:
            continue
        session, ts = found
        if session not in lifecycle and session not in checkpoint:
            order.append(session)
        checkpoint[session] = ts
    actions = []
    for session in order:
        life = lifecycle.get(session)
        stamp = checkpoint.get(session)
        fresh = (
            stamp is not None
            and now_wall - stamp < WORKING_TIMEOUT_S
            and (life is None or (life[0] == "idle" and stamp > life[1]))
        )
        if (
            life is not None
            and life[0] == "attention"
            and _cursor_lifecycle_current(life[0], life[1], now_wall)
        ):
            actions.append((session, "attention", life[1], "log"))
            continue
        if fresh:
            actions.append((session, "working", stamp, "checkpoint"))
            continue
        if life is not None and _cursor_lifecycle_current(life[0], life[1], now_wall):
            actions.append((session, life[0], life[1], "log"))
    return actions


def _cursor_lifecycle_current(state, ts, now_wall):
    """True for idle, and for a working or attention line still inside the hold.

    Idle is always applied so an old close stays on record. A working or
    attention line older than ``ATTENTION_HOLD_S`` belongs to a Cursor
    session that is gone; restoring it would pin the lamp until the hold
    expired again.
    """
    if state == "idle":
        return True
    return now_wall - ts < ATTENTION_HOLD_S


def cursor_log_event(line):
    """Return ``(session, state, wall_ts)`` for one Cursor wakelock line.

    ``agent-loop`` and ``agent-loop-resumed`` are working, an approval card
    is attention, and ``generation-ended`` is idle. ``wall_ts`` is taken
    from the line so a delayed read cannot override a newer transition.
    """
    for pattern, state in CURSOR_LOG_RULES:
        match = pattern.search(line)
        if match:
            return match.group(1), state, log_line_epoch(line)
    return None


def take_complete_lines(buffer):
    """Split ``buffer`` into newline-terminated lines and a leftover tail."""
    if not buffer:
        return [], ""
    if buffer.endswith("\n"):
        return buffer.splitlines(keepends=True), ""
    split = buffer.rfind("\n")
    if split < 0:
        return [], buffer
    head = buffer[: split + 1]
    return head.splitlines(keepends=True), buffer[split + 1 :]


def latest_log_events(lines, parse):
    """Keep the last parsed event for each session, in first-seen order."""
    order = []
    latest = {}
    for line in lines:
        event = parse(line)
        if event is None:
            continue
        session = event[0]
        if session not in latest:
            order.append(session)
        latest[session] = event
    return [latest[key] for key in order]


class LogTail:
    """Byte-offset tail that does not consume a partial trailing line."""

    def __init__(self):
        self.offset = {}
        self.carry = {}

    def drop(self, path):
        self.offset.pop(path, None)
        self.carry.pop(path, None)

    def poll(self, path):
        """Return ``(lines, history)``.

        ``history`` is true the first time ``path`` is seen and whenever the
        file shrinks. Those lines are a backlog to fold, not a live tail.
        """
        with open(path, "rb") as stream:
            stream.seek(0, os.SEEK_END)
            size = stream.tell()
            first = path not in self.offset
            if first or size < self.offset[path]:
                self.offset[path] = 0
                self.carry[path] = b""
                history = True
            else:
                history = False
            stream.seek(self.offset[path])
            raw = stream.read()
            self.offset[path] = stream.tell()
        # Keep the tail as bytes so a multibyte character split across
        # reads (CodeBuddy's arrow, for example) is not decoded early.
        data = self.carry.get(path, b"") + raw
        split = data.rfind(b"\n")
        if split < 0:
            self.carry[path] = data
            return [], history
        complete = data[: split + 1]
        self.carry[path] = data[split + 1 :]
        text = complete.decode("utf-8", "replace")
        return text.splitlines(keepends=True), history


def update_cursor_holds(working, attention, session, state, now, log_ts=None):
    """Track generations the log still considers open.

    A chat emits ``agent-loop`` once when it starts and then nothing for
    minutes. Two such chats both expire at the working TTL and the lamp
    goes idle while they are still running. Holding them here lets the
    watcher refresh each one until ``generation-ended`` or a real stop.
    Attention keeps the log timestamp so a refresh can put the card back
    without outranking a later resume line.
    """
    if state == "working":
        working[session] = (now, now)
        attention.pop(session, None)
    elif state == "attention":
        prev = attention.get(session)
        opened = prev[0] if prev else now
        stamp = log_ts if log_ts is not None else (prev[2] if prev and len(prev) > 2 else None)
        attention[session] = (opened, now, stamp)
        working.pop(session, None)
    else:
        working.pop(session, None)
        attention.pop(session, None)


def due_hold_refreshes(holds, now, interval, limit):
    """Return sessions whose open generation should be refreshed."""
    due = []
    for session, item in list(holds.items()):
        opened, refreshed = item[0], item[1]
        if now - opened > limit:
            holds.pop(session, None)
            continue
        if now - refreshed > interval:
            due.append(session)
            holds[session] = (opened, now) + tuple(item[2:])
    return due


def cursor_log_session(path):
    """Return the Cursor launch directory that contains one renderer log."""
    return os.path.dirname(os.path.dirname(path))


def active_cursor_renderer_logs(log_dir=None):
    """Renderer logs for the Cursor launch that wrote most recently.

    ``logs/*/window*/renderer.log`` also matches launches from earlier
    days. Folding those restored generations whose ``generation-ended``
    line never arrived, and the 12-hour hold then kept the lamp working.
    """
    root = log_dir or os.path.expanduser(
        "~/Library/Application Support/Cursor/logs"
    )
    paths = glob.glob(os.path.join(root, "*", "window*", "renderer.log"))
    newest_mtime = None
    newest_session = None
    grouped = {}
    for path in paths:
        session = cursor_log_session(path)
        grouped.setdefault(session, []).append(path)
        try:
            mtime = os.path.getmtime(path)
        except OSError:
            continue
        if newest_mtime is None or mtime > newest_mtime:
            newest_mtime = mtime
            newest_session = session
    if newest_session is None:
        return []
    return grouped.get(newest_session, [])


def watch_cursor_logs():
    """Follow Cursor renderer logs and keep the lamp on the latest generation."""
    tail = LogTail()
    working = {}  # session -> (opened, last refresh), monotonic
    attention = {}
    session = None
    while True:
        paths = set(active_cursor_renderer_logs())
        current = cursor_log_session(next(iter(paths))) if paths else None
        if current != session:
            # A new Cursor launch must not keep refreshing composers that
            # only exist in the previous launch's log.
            if session is not None:
                working.clear()
                attention.clear()
                for stale in list(tail.offset):
                    tail.drop(stale)
            session = current
        for stale in set(tail.offset) - paths:
            tail.drop(stale)
        for path in paths:
            try:
                lines, history = tail.poll(path)
            except OSError:
                continue
            now = time.monotonic()
            now_wall = time.time()
            if history:
                actions = fold_cursor_snapshot(lines, now_wall)
            else:
                actions = []
                for line in lines:
                    event = cursor_log_event(line)
                    if event is not None and event[2] is not None:
                        actions.append((*event, "log"))
                        continue
                    found = cursor_checkpoint(line)
                    if found is not None and found[1] is not None:
                        actions.append((found[0], "working", found[1], "checkpoint"))
            for session, state, ts, kind in actions:
                if kind == "checkpoint":
                    # Do not arm the 12-hour hold. The next save is the
                    # refresh; three quiet minutes means the turn is over.
                    LAMP.note_cursor_checkpoint(session, ts)
                    continue
                LAMP.event("cursor", session, state, ts=ts, log=True)
                update_cursor_holds(working, attention, session, state, now, ts)
        now = time.monotonic()
        for session in due_hold_refreshes(
            working, now, ATTENTION_REFRESH_S, ATTENTION_HOLD_S
        ):
            # Do not recreate a session Stop or generation-ended already closed.
            LAMP.event("cursor", session, "working", heartbeat=True)
        for session in due_hold_refreshes(
            attention, now, ATTENTION_REFRESH_S, ATTENTION_HOLD_S
        ):
            stamp = attention.get(session, (None, None, None))[2]
            # Re-post the same log line. A hook stop that raced the card
            # cannot keep the session closed, and a later resume still wins.
            LAMP.event("cursor", session, "attention", ts=stamp, log=True)
        time.sleep(0.5)


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def do_GET(self):
        if self.path != "/status":
            self._send(404, {"error": "not found"})
            return
        self._send(200, LAMP.snapshot())

    def do_POST(self):
        try:
            length = int(self.headers.get("Content-Length", "0"))
        except ValueError:
            length = 0
        if length > 65536:
            self._send(400, {"error": "too large"})
            return
        raw = self.rfile.read(length) if length else b""
        try:
            body = json.loads(raw.decode() or "{}")
        except json.JSONDecodeError:
            self._send(400, {"error": "bad json"})
            return
        if self.path == "/event":
            ts = body.get("ts")
            try:
                ts = float(ts) if ts is not None else None
            except (TypeError, ValueError):
                ts = None
            ok = LAMP.event(
                body.get("app"),
                str(body.get("session") or ""),
                body.get("state"),
                heartbeat=body.get("heartbeat") is True,
                refresh=body.get("refresh") is True,
                activity=body.get("activity") is True,
                ts=ts,
            )
            self._send(200 if ok else 400, LAMP.snapshot())
            return
        if self.path == "/override":
            ok = LAMP.set_override(body.get("app"), body.get("state"))
            self._send(200 if ok else 400, LAMP.snapshot())
            return
        self._send(404, {"error": "not found"})

    def log_message(self, fmt, *args):
        return

    def _send(self, code, payload):
        data = json.dumps(payload).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)


def serve_http():
    server = ThreadingHTTPServer((HOST, PORT), Handler)
    server.serve_forever()


async def ble_loop():
    from bleak import BleakClient, BleakScanner

    while True:
        try:
            device = await BleakScanner.find_device_by_name("AgentLamp", timeout=6.0)
            if device is None:
                LAMP.set_linked(False)
                continue
            async with BleakClient(device) as client:
                LAMP.set_linked(True)
                print("BLE linked", device.address, flush=True)

                def on_notify(_char, data):
                    LAMP.note_echo(data)

                await client.start_notify(CHAR_UUID, on_notify)
                last = None
                last_write = 0.0
                while client.is_connected:
                    payload = LAMP.payload()
                    echo = LAMP.echoed()
                    now_m = time.monotonic()
                    changed = payload != last
                    mismatch = len(echo) == 3 and echo != payload
                    due = now_m - last_write >= BLE_RESEND_S
                    # A changed payload is written immediately. A mismatched
                    # echo or a 2s keepalive is written too, so a dropped
                    # apply cannot stick until the next agent transition.
                    if changed or ((mismatch or due) and now_m - last_write >= 0.5):
                        await client.write_gatt_char(CHAR_UUID, payload, response=True)
                        if changed:
                            print("wrote", list(payload), flush=True)
                        last = payload
                        last_write = now_m
                    await asyncio.sleep(0.25)
        except Exception as exc:
            LAMP.set_linked(False)
            print("BLE retry:", exc, flush=True)
            await asyncio.sleep(2)


def run_menu():
    import rumps

    icon = os.path.join(os.path.dirname(os.path.abspath(__file__)), "lamp_icon.png")
    marks = {"idle": "·", "working": "●", "error": "!", "attention": "?"}
    choices = (
        ("Auto", None),
        ("Idle", "idle"),
        ("Working", "working"),
        ("Needs you", "attention"),
        ("Error", "error"),
    )

    class LampApp(rumps.App):
        def __init__(self):
            # rumps adds its own "Quit" item when run() starts; never add one
            # manually or the menu shows two Quit entries.
            have_icon = os.path.exists(icon)
            # Template mode renders the lamp shape black/white to match the
            # menu bar in light and dark mode; the marks carry the state.
            super().__init__(
                "AgentLamp",
                title=None if have_icon else "Lamp",
                icon=icon if have_icon else None,
                template=True,
            )
            self._last_status = None
            self.status_item = rumps.MenuItem("Status")
            self.menu = [self.status_item, None]
            self._choice_items = {}
            for app in APPS:
                app_menu = rumps.MenuItem(app)
                self._choice_items[app] = []
                for label, state in choices:
                    item = rumps.MenuItem(label, callback=self._pick)
                    item.app_name = app
                    item.lamp_state = state
                    app_menu.add(item)
                    self._choice_items[app].append(item)
                self.menu.add(app_menu)
                self.menu.add(None)
            rumps.Timer(self._refresh, 1).start()

        def _pick(self, sender):
            LAMP.set_override(sender.app_name, sender.lamp_state)
            self._refresh(None)

        def _refresh(self, _timer):
            snap = LAMP.snapshot()
            title = "".join(marks[snap["apps"][app]] for app in APPS)
            if title != self.title:
                self.title = title
            link = "up" if snap["linked"] else "down"
            status = "Link {}  ".format(link) + "  ".join(
                self._app_line(app, snap) for app in APPS
            )
            if status != self._last_status:
                self.status_item.title = status
                self._last_status = status
            # Check the override item that matches the current override per app
            # so the menu reflects the actual state ("Auto" = no override).
            for app, items in self._choice_items.items():
                override = snap["override"][app]
                for item in items:
                    item.state = 1 if item.lamp_state == override else 0

        @staticmethod
        def _app_line(app, snap):
            kind = snap["apps"][app]
            age = snap["ages"].get(app)
            if age is None:
                return f"{app} {kind} (never reported)"
            if age < 90:
                return f"{app} {kind} ({int(age)}s ago)"
            return f"{app} {kind} ({int(age // 60)}m ago)"

    LampApp().run()


def main():
    threading.Thread(target=serve_http, daemon=True).start()
    if sys.platform == "darwin":
        threading.Thread(target=watch_cursor_logs, daemon=True).start()
    print(f"AgentLamp bridge on http://{HOST}:{PORT}", flush=True)
    terminal = "--terminal" in sys.argv
    try:
        import rumps  # noqa: F401
        have_menu = True
    except ImportError:
        have_menu = False
    if terminal or not have_menu:
        if not have_menu:
            print("rumps is not installed; running in the terminal. Ctrl-C to stop.", flush=True)
        asyncio.run(ble_loop())
        return
    threading.Thread(target=lambda: asyncio.run(ble_loop()), daemon=True).start()
    run_menu()


if __name__ == "__main__":
    main()
