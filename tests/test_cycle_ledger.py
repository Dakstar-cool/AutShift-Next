# SPDX-License-Identifier: Apache-2.0
"""Short transaction boundaries for the single, locked edit cycle."""

from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from pathlib import Path
import sqlite3
import sys
import tempfile
import unittest
from unittest.mock import patch

SCRIPTS = Path(__file__).resolve().parents[1] / "skills/autshift/scripts"
with patch.object(sys, "path", [str(SCRIPTS), *sys.path]):
    import dispatch_queue as queue
    import ledger


class CycleLedgerTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.path = self.root / "trial #1.db"
        with ledger.session(self.path, initialize=True) as store:
            store.apply(dict(v=1, plan=1, goal="api", tasks=[
                dict(id="api", priority=1, depends_on=[], required=["check"], resources={})]))
            queue.setup(store, self.root)
        self.enterContext(queue.exclusive(self.path))
        self.cycle = self.enterContext(closing(ledger.CycleLedger(self.path)))

    def test_handles_are_separate_reused_and_closed(self):
        with patch.object(sqlite3, "connect", wraps=sqlite3.connect) as connect:
            for i in range(3):
                with ledger.session(self.cycle) as store:
                    store.log("mark")
                    writer = store.db
                self.assertFalse(writer.in_transaction)
                with ledger.session(self.cycle, readonly=True) as view:
                    self.assertEqual(len(view.history(0, 10)["events"]), i + 2)
                    with self.assertRaises(sqlite3.OperationalError):
                        view.log("disallowed")
                    reader = view.db
                self.assertFalse(reader.in_transaction)
            self.assertEqual(connect.call_count, 2)
        self.cycle.close()
        for db in (writer, reader):
            with self.assertRaises(sqlite3.ProgrammingError):
                db.execute("SELECT 1")
        with self.assertRaises(ledger.Conflict), ledger.session(self.cycle):
            self.fail()

    def test_external_commands_visible_during_poll_and_no_transaction_between_polls(self):
        with ledger.session(self.cycle) as store:
            queue.submit(store, "api", 1, "a", None, "brief")
            queue.reserve(store, "host")
            queue.begin(store, "host")
            queue.take(store, "host", 30, 512)
            self.assertTrue(queue.opened(store, "a", "chat", {}, "model"))
            queue.bind(store, "a", "chat", "turn")
        with queue.control_reader(self.cycle, "a") as poll:
            self.assertIsNone(poll())
            with ledger.session(self.path) as external:
                queue.request(external, "a", "more")
            action = poll()
            self.assertEqual(action, {"steer": "more"})
            queue.acknowledge(self.cycle, "a", "steer")
            self.assertIsNone(poll())
        with ledger.session(self.path, readonly=True) as external:
            self.assertEqual(queue.job(external, "a")["delivery"], "steer_ack")

    def test_abort_and_deferred_commit_error_both_roll_back(self):
        with self.assertRaises(KeyboardInterrupt), ledger.session(self.cycle) as store:
            store.log("abort")
            raise KeyboardInterrupt
        with self.assertRaises(sqlite3.IntegrityError), ledger.session(self.cycle) as store:
            store.db.execute("PRAGMA defer_foreign_keys=ON")
            store.claim("api", 1, "worker", "a", None)
            store.db.execute("UPDATE attempts SET plan=999 WHERE id='a'")
        with ledger.session(self.cycle) as store:
            self.assertEqual([e["action"] for e in store.history(0, 10)["events"]], ["init"])
            store.log("next")
        with ledger.session(self.path, readonly=True) as external:
            self.assertEqual(external.history(0, 10)["events"][-1]["action"], "next")

    def test_reject_replacement_and_reinitialization(self):
        with self.assertRaises(ledger.Conflict), ledger.session(self.cycle, initialize=True):
            self.fail()
        self.path.rename(self.root / "old.db")
        self.path.write_bytes(b"untouched")
        with self.assertRaises(ledger.Conflict), ledger.session(self.cycle):
            self.fail()
        self.assertEqual(self.path.read_bytes(), b"untouched")

    def test_schema_checked_again_and_handle_cannot_cross_threads(self):
        def read():
            with ledger.session(self.cycle, readonly=True) as store:
                return store.version

        self.assertEqual(read(), 1)
        with ThreadPoolExecutor(max_workers=1) as pool, self.assertRaises(ledger.Conflict):
            pool.submit(read).result()
        with ledger.session(self.path) as store:
            store.db.execute("PRAGMA user_version=999")
        with self.assertRaisesRegex(ValueError, "schema"):
            read()
