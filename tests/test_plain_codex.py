# SPDX-License-Identifier: Apache-2.0
"""Ordinary Codex benchmark contract. All server traffic and process launches are fake."""

from contextlib import contextmanager
import json
import os
from pathlib import Path
import queue
import signal
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch


BENCHMARKS = Path(__file__).resolve().parents[1] / "benchmarks"
with patch.object(sys, "path", [str(BENCHMARKS), *sys.path]):
    import plain_codex as plain


COUNTS = dict(totalTokens=142, inputTokens=100, cachedInputTokens=25,
              outputTokens=42, reasoningOutputTokens=9)


class Server:
    """The real protocol client reads newline-delimited frames from this fake pipe."""

    def __init__(self, cwd):
        self.stdin = self.stdout = self
        self.frames = queue.Queue()
        self.sent = []
        self.closed = False
        self.status = "completed"
        self.usage = COUNTS
        self.effort = "low"
        self.servers = {}
        self.fail = None
        self.policy = dict(type="workspaceWrite", networkAccess=False, writableRoots=[],
                           excludeTmpdirEnvVar=True, excludeSlashTmp=True)
        self.info = dict(id="thread", cwd=str(cwd), modelProvider="openai", turns=[], status={"type": "idle"})

    def emit(self, packet):
        self.frames.put(json.dumps(packet).encode() + b"\n")

    def readline(self, limit):
        return self.frames.get()[:limit]

    def flush(self):
        pass

    def write(self, data):
        frame = json.loads(data)
        self.sent.append(frame)
        method = frame.get("method")
        if not method or "id" not in frame:
            return len(data)
        if method == self.fail:
            self.emit(dict(id=frame["id"], error={"code": -1, "message": "secret from server"}))
            return len(data)
        if method == "turn/start":
            # Usage and approval requests may arrive before the RPC reply.
            if self.usage is not None:
                self.emit(dict(method="thread/tokenUsage/updated", params=dict(
                    threadId="thread", turnId="turn", tokenUsage={"total": self.usage})))
            self.emit(dict(method="item/commandExecution/requestApproval", id=317, params={}))
            self.info["turns"] = [dict(id="turn", status=self.status,
                                       items=[dict(type="agentMessage", text="private response")])]
        replies = {
            "initialize": {},
            "account/read": {"account": {"type": "chatgpt", "email": "private"}},
            "config/read": {"config": {"mcp_servers": self.servers}},
            "model/list": {"data": [dict(model="visible", hidden=False,
                                        supportedReasoningEfforts=[{"reasoningEffort": self.effort}])]},
            "thread/start": dict(thread=self.info, cwd=self.info["cwd"], model="visible",
                                 modelProvider="openai", approvalPolicy="never", sandbox=self.policy),
            "turn/start": {"turn": {"id": "turn", "status": self.status}},
            "thread/read": {"thread": self.info},
        }
        self.emit(dict(id=frame["id"], result=replies.get(method, {})))
        return len(data)

    def calls(self, method):
        return [r.get("params") for r in self.sent if r.get("method") == method]


class PlainTests(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.cwd = root / "checkout"
        self.cwd.mkdir()
        self.exe = root / ("codex.exe" if os.name == "nt" else "codex")
        self.exe.touch()
        self.exe.chmod(0o700)
        self.server = Server(self.cwd)
        self.servers = [self.server]
        self.launches = []
        self.enterContext(patch.object(plain, "_hints", return_value=set()))
        self.enterContext(patch.object(plain, "_process", self.launch))

    @contextmanager
    def launch(self, argv, cwd):
        self.assertEqual(cwd, self.cwd)
        self.launches.append(argv)
        server = self.servers.pop(0)
        try:
            yield server
        finally:
            server.frames.put(b"")
            server.closed = True

    def edit(self, before_turn=None):
        return plain.run(self.exe, self.cwd, "private prompt", "visible", "low", 15,
                         before_turn=before_turn)

    def test_scoped_one_turn_with_raw_usage_and_no_answer(self):
        def verify(client):
            self.assertTrue(self.server.calls("model/list"))
            self.assertFalse(self.server.calls("thread/start"))

        guard = Mock(side_effect=verify)
        self.assertEqual(self.edit(guard), dict(status="completed", usage=dict(COUNTS, cacheWriteInputTokens=0)))
        guard.assert_called_once()
        self.assertTrue(self.server.closed)
        self.assertEqual(len(self.launches), 1)
        self.assertNotIn("private prompt", self.launches[0])
        opened, = self.server.calls("thread/start")
        request, = self.server.calls("turn/start")
        self.assertEqual((opened["model"], opened["sandbox"]), ("visible", "workspace-write"))
        self.assertEqual(request["input"][0]["text"], "private prompt")
        self.assertEqual(request["effort"], "low")
        self.assertEqual(request["sandboxPolicy"], dict(self.server.policy, writableRoots=[str(self.cwd)]))
        self.assertEqual(request["approvalPolicy"], "never")
        self.assertIn({"id": 317, "result": {"decision": "decline"}}, self.server.sent)

    def test_account_guard_propagates_exact_failure_without_opening_a_chat(self):
        failure = ValueError("budget reserved")
        with self.assertRaises(ValueError) as error:
            self.edit(Mock(side_effect=failure))
        self.assertIs(error.exception, failure)
        self.assertFalse(self.server.calls("thread/start"))
        self.assertTrue(self.server.closed)

    def test_no_retry_after_ambiguous_submission_and_no_server_details(self):
        self.server.fail = "turn/start"
        with self.assertRaises(RuntimeError) as error:
            self.edit()
        self.assertNotIn("secret", str(error.exception))
        self.assertEqual(len(self.launches), 1)
        self.assertEqual(len(self.server.calls("turn/start")), 1)
        self.assertTrue(self.server.closed)

    def test_mcp_retry_is_permitted_only_before_thread_creation(self):
        self.server.servers = {"example": {"enabled": True}}
        second = Server(self.cwd)
        self.servers.append(second)
        self.edit()
        self.assertTrue(self.server.closed and second.closed)
        self.assertIn("mcp_servers.example.enabled=false", self.launches[1])
        self.assertFalse(self.server.calls("thread/start"))
        self.assertEqual(len(second.calls("turn/start")), 1)

    def test_unsupported_effort_and_unsafe_sandbox_do_not_send_prompt(self):
        self.server.effort = "high"
        with self.assertRaises(RuntimeError):
            self.edit()
        self.assertFalse(self.server.calls("thread/start"))
        other = Server(self.cwd)
        other.policy["networkAccess"] = True
        self.servers.append(other)
        with self.assertRaises(RuntimeError):
            self.edit()
        self.assertFalse(other.calls("turn/start"))

    def test_failed_turn_preserves_missing_usage(self):
        self.server.status = "failed"
        self.server.usage = None
        self.assertEqual(self.edit(), dict(status="failed", usage=None))

    def test_late_completion_is_a_timeout_not_a_success(self):
        with patch.object(plain._Client, "wait", return_value={"status": "completed", "timed_out": True}):
            with self.assertRaises(TimeoutError):
                self.edit()
        self.assertTrue(self.server.closed)
        self.assertEqual(len(self.server.calls("turn/start")), 1)


class ProcessTests(unittest.TestCase):
    def test_real_private_process_and_byte_streams_without_codex(self):
        # Exercise the native process and cleanup path on each hosted OS.
        with tempfile.TemporaryDirectory() as tmp:
            argv = [sys.executable, "-I", "-B", "-c",
                    "import sys; print(sys.stdin.readline().strip(), flush=True)"]
            with plain._process(argv, Path(tmp).resolve()) as proc:
                proc.stdin.write(b"ready\n")
                proc.stdin.flush()
                self.assertEqual(proc.stdout.readline().strip(), b"ready")

    @unittest.skipUnless(os.name == "posix", "POSIX process groups")
    def test_timeout_stops_the_group_before_closing_pipes(self):
        with patch.object(plain.subprocess, "Popen") as start, patch.object(plain.os, "killpg") as kill:
            proc = start.return_value
            proc.pid = 123
            proc.wait.side_effect = lambda **kw: kill.assert_called_once_with(123, signal.SIGKILL)
            with self.assertRaises(TimeoutError), plain._posix(["unused"], Path.cwd()):
                raise TimeoutError
            self.assertTrue(start.call_args.kwargs["start_new_session"])
            proc.stdin.close.assert_called_once()
            proc.stdout.close.assert_called_once()

    @unittest.skipUnless(os.name == "nt", "Windows cleanup-only Job Object")
    def test_suspended_worker_enters_job_before_resume_and_termination(self):
        import ctypes
        import _winapi as win
        api = Mock()
        api.CreateJobObjectW.return_value = 41
        api.ResumeThread.return_value = 1
        api.ResumeThread.side_effect = lambda handle: (api.AssignProcessToJobObject.assert_called_once_with(
            41, 42) or 1)
        with patch.object(ctypes, "WinDLL", return_value=api), \
                patch.object(win, "CreateProcess", return_value=(42, 43, 44, 45)) as create, \
                patch.object(win, "CloseHandle"), patch.object(win, "WaitForSingleObject", return_value=0):
            with self.assertRaises(TimeoutError), plain._windows(["unused"], Path.cwd()):
                raise TimeoutError
            self.assertTrue(create.call_args.args[5] & plain.subprocess.CREATE_NO_WINDOW)
            self.assertTrue(create.call_args.args[5] & 0x4)
            api.ResumeThread.assert_called_once_with(43)
            api.TerminateJobObject.assert_called_once_with(41, 1)
