import os
import sys
import tempfile
import time
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import bridge  # noqa: E402


class LampStateTests(unittest.TestCase):
    def test_attention_beats_error_and_working(self):
        lamp = bridge.LampState()
        lamp.event("cursor", "a", "working")
        lamp.event("cursor", "b", "error")
        lamp.event("cursor", "c", "attention")
        self.assertEqual(lamp.snapshot()["apps"]["cursor"], "attention")
        self.assertEqual(list(lamp.payload()), [3, 0, 0])

    def test_error_beats_working(self):
        lamp = bridge.LampState()
        lamp.event("codex", "a", "working")
        lamp.event("codex", "b", "error")
        self.assertEqual(lamp.payload()[2], 2)

    def test_idle_removes_only_that_session(self):
        lamp = bridge.LampState()
        lamp.event("cursor", "a", "working")
        lamp.event("cursor", "b", "working")
        self.assertTrue(lamp.event("cursor", "a", "idle"))
        self.assertEqual(lamp.snapshot()["apps"]["cursor"], "working")  # b stays
        lamp.event("cursor", "b", "idle")
        self.assertEqual(lamp.snapshot()["apps"]["cursor"], "idle")

    def test_wildcard_idle_clears_all_app_sessions(self):
        lamp = bridge.LampState()
        lamp.event("codebuddy", "parent", "working")
        lamp.event("codebuddy", "child", "working")
        lamp.event("cursor", "other-app", "working")
        self.assertTrue(lamp.event("codebuddy", "*", "idle"))
        snap = lamp.snapshot()
        self.assertEqual(snap["apps"]["codebuddy"], "idle")
        self.assertEqual(snap["sessions"]["codebuddy"], [])
        self.assertEqual(snap["apps"]["cursor"], "working")

    def test_wildcard_cannot_set_non_idle_state(self):
        lamp = bridge.LampState()
        self.assertFalse(lamp.event("codebuddy", "*", "working"))
        self.assertEqual(lamp.snapshot()["apps"]["codebuddy"], "idle")

    def test_heartbeat_creates_and_refreshes_working(self):
        lamp = bridge.LampState()
        self.assertTrue(
            lamp.event("codebuddy", "long-tool", "working", heartbeat=True)
        )
        self.assertEqual(lamp.snapshot()["apps"]["codebuddy"], "working")
        with lamp._lock:
            lamp._sessions["codebuddy"]["long-tool"] = (
                "working",
                time.monotonic() - bridge.WORKING_TIMEOUT_S - 1,
            )
        self.assertTrue(
            lamp.event("codebuddy", "long-tool", "working", heartbeat=True)
        )
        snap = lamp.snapshot()
        self.assertEqual(snap["apps"]["codebuddy"], "working")
        self.assertLess(snap["sessions"]["codebuddy"][0]["age_s"], 2)

    def test_heartbeat_does_not_downgrade_attention(self):
        lamp = bridge.LampState()
        lamp.event("codebuddy", "cb1", "attention")
        with lamp._lock:
            lamp._sessions["codebuddy"]["cb1"] = (
                "attention",
                time.monotonic() - bridge.TIMEOUT_S + 60,
            )
        self.assertTrue(
            lamp.event("codebuddy", "cb1", "working", heartbeat=True)
        )
        snap = lamp.snapshot()
        self.assertEqual(snap["apps"]["codebuddy"], "attention")
        self.assertLess(snap["sessions"]["codebuddy"][0]["age_s"], 2)

    def test_heartbeat_is_validated(self):
        lamp = bridge.LampState()
        self.assertFalse(
            lamp.event("codebuddy", "*", "working", heartbeat=True)
        )
        self.assertFalse(
            lamp.event("codebuddy", "cb1", "idle", heartbeat=True)
        )
        self.assertEqual(lamp.snapshot()["apps"]["codebuddy"], "idle")

    def test_override_wins_and_clears(self):
        lamp = bridge.LampState()
        lamp.event("cursor", "a", "attention")
        self.assertTrue(lamp.set_override("cursor", "idle"))
        self.assertEqual(lamp.snapshot()["apps"]["cursor"], "idle")
        self.assertTrue(lamp.set_override("cursor", None))
        self.assertEqual(lamp.snapshot()["apps"]["cursor"], "attention")

    def test_events_are_validated(self):
        lamp = bridge.LampState()
        self.assertFalse(lamp.event("vscode", "a", "working"))
        self.assertFalse(lamp.event("cursor", "a", "sleeping"))
        self.assertFalse(lamp.event("cursor", "", "working"))
        self.assertFalse(lamp.set_override("cursor", "busy"))
        self.assertFalse(lamp.set_override("nope", "idle"))
        self.assertEqual(list(lamp.payload()), [0, 0, 0])

    def test_sessions_expire_after_timeout(self):
        lamp = bridge.LampState()
        lamp.event("cursor", "attention-session", "attention")
        old = time.monotonic() - bridge.TIMEOUT_S - 1
        with lamp._lock:
            # Both an old attention session past the long TTL and a working
            # session past the (shorter) working TTL are reaped.
            lamp._sessions["cursor"]["old-attention"] = ("attention", old)
            lamp._sessions["cursor"]["old-working"] = (
                "working",
                time.monotonic() - bridge.WORKING_TIMEOUT_S - 1,
            )
        snap = lamp.snapshot()
        self.assertEqual(snap["apps"]["cursor"], "attention")
        labels = [s["session"] for s in snap["sessions"]["cursor"]]
        self.assertEqual(labels, ["attention-se"])

    def test_stale_working_expires_faster_than_attention(self):
        lamp = bridge.LampState()
        lamp.event("cursor", "still-waiting", "attention")
        with lamp._lock:
            lamp._sessions["cursor"]["stale-working"] = (
                "working",
                time.monotonic() - bridge.WORKING_TIMEOUT_S - 1,
            )
        snap = lamp.snapshot()
        self.assertEqual(snap["apps"]["cursor"], "attention")
        labels = [s["session"] for s in snap["sessions"]["cursor"]]
        self.assertIn("still-waitin", labels)
        self.assertNotIn("stale-worki", labels)
        # A fresh working session is untouched by the short TTL.
        lamp.event("cursor", "fresh-work", "working")
        labels = [s["session"] for s in lamp.snapshot()["sessions"]["cursor"]]
        self.assertIn("fresh-work", labels)

    def test_snapshot_lists_sessions(self):
        lamp = bridge.LampState()
        lamp.event("cursor", "abcd1234ef5678", "working")
        entries = lamp.snapshot()["sessions"]["cursor"]
        self.assertEqual(len(entries), 1)
        self.assertEqual(entries[0]["session"], "abcd1234ef56")
        self.assertEqual(entries[0]["state"], "working")
        self.assertLessEqual(entries[0]["age_s"], 2)

    def test_snapshot_exposes_echo_and_ages(self):
        lamp = bridge.LampState()
        snap = lamp.snapshot()
        self.assertIsNone(snap["ages"]["cursor"])
        self.assertEqual(snap["echo"], [])
        lamp.event("cursor", "a", "working")
        snap = lamp.snapshot()
        self.assertLess(snap["ages"]["cursor"], 2)
        lamp.note_echo(b"\x01\x00\x00")
        self.assertEqual(lamp.snapshot()["echo"], [1, 0, 0])
        self.assertEqual(lamp.echoed(), b"\x01\x00\x00")

    def test_refresh_does_not_create_or_downgrade(self):
        lamp = bridge.LampState()
        self.assertTrue(lamp.event("cursor", "a", "working", refresh=True, ts=10))
        self.assertEqual(lamp.snapshot()["apps"]["cursor"], "idle")
        lamp.event("cursor", "a", "attention", ts=20)
        with lamp._lock:
            state, _seen, wall = lamp._sessions["cursor"]["a"]
            lamp._sessions["cursor"]["a"] = (
                state,
                time.monotonic() - 30,
                wall,
            )
        self.assertTrue(lamp.event("cursor", "a", "working", refresh=True, ts=30))
        snap = lamp.snapshot()
        self.assertEqual(snap["apps"]["cursor"], "attention")
        self.assertLess(snap["sessions"]["cursor"][0]["age_s"], 2)

    def test_closed_session_rejects_late_events(self):
        lamp = bridge.LampState()
        lamp.event("cursor", "a", "working", ts=100)
        lamp.event("cursor", "a", "idle", ts=200)
        # A shell that exits after Stop, and a heartbeat still in flight.
        self.assertTrue(lamp.event("cursor", "a", "working", refresh=True, ts=300))
        self.assertTrue(
            lamp.event("cursor", "a", "working", heartbeat=True, ts=300)
        )
        self.assertTrue(lamp.event("cursor", "a", "working", activity=True, ts=150))
        self.assertEqual(lamp.snapshot()["apps"]["cursor"], "idle")
        # A newer turn, and a child that really kept working, may open it.
        self.assertTrue(lamp.event("cursor", "a", "working", ts=400))
        self.assertEqual(lamp.snapshot()["apps"]["cursor"], "working")

    def test_wildcard_close_blocks_heartbeat_until_activity(self):
        lamp = bridge.LampState()
        lamp.event("codebuddy", "child", "working", ts=100)
        lamp.event("codebuddy", "*", "idle", ts=200)
        self.assertTrue(
            lamp.event("codebuddy", "child", "working", heartbeat=True, ts=300)
        )
        self.assertEqual(lamp.snapshot()["apps"]["codebuddy"], "idle")
        self.assertTrue(
            lamp.event("codebuddy", "child", "working", activity=True, ts=300)
        )
        self.assertEqual(lamp.snapshot()["apps"]["codebuddy"], "working")

    def test_activity_does_not_downgrade_attention(self):
        lamp = bridge.LampState()
        lamp.event("codebuddy", "cb", "attention", ts=100)
        self.assertTrue(
            lamp.event("codebuddy", "cb", "working", activity=True, ts=200)
        )
        self.assertEqual(lamp.snapshot()["apps"]["codebuddy"], "attention")
        lamp.event("codebuddy", "cb", "working", ts=300)
        self.assertEqual(lamp.snapshot()["apps"]["codebuddy"], "working")

    def test_heartbeat_attention_can_raise_and_cannot_override_newer(self):
        lamp = bridge.LampState()
        lamp.event("codebuddy", "cb", "working", ts=100)
        lamp.event("codebuddy", "cb", "attention", heartbeat=True, ts=200)
        self.assertEqual(lamp.snapshot()["apps"]["codebuddy"], "attention")
        lamp.event("codebuddy", "cb", "working", ts=300)
        lamp.event("codebuddy", "cb", "attention", heartbeat=True, ts=250)
        self.assertEqual(lamp.snapshot()["apps"]["codebuddy"], "working")

    def test_older_explicit_event_does_not_override(self):
        lamp = bridge.LampState()
        lamp.event("codex", "c", "attention", ts=200)
        lamp.event("codex", "c", "working", ts=100)
        self.assertEqual(lamp.snapshot()["apps"]["codex"], "attention")
        lamp.event("codex", "c", "working", ts=300)
        self.assertEqual(lamp.snapshot()["apps"]["codex"], "working")
        lamp.event("codex", "c", "idle", ts=250)
        self.assertEqual(lamp.snapshot()["apps"]["codex"], "working")

    def test_modes_are_exclusive_and_cannot_idle(self):
        lamp = bridge.LampState()
        self.assertFalse(
            lamp.event("cursor", "a", "working", heartbeat=True, refresh=True)
        )
        self.assertFalse(lamp.event("cursor", "a", "idle", refresh=True))
        self.assertFalse(lamp.event("cursor", "*", "working", activity=True))
        self.assertEqual(lamp.snapshot()["apps"]["cursor"], "idle")


class CursorLogTests(unittest.TestCase):
    def test_approval_requested_maps_to_attention(self):
        line = (
            '2026-10-26 11:49:29.905 [info] [ComposerWakelockManager] '
            'Released wakelock id=8 reason="user-approval-requested" '
            "composerId=abc123-def456\n"
        )
        session, state, _ts = bridge.cursor_log_event(line)
        self.assertEqual((session, state), ("abc123-def456", "attention"))

    def test_agent_loop_resumed_maps_to_working(self):
        line = (
            '2026-10-26 11:49:33.374 [info] [ComposerWakelockManager] '
            'Acquired wakelock id=9 reason="agent-loop-resumed" '
            "composerId=abc123-def456\n"
        )
        session, state, ts = bridge.cursor_log_event(line)
        self.assertEqual((session, state), ("abc123-def456", "working"))
        self.assertIsInstance(ts, float)

    def test_agent_loop_maps_to_working(self):
        line = (
            '2026-11-30 09:48:44.110 [info] [ComposerWakelockManager] '
            'Acquired wakelock id=0 reason="agent-loop" '
            "composerId=abc123-def456\n"
        )
        session, state, _ts = bridge.cursor_log_event(line)
        self.assertEqual((session, state), ("abc123-def456", "working"))

    def test_generation_ended_maps_to_idle(self):
        line = (
            '2026-10-26 11:49:59.000 [info] [ComposerWakelockManager] '
            'Released wakelock id=9 reason="generation-ended" '
            "composerId=abc123-def456\n"
        )
        session, state, _ts = bridge.cursor_log_event(line)
        self.assertEqual((session, state), ("abc123-def456", "idle"))

    def test_unrelated_wakelock_line_is_ignored(self):
        line = (
            '2026-10-26 11:49:59.000 [info] [ComposerWakelockManager] '
            'Released wakelock id=9 reason="generation-cancelled" '
            "composerId=abc123-def456\n"
        )
        self.assertIsNone(bridge.cursor_log_event(line))

    def test_approval_line_carries_its_timestamp(self):
        line = (
            '2026-10-26 11:49:29.905 [info] [ComposerWakelockManager] '
            'Released wakelock id=8 reason="user-approval-requested" '
            "composerId=abc123-def456\n"
        )
        _session, state, ts = bridge.cursor_log_event(line)
        self.assertEqual(state, "attention")
        self.assertAlmostEqual(ts, bridge.log_line_epoch(line))

    def test_latest_log_event_keeps_the_end_of_the_generation(self):
        lines = [
            '2026-10-26 11:49:06.882 [info] Acquired wakelock id=0 '
            'reason="agent-loop" composerId=abc\n',
            '2026-10-26 11:49:29.905 [info] Released wakelock id=0 '
            'reason="user-approval-requested" composerId=abc\n',
            '2026-10-26 11:49:33.374 [info] Acquired wakelock id=1 '
            'reason="agent-loop-resumed" composerId=abc\n',
            '2026-10-26 11:49:59.000 [info] Released wakelock id=1 '
            'reason="generation-ended" composerId=abc\n',
        ]
        events = bridge.latest_log_events(lines, bridge.cursor_log_event)
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0][0], "abc")
        self.assertEqual(events[0][1], "idle")


class LogTailTests(unittest.TestCase):
    def test_partial_line_is_held_until_newline(self):
        self.assertEqual(bridge.take_complete_lines(""), ([], ""))
        self.assertEqual(bridge.take_complete_lines("partial"), ([], "partial"))
        lines, rest = bridge.take_complete_lines("partial line\nfull\n")
        self.assertEqual(lines, ["partial line\n", "full\n"])
        self.assertEqual(rest, "")
        lines, rest = bridge.take_complete_lines("one\ntwo")
        self.assertEqual(lines, ["one\n"])
        self.assertEqual(rest, "two")

    def test_tail_does_not_emit_a_partial_line_and_folds_history(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "renderer.log")
            with open(path, "w") as handle:
                handle.write("partial")
            tail = bridge.LogTail()
            lines, history = tail.poll(path)
            self.assertTrue(history)
            self.assertEqual(lines, [])
            with open(path, "a") as handle:
                handle.write(" line\nnext\n")
            lines, history = tail.poll(path)
            self.assertFalse(history)
            self.assertEqual(lines, ["partial line\n", "next\n"])

    def test_tail_rejoins_a_split_multibyte_character(self):
        arrow = "→".encode()
        self.assertEqual(len(arrow), 3)
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "agent.log")
            with open(path, "wb") as handle:
                handle.write(b"running " + arrow[:1])
            tail = bridge.LogTail()
            lines, _history = tail.poll(path)
            self.assertEqual(lines, [])
            with open(path, "ab") as handle:
                handle.write(arrow[1:] + b" waiting\n")
            lines, history = tail.poll(path)
            self.assertFalse(history)
            self.assertEqual(lines, ["running → waiting\n"])


if __name__ == "__main__":
    unittest.main()