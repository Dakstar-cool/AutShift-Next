# SPDX-License-Identifier: Apache-2.0
"""Offline dispatch, ownership, restart and control invariants."""

from contextlib import nullcontext
import json
from pathlib import Path
import subprocess
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

SCRIPTS = Path(__file__).resolve().parents[1] / "skills/autshift/scripts"
sys.path.insert(0, str(SCRIPTS))
import dispatcher as cli
import dispatch_queue as queue
import ledger


def plan(**resources):
    return {"v": 1, "plan": 1, "goal": "release", "tasks": [
        {"id": task, "required": ["review"], "depends_on": ["api"] if task == "release" else [],
         "priority": 1, "resources": resources}
        for task in ("api", "ui", "release")]}


class DispatchTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.cwd = self.root / "work dir"
        self.cwd.mkdir()
        self.path = self.root / "trial #1.db"
        self.args = SimpleNamespace(db=self.path, cwd=self.cwd, cpu_percent=25, memory_mib=512,
                                    token=None, timeout=30, idle=10, codex="codex.exe")
        with ledger.session(self.path, initialize=True) as store:
            store.apply(plan())

    def seed(self):
        with ledger.session(self.path) as store:
            queue.setup(store, self.cwd)
            queue.submit(store, "api", 1, "a", None, "private brief")
            queue.reserve(store, "host")
            queue.begin(store, "host")

    def running(self):
        self.seed()
        with ledger.session(self.path) as store:
            work = queue.take(store, "host", 25, 512)
            self.assertEqual(work["attempt"], "a")
            self.assertTrue(queue.opened(store, "a", "chat", {"cpu_percent": 25}, "model"))
            queue.bind(store, "a", "chat", "turn")

    def test_setup_claim_rollback_and_binding(self):
        with self.assertRaises(ledger.Conflict), ledger.session(self.path) as store:
            queue.setup(store, self.cwd)
            queue.submit(store, "release", 1, "a", "candidate", "review")
        with ledger.session(self.path) as store:
            self.assertEqual(store.db.execute("PRAGMA user_version").fetchone()[0], 1)
            self.assertEqual(store.latest(), {})
        self.seed()
        with ledger.session(self.path) as store:
            self.assertEqual(store.db.execute("PRAGMA user_version").fetchone()[0], 2)
            with self.assertRaises(ledger.Conflict):
                queue.setup(store, self.root)
            with self.assertRaises(ledger.Conflict):
                queue.submit(store, "api", 1, "b", None, "duplicate")
            self.assertNotIn("private brief", json.dumps(queue.show(store)))
            self.assertNotIn("private brief", json.dumps(store.history(0, 100)))

    def test_manual_changes_rejected_and_queue_cancellation(self):
        self.seed()
        with ledger.session(self.path) as store:
            for fn, args in [(store.start, ("a",)), (store.stop, ("a",)),
                             (store.handoff, ("a", "human", "b", None))]:
                with self.assertRaises(ledger.Conflict):
                    fn(*args)
            self.assertEqual(queue.request(store, "a"), {"state": "cancelled"})
            self.assertIsNone(queue.take(store, "host", 25, 512))
            self.assertIsNone(queue.job(store, "a")["prompt"])
            store.claim("api", 1, "human", "b", None)

    def test_shutdown_fences_late_host_and_preserves_pending(self):
        self.seed()
        with ledger.session(self.path) as store:
            store.db.execute("UPDATE dispatcher SET pid=NULL, shutdown=1")
            with self.assertRaises(ledger.Conflict):
                queue.begin(store, "host")
            queue.reserve(store, "new")
            with self.assertRaises(ledger.Conflict):
                queue.begin(store, "host")
            queue.begin(store, "new")
            self.assertEqual(queue.take(store, "host", 25, 512), "shutdown")
            self.assertEqual(queue.job(store, "a")["state"], "queued")

    def test_start_cancelled_before_model_call(self):
        self.seed()
        with ledger.session(self.path) as store:
            queue.take(store, "host", 25, 512)
            queue.request(store, "a")
            self.assertFalse(queue.opened(store, "a", "chat", {}, "model"))
            self.assertEqual(queue.job(store, "a")["state"], "cancelled")
            self.assertIsNone(store.current("a")["turn"])

    def test_controls_until_confirmed_and_no_manual_completion(self):
        self.running()
        with ledger.session(self.path) as store:
            with self.assertRaises(ledger.Conflict):
                store.finish("a", "completed", "chat", "turn")
            queue.request(store, "a", "focus")
        self.assertEqual(queue.consume(self.path, "a"), {"steer": "focus"})
        self.assertIsNone(queue.consume(self.path, "a"))
        with self.assertRaises(ledger.Conflict):
            queue.acknowledge(self.path, "a", "interrupt")
        queue.acknowledge(self.path, "a", "steer")
        with ledger.session(self.path) as store:
            queue.request(store, "a")
        self.assertEqual(queue.consume(self.path, "a"), "interrupt")
        queue.acknowledge(self.path, "a", "interrupt")
        with ledger.session(self.path) as store:
            with self.assertRaises(ledger.Conflict):
                queue.request(store, "a", "too late")
            queue.finish(store, "a", "chat", "turn", "interrupted", "")
            self.assertTrue(store.unsettled(store.current("a")))
            self.assertEqual(queue.show(store, "a")["delivery"], "interrupt_ack")

    def test_resume_only_for_owned_latest_chat(self):
        self.running()
        with ledger.session(self.path) as store:
            queue.request(store, "a", "late")
            queue.finish(store, "a", "chat", "turn", "completed", "untrusted response")
            self.assertEqual(queue.show(store, "a")["delivery"], "unconfirmed")
            self.assertEqual(store.current("a")["state"], "review")
            with self.assertRaises(ledger.Conflict):
                queue.submit(store, "ui", 1, "b", None, "resume", "unknown")
            queue.submit(store, "ui", 1, "b", None, "resume", "a")
            work = queue.take(store, "host", 25, 512)
            self.assertEqual((work["thread"], work["turn"], work["model"]), ("chat", "turn", "model"))
            queue.opened(store, "b", "chat", {}, "model")
            queue.bind(store, "b", "chat", "turn2")
            queue.finish(store, "b", "chat", "turn2", "completed", "done")
            with self.assertRaises(ledger.Conflict):
                queue.previous(store, "a")
            store.stop("b")
            with self.assertRaises(ledger.Conflict):
                queue.previous(store, "b")

    def test_mismatched_history_never_sends_prompt(self):
        self.running()
        with ledger.session(self.path) as store:
            queue.finish(store, "a", "chat", "turn", "completed", "response")
            queue.submit(store, "ui", 1, "b", None, "resume", "a")
            work = queue.take(store, "host", 25, 512)
        client = Mock()
        client.open.return_value = "chat"
        client.read.return_value = {"status": {"type": "idle"},
                                    "turns": [{"id": "external", "status": "completed"}]}
        with patch.object(cli, "worker", return_value=nullcontext((Mock(), client))):
            with self.assertRaises(RuntimeError):
                cli.execute(self.args, work)
        client.start.assert_not_called()
        with ledger.session(self.path) as store:
            self.assertEqual(queue.job(store, "b")["state"], "uncertain")

    def test_failure_drains_without_repeating_the_fault(self):
        self.running()
        with ledger.session(self.path) as store:
            queue.submit(store, "ui", 1, "b", None, "pending")
            queue.finish(store, "a", "chat", "turn", "failed", "", "unauthorized")
            self.assertEqual(queue.take(store, "host", 25, 512), "shutdown")
            self.assertEqual(queue.show(store)["error"], "unauthorized")
            self.assertEqual(queue.job(store, "b")["state"], "queued")

    def test_manual_attempt_cannot_adopt_owned_chat(self):
        self.running()
        with ledger.session(self.path) as store:
            store.claim("ui", 1, "human", "b", None)
            with self.assertRaises(ledger.Conflict):
                store.start("b", "chat", "foreign")

    def test_mcp_overrides_must_be_confirmed_before_opening_chat(self):
        import codex_api
        import winjob
        proc, client = Mock(), Mock()
        with patch.object(winjob, "limited_process", return_value=nullcontext(proc)) as start, \
                patch.object(codex_api, "Client", return_value=client):
            client.enabled_servers.side_effect = [["docs"], []]
            with cli.worker(self.args) as (_, connected):
                self.assertIs(connected, client)
            self.assertIn("mcp_servers.docs.enabled=false", start.call_args.args[0])
            self.assertEqual(start.call_count, 2)
            client.enabled_servers.side_effect = [["docs"], ["docs"]]
            with self.assertRaises(RuntimeError), cli.worker(self.args):
                self.fail()
            client.open.assert_not_called()

    def test_crash_releases_lock_but_never_replays_turn(self):
        self.seed()
        code = """
import os,sys,pathlib
sys.path.insert(0,sys.argv[1])
import ledger,dispatch_queue as q
path=pathlib.Path(sys.argv[2])
with q.exclusive(path):
    with ledger.session(path) as s:
        q.take(s,'host',25,512)
        q.opened(s,'a','chat',{},'model')
        q.bind(s,'a','chat','turn')
    os._exit(22)
"""
        child = subprocess.run([sys.executable, "-I", "-B", "-c", code, str(SCRIPTS), str(self.path)],
                               timeout=15)
        self.assertEqual(child.returncode, 22)
        status = cli.run(SimpleNamespace(db=self.path, action="status"))
        self.assertTrue(status["recovery_needed"])
        self.assertFalse(status["active"])
        with self.assertRaises(ledger.Conflict):
            cli.serve(self.args)
        with queue.exclusive(self.path):
            with self.assertRaises(ledger.Conflict), queue.exclusive(self.path):
                self.fail()
            with ledger.session(self.path) as store:
                queue.recover(store, "a")
                queue.reserve(store, "after")
                queue.begin(store, "after")
                self.assertIsNone(queue.take(store, "after", 25, 512))
                self.assertEqual(store.current("a")["turn"], "turn")
                store.claim("api", 1, "human", "b", None)

    def test_lost_start_response_stops_queue_and_avoids_private_error(self):
        self.seed()
        with ledger.session(self.path) as store:
            queue.submit(store, "ui", 1, "b", None, "other")
        client = Mock()
        client.catalog_model.return_value = "model"
        client.open.return_value = "chat"
        client.start.side_effect = TimeoutError("private message")
        with patch.object(cli, "worker", return_value=nullcontext((Mock(limits={}), client))):
            with self.assertRaisesRegex(RuntimeError, "start/TimeoutError"):
                cli.serve(self.args)
            with self.assertRaises(ledger.Conflict):
                cli.serve(self.args)
        client.start.assert_called_once()
        with ledger.session(self.path) as store:
            self.assertEqual(queue.job(store, "b")["state"], "queued")
            self.assertNotIn("private message", json.dumps(store.history(0, 100)))

    def test_limit_mismatch_or_unenforceable_request_stays_queued(self):
        for resource in ({"memory_mib": 1024}, {"cpu": 9999}, {"disk_mib": 1}, {"vram_mib": 1}):
            with self.subTest(resource=resource):
                self.path = self.root / (next(iter(resource)) + ".db")
                with ledger.session(self.path, initialize=True) as store:
                    store.apply(plan(**resource))
                self.seed()
                with ledger.session(self.path) as store:
                    with self.assertRaises(ledger.Conflict):
                        queue.take(store, "host", 25, 512)
                    self.assertEqual(queue.job(store, "a")["state"], "queued")

    def test_reject_unsafe_prompt_and_db_location(self):
        f = self.root / "brief.txt"
        for contents in (b"", b"\0", b"\xff", b"a" * 65537):
            f.write_bytes(contents)
            with self.assertRaises(ValueError):
                cli.prompt_file(f)
        with self.assertRaises(ValueError):
            cli.run(SimpleNamespace(db=self.path, cwd=self.root, action="submit"))


if __name__ == "__main__":
    unittest.main()
