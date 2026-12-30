# SPDX-License-Identifier: Apache-2.0
"""Verify server lifetimes using a scripted, in-memory App Server connection."""

from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager, nullcontext
from copy import copy
import json
from pathlib import Path
import sys
import tempfile
import threading
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch


HERE = Path(__file__).resolve().parent
with patch.object(sys, "path", [str(HERE.parent / "skills/autshift/scripts"), str(HERE), *sys.path]):
    import codex_api
    import worker_reuse
    from test_codex_api import Server, message, notice, usage_notice


class Process(Server):
    def __init__(self, args):
        super().__init__()
        self.closed = False
        self.returncode = None
        self.limits = dict(cpu_percent=args.cpu_percent, memory_mib=args.memory_mib)
        self.thread["cwd"] = self.settings["cwd"] = str(args.cwd)
        self.replies["config/read"] = {"config": {"mcp_servers": {}}}
        self.replies["thread/unsubscribe"] = {"status": "unsubscribed"}
        self.unsubscribe_missing = False

    def write(self, data):
        packet = json.loads(data)
        if self.unsubscribe_missing and packet.get("method") == "thread/unsubscribe":
            self.emit({"id": packet["id"], "error": {"code": -32601, "message": "private"}})
            return len(data)
        return super().write(data)

    def close(self):
        if not self.closed:
            self.closed = True
            self.returncode = 0
            self.emit(b"")

    def wait(self, timeout):
        if not self.closed or timeout > 5:
            raise AssertionError("unbounded wait or input left open")
        return self.returncode

    def poll(self):
        return self.returncode


class WorkerTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        cwd = self.root / "source"
        cwd.mkdir()
        self.args = SimpleNamespace(cwd=cwd, codex=Path(sys.executable), jobs=1, cpu_percent=25,
                                    memory_mib=1024, portable=False, cgroup_root=None)
        self.processes = []
        self.events = []
        self.pool = self.enterContext(worker_reuse.Workers(self.worker))

    @contextmanager
    def worker(self, args):
        proc = Process(args)
        self.processes.append(proc)
        self.events.append(("open", threading.get_ident()))
        try:
            client = codex_api.Client(proc, timeout=2)
            client.require_chatgpt()
            self.assertFalse(client.enabled_servers(args.cwd))
            yield proc, client
        finally:
            proc.close()
            self.events.append(("close", threading.get_ident()))

    def run_review(self, name, *, args=None, reusable=True, complete=True, late=False, change=None):
        args = args or self.args
        with self.pool.acquire(args, reusable=reusable) as lease:
            proc, client = lease.proc, lease.client
            proc.thread.update(id=name, turns=[], status={"type": "idle"})
            thread = client.open(args.cwd)
            client.require_fresh(thread)
            turn = client.start(thread, "review", collect_usage=True)
            event = notice(thread=thread, turn=turn, items=[message(name)])
            proc.thread["turns"] = [event["params"]["turn"]]
            proc.emit(usage_notice(thread=thread, turn=turn))
            proc.emit(event)
            result = client.wait(thread, turn, 2)
            self.assertEqual(result, {"status": "completed", "text": name})
            self.assertIsNotNone(client.usage(thread, turn))
            if change:
                change(proc)
            if late:
                result["timed_out"] = True
            if complete:
                lease.complete(thread, turn, result)
            return lease.process_id, lease.reused

    def test_two_fresh_chats_recheck_identity_and_drop_prior_receipts(self):
        self.assertEqual(self.run_review("one"), (1, False))
        self.assertEqual(self.run_review("two"), (1, True))
        proc, = self.processes
        self.assertEqual(len(proc.calls("account/read")), 2)
        self.assertEqual(len(proc.calls("config/read")), 2)
        self.assertEqual(len(proc.calls("thread/start")), 2)
        self.assertEqual([x["threadId"] for x in proc.calls("turn/start")], ["one", "two"])
        self.assertEqual(proc.calls("thread/unsubscribe"), [{"threadId": "one"}, {"threadId": "two"}])
        self.assertFalse(proc.calls("thread/resume") or proc.calls("thread/archive"))
        with self.assertRaises(RuntimeError):
            self.run_review("one")
        self.assertEqual(len(proc.calls("turn/start")), 2)
        self.assertTrue(proc.closed)

    def test_rejects_nonfresh_first_response_before_any_turn(self):
        for field in (dict(turns=[{"id": "prior"}]), dict(turns=None), dict(forkedFromId="prior"),
                      dict(parentThreadId="prior")):
            with self.subTest(field=field), self.assertRaises(RuntimeError):
                with self.pool.acquire(self.args, reusable=True) as lease:
                    lease.proc.thread.update(field)
                    lease.client.require_fresh(lease.client.open(self.args.cwd))
            self.assertFalse(lease.proc.calls("turn/start"))
            self.assertTrue(lease.proc.closed)

    def test_retired_events_do_not_reach_another_review_and_reactivation_is_fatal(self):
        self.run_review("one")
        proc, = self.processes
        proc.emit(notice(thread="one", items=[message("old answer")]))
        proc.emit(usage_notice({"invalid": True}, thread="one"))
        with self.pool.acquire(self.args, reusable=True) as lease:
            self.assertTrue(lease.reused)
            self.assertFalse(lease.client._notes)
            self.assertIsNone(lease.client.usage("one", "u"))
            with self.assertRaises(RuntimeError):
                lease.client.start("one", "forbidden")
        self.run_review("two")
        proc = self.processes[-1]
        proc.emit({"method": "turn/started", "params": {"threadId": "two"}})
        with self.assertRaises(RuntimeError):
            self.run_review("three")
        self.assertTrue(proc.closed)
        self.assertEqual(len(proc.calls("turn/start")), 1)

    def test_directory_replaced_after_open_blocks_start(self):
        with self.assertRaises(RuntimeError), self.pool.acquire(self.args, reusable=True) as lease:
            thread = lease.client.open(self.args.cwd)
            lease.client.require_fresh(thread)
            self.args.cwd.rename(self.root / "prior")
            self.args.cwd.mkdir()
            lease.client.start(thread, "forbidden")
        self.assertFalse(lease.proc.calls("turn/start"))

    def test_unsupported_unsubscribe_is_optional_but_bad_history_retires_worker(self):
        self.run_review("one", change=lambda p: setattr(p, "unsubscribe_missing", True))
        self.assertEqual(self.run_review("two", change=lambda p: p.thread.update(status={"type": "active"})),
                         (1, True))
        self.assertTrue(self.processes[-1].closed)
        changes = (lambda p: p.thread["turns"].append({"id": "extra"}),
                   lambda p: p.thread["turns"][0].update(id="other"),
                   lambda p: p.thread["turns"][0].update(error={"message": "private"}),
                   lambda p: p.fail.add("thread/read"),
                   lambda p: p.fail.add("thread/unsubscribe"))
        for i, change in enumerate(changes):
            self.run_review("chat" + str(i), change=change)
            self.assertTrue(self.processes[-1].closed)
            self.assertEqual(len(self.processes[-1].calls("turn/start")), 1)

    def test_control_timeout_and_unknown_result_cannot_replay_a_turn(self):
        self.run_review("controlled", complete=False)
        self.run_review("timeout", late=True)
        with self.assertRaisesRegex(RuntimeError, "uncertain"):
            self.run_review("lost", change=lambda _: self.fail_unknown())
        self.assertEqual(len(self.processes), 3)
        for proc in self.processes:
            self.assertEqual(len(proc.calls("turn/start")), 1)
            self.assertTrue(proc.closed)

    @staticmethod
    def fail_unknown():
        raise RuntimeError("uncertain")

    def test_recheck_failure_does_not_open_another_thread_or_retry(self):
        for i, change in enumerate((lambda p: p.replies["account/read"].update(account=None),
                                    lambda p: p.replies["account/read"]["account"].update(email="different"),
                                    lambda p: p.replies["config/read"]["config"].update(mcp_servers={"x": {}}))):
            self.run_review("chat" + str(i))
            proc = self.processes[-1]
            change(proc)
            with self.assertRaises(RuntimeError):
                self.run_review("blocked")
            self.assertEqual(len(self.processes), i + 1)
            self.assertEqual(len(proc.calls("turn/start")), 1)
            self.assertTrue(proc.closed)

    def test_limits_directory_and_process_identity_form_a_single_slot(self):
        self.run_review("one")
        self.args.memory_mib *= 2
        self.assertEqual(self.run_review("two"), (2, False))
        self.args.cpu_percent += 1
        self.assertEqual(self.run_review("three"), (3, False))
        self.args.cwd.rename(self.root / "old")
        self.args.cwd.mkdir()
        self.assertEqual(self.run_review("four"), (4, False))
        self.processes[-1].returncode = 1
        self.assertEqual(self.run_review("five"), (5, False))
        self.processes[-1].limits["cpu_percent"] = 100
        self.assertEqual(self.run_review("six"), (6, False))
        self.assertTrue(all(proc.closed for proc in self.processes[:-1]))

    def test_one_shot_cgroup_and_parallel_work_close_before_next_acquisition(self):
        self.run_review("pooled")
        for index, option in enumerate((None, "cgroup_root", "jobs"), 2):
            args = copy(self.args)
            if option:
                setattr(args, option, self.root if option == "cgroup_root" else 2)
            self.assertEqual(self.run_review(f"one-shot-{index}", args=args, reusable=bool(option)),
                             (index, False))
            self.assertTrue(self.processes[-1].closed)
        self.assertEqual([kind for kind, _ in self.events], ["open", "close"] * 4)

    def test_failed_telemetry_leaves_pipe_cleanup_to_process_host(self):
        proc = Mock()
        with worker_reuse.Workers(lambda args: nullcontext((proc, object()))) as pool:
            with pool.acquire(SimpleNamespace(), reusable=False) as lease:
                lease.abort()
            proc.stdin.close.assert_not_called()
            proc.wait.assert_not_called()

    def test_one_shot_does_not_inspect_or_copy_process_metadata(self):
        proc = Mock()
        with worker_reuse.Workers(lambda args: nullcontext((proc, object()))) as pool:
            with pool.acquire(SimpleNamespace(), reusable=False) as lease:
                self.assertIs(lease.proc, proc)
                self.assertFalse(lease.reused)
                lease.complete("one", "u", {"status": "completed"})
            proc.poll.assert_not_called()
            proc.stdin.close.assert_called_once_with()
            proc.wait.assert_called_once_with(timeout=5)

    def test_eight_turn_bound_and_cross_thread_disposal(self):
        for index in range(8):
            self.assertEqual(self.run_review("t" + str(index)), (1, index != 0))
        self.assertTrue(self.processes[-1].closed)
        with ThreadPoolExecutor(max_workers=1) as slot:
            self.assertEqual(slot.submit(self.run_review, "next").result(timeout=10), (2, False))
            self.pool.discard()
            self.pool.discard()
        self.assertEqual(self.events[-1], ("close", threading.get_ident()))
        self.assertNotEqual(self.events[-2][1], threading.get_ident())
        self.assertTrue(self.processes[-1].closed)

    def test_no_overlapping_leases_or_reopening_a_closed_pool(self):
        with worker_reuse.Workers(self.worker) as pool:
            with pool.acquire(self.args, reusable=True):
                with self.assertRaises(RuntimeError):
                    with pool.acquire(self.args, reusable=True):
                        self.fail("overlapping lease")
                with self.assertRaises(RuntimeError):
                    pool.discard()
        with self.assertRaises(RuntimeError):
            with pool:
                self.fail("second session")
        self.assertTrue(self.processes[-1].closed)
