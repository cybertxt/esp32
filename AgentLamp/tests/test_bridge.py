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

    def test_hook_stop_does_not_hide_an_open_approval_card(self):
        lamp = bridge.LampState()
        lamp.event("cursor", "chat-a", "working", ts=100, log=True)
        lamp.event("cursor", "chat-b", "working", ts=110, log=True)
        # The stop hook can be timestamped after the approval line and still
        # arrive first. The card has to win, including for a second chat.
        lamp.event("cursor", "chat-a", "idle", ts=250)
        lamp.event("cursor", "chat-a", "attention", ts=200, log=True)
        lamp.event("cursor", "chat-a", "idle", ts=260)
        lamp.event("cursor", "chat-a", "working", heartbeat=True, ts=270)
        self.assertEqual(lamp.snapshot()["apps"]["cursor"], "attention")
        # The other chat is still working, and answering the card returns
        # only that chat to working.
        lamp.event("cursor", "chat-a", "working", ts=300, log=True)
        snap = lamp.snapshot()
        self.assertEqual(snap["apps"]["cursor"], "working")
        states = {item["session"]: item["state"] for item in snap["sessions"]["cursor"]}
        self.assertEqual(states["chat-a"], "working")
        self.assertEqual(states["chat-b"], "working")
        lamp.event("cursor", "chat-a", "idle", ts=400, log=True)
        states = {item["session"]: item["state"] for item in lamp.snapshot()["sessions"]["cursor"]}
        self.assertNotIn("chat-a", states)
        self.assertEqual(states["chat-b"], "working")

    def test_older_approval_does_not_override_resume(self):
        lamp = bridge.LampState()
        lamp.event("cursor", "chat-a", "attention", ts=200, log=True)
        lamp.event("cursor", "chat-a", "working", ts=300, log=True)
        self.assertTrue(lamp.event("cursor", "chat-a", "attention", ts=200, log=True))
        self.assertEqual(lamp.snapshot()["apps"]["cursor"], "working")

    def test_two_working_sessions_stay_working_when_one_is_refreshed(self):
        lamp = bridge.LampState()
        lamp.event("cursor", "chat-a", "working", ts=100)
        lamp.event("cursor", "chat-b", "working", ts=110)
        with lamp._lock:
            for key in ("chat-a", "chat-b"):
                state, _seen, wall = lamp._sessions["cursor"][key]
                lamp._sessions["cursor"][key] = (
                    state,
                    time.monotonic() - bridge.WORKING_TIMEOUT_S - 5,
                    wall,
                )
        # A refresh for one open generation must not drop the other, and
        # the refreshed one must not expire on this same call.
        self.assertTrue(
            lamp.event("cursor", "chat-a", "working", heartbeat=True, ts=200)
        )
        snap = lamp.snapshot()
        self.assertEqual(snap["apps"]["cursor"], "working")
        labels = [item["session"] for item in snap["sessions"]["cursor"]]
        self.assertIn("chat-a", labels)
        self.assertNotIn("chat-b", labels)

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

    def test_checkpoint_line_maps_to_a_session(self):
        line = (
            "2026-12-01 16:31:54.727 [info] [composer] renderer conversation "
            "root write session=484f8c1d-471a-4192-8450-1a75c25d418d "
            "reason=agent_checkpoint hostOwned=unknown fields=turns:changed:1->1\n"
        )
        session, ts = bridge.cursor_checkpoint(line)
        self.assertEqual(session, "484f8c1d-471a-4192-8450-1a75c25d418d")
        self.assertAlmostEqual(ts, bridge.log_line_epoch(line))
        other = line.replace("agent_checkpoint", "user_edit")
        self.assertIsNone(bridge.cursor_checkpoint(other))

    def test_checkpoint_after_generation_end_is_working(self):
        lamp = bridge.LampState()
        ended = bridge.log_line_epoch(
            "2026-12-01 15:39:15.919 [info] Released wakelock "
            'reason="generation-ended" composerId=remote-a\n'
        )
        later = bridge.log_line_epoch(
            "2026-12-01 16:31:54.727 [info] [composer] renderer conversation "
            "root write session=remote-a reason=agent_checkpoint\n"
        )
        lamp.event("cursor", "remote-a", "idle", ts=ended, log=True)
        self.assertEqual(lamp.snapshot()["apps"]["cursor"], "idle")
        lamp.note_cursor_checkpoint("remote-a", later)
        lamp.note_cursor_checkpoint("remote-b", later)
        snap = lamp.snapshot()
        self.assertEqual(snap["apps"]["cursor"], "working")
        states = {item["session"]: item["state"] for item in snap["sessions"]["cursor"]}
        self.assertEqual(states["remote-a"], "working")
        self.assertEqual(states["remote-b"], "working")
        # The ended line is older than the checkpoint, so it cannot re-idle.
        lamp.event("cursor", "remote-a", "idle", ts=ended, log=True)
        states = {
            item["session"]: item["state"]
            for item in lamp.snapshot()["sessions"]["cursor"]
        }
        self.assertEqual(states["remote-a"], "working")

    def test_checkpoint_does_not_cover_an_approval_card(self):
        lamp = bridge.LampState()
        lamp.event("cursor", "remote-a", "attention", ts=200, log=True)
        lamp.note_cursor_checkpoint("remote-a", 210)
        self.assertEqual(lamp.snapshot()["apps"]["cursor"], "attention")
        lamp.event("cursor", "remote-a", "working", ts=300, log=True)
        self.assertEqual(lamp.snapshot()["apps"]["cursor"], "working")

    def test_checkpoint_older_than_a_close_stays_idle(self):
        lamp = bridge.LampState()
        lamp.event("cursor", "remote-a", "idle", ts=300, log=True)
        lamp.note_cursor_checkpoint("remote-a", 250)
        self.assertEqual(lamp.snapshot()["apps"]["cursor"], "idle")
        lamp.event("cursor", "remote-a", "working", ts=100, log=True)
        lamp.event("cursor", "remote-a", "idle", ts=400)
        lamp.note_cursor_checkpoint("remote-a", 350)
        self.assertEqual(lamp.snapshot()["apps"]["cursor"], "idle")

    def test_snapshot_restores_two_remote_turns_and_keeps_a_card(self):
        now = bridge.log_line_epoch("2026-12-01 16:32:00.000 placeholder\n")
        lines = [
            '2026-12-01 15:39:15.919 [info] Released wakelock id=62 '
            'reason="generation-ended" composerId=remote-a\n',
            "2026-12-01 16:31:54.727 [info] [composer] renderer conversation "
            "root write session=remote-a reason=agent_checkpoint fields=x\n",
            '2026-12-01 15:59:34.559 [info] Released wakelock id=65 '
            'reason="generation-ended" composerId=remote-b\n',
            "2026-12-01 16:31:57.123 [info] [composer] renderer conversation "
            "root write session=remote-b reason=agent_checkpoint fields=x\n",
            '2026-12-01 16:31:00.000 [info] Released wakelock id=9 '
            'reason="user-approval-requested" composerId=remote-c\n',
            "2026-12-01 16:31:10.000 [info] [composer] renderer conversation "
            "root write session=remote-c reason=agent_checkpoint fields=x\n",
            '2026-12-01 15:47:58.926 [info] Released wakelock id=63 '
            'reason="generation-ended" composerId=remote-d\n',
            "2026-12-01 15:47:58.593 [info] [composer] renderer conversation "
            "root write session=remote-d reason=agent_checkpoint fields=x\n",
        ]
        actions = bridge.fold_cursor_snapshot(lines, now)
        kinds = {item[0]: item for item in actions}
        self.assertEqual(kinds["remote-a"][3], "checkpoint")
        self.assertEqual(kinds["remote-b"][3], "checkpoint")
        self.assertEqual(kinds["remote-c"][:2], ("remote-c", "attention"))
        self.assertEqual(kinds["remote-d"][1], "idle")
        lamp = bridge.LampState()
        for session, state, ts, kind in actions:
            if kind == "checkpoint":
                lamp.note_cursor_checkpoint(session, ts)
            else:
                lamp.event("cursor", session, state, ts=ts, log=True)
        snap = lamp.snapshot()
        self.assertEqual(snap["apps"]["cursor"], "attention")
        states = {item["session"]: item["state"] for item in snap["sessions"]["cursor"]}
        self.assertEqual(states["remote-a"], "working")
        self.assertEqual(states["remote-b"], "working")
        self.assertEqual(states["remote-c"], "attention")
        self.assertNotIn("remote-d", states)

    def test_stale_open_generation_is_not_restored(self):
        now = bridge.log_line_epoch("2026-12-07 20:00:00.000 placeholder\n")
        lines = [
            '2026-12-04 11:44:55.880 [info] Acquired wakelock id=1 '
            'reason="agent-loop" composerId=old-chat\n',
            '2026-12-04 11:50:00.000 [info] Released wakelock id=1 '
            'reason="generation-ended" composerId=closed-chat\n',
            '2026-12-07 19:00:00.000 [info] Acquired wakelock id=2 '
            'reason="agent-loop" composerId=live-chat\n',
            '2026-12-04 12:00:00.000 [info] Released wakelock id=3 '
            'reason="user-approval-requested" composerId=old-card\n',
        ]
        actions = {item[0]: item for item in bridge.fold_cursor_snapshot(lines, now)}
        self.assertNotIn("old-chat", actions)
        self.assertNotIn("old-card", actions)
        self.assertEqual(actions["closed-chat"][1], "idle")
        self.assertEqual(actions["live-chat"][1], "working")

    def test_active_logs_follow_the_launch_that_wrote_last(self):
        with tempfile.TemporaryDirectory() as tmp:
            old = os.path.join(tmp, "20261204T114450", "window2_wb1")
            current = os.path.join(tmp, "20261207T181154", "window1")
            other = os.path.join(tmp, "20261207T181154", "window2")
            for path in (old, current, other):
                os.makedirs(path)
            old_log = os.path.join(old, "renderer.log")
            current_log = os.path.join(current, "renderer.log")
            other_log = os.path.join(other, "renderer.log")
            for path in (old_log, current_log, other_log):
                with open(path, "w") as handle:
                    handle.write("x\n")
            os.utime(old_log, (1_700_000_000, 1_700_000_000))
            found = bridge.active_cursor_renderer_logs(tmp)
            self.assertEqual(set(found), {current_log, other_log})


class CursorHoldTests(unittest.TestCase):
    def test_two_open_generations_refresh_until_one_ends(self):
        working, attention = {}, {}
        now = 1000.0
        bridge.update_cursor_holds(working, attention, "chat-a", "working", now)
        bridge.update_cursor_holds(working, attention, "chat-b", "working", now)
        self.assertEqual(set(working), {"chat-a", "chat-b"})
        due = bridge.due_hold_refreshes(
            working, now + bridge.ATTENTION_REFRESH_S + 1,
            bridge.ATTENTION_REFRESH_S, bridge.ATTENTION_HOLD_S,
        )
        self.assertEqual(set(due), {"chat-a", "chat-b"})
        self.assertEqual(set(working), {"chat-a", "chat-b"})
        bridge.update_cursor_holds(
            working, attention, "chat-a", "idle", now + 30
        )
        self.assertEqual(set(working), {"chat-b"})
        self.assertEqual(attention, {})

    def test_attention_and_working_holds_do_not_overlap(self):
        working, attention = {}, {}
        bridge.update_cursor_holds(working, attention, "chat-a", "working", 1)
        bridge.update_cursor_holds(working, attention, "chat-a", "attention", 2)
        self.assertEqual(set(attention), {"chat-a"})
        self.assertEqual(working, {})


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