import importlib.util
import json
import os
import queue
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SCRIPT = os.path.join(ROOT, "hook_report.py")

_spec = importlib.util.spec_from_file_location("hook_report", SCRIPT)
hook_report = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(hook_report)

class CaptureServer:
    """Tiny local bridge that records every POST body hook_report makes."""

    def __init__(self):
        self.posts = queue.Queue()

        outer = self

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self):
                length = int(self.headers.get("Content-Length", "0"))
                body = json.loads(self.rfile.read(length) or b"{}")
                data = b"{}"
                self.send_response(200)
                self.send_header(
                    "Content-Type", "application/json; charset=utf-8"
                )
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)
                outer.posts.put(body)

            def log_message(self, fmt, *args):
                return

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.port = self.server.server_address[1]
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    def url(self):
        return "http://127.0.0.1:%d/event" % self.port

    def stop(self):
        self.server.shutdown()
        self.server.server_close()

    def next_post(self, timeout=4.0):
        return self.posts.get(timeout=timeout)

    def assert_no_post(self, timeout=0.8):
        try:
            item = self.posts.get(timeout=timeout)
        except queue.Empty:
            return
        raise AssertionError("unexpected post: %r" % (item,))


class HookReportTests(unittest.TestCase):
    def setUp(self):
        self.server = CaptureServer()
        self._tmp = tempfile.TemporaryDirectory()
        self.base_env = os.environ.copy()
        self.base_env["AGENTLAMP_BRIDGE"] = self.server.url()
        self.base_env["TMPDIR"] = self._tmp.name
        # Heartbeat daemons are covered by one dedicated test; elsewhere
        # they would keep posting to the capture server in the background.
        self.base_env["AGENTLAMP_HEARTBEAT"] = "0"
        self.base_env["AGENTLAMP_CODEBUDDY_WATCHER"] = "0"

    def tearDown(self):
        self.server.stop()
        self._tmp.cleanup()

    def run_hook(self, app, event, stdin="", env=None):
        proc = subprocess.run(
            [sys.executable, SCRIPT, app, event],
            input=stdin.encode(),
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            env=env or self.base_env,
            timeout=10,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr.decode())
        return proc.stdout.decode()

    def test_before_submit_posts_working(self):
        out = self.run_hook("cursor", "before-submit",
                            '{"conversation_id":"t1"}')
        self.assertEqual(json.loads(out), {"continue": True})
        post = self.server.next_post()
        self.assertEqual(post["app"], "cursor")
        self.assertEqual(post["session"], "t1")
        self.assertEqual(post["state"], "working")
        self.assertNotIn("heartbeat", post)
        self.assertNotIn("refresh", post)
        self.assertIsInstance(post["ts"], float)
        self.server.assert_no_post()

    def test_stop_with_error_posts_error(self):
        self.run_hook("cursor", "stop",
                      '{"conversation_id":"t1","status":"error"}')
        self.assertEqual(self.server.next_post()["state"], "error")

    def test_before_shell_refreshes_working_not_attention(self):
        out = self.run_hook("cursor", "before-shell",
                            '{"conversation_id":"t1","command":"npm test","sandbox":false}')
        self.assertEqual(json.loads(out), {"permission": "allow"})
        post = self.server.next_post()
        self.assertEqual(post["state"], "working")
        self.assertTrue(post.get("refresh"))
        self.assertNotIn("heartbeat", post)
        self.server.assert_no_post()

    def test_after_shell_only_refreshes(self):
        after = '{"conversation_id":"t1","command":"npm test"}'
        self.run_hook("cursor", "after-shell", after)
        post = self.server.next_post()
        self.assertEqual(post["state"], "working")
        self.assertTrue(post.get("refresh"))

    def test_failed_tool_only_refreshes(self):
        self.run_hook("cursor", "post-tool-failure",
                      '{"conversation_id":"t1","command":"dangerous deploy",'
                      '"failure_type":"permission_denied"}')
        post = self.server.next_post()
        self.assertEqual(post["state"], "working")
        self.assertTrue(post.get("refresh"))

    def test_sandboxed_shell_refreshes_working(self):
        self.run_hook("cursor", "before-shell",
                      '{"conversation_id":"t1","command":"ls","sandbox":true}')
        post = self.server.next_post()
        self.assertEqual(post["state"], "working")
        self.assertTrue(post.get("refresh"))
        self.server.assert_no_post()

    def test_codebuddy_pre_tool_posts_working_not_attention(self):
        out = self.run_hook("codebuddy", "pre-tool",
                            '{"session_id":"cb1","tool_name":"Bash"}')
        self.assertEqual(out, "")
        post = self.server.next_post()
        self.assertEqual(post["state"], "working")
        self.assertTrue(post.get("activity"))
        self.assertNotIn("heartbeat", post)

    def test_codebuddy_post_tool_is_activity(self):
        self.run_hook("codebuddy", "post-tool",
                      '{"session_id":"cb1","tool_name":"Bash"}')
        post = self.server.next_post()
        self.assertEqual(post["state"], "working")
        self.assertTrue(post.get("activity"))

    def test_codebuddy_notify_types(self):
        self.run_hook("codebuddy", "notify",
                      '{"session_id":"cb1","notification_type":"elicitation_dialog"}')
        self.assertEqual(self.server.next_post()["state"], "attention")
        self.run_hook("codebuddy", "notify",
                      '{"session_id":"cb1","notification_type":"auth_success"}')
        self.server.assert_no_post()

    def test_codebuddy_stop_sets_idle(self):
        self.run_hook("codebuddy", "stop", '{"session_id":"cb1"}')
        post = self.server.next_post()
        self.assertEqual(post["state"], "idle")
        self.assertEqual(post["session"], "*")

    def test_codebuddy_heartbeat_posts_until_stop(self):
        env = dict(self.base_env)
        env["AGENTLAMP_HEARTBEAT"] = "1"
        env["AGENTLAMP_HEARTBEAT_INTERVAL_S"] = "0.1"
        try:
            self.run_hook("codebuddy", "prompt",
                          '{"session_id":"cb-heartbeat"}', env=env)
            first = self.server.next_post()
            self.assertEqual(first["state"], "working")
            self.assertNotIn("heartbeat", first)
            deadline = time.monotonic() + 4
            while True:
                post = self.server.next_post(
                    timeout=max(0.1, deadline - time.monotonic())
                )
                if post.get("heartbeat") is True:
                    self.assertEqual(post["session"], "cb-heartbeat")
                    self.assertEqual(post["state"], "working")
                    break
                self.assertLess(time.monotonic(), deadline)
        finally:
            self.run_hook("codebuddy", "stop",
                          '{"session_id":"cb-heartbeat"}', env=env)
        # Consume the idle clear (heartbeats queued before the stop may
        # precede it), then confirm the heartbeat really stopped.
        deadline = time.monotonic() + 4
        while True:
            post = self.server.next_post(
                timeout=max(0.1, deadline - time.monotonic())
            )
            if post["state"] == "idle" and post["session"] == "*":
                break
            self.assertLess(time.monotonic(), deadline)
        time.sleep(0.3)
        while True:
            try:
                self.server.posts.get_nowait()
            except queue.Empty:
                break
        self.server.assert_no_post(timeout=0.5)

    def test_codebuddy_watcher_posts_attention_lifecycle(self):
        with tempfile.TemporaryDirectory() as tmp:
            env = dict(self.base_env)
            env["HOME"] = tmp
            env["TMPDIR"] = tmp
            env["AGENTLAMP_CODEBUDDY_WATCHER"] = "1"
            log_dir = os.path.join(
                tmp, ".codebuddy-server-cn", "data", "logs", "run1",
                "exthost1", "Tencent-Cloud.coding-copilot",
            )
            os.makedirs(log_dir)
            log_path = os.path.join(log_dir, "agent.log")
            open(log_path, "w").close()
            proc = subprocess.Popen(
                [sys.executable, SCRIPT, "--watch-codebuddy-log"],
                env=env,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
            try:
                time.sleep(1.2)  # let the watcher open existing logs at EOF
                with open(log_path, "a") as handle:
                    handle.write(
                        "2026-10-27 11:57:31.884 [info] [AgentSessionManager] "
                        "Session cbwatch1 state: running → waiting_user_input\n"
                    )
                post = self.server.next_post(timeout=5)
                self.assertEqual(post["app"], "codebuddy")
                self.assertEqual(post["session"], "cbwatch1")
                self.assertEqual(post["state"], "attention")
                self.assertNotIn("heartbeat", post)
                self.assertIsInstance(post["ts"], float)
                with open(log_path, "a") as handle:
                    handle.write(
                        "2026-10-27 11:57:54.632 [info] [AgentSessionManager] "
                        "Session cbwatch1 state: waiting_user_input → running\n"
                    )
                self.assertEqual(self.server.next_post(timeout=5)["state"],
                                 "working")
                with open(log_path, "a") as handle:
                    handle.write(
                        "2026-10-27 11:58:10.000 [info] [AgentSessionManager] "
                        "Session cbwatch1 state: running → completed\n"
                    )
                self.assertEqual(self.server.next_post(timeout=5)["state"],
                                 "idle")
            finally:
                proc.terminate()
                proc.wait(timeout=5)


    def test_garbage_input_is_safe(self):
        out = self.run_hook("cursor", "post-tool", "this is not json")
        self.assertEqual(out, "")
        self.server.assert_no_post()

    def test_unknown_args_emit_nothing(self):
        out = self.run_hook("vscode", "prompt", "{}")  # not in APPS
        self.assertEqual(out, "")
        self.server.assert_no_post()

    def test_stop_signals_the_watcher_to_drop_dialogs(self):
        path = os.path.join(self._tmp.name, "agentlamp-codebuddy-reset")
        self.assertFalse(os.path.exists(path))
        self.run_hook("codebuddy", "stop", '{"session_id":"cb1"}')
        with open(path) as handle:
            self.assertTrue(handle.read().strip())
        self.assertEqual(self.server.next_post()["session"], "*")

    def test_codex_pre_tool_sets_working(self):
        self.run_hook("codex", "pre-tool", '{"session_id":"cx1"}')
        post = self.server.next_post()
        self.assertEqual(post["app"], "codex")
        self.assertEqual(post["state"], "working")
        self.assertNotIn("activity", post)
        self.assertNotIn("refresh", post)


class CodeBuddyLogTests(unittest.TestCase):
    def test_waiting_user_input_maps_to_attention(self):
        line = (
            "2026-10-27 11:57:31.884 [info] [AgentSessionManager] "
            "Session fe07f10bee1e40eba3be09438fbb4bec state: "
            "running → waiting_user_input\n"
        )
        session, state, ts = hook_report.codebuddy_log_event(line)
        self.assertEqual(
            (session, state),
            ("fe07f10bee1e40eba3be09438fbb4bec", "attention"),
        )
        self.assertIsInstance(ts, float)

    def test_waiting_to_running_maps_to_working(self):
        line = "Session cb1 state: waiting_user_input → running\n"
        self.assertEqual(
            hook_report.codebuddy_log_event(line)[:2], ("cb1", "working")
        )

    def test_completed_maps_to_idle(self):
        line = "Session cb1 state: running → completed\n"
        self.assertEqual(
            hook_report.codebuddy_log_event(line)[:2], ("cb1", "idle")
        )

    def test_partial_log_line_is_held(self):
        self.assertEqual(
            hook_report.take_complete_lines("Session cb1 state: running"),
            ([], "Session cb1 state: running"),
        )
        lines, rest = hook_report.take_complete_lines(
            "Session cb1 state: running → waiting_user_input\npartial"
        )
        self.assertEqual(len(lines), 1)
        self.assertEqual(rest, "partial")

    def test_unrelated_lines_are_ignored(self):
        self.assertIsNone(hook_report.codebuddy_log_event(
            "[MediaWatcherService] Agent state changed: "
            "running -> waiting_user_input\n"
        ))
        self.assertIsNone(hook_report.codebuddy_log_event(
            "Session cb1 state: running → preparing\n"
        ))


if __name__ == "__main__":
    unittest.main()