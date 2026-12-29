# SPDX-License-Identifier: Apache-2.0
"""Exercise the CLI, actual SQLite transactions, lifecycle and path decisions together."""

from contextlib import contextmanager
import io
import json
import os
from pathlib import Path
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, call, patch

SCRIPTS = Path(__file__).resolve().parents[1] / "skills/autshift/scripts"
with patch.object(sys, "path", [str(SCRIPTS), *sys.path]):
    import dispatcher
    import dispatch_queue as queue
    import ledger
    import routing


class RoutingTests(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch.object(sys, "path", [str(SCRIPTS), *sys.path]))
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.source = self.root / "source"
        self.source.mkdir()
        self.db = self.root / "ledger.db"
        with ledger.session(self.db, initialize=True) as store:
            store.apply(dict(v=1, plan=1, goal="a", tasks=[
                dict(id=name, priority=1, resources={"memory_mib": 512}, required=["check"], depends_on=[])
                for name in "abc"]))
        self.prompt = self.root / "brief.txt"
        self.brief = "  Read this.\r\n  Preserve indentation.\n"
        self.prompt.write_bytes(self.brief.encode())
        self.executable = self.root / ("codex.exe" if os.name == "nt" else "codex")
        self.executable.touch(mode=0o700)
        self.service = ["--cwd", str(self.source), "--codex", str(self.executable),
                        "--drain", "--idle", "1", *(["--portable"] if os.name == "posix" else [])]
        self.clients = []
        self.sent = []
        self.closed = []
        self.on_wait = None
        self.fail_start = None
        self.catalog_effort = lambda model, *, preferred: (model or "test", preferred)
        self.enterContext(patch.object(dispatcher, "worker", self.worker))

    @contextmanager
    def worker(self, args):
        client = Mock()
        self.clients.append(client)
        number = len(self.clients)
        proc = SimpleNamespace(autshift_key=f"server{number}", autshift_starts=2, pid=number + 10,
                               limits=dict(cpu_percent=args.cpu_percent, memory_mib=args.memory_mib),
                               poll=lambda: None, stdin=io.BytesIO(), stdout=io.BytesIO(), wait=Mock())
        client.catalog_model.return_value = "test"
        client.catalog_effort.side_effect = self.catalog_effort
        client.enabled_servers.return_value = []
        client.usage.return_value = None
        client.open.side_effect = lambda cwd, prior, **kw: prior or f"thread{len(self.sent)}"

        def start(thread, text, **kw):
            self.sent.append(text)
            if self.fail_start == len(self.sent):
                raise TimeoutError("private reply")
            return f"turn{len(self.sent)}"

        def wait(thread, turn, *rest):
            if self.on_wait:
                self.on_wait(turn)
            return {"status": "completed", "text": "answer " + turn}

        client.start.side_effect = start
        client.wait.side_effect = wait
        try:
            yield proc, client
        finally:
            self.closed.append(number)

    def cli(self, *args):
        with patch.object(sys, "argv", ["dispatcher.py", "--db", str(self.db), *args]):
            return dispatcher.cli()

    def submit(self, name, *options, edit=False):
        with patch.object(dispatcher.worktrees, "base", return_value="a" * 40):
            return dispatcher.run(self.cli(
                "submit-edit" if edit else "submit", "--cwd", str(self.source), "--task", name,
                "--plan", "1", "--attempt", name, "--prompt-file", str(self.prompt), *options,
                *(["--allow-file", "target.py", "--check", "tests/test_file.py"] if edit else [])))

    def serve(self, mode="auto", *options):
        return dispatcher.run(self.cli("serve", *self.service, "--execution", mode, *options))

    def result(self, name):
        return dispatcher.run(self.cli("result", "--attempt", name))

    def test_auto_effort_negotiates_each_review_and_records_only_labels(self):
        selected = {"low": "low", "medium": "high", "high": None}
        self.catalog_effort = lambda model, *, preferred: (model, selected[preferred])
        (self.source / "security.py").write_text("# security private_source", encoding="utf-8")
        for attempt, brief in zip("abc", ("Проверь отступы", "Check parser", "Проверь архитектуру")):
            self.prompt.write_bytes((brief + " private_brief").encode())
            self.submit(attempt, "--effort", "auto", "--model", "test", "--context-file", "security.py")
        self.serve("auto", "--reuse-process")
        client, = self.clients
        client.catalog_model.assert_not_called()
        self.assertEqual(client.catalog_effort.call_args_list,
                         [call("test", preferred=tier) for tier in selected])
        self.assertEqual([x.kwargs for x in client.start.call_args_list],
                         [{"effort": "low"}, {"effort": "high"}, {}])
        self.assertTrue(all("private_source" in text and "private_brief" in text for text in self.sent))
        with ledger.session(self.db, readonly=True) as store:
            for attempt, preferred, signal, resolution in (
                    ("a", "low", "bounded_scope", "matched"),
                    ("b", "medium", "data_boundary", "nearest_supported"),
                    ("c", "high", "sensitive_change", "server_default")):
                execution = routing.describe(store, attempt)
                self.assertEqual(execution["effort"], "auto")
                self.assertEqual(execution["effort_decision"],
                                 dict(preferred=preferred, signals=[signal],
                                      selected=selected[preferred], resolution=resolution))
                self.assertIsNone(queue.job(store, attempt)["prompt"])
                self.assertNotRegex(json.dumps(execution), "private_|security.py")
            self.assertNotRegex(json.dumps(store.history(0, 100)), "private_|security.py")

    def test_auto_effort_catalog_failure_never_starts_a_chat(self):
        self.catalog_effort = RuntimeError("private_catalog_error")
        self.submit("a", "--effort", "auto")
        with self.assertRaisesRegex(RuntimeError, "model/RuntimeError"):
            self.serve()
        client, = self.clients
        client.catalog_effort.assert_called_once_with(None, preferred="medium")
        client.catalog_model.assert_not_called()
        client.open.assert_not_called()
        client.start.assert_not_called()
        self.assertNotIn("private_catalog_error", json.dumps(self.result("a")))

    def test_effort_is_per_attempt_and_does_not_leak_on_reuse(self):
        self.submit("a", "--effort", "low")
        self.submit("b")
        self.assertEqual(self.result("a")["execution"]["effort"], "low")
        self.serve("auto", "--reuse-process", "--usage")
        client, = self.clients
        client.catalog_effort.assert_not_called()
        self.assertEqual([call.kwargs for call in client.catalog_model.call_args_list],
                         [{"effort": "low"}, {}])
        self.assertEqual([call.kwargs for call in client.start.call_args_list],
                         [{"effort": "low", "collect_usage": True}, {"collect_usage": True}])
        first, second = [self.result(attempt)["execution"] for attempt in "ab"]
        self.assertEqual(first["effort"], "low")
        self.assertNotIn("effort", second)
        for receipt in (first, second):
            self.assertNotIn("effort_decision", receipt)
            timing = receipt["timing_ms"]
            self.assertEqual(set(timing), {"worktree", "startup", "thread", "turn", "close"})
            self.assertTrue(all(isinstance(t, (int, float)) and t >= 0 for t in timing.values()))

    def test_legacy_execution_receipt_survives_additive_upgrade(self):
        self.submit("a", "--compact", edit=True)
        with ledger.session(self.db) as store:
            store.db.execute("ALTER TABLE dispatch_execution RENAME TO new_execution")
            store.db.execute("""CREATE TABLE dispatch_execution (
                attempt TEXT PRIMARY KEY NOT NULL REFERENCES dispatch_jobs(attempt),
                compact INTEGER NOT NULL DEFAULT 0, context TEXT, receipt TEXT)""")
            store.db.execute("""INSERT INTO dispatch_execution
                                SELECT attempt,compact,context,receipt FROM new_execution""")
            store.db.execute("DROP TABLE new_execution")
        self.assertTrue(self.result("a")["execution"]["compact"])
        self.submit("b", "--effort", "medium")
        self.assertEqual(self.result("b")["execution"]["effort"], "medium")
        self.assertNotIn("effort", self.result("a")["execution"])
        with ledger.session(self.db) as store:
            routing.setup(store)
            self.assertTrue(routing.options(store, "a")["compact"])
            self.assertEqual(routing.options(store, "a")["test_jobs"], 1)

    def test_upgrade_preserves_existing_effort_and_defaults_to_serial_checks(self):
        self.submit("a", "--effort", "high", edit=True)
        with ledger.session(self.db) as store:
            store.db.execute("ALTER TABLE dispatch_execution RENAME TO new_execution")
            store.db.execute("""CREATE TABLE dispatch_execution (
                attempt TEXT PRIMARY KEY NOT NULL REFERENCES dispatch_jobs(attempt),
                compact INTEGER NOT NULL DEFAULT 0, context TEXT, receipt TEXT, effort TEXT)""")
            store.db.execute("""INSERT INTO dispatch_execution
                                SELECT attempt,compact,context,receipt,effort FROM new_execution""")
            store.db.execute("DROP TABLE new_execution")
        before = self.result("a")["execution"]
        self.assertEqual(before["effort"], "high")
        self.assertNotIn("test_jobs", before)
        self.submit("b", "--effort", "auto", "--test-jobs", "2", "--check", "tests/test_more.py", edit=True)
        self.assertEqual(self.result("a")["execution"], before)
        self.assertEqual(self.result("b")["execution"]["test_jobs"], 2)
        with ledger.session(self.db) as store:
            routing.setup(store)
            self.assertEqual(routing.options(store, "a")["test_jobs"], 1)
            self.assertEqual(routing.options(store, "b")["effort"], "auto")

    def test_queue_uses_repair_phase_for_auto_edit(self):
        self.submit("a", "--effort", "auto", "--phase", "repair", edit=True)
        with ledger.session(self.db) as store:
            queue.reserve(store, "host")
            work = queue.take(store, "host", 25, 1024, allow_edits=True)
            self.assertEqual(work["recommendation"], dict(preferred="medium", signals=["repair"]))

    def test_phase_measurements_are_elapsed_intervals(self):
        actual = routing.timing(10, 1000010, 3000010, 6000010, 10000010, 15000010)
        self.assertEqual(actual, {"worktree": 1, "startup": 2, "thread": 3, "turn": 4, "close": 5})

    def test_auto_direct_preserves_exact_brief_and_takes_no_executor(self):
        body = "def chosen():\n    return 'λ'\n"
        (self.source / "source.py").write_bytes((body + "# discarded\n").encode())
        receipt = self.submit("a", "--context-file", "source.py", "--context-symbol", "source.py:chosen")
        with patch.object(dispatcher, "ThreadPoolExecutor", side_effect=AssertionError):
            result = self.serve()
        self.assertEqual(result["execution"], dict(route="direct", reason="single_task"))
        self.assertEqual(result["exit_reason"], "empty")
        sent, = self.sent
        self.assertTrue(sent.startswith(self.brief))
        self.assertTrue(sent.endswith(body))
        self.assertNotIn("discarded", sent)
        detail = self.result("a")["execution"]
        self.assertEqual(detail["sent_bytes"], len(sent.encode()))
        self.assertEqual(detail["full_bytes"], receipt["context"]["before_bytes"])
        self.assertGreater(detail["full_bytes"], detail["sent_bytes"])
        with ledger.session(self.db, readonly=True) as store:
            self.assertIsNone(queue.job(store, "a")["prompt"])
            self.assertNotIn("chosen", json.dumps(store.history(0, 100)))
        self.assertEqual(self.closed, [1])
        self.clients[0].require_fresh.assert_called_once_with("thread0")

    def test_orchestrated_batch_shares_only_the_process(self):
        self.submit("a")
        self.submit("b")
        result = self.serve("auto", "--reuse-process")
        self.assertEqual(result["execution"], dict(route="orchestrated", reason="batch"))
        a, b = self.result("a"), self.result("b")
        self.assertNotEqual(a["thread"], b["thread"])
        self.assertNotEqual(a["answer"], b["answer"])
        self.assertEqual([x["execution"]["launches"] for x in (a, b)], [2, 0])
        self.assertEqual([x["execution"]["reused"] for x in (a, b)], [False, True])
        self.assertEqual(a["execution"]["process_id"], b["execution"]["process_id"])
        self.assertEqual(self.closed, [1])
        self.assertEqual(self.clients[0].require_fresh.call_count, 2)

    def test_ordinary_queue_still_closes_each_worker(self):
        self.submit("a")
        self.submit("b")
        dispatcher.run(self.cli("serve", *self.service))
        self.assertEqual(self.closed, [1, 2])
        for client in self.clients:
            client.require_fresh.assert_called_once()
        self.assertFalse(self.result("b")["execution"]["reused"])

    def test_pending_steer_retires_worker_even_when_result_completed(self):
        self.submit("a")
        self.submit("b")

        def steer(turn):
            if turn == "turn1":
                with ledger.session(self.db) as store:
                    queue.request(store, "a", "new instruction")

        self.on_wait = steer
        self.serve("auto", "--reuse-process")
        self.assertEqual(self.closed, [1, 2])
        self.assertEqual(self.result("a")["delivery"], "unconfirmed")
        self.clients[0].release_review.assert_not_called()

    def test_ambiguous_second_start_cannot_replay_or_fall_back(self):
        for name in "abc":
            self.submit(name)
        self.fail_start = 2
        with self.assertRaisesRegex(RuntimeError, "start/TimeoutError"):
            self.serve("auto", "--reuse-process")
        self.assertEqual(self.closed, [1])
        self.assertEqual(self.result("a")["state"], "completed")
        self.assertEqual(self.result("b")["state"], "uncertain")
        self.assertNotIn("private reply", json.dumps(self.result("b")))
        self.assertEqual(self.result("c")["state"], "queued")
        with self.assertRaises(ledger.Conflict):
            self.serve()
        self.assertEqual(len(self.sent), 2)

    def test_forced_direct_refuses_batch_before_claiming_any_work(self):
        self.submit("a")
        self.submit("b")
        with self.assertRaisesRegex(ledger.Conflict, "batch"):
            self.serve("direct")
        self.assertFalse(self.clients)
        self.assertEqual([self.result(k)["state"] for k in "ab"], ["queued", "queued"])

    def test_late_arrival_switches_auto_once(self):
        self.submit("a")
        self.on_wait = lambda turn: self.submit("b") if turn == "turn1" else None
        self.assertEqual(self.serve()["exit_reason"], "empty")
        self.assertEqual(self.result("a")["execution"]["route"], "direct")
        self.assertEqual(self.result("b")["execution"]["reason"], "new_arrivals")
        self.assertEqual(len(self.sent), 2)

    def test_late_arrival_kept_pending_on_explicit_direct(self):
        self.submit("a")
        self.on_wait = lambda _: self.submit("b")
        self.assertEqual(self.serve("direct")["exit_reason"], "pending")
        self.assertEqual(self.result("b")["state"], "queued")
        self.assertEqual(len(self.sent), 1)

    def test_edit_gate_limits_and_compact_metadata(self):
        self.submit("a", "--compact", edit=True)
        with self.assertRaisesRegex(ledger.Conflict, "allow-edits"):
            self.serve()
        with self.assertRaisesRegex(ledger.Conflict, "caps"):
            self.serve("auto", "--allow-edits", "--memory-mib", "256")
        self.assertFalse(self.clients)
        self.assertTrue(self.result("a")["execution"]["compact"])
        self.assertEqual(self.result("a")["edit"]["stage"], "queued")
        with patch.object(dispatcher.worktrees, "create"), patch.object(dispatcher.edit_jobs, "check") as check:
            def boundary(*args):
                self.assertEqual(self.closed, [1])
                return {"stage": "waiting"}
            check.side_effect = boundary
            with ledger.session(self.db) as store:
                queue.reserve(store, "host")
                work = queue.take(store, "host", 25, 1024, allow_edits=True)
            dispatcher.execute(self.cli("serve", *self.service), work)
            check.assert_called_once()
        detail = self.result("a")["execution"]
        self.assertIn("timing_ms", detail)
        self.assertLess(detail["sent_bytes"], detail["full_bytes"])
        self.assertIn("tests/test_file.py", self.sent[0])
        self.assertIn("target.py", self.sent[0])

    def test_repair_series_uses_original_brief_without_stale_source(self):
        (self.source / "target.py").write_bytes(b"old = True\n")
        self.submit("a", "--context-file", "target.py", "--max-repairs", "1", edit=True)
        with self.assertRaisesRegex(ledger.Conflict, "repair_series"):
            self.serve("direct", "--allow-edits")
        with ledger.session(self.db, readonly=True) as store:
            self.assertEqual(store.db.execute("SELECT brief FROM edit_repairs").fetchone()[0], self.brief)
            self.assertIn("old = True", queue.job(store, "a")["prompt"])

    def test_supervision_modes_and_pause_are_preserved(self):
        self.submit("a")
        dispatcher.run(self.cli("pause", "--attempt", "a"))
        for opts, reason in (([], "operation_policy"), (["--adaptive"], "adaptive"), (["--jobs", "2"], "parallel")):
            args = self.cli("serve", *self.service, "--execution", "auto", *opts)
            with ledger.session(self.db, readonly=True) as store:
                self.assertEqual(routing.choose(store, args), dict(route="orchestrated", reason=reason))
        with self.assertRaises(ValueError):
            self.serve("auto", "--reuse-process", "--jobs", "2")
        self.assertFalse(self.clients)

    def test_invalid_source_does_not_claim_and_old_receipts_are_readable(self):
        with self.assertRaises(ValueError):
            self.submit("a", "--context-lines", "../outside:1-1")
        self.submit("a")
        with ledger.session(self.db) as store:
            store.db.execute("DROP TABLE dispatch_execution")
        self.assertNotIn("execution", self.result("a"))
        self.serve()
        self.assertEqual(self.result("a")["execution"]["route"], "direct")
