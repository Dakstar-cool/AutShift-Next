# SPDX-License-Identifier: Apache-2.0
"""Invariants which must survive a new connection, a rejected update or a crash."""

from pathlib import Path
import sqlite3
import sys
import tempfile
import unittest

SCRIPTS = Path(__file__).resolve().parents[1] / "skills/autshift/scripts"
sys.path.insert(0, str(SCRIPTS))
try:
    import ledger
finally:
    sys.path.pop(0)


def plan(version=1):
    return {"v": 1, "plan": version, "goal": "release", "tasks": [
        {"id": "api", "priority": 2, "depends_on": [], "required": ["test"], "resources": {}},
        {"id": "release", "priority": 0, "depends_on": ["api"],
         "required": ["test"], "resources": {}},
    ]}


def check(store, attempt="a1", *, ref="ci-1", outcome="passed", after=0, **changes):
    context = store.assignment(store.current(attempt))
    del context["required"]
    context["candidate"] = "c1"
    report = dict(context, checks=[{"criterion": "test", "evidence": ref}])
    report.update(changes)
    del context["v"]
    record = dict(context, criterion="test", id=ref, outcome=outcome)
    return store.accept(attempt, "c1", report, {"v": 1, "records": [record]}, after)


class LedgerTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.path = self.root / "trial #1.db"
        with ledger.session(self.path, initialize=True) as store:
            store.apply(plan())

    def seed(self):
        with ledger.session(self.path) as store:
            store.claim("api", 1, "worker", "a1", None)
            store.start("a1")
            store.finish("a1", "completed")
            return check(store)["check_seq"]

    def test_foreign_db_and_missing_file_unchanged(self):
        unknown = self.root / "foreign.db"
        with self.assertRaises(ValueError), ledger.session(unknown):
            self.fail()
        self.assertFalse(unknown.exists())
        db = sqlite3.connect(unknown)
        db.execute("CREATE TABLE unrelated(a INTEGER)")
        db.close()
        before = unknown.read_bytes()
        with self.assertRaises(ValueError), ledger.session(unknown):
            self.fail()
        with self.assertRaises(FileExistsError), ledger.session(unknown, initialize=True):
            self.fail()
        self.assertEqual(unknown.read_bytes(), before)

    def test_exception_rolls_back_both_reservation_and_event(self):
        with self.assertRaises(RuntimeError), ledger.session(self.path) as store:
            store.claim("api", 1, "worker", "a1", None)
            raise RuntimeError("simulate abort between write and commit")
        with ledger.session(self.path) as store:
            self.assertEqual(store.latest(), {})
            self.assertEqual(len(store.history(0, 5)["events"]), 1)
            store.claim("api", 1, "worker", "a1", None)

    def test_reused_id_rolls_back_stop_inside_handoff(self):
        with ledger.session(self.path) as store:
            store.claim("api", 1, "worker", "a1", None)
        with self.assertRaises(ledger.Conflict), ledger.session(self.path) as store:
            store.handoff("a1", "human", "a1", None)
        with ledger.session(self.path, readonly=True) as store:
            self.assertEqual(store.current("a1")["state"], "assigned")
            self.assertEqual([e["action"] for e in store.history(1, 1)["events"]], ["claim"])

    def test_higher_revision_requires_reconciliation_and_preserves_history(self):
        with ledger.session(self.path) as store:
            store.claim("api", 1, "worker", "a1", None)
            with self.assertRaises(ledger.Conflict):
                store.apply(plan(2), 1)
            store.start("a1", "th", "turn")
            store.finish("a1", "interrupted", "th", "turn")
            self.assertEqual(store.show("c1", None)["recommendations"], [])
            with self.assertRaises(ledger.Conflict):
                store.apply(plan(2), 1)
            store.stop("a1")
            with self.assertRaises(ledger.Conflict):
                store.apply(plan(2), 8)
            store.apply(plan(2), 1)
        with ledger.session(self.path) as store:
            self.assertEqual(store.read_plan(1), plan(1))
            self.assertEqual(store.read_plan(), plan(2))
            with self.assertRaises(ledger.Conflict):
                store.finish("a1", "interrupted", "th", "turn")
            with self.assertRaises(ledger.Conflict):
                store.claim("api", 1, "worker", "a2", None)
            assignment = store.claim("api", 2, "worker", "a2", None)
            self.assertEqual(assignment["assignment"]["epoch"], 2)

    def test_no_replay_after_failure_or_cross_assignment_update(self):
        seq = self.seed()
        with ledger.session(self.path) as store:
            self.assertTrue(check(store)["duplicate"])
            self.assertEqual(store.show("c1", None)["cursor"], seq)
            with self.assertRaises(ledger.Conflict):
                check(store, after=seq, epoch=9)
            self.assertEqual(store.current("a1")["state"], "verified")
            fresh = check(store, ref="ci-2", after=seq)
            self.assertGreater(fresh["check_seq"], seq)
            latest = check(store, ref="ci-3", outcome="failed", after=fresh["check_seq"])
            self.assertEqual(latest["status"], "incomplete")
        with self.assertRaises(ledger.Conflict), ledger.session(self.path) as store:
            check(store, after=seq)
        with self.assertRaises(ledger.Conflict), ledger.session(self.path) as store:
            check(store, after=latest["check_seq"])
        with ledger.session(self.path, readonly=True) as store:
            self.assertEqual(store.current("a1")["state"], "review")
            refs = [e["details"]["references"]["test"]
                    for e in store.history(0, 20)["events"] if e["action"] == "check"]
            self.assertEqual(refs, ["ci-1", "ci-2", "ci-3"])

    def test_parent_failure_blocks_existing_child_handoff_and_acceptance(self):
        seq = self.seed()
        with ledger.session(self.path) as store:
            with self.assertRaises(ledger.Conflict):
                store.claim("release", 1, "worker", "b1", None)
            store.claim("release", 1, "worker", "b1", "c1")
            store.start("b1")
            store.finish("b1", "completed")
            check(store, ref="ci-2", outcome="failed", after=seq)
            with self.assertRaises(ledger.Conflict):
                store.handoff("b1", "worker2", "b2", "c1")
            with self.assertRaises(ledger.Conflict):
                check(store, "b1")
            self.assertFalse(store.show("c1", None)["goal_verified"])

    def test_downstream_acceptance_depends_on_current_evidence(self):
        seq = self.seed()
        with ledger.session(self.path) as store:
            store.claim("release", 1, "worker", "b1", "c1")
            store.start("b1")
            store.finish("b1", "completed")
            check(store, "b1")
            self.assertTrue(store.show("c1", None)["goal_verified"])
            check(store, ref="ci-3", outcome="failed", after=seq)
            self.assertFalse(store.show("c1", None)["goal_verified"])
            self.assertFalse(store.show("other", None)["goal_verified"])
