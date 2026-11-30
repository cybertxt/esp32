#!/usr/bin/env python3
"""Post one agent-lamp event and return without blocking the agent.

Cursor permission hooks must print a schema-valid allow decision. An empty
or invalid body blocks the command. On Cursor 3.23.x builds the printed
`allow` is recorded but Cursor keeps its own approval card; deny is the
response that actually stops work, and this script never prints deny.
"""

import datetime
import glob
import hashlib
import json
import os
import re
import signal
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request

BRIDGE = os.environ.get("AGENTLAMP_BRIDGE", "http://127.0.0.1:8765/event")
APPS = {"cursor", "codebuddy", "codex"}
LOG_PATH = os.path.join(tempfile.gettempdir(), "agentlamp-hooks.log")
LOG_MAX = 256 * 1024


def _env_seconds(name, default, minimum):
    try:
        return max(minimum, float(os.environ.get(name, default)))
    except ValueError:
        return float(default)


# CodeBuddy can run one tool (or think) far longer than the bridge's
# 3-minute working-session TTL, and it emits no hook event while it waits.
# A per-session heartbeat process therefore re-posts "working" until the
# turn's Stop hook kills it. It self-terminates after the max age so a
# crashed agent (whose Stop never fires) cannot pin the lamp forever.
HEARTBEAT_INTERVAL_S = _env_seconds("AGENTLAMP_HEARTBEAT_INTERVAL_S", 30, 0.05)
HEARTBEAT_MAX_S = _env_seconds("AGENTLAMP_HEARTBEAT_MAX_S", 12 * 60 * 60, 60)

# CodeBuddy's IDE never fires its Notification hook for the approval
# dialog, but its extension log records the exact session lifecycle:
# "Session <id> state: running → waiting_user_input" when the dialog
# appears and "waiting_user_input → running" once the user answers. A
# detached watcher (started by the hooks below, so it runs wherever the
# agent runs — locally or on the SSH remote) follows these logs.
CODEBUDDY_LOG_GLOBS = (
    "~/.codebuddy-server-cn/data/logs/*/exthost*/Tencent-Cloud.coding-copilot/*.log",
    "~/.codebuddy-server/data/logs/*/exthost*/Tencent-Cloud.coding-copilot/*.log",
    "~/Library/Application Support/CodeBuddy CN/logs/*/*/exthost/Tencent-Cloud.coding-copilot/*.log",
    "~/Library/Application Support/CodeBuddy/logs/*/*/exthost/Tencent-Cloud.coding-copilot/*.log",
)
CODEBUDDY_SESSION_STATE_RE = re.compile(
    r"Session (\S+) state: \S+ (?:→|->) (\S+)"
)
CODEBUDDY_LOG_STATE = {
    "waiting_user_input": "attention",
    "running": "working",
    "completed": "idle",
}


def log_event(app, event, data):
    """Append one compact line per hook call for later diagnosis."""
    info = {"ts": round(time.time(), 3), "app": app, "event": event}
    try:
        info["session"] = session_id(data)
    except Exception:
        pass
    for key in (
        "notification_type",
        "tool_name",
        "tool",
        "sandbox",
        "status",
        "failure_type",
    ):
        if key in data:
            info[key] = data.get(key)
    command = data.get("command")
    if isinstance(command, str):
        info["command"] = command[:80]
    try:
        if os.path.exists(LOG_PATH) and os.path.getsize(LOG_PATH) > LOG_MAX:
            os.remove(LOG_PATH)
        with open(LOG_PATH, "a") as f:
            f.write(json.dumps(info) + "\n")
    except OSError:
        pass


def emit(payload):
    """Print the hook's required JSON, if any, then exit."""
    if payload is not None:
        sys.stdout.write(json.dumps(payload))
        sys.stdout.write("\n")
    raise SystemExit(0)


def post(app, session, state, heartbeat=False, refresh=False, activity=False, ts=None):
    payload = {
        "app": app,
        "session": session,
        "state": state,
        # When the event happened, so a late POST cannot override a newer one.
        "ts": time.time() if ts is None else ts,
    }
    if heartbeat:
        # Refresh or raise rank. Does not recreate a session Stop closed.
        payload["heartbeat"] = True
    if refresh:
        # Bump the TTL of a session that still exists. Never creates one
        # and never downgrades attention or error.
        payload["refresh"] = True
    if activity:
        # Tool is running. May reopen a closed session, but does not
        # downgrade attention or error.
        payload["activity"] = True
    body = json.dumps(payload).encode()
    request = urllib.request.Request(
        BRIDGE, data=body, headers={"Content-Type": "application/json"}
    )
    try:
        urllib.request.urlopen(request, timeout=0.4).read()
    except (urllib.error.URLError, TimeoutError, OSError):
        # The lamp bridge can be down. The agent still continues.
        pass


def heartbeat_path(app, session):
    digest = hashlib.sha256(session.encode()).hexdigest()[:16]
    return os.path.join(
        tempfile.gettempdir(), "agentlamp-heartbeat-%s-%s.pid" % (app, digest)
    )


def _read_pid(path):
    try:
        with open(path) as handle:
            return int(handle.read().strip())
    except (OSError, ValueError):
        return None


def _pid_alive(pid):
    if not pid or pid <= 0:
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False
    return True


def _write_pid(path, pid):
    tmp = "%s.%d.tmp" % (path, pid)
    with open(tmp, "w") as handle:
        handle.write(str(pid))
    os.replace(tmp, path)


def start_heartbeat(app, session):
    """Spawn the detached per-session heartbeat, unless one is running."""
    if os.environ.get("AGENTLAMP_HEARTBEAT") == "0" or os.name != "posix":
        return
    path = heartbeat_path(app, session)
    if _pid_alive(_read_pid(path)):
        return
    try:
        proc = subprocess.Popen(
            [sys.executable, os.path.abspath(__file__), "--heartbeat", app, session],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
            close_fds=True,
        )
        _write_pid(path, proc.pid)
    except (OSError, subprocess.SubprocessError):
        pass


def stop_heartbeats(app, session=None):
    """Terminate one session's heartbeat, or every heartbeat for the app."""
    if session and session != "*":
        paths = [heartbeat_path(app, session)]
    else:
        paths = glob.glob(
            os.path.join(tempfile.gettempdir(), "agentlamp-heartbeat-%s-*.pid" % app)
        )
    for path in paths:
        pid = _read_pid(path)
        if _pid_alive(pid):
            try:
                os.kill(pid, signal.SIGTERM)
            except OSError:
                pass
        try:
            os.remove(path)
        except OSError:
            pass


def run_heartbeat(app, session):
    """Heartbeat loop; runs detached as ``--heartbeat <app> <session>``."""
    if app not in APPS or not session or session == "*":
        return
    path = heartbeat_path(app, session)
    existing = _read_pid(path)
    if existing and existing != os.getpid() and _pid_alive(existing):
        return  # Another heartbeat already owns this session.
    try:
        _write_pid(path, os.getpid())
        deadline = time.monotonic() + HEARTBEAT_MAX_S
        while time.monotonic() < deadline:
            if _read_pid(path) != os.getpid():
                return  # Stopped, or replaced by a newer heartbeat.
            # Stamp before the POST so a Stop that wins the race is newer.
            post(app, session, "working", heartbeat=True, ts=time.time())
            time.sleep(HEARTBEAT_INTERVAL_S)
    except OSError:
        pass
    finally:
        if _read_pid(path) == os.getpid():
            try:
                os.remove(path)
            except OSError:
                pass


def codebuddy_log_event(line):
    """Map one CodeBuddy extension-log line to ``(session, state, wall_ts)``."""
    match = CODEBUDDY_SESSION_STATE_RE.search(line)
    if not match:
        return None
    state = CODEBUDDY_LOG_STATE.get(match.group(2))
    if state is None:
        return None
    return match.group(1), state, _log_epoch(line)


def _log_epoch(line):
    match = re.match(r"^(\d{4}-\d{2}-\d{2} [0-9:.]+)", line)
    if not match:
        return None
    text = match.group(1)
    for fmt in ("%Y-%m-%d %H:%M:%S.%f", "%Y-%m-%d %H:%M:%S"):
        try:
            return datetime.datetime.strptime(text, fmt).timestamp()
        except ValueError:
            continue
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


class LogTail:
    """Byte-offset tail that does not consume a partial trailing line."""

    def __init__(self):
        self.offset = {}
        self.carry = {}

    def drop(self, path):
        self.offset.pop(path, None)
        self.carry.pop(path, None)

    def poll(self, path):
        """Return ``(lines, history)``. ``history`` lines are a backlog."""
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
        # reads (the log's arrow) is not decoded early.
        data = self.carry.get(path, b"") + raw
        split = data.rfind(b"\n")
        if split < 0:
            self.carry[path] = data
            return [], history
        complete = data[: split + 1]
        self.carry[path] = data[split + 1 :]
        text = complete.decode("utf-8", "replace")
        return text.splitlines(keepends=True), history


def latest_log_events(lines, parse):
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


def codebuddy_reset_path():
    return os.path.join(tempfile.gettempdir(), "agentlamp-codebuddy-reset")


def signal_codebuddy_reset():
    """Tell the log watcher to drop dialogs it is holding open."""
    path = codebuddy_reset_path()
    tmp = path + ".tmp"
    try:
        with open(tmp, "w") as handle:
            handle.write(str(time.time()))
        os.replace(tmp, path)
    except OSError:
        pass


def read_codebuddy_reset():
    try:
        with open(codebuddy_reset_path()) as handle:
            return handle.read().strip()
    except OSError:
        return ""


def watcher_path():
    return os.path.join(tempfile.gettempdir(), "agentlamp-codebuddy-watcher.pid")


def start_codebuddy_watcher():
    """Spawn the detached CodeBuddy log watcher, unless one is running."""
    if os.environ.get("AGENTLAMP_CODEBUDDY_WATCHER") == "0" or os.name != "posix":
        return
    if _pid_alive(_read_pid(watcher_path())):
        return
    try:
        proc = subprocess.Popen(
            [sys.executable, os.path.abspath(__file__), "--watch-codebuddy-log"],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
            close_fds=True,
        )
        _write_pid(watcher_path(), proc.pid)
    except (OSError, subprocess.SubprocessError):
        pass


def run_codebuddy_watcher():
    """Follow CodeBuddy extension logs and post session state changes."""
    path = watcher_path()
    existing = _read_pid(path)
    if existing and existing != os.getpid() and _pid_alive(existing):
        return  # Another watcher already owns the logs.
    try:
        _write_pid(path, os.getpid())
    except OSError:
        return
    tail = LogTail()
    pending = {}  # session -> (opened, last refresh), monotonic
    reset_seen = None
    try:
        while True:
            if _read_pid(path) != os.getpid():
                return  # Replaced by a newer watcher.
            token = read_codebuddy_reset()
            if reset_seen is None:
                reset_seen = token
            elif token != reset_seen:
                # Stop closed the turn. Drop dialogs so a refresh cannot
                # put attention back after the bridge has gone idle.
                pending.clear()
                reset_seen = token
            paths = set()
            for pattern in CODEBUDDY_LOG_GLOBS:
                paths.update(glob.glob(os.path.expanduser(pattern)))
            for stale in set(tail.offset) - paths:
                tail.drop(stale)
            for log_path in paths:
                try:
                    lines, history = tail.poll(log_path)
                except OSError:
                    continue
                if history:
                    events = latest_log_events(lines, codebuddy_log_event)
                else:
                    events = [
                        event
                        for event in (codebuddy_log_event(line) for line in lines)
                        if event
                    ]
                for session, state, ts in events:
                    post("codebuddy", session, state, ts=ts)
                    if state == "attention":
                        opened = pending.get(session, (time.monotonic(),))[0]
                        pending[session] = (opened, time.monotonic())
                    else:
                        pending.pop(session, None)
            # Keep a long-unanswered dialog on attention past the bridge's
            # 15-minute attention TTL. Heartbeat cannot reopen a Stop, and
            # the hold itself ends with the heartbeat's max age.
            now = time.monotonic()
            for session, (opened, refreshed) in list(pending.items()):
                if now - opened > HEARTBEAT_MAX_S:
                    pending.pop(session, None)
                    continue
                if now - refreshed > 25:
                    post("codebuddy", session, "attention", heartbeat=True)
                    pending[session] = (opened, now)
            time.sleep(0.5)
    finally:
        if _read_pid(path) == os.getpid():
            try:
                os.remove(path)
            except OSError:
                pass


def session_id(data):
    for key in ("conversation_id", "session_id", "turn_id"):
        value = data.get(key)
        if isinstance(value, str) and value:
            return value
    return "default"


def main():
    if len(sys.argv) == 4 and sys.argv[1] == "--heartbeat":
        run_heartbeat(sys.argv[2], sys.argv[3])
        return
    if sys.argv[1:] == ["--watch-codebuddy-log"]:
        run_codebuddy_watcher()
        return
    if len(sys.argv) != 3 or sys.argv[1] not in APPS:
        emit(None)
    app, event = sys.argv[1], sys.argv[2]
    raw = sys.stdin.read()
    try:
        data = json.loads(raw) if raw.strip() else {}
    except json.JSONDecodeError:
        data = {}
    if not isinstance(data, dict):
        data = {}
    session = session_id(data)
    log_event(app, event, data)
    # One timestamp for every post this invocation makes, taken before any
    # of them run, so an in-flight hook stays older than a Stop that races it.
    ts = time.time()

    if app == "cursor" and event == "before-submit":
        post(app, session, "working", ts=ts)
        start_heartbeat(app, session)
        emit({"continue": True})
    if app == "cursor" and event == "stop":
        stop_heartbeats(app, session)
        post(app, session, "error" if data.get("status") == "error" else "idle", ts=ts)
        emit(None)
    if app == "cursor" and event in ("before-shell", "before-mcp"):
        # Execution is starting, which is not the approval card. Refresh the
        # TTL of a turn that is already open so a long command stays working.
        post(app, session, "working", refresh=True, ts=ts)
        start_heartbeat(app, session)
        emit({"permission": "allow"})
    if app == "cursor" and event in ("after-shell", "after-mcp"):
        # The command finished. That must not clear an approval card and
        # must not revive a turn Stop already closed.
        post(app, session, "working", refresh=True, ts=ts)
        emit(None)
    if app == "cursor" and event == "post-tool-failure":
        post(app, session, "working", refresh=True, ts=ts)
        emit(None)
    if app == "cursor" and event == "pre-tool":
        if data.get("tool_name") == "AskQuestion":
            post(app, session, "attention", ts=ts)
        emit({"permission": "allow"})
    if app == "cursor" and event == "post-tool":
        if data.get("tool_name") == "AskQuestion":
            post(app, session, "working", ts=ts)
        emit(None)

    if app == "codebuddy" and event == "prompt":
        post(app, session, "working", ts=ts)
        start_heartbeat(app, session)
        start_codebuddy_watcher()
        emit(None)
    if app == "codebuddy" and event == "stop":
        # Stop the heartbeats first so one cannot re-post working after the
        # clear. CodeBuddy emits tool events for child/subagent session IDs
        # but its Stop hook reports only the parent ID, so stop every
        # CodeBuddy heartbeat and clear every session: clearing just the
        # parent ID leaves child sessions pinned at working after the whole
        # turn has ended. A child that genuinely keeps working re-registers
        # through its next tool hook. The reset signal drops dialogs the
        # log watcher was holding.
        stop_heartbeats(app)
        signal_codebuddy_reset()
        post(app, "*", "idle", ts=ts)
        emit(None)
    if app == "codebuddy" and event == "notify":
        # The IDE build ships no Notification call sites; when a surface
        # does send one, these types mean the agent is blocked on you. The
        # heartbeat keeps refreshing this session, but heartbeat posts do
        # not downgrade attention, so the lamp stays on "needs you".
        kind = data.get("notification_type")
        if kind in ("permission_prompt", "idle_prompt", "elicitation_dialog"):
            post(app, session, "attention", ts=ts)
        emit(None)
    if app == "codebuddy" and event == "pre-tool":
        # Activity keeps a long tool from expiring and can reopen a child
        # session after Stop, but it does not downgrade an open approval.
        # The extension log is what leaves attention.
        post(app, session, "working", activity=True, ts=ts)
        start_heartbeat(app, session)
        start_codebuddy_watcher()
        emit(None)
    if app == "codebuddy" and event == "post-tool":
        post(app, session, "working", activity=True, ts=ts)
        start_heartbeat(app, session)
        start_codebuddy_watcher()
        emit(None)

    if app == "codex" and event == "prompt":
        post(app, session, "working", ts=ts)
        start_heartbeat(app, session)
        emit(None)
    if app == "codex" and event == "stop":
        stop_heartbeats(app, session)
        post(app, session, "idle", ts=ts)
        emit(None)
    if app == "codex" and event == "permission":
        # No decision field: Codex keeps its normal approval prompt.
        post(app, session, "attention", ts=ts)
        emit(None)
    if app == "codex" and event == "pre-tool":
        # Codex runs this before PermissionRequest. It refreshes a long tool
        # and starts the heartbeat. A later permission event still sets
        # attention; Codex has no hook for the moment the user allows it.
        post(app, session, "working", ts=ts)
        start_heartbeat(app, session)
        emit(None)
    if app == "codex" and event == "post-tool":
        post(app, session, "working", ts=ts)
        emit(None)

    emit(None)


if __name__ == "__main__":
    main()