# AgentLamp

A desk lamp for an ESP32-S3. The onboard RGB LED shows whether Cursor, CodeBuddy, or Codex is working, has failed, or is waiting on you.

USB powers the board and carries the serial log. The status itself travels over Bluetooth Low Energy. There is no pairing step and nothing to select in System Settings.

## What the LED means

One color per app:

| App | Color |
| --- | --- |
| Cursor | cyan |
| CodeBuddy | amber |
| Codex | violet |

The pattern says what that app is doing. A higher pattern wins. If two apps share the winning pattern, the lamp cycles their colors about every 0.8 s.

| Pattern | Meaning |
| --- | --- |
| Fast double-blink, plus one short beep | Needs you. A question, or permission to run something. This beats the other patterns. |
| Slow pulse | Working. |
| Red blink | The turn ended with an error. |
| Dim white heartbeat, about every 4 s | Linked to the Mac, and every app is idle. The lamp is on and waiting. |
| Slow white breathe | USB power is on, but the Mac bridge is not connected. |

The app colors in [AgentLamp.ino](AgentLamp.ino) are already the dim level used for blinks and the working glow.

Press BOOT (GPIO 0) to print the link and the three states on serial, and to run a short color self-test.

## How a status gets to the board

None of the three apps publishes a live “agent is busy” socket. Each one can run a user hook when a turn starts, when it ends, and when it is blocked on you. The hook does not talk to the board.

```mermaid
flowchart LR
  cursor[Cursor hooks]
  buddy[CodeBuddy hooks]
  codex[Codex hooks]
  bridge[Mac bridge on 127.0.0.1:8765]
  esp[ESP32-S3 AgentLamp]
  cursor -->|HTTP POST| bridge
  buddy -->|HTTP POST| bridge
  codex -->|HTTP POST| bridge
  bridge -->|BLE write, 3 bytes| esp
```

1. A hook runs alongside the agent and POSTs one JSON event to the bridge. Local hooks use `http://127.0.0.1:8765/event`; remote hooks reach the same endpoint through the SSH tunnel described below. The Mac bridge also follows Cursor's local renderer log for the native approval-card lifecycle that Cursor hooks do not expose.
2. [bridge.py](bridge.py) keeps a set of session ids per app. The byte it sends is the strongest state among that app’s sessions: attention, then error, then working, then idle. A quiet `working` session falls back to idle after 3 minutes (`AGENTLAMP_WORKING_TTL_S`). Each app refreshes a live turn with a heartbeat, so the TTL is only the failsafe if that heartbeat dies. An explicit idle closes the session: a late heartbeat or a command that finishes afterwards cannot open it again. A newer event can. `error` and `attention` drop after 15 minutes unless a live card or heartbeat is still refreshing them.
3. The bridge scans for the BLE name `AgentLamp` and writes three bytes to one GATT characteristic. The board notifies the same three bytes back. The bridge writes again when that echo disagrees, and at least every 2 seconds, so a dropped update does not stick until the next change.

The ESP32-S3 has BLE 5 only. Classic Bluetooth serial is not available, so the Mac must use CoreBluetooth. The bridge does that through Python `bleak`. Only one bridge can hold the connection. A second Mac must stop the first bridge before it connects.

### BLE contract

| | |
| --- | --- |
| Device name | `AgentLamp` |
| Service | `6f4c0001-8b3a-4c1e-9a2d-5e7b1c0a4d10` |
| Characteristic | `6f4c0002-8b3a-4c1e-9a2d-5e7b1c0a4d10` (read, write, write-without-response, notify) |
| Payload | 3 bytes: Cursor, CodeBuddy, Codex |
| Byte values | `0` idle, `1` working, `2` error, `3` attention |

No bonding and no passcode. The bridge connects to the first board advertising that name.

### Where each state comes from

Hooks return immediately and do not approve or block the agent. If the bridge is down, the hook gives up after 0.4 s and the agent continues.

**Cursor** (`~/.cursor/hooks.json`, user-level, so every workspace counts):

- `beforeSubmitPrompt` sets working and starts a heartbeat, so a long think does not fall idle at 3 minutes. `stop` stops that heartbeat and sets idle, or error when `status` is `error`.
- `beforeShellExecution` and `beforeMCPExecution` refresh the open turn. They do not mean an approval card. `afterShellExecution`, `afterMCPExecution`, and `postToolUseFailure` refresh a turn that is still open: they do not clear an approval card, and they do not bring back a turn `stop` already closed.
- `preToolUse` / `postToolUse` for the tool name `AskQuestion` set attention, then working again.
- The Mac bridge follows `renderer.log` files from the Cursor launch that wrote most recently, not earlier launch directories still on disk. `agent-loop` is working, `user-approval-requested` is attention, `agent-loop-resumed` is working, and `generation-ended` is idle. Each line keeps the time it was logged, so a line read late cannot override a newer transition. The first time a file is seen, the bridge applies the latest line for each composer, which restores a turn or a card that was already open, unless that working or attention line is already older than 12 hours. An open generation and an open card are each refreshed every 25 seconds, for at most 12 hours, so two long-running chats do not fall idle together when no new wakelock line arrives. A remote turn can release that wakelock and keep writing `agent_checkpoint` lines; a checkpoint newer than `generation-ended` is working again, and it does not cover an open approval card. The lamp returns to idle three minutes after those checkpoints stop. A partial line is held until its newline arrives. This works for local and SSH-remote workspaces because the approval UI and the renderer log live on the Mac.

Cursor has no public hook that means “an approval card is on screen,” so command duration is never guessed as attention. The renderer-log lifecycle is an internal Cursor 3.27.6 signal and may need adjustment if Cursor changes its log format. Explicit `AskQuestion` calls still report attention. A reply that merely ends with a question mark is a finished turn, so the lamp goes idle. Cloud agents and Tab autocomplete do not move the lamp. Docs: [cursor.com/docs/hooks](https://cursor.com/docs/hooks).

**CodeBuddy** (`~/.codebuddy/settings.json`, hooks beta since v1.16):

- `UserPromptSubmit` sets working and starts a per-session heartbeat. CodeBuddy can run a single tool for many minutes without emitting any hook event, so the heartbeat re-posts working every 30 s (`AGENTLAMP_HEARTBEAT_INTERVAL_S`) until `Stop`. A heartbeat refreshes the session and may raise it to attention, and it does not recreate a session `Stop` closed. It can recreate one that merely expired. The heartbeat self-terminates after 12 h (`AGENTLAMP_HEARTBEAT_MAX_S`) so a crashed agent cannot pin the lamp forever, and `AGENTLAMP_HEARTBEAT=0` disables it. Cursor and Codex use the same heartbeat.
- CodeBuddy emits tool events for parent and child/subagent session ids but reports `Stop` only for the parent. `Stop` therefore stops every CodeBuddy heartbeat, clears every CodeBuddy session, and tells the log watcher to drop dialogs it was holding. A child that genuinely keeps working re-registers through its next tool hook. A tool hook that was already in flight is older than `Stop` and is ignored.
- `Notification` runs without a matcher so every type reaches the hook; `permission_prompt`, `idle_prompt`, and `elicitation_dialog` set attention, other types are ignored. The IDE build defines these notification calls but never invokes them (zero recorded calls), so the approval dialog is detected from the extension log instead.
- The prompt/tool hooks also start a detached log watcher (`AGENTLAMP_CODEBUDDY_WATCHER=0` disables it). CodeBuddy's extension log (`Tencent-Cloud.coding-copilot` output, locally or in `~/.codebuddy-server-cn` over SSH) records `Session <id> state: running → waiting_user_input` when an approval dialog appears, `waiting_user_input → running` when the user answers, and `running → completed` at the end; the watcher maps these to attention, working, and idle for that exact session. It re-posts attention every 25 s while a dialog stays unanswered, for at most 12 hours. The first time a log is seen, the latest line for each session is applied, so a dialog that is already open is restored. A partial line is held until its newline arrives. Like the Cursor renderer signal, this log format is internal and may need adjustment if CodeBuddy changes it.
- `PreToolUse` and `PostToolUse` are activity, not a new state assignment. They keep a long tool from expiring and can reopen a child session after `Stop`, and they do not downgrade an open approval. The extension log is what leaves attention.
- Every hook invocation is appended to `$TMPDIR/agentlamp-hooks.log` (256 KB cap) so silent surfaces are easy to diagnose. Docs: [codebuddy.ai/docs/cli/hooks](https://www.codebuddy.ai/docs/cli/hooks).

**Codex** (`~/.codex/hooks.json`), not the normal ChatGPT desktop chat:

- `UserPromptSubmit` sets working and starts a heartbeat. `Stop` stops that heartbeat and sets idle.
- `PermissionRequest` sets attention and returns no decision, so Codex still shows its own approval prompt. `PreToolUse` runs before that dialog: it refreshes working and starts the heartbeat, and the later permission event still wins. `PostToolUse` sets working when it fires. Codex does not emit a hook at the moment the user allows a command, so an approved command stays on attention until `PostToolUse` or `Stop`.

Codex skips a new hook until you trust it with `/hooks`. The violet LED means Codex. The regular ChatGPT window has no documented busy signal. Docs: [developers.openai.com/codex/hooks](https://developers.openai.com/codex/hooks).

## Hardware

Generic ESP32-S3 dev board, native USB:

| Part | GPIO |
| --- | --- |
| RGB LED | 48 |
| Fallback single LED | 2 |
| BOOT button | 0, input with pull-up |
| Passive buzzer | 42, other leg to GND |

Board options match [sketch.yaml](sketch.yaml): `esp32:esp32:esp32s3`, USB CDC on boot, upload over the USB modem port. Serial is 115200.

## How to use

Commands below are run from the repository root.

### 1. Flash the board

Leave it plugged in over USB. With [arduino-cli](https://arduino.github.io/arduino-cli/) and the ESP32 core installed:

```bash
arduino-cli compile --fqbn "esp32:esp32:esp32s3:USBMode=default,CDCOnBoot=cdc,UploadMode=cdc,UploadSpeed=921600" AgentLamp
arduino-cli upload -p /dev/cu.usbmodemXXXX --fqbn "esp32:esp32:esp32s3:USBMode=default,CDCOnBoot=cdc,UploadMode=cdc,UploadSpeed=921600" AgentLamp
```

Use the modem port from `ls /dev/cu.usbmodem*`. After a reset the LED breathes white until a bridge connects.

Without the Mac, the serial monitor accepts a line of three digits (`0`–`3`) in the same order as the BLE payload, for example `1 0 3`. `s` prints the current bytes.

### 2. Run the bridge on the Mac that should drive the lamp

```bash
python3 -m venv AgentLamp/.venv
AgentLamp/.venv/bin/pip install -r AgentLamp/requirements.txt
AgentLamp/.venv/bin/python AgentLamp/bridge.py
```

Allow Bluetooth for the terminal or Python process when macOS asks. Leave the process running. The menu bar shows a lamp icon plus three marks, in order Cursor, CodeBuddy, Codex (no icon file means the text `Lamp` is used instead):

| Mark | State |
| --- | --- |
| `·` | idle |
| `●` | working |
| `?` | needs you |
| `!` | error |

Each app has Auto, Idle, Working, Needs you, and Error. Auto follows the hooks. The other four override that app until you choose Auto again. `--terminal` skips the menu and logs in the shell.

`GET http://127.0.0.1:8765/status` returns the link and the three states, the live sessions behind them, how long since each app's last hook event, and the bytes the board last echoed. `POST /event` with `{"app","session","state","ts"}` is what the hooks send. `ts` is when the event happened. An older `ts` is ignored. An idle event with `"session":"*"` clears every session for that app; the bridge rejects `*` for non-idle states. `"heartbeat": true` refreshes a live session, may raise its rank, and may recreate one that expired, but not one that was explicitly closed. `"refresh": true` bumps the TTL of a session that still exists and never downgrades it. `"activity": true` reports a running tool: it may reopen a closed session when `ts` is newer, and it does not downgrade attention or error. `POST /override` with `{"app","state"}` sets a manual state; `state: null` clears it.

The icon in the menu bar is a plain template PNG. It lives in [lamp_icon.png](lamp_icon.png); [tools/make_icon.py](tools/make_icon.py) regenerates it. To check the state logic without hardware, run `python3 -m unittest discover -s AgentLamp/tests -p "test_*.py"`.

### 3. Install hooks on that same Mac

The hook script is [hook_report.py](hook_report.py). It uses `/usr/bin/python3` and does not need the virtualenv. Point every command at the copy of the script on that machine. Copying this Mac’s `hooks.json` onto another account will not work, because the path is absolute.

Cursor, `~/.cursor/hooks.json`:

```json
{
  "version": 1,
  "hooks": {
    "beforeSubmitPrompt": [{ "command": "/usr/bin/python3 /ABS/PATH/AgentLamp/hook_report.py cursor before-submit" }],
    "stop": [{ "command": "/usr/bin/python3 /ABS/PATH/AgentLamp/hook_report.py cursor stop" }],
    "beforeShellExecution": [{ "command": "/usr/bin/python3 /ABS/PATH/AgentLamp/hook_report.py cursor before-shell" }],
    "afterShellExecution": [{ "command": "/usr/bin/python3 /ABS/PATH/AgentLamp/hook_report.py cursor after-shell" }],
    "beforeMCPExecution": [{ "command": "/usr/bin/python3 /ABS/PATH/AgentLamp/hook_report.py cursor before-mcp" }],
    "afterMCPExecution": [{ "command": "/usr/bin/python3 /ABS/PATH/AgentLamp/hook_report.py cursor after-mcp" }],
    "preToolUse": [{ "command": "/usr/bin/python3 /ABS/PATH/AgentLamp/hook_report.py cursor pre-tool", "matcher": "AskQuestion" }],
    "postToolUse": [{ "command": "/usr/bin/python3 /ABS/PATH/AgentLamp/hook_report.py cursor post-tool", "matcher": "AskQuestion" }],
    "postToolUseFailure": [{ "command": "/usr/bin/python3 /ABS/PATH/AgentLamp/hook_report.py cursor post-tool-failure", "matcher": "Shell" }]
  }
}
```

CodeBuddy, inside `~/.codebuddy/settings.json`, a `hooks` object:

- `UserPromptSubmit` → `codebuddy prompt`
- `Stop` → `codebuddy stop`
- `Notification` (no matcher) → `codebuddy notify`
- `PreToolUse` → `codebuddy pre-tool`
- `PostToolUse` → `codebuddy post-tool`

Codex, `~/.codex/hooks.json`:

- `UserPromptSubmit` → `codex prompt`
- `Stop` → `codex stop`
- `PermissionRequest` → `codex permission`
- `PreToolUse` → `codex pre-tool`
- `PostToolUse` → `codex post-tool`

Then run `/hooks` in Codex and trust the AgentLamp hook. Restart Cursor if a new prompt does not move the lamp.

### SSH remote workspace

When Cursor, CodeBuddy, or Codex runs against a workspace over SSH, the agent and its hooks execute on the remote machine. The remote hook cannot reach a bridge that only listens on the Mac. The fix is a reverse tunnel: a chosen remote port (18765 below) forwards back to port 8765 on the Mac.

On the Mac, add one line to that host's block in `~/.ssh/config`:

```ssh-config
Host your-remote-host
  RemoteForward 18765 127.0.0.1:8765
```

The left port is on the remote machine, the right one is always the Mac's bridge. Pick any free remote port; 8765 itself is often taken (a busy remote port logs an SSH warning, the session itself is unaffected). Check with `ss -tln | grep <port>` on the remote.

VS Code-based remotes (CodeBuddy, Cursor) launch the system `ssh`, which reads this file, so their next connect opens the tunnel. Reconnect the remote window after editing; hooks and settings are not hot-reloaded either.

Then, on the remote machine:

1. Copy the hook script: `scp AgentLamp/hook_report.py your-remote-host:agentlamp/`.
2. Install the same hook events in the remote `~/.codebuddy/settings.json` (or the remote workspace's `.codebuddy/settings.json`), pointing at the remote copy of the script. With the example tunnel port, prefix each command with `AGENTLAMP_BRIDGE=http://127.0.0.1:18765/event`.
3. Verify from the remote machine: `curl http://127.0.0.1:18765/status` should print the Mac bridge state, and a remote agent turn should move the lamp.

Notes:

- The remote needs Python 3 (the hook is standard library only) and the chosen remote port (18765 in the example) free. A busy port logs an SSH warning; the session itself is unaffected, but AgentLamp events cannot cross that failed tunnel.
- Remote sessions report with their own session ids and merge with local ones; the strongest state still wins.
- CodeBuddy IDE does not emit `Notification` events for permission cards, but the log watcher runs on the remote and reads the server extension log there, so IDE approval dialogs over SSH do produce an attention blink; the watcher posts through the same tunnel as the hooks.
- Without a tunnel, run the bridge on `AGENTLAMP_HOST=0.0.0.0` and point the remote hook at the Mac with `AGENTLAMP_BRIDGE=http://<mac-ip>:8765/event`. That exposes the bridge on the network; prefer the tunnel.
- If the tunnel drops, remote hooks fail after 0.4 s and the agent continues. Heartbeat and watcher posts fail the same way, so a working session falls back to idle after 3 minutes without a tunnel; error and attention sessions expire after 15 minutes. When the tunnel returns, the still-running heartbeat resumes refreshing the session, and the watcher re-posts any dialog that is still unanswered.

### Another Mac

Stop the bridge on this Mac, copy the repo to the other Mac, create the virtualenv, and start the bridge there. Install hooks on that Mac only if its own agents should drive the lamp. The board does not remember a host.
