# SPDX-License-Identifier: Apache-2.0
"""Replay deterministic operation timelines in isolated SQLite ledgers."""

from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path
import tempfile
from types import SimpleNamespace
import sys
import unittest
from unittest.mock import patch


SCRIPTS = Path(__file__).resolve().parents[1] / "skills/autshift/scripts"
with patch.object(sys, "path", [str(SCRIPTS), *sys.path]):
    import dispatch_queue as queue
    import edit_jobs
    import forecast
    import ledger
    import operations


def stamp(seconds):
    return (datetime(2025, 1, 1, tzinfo=timezone.utc) + timedelta(seconds=seconds)).isoformat()


class ForecastTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.path = self.root / "private.db"
        self.args = SimpleNamespace(cpu_percent=50, memory_mib=2048, jobs=2,
                                    check_jobs=1, allow_edits=True)
        self.enterContext(patch.object(os, "sched_getaffinity", create=True, return_value=set(range(8))))

    def initialize(self, path=None):
        with ledger.session(path or self.path, initialize=True) as db:
            tasks = [dict(id=f"task{i}", priority=2, resources={}, required=["review"], depends_on=[])
                     for i in range(50)]
            db.apply(dict(v=1, plan=1, goal="task0", tasks=tasks))
            queue.setup(db, self.root)
            edit_jobs.enable(db)
            queue.reserve(db, "token", adaptive=True)
            queue.begin(db, "token")

    def submit(self, db, index, model=None, tests=None, task=None, phase="development"):
        key = f"op{index}"
        task = task or f"task{index}"
        if tests:
            args = SimpleNamespace(db=self.path, task=task, attempt=key, plan=1,
                                   model=model, allow_file=["private-file.py"], test=tests, phase=phase)
            edit_jobs.submit(db, args, "private-prompt", "a" * 40)
        else:
            queue.submit(db, task, 1, key, None, "private-prompt", model=model)
        return key

    def start(self, db, key, when):
        readings = dict(time_utc=operations.stamp(), logical_cpus=8,
                        cpu_busy_percent_samples=[0, 0, 0],
                        memory_mib={"total": 8192, "available": 4096})
        with patch.object(operations, "stamp", return_value=stamp(when)):
            work = queue.take(db, "token", 25, 1024, 2, True, adaptive=self.args, readings=readings)
        self.assertEqual(work["attempt"], key)
        schedule = queue.show(db, key)["schedule"]
        prediction = schedule["operations"][-1]["forecast"]
        self.assertEqual(schedule["decision"]["forecast"], prediction)
        self.assertEqual(schedule["decision"]["phase"], prediction["phase"])
        self.assertEqual(schedule["operations"][-1]["phase"], prediction["phase"])
        self.assertFalse(prediction["legacy_mixed"])
        self.assertIsNone(prediction["actual_seconds"])
        if not work.get("checks_only"):
            queue.opened(db, key, "thread-" + key, {}, work["model"] or "default")
            queue.bind(db, key, "thread-" + key, "turn-" + key)
        return prediction

    def finish(self, db, key, when, state="completed"):
        with patch.object(operations, "stamp", return_value=stamp(when)):
            operations.finish(db, key, state, {"note": "private-output"})
        edit = db.edit(key)
        if edit and edit["stage"] == "editing":
            db.db.execute("UPDATE edits SET stage='waiting',snapshot=? WHERE attempt=?", ("b" * 40, key))
            db.db.execute("UPDATE dispatch_jobs SET answer='private-answer' WHERE attempt=?", (key,))
        else:
            if edit:
                db.db.execute("UPDATE edits SET stage=? WHERE attempt=?", (state, key))
            queue.finish(db, key, "thread-" + key, "turn-" + key, "completed", "private-answer")
        return queue.show(db, key)["schedule"]

    def seed(self, db, index, start, end, *, state="completed", model="chosen", tests=None, kind="review"):
        key = self.submit(db, index, model, tests)
        db.db.execute("UPDATE dispatch_jobs SET state='completed' WHERE attempt=?", (key,))
        db.db.execute("""INSERT INTO dispatch_operations
            (attempt,kind,state,started,ended,cpu_percent,memory_mib,limit_mode,reserve_mib,details)
            VALUES(?,?,?,?,?,25,1024,'portable',1024,'{"diagnostic":"private-output"}')""",
            (key, kind, state, start, end))
        return key

    def test_cold_start_parallel_predictions_are_frozen_before_dispatch(self):
        self.initialize()
        with ledger.session(self.path) as db:
            one = self.submit(db, 0)
            cold = self.start(db, one, 0)
            self.assertIsNone(cold["phase"])
            self.assertEqual((cold["estimate_seconds"], cold["samples"], cold["basis"]),
                             (None, 0, "cold_start"))
            self.assertIsNone(cold["low_seconds"])
            self.assertIsNone(cold["high_seconds"])
            measured = self.finish(db, one, 10)["decision"]["forecast"]
            self.assertEqual(measured["actual_seconds"], 10)
            self.assertIsNone(measured["absolute_error_seconds"])
            two = self.submit(db, 1)
            three = self.submit(db, 2)
            prior = self.start(db, two, 12)
            self.assertEqual((prior["estimate_seconds"], prior["samples"], prior["basis"]),
                             (10, 1, "kind"))
            self.assertEqual(self.start(db, three, 13), prior)
            self.finish(db, three, 19)
            result = self.finish(db, two, 42)
            expected = prior | {"actual_seconds": 30, "absolute_error_seconds": 20}
            self.assertEqual(result["operations"][-1]["forecast"], expected)
            self.assertEqual(result["decision"]["forecast"], expected)
            events = db.history(0, 100)["events"]
            evidence = [e for e in events if e["attempt"] == two and e["action"] == "operation_start"]
            self.assertEqual(evidence[0]["details"]["decision"]["forecast"], prior)
            operations.finish(db, two, "cancelled")
            self.assertEqual(queue.show(db, two)["schedule"]["operations"][-1]["forecast"], expected)
        with ledger.session(self.path, readonly=True) as db:
            result = forecast.report(db)
            self.assertEqual(db.db.total_changes, 0)
        self.assertEqual((result["recorded"], result["estimated"], result["scored"]), (3, 2, 2))
        self.assertAlmostEqual(result["coverage"], 2 / 3, places=6)
        self.assertEqual((result["mae_seconds"], result["median_absolute_error_seconds"]), (12, 12))
        group, = result["groups"]
        self.assertEqual((group["kind"], group["model"], group["successful"]), ("review", "default", 3))
        next_time = group["next"]
        self.assertEqual((next_time["estimate_seconds"], next_time["low_seconds"], next_time["high_seconds"]),
                         (10, 8, 20))
        self.assertNotIn("private-", json.dumps(result))

    def test_new_attempt_is_development_unless_marked_as_repair(self):
        self.initialize()
        with ledger.session(self.path) as db:
            specs = ["pytest:tests/private-test.py"]
            initial = self.submit(db, 0, "model", specs)
            self.assertEqual(self.start(db, initial, 0)["phase"], "development")
            self.finish(db, initial, 7)
            pending, = forecast.report(db)["queued"]
            self.assertEqual((pending["kind"], pending["profiles"]), ("test", ["pytest"]))
            self.assertIsNone(pending["phase"])
            self.assertIsNone(self.start(db, initial, 8)["estimate_seconds"])
            self.finish(db, initial, 14, "failed")
            db.stop(initial)
            second = self.submit(db, 1, "model", specs, task="task0")
            queued, = forecast.report(db)["queued"]
            self.assertEqual(queued["forecast"]["estimate_seconds"], 7)
            before = self.start(db, second, 20)
            self.assertEqual((before["basis"], before["samples"], before["estimate_seconds"]),
                             ("kind_phase_model", 1, 7))
            self.finish(db, second, 28)
            self.assertIsNone(self.start(db, second, 30)["estimate_seconds"])
            self.finish(db, second, 32, "passed")
            report = forecast.report(db)
            self.assertNotIn("private-", json.dumps(report))
            checks = next(g for g in report["groups"] if g["kind"] == "test")
            self.assertEqual((checks["next"]["samples"], checks["next"]["estimate_seconds"]), (1, 2))
            self.assertIsNone(checks["next"]["phase"])

    def test_manual_repairs_do_not_borrow_development_or_other_model_samples(self):
        self.initialize()
        specs = ["tests/test_value.py"]
        with ledger.session(self.path) as db:
            self.seed(db, 0, stamp(0), stamp(30), kind="edit", tests=specs)
            manual = self.submit(db, 1, "chosen", specs, phase="repair")
            self.assertEqual(forecast.phase_for(db, manual), "repair")
            queued, = forecast.report(db)["queued"]
            self.assertEqual((queued["kind"], queued["phase"]), ("edit", "repair"))
            self.assertIsNone(queued["forecast"]["estimate_seconds"])
            self.assertEqual(self.start(db, manual, 40), queued["forecast"])
            self.finish(db, manual, 43)
            self.assertIsNone(self.start(db, manual, 45)["phase"])
            self.finish(db, manual, 50, "passed")
            keys = {
                "dev": forecast.signature("edit", None),
                "repair": forecast.signature("edit", None, phase="repair"),
                "other": forecast.signature("edit", "other", phase="repair"),
                "review": forecast.signature("review", "chosen", phase="repair"),
            }
            rows = forecast.predict(db, keys, stamp(55))
            self.assertEqual({name: row["estimate_seconds"] for name, row in rows.items()},
                             dict(dev=30, repair=3, other=None, review=None))
            self.assertEqual(rows["repair"]["basis"], "kind_phase")
            second = self.submit(db, 2, "chosen", specs, phase="repair")
            before = self.start(db, second, 55)
            self.assertEqual((before["basis"], before["samples"], before["estimate_seconds"]),
                             ("kind_phase_model", 1, 3))
            self.finish(db, second, 59)
            self.assertEqual(self.start(db, second, 60)["estimate_seconds"], 5)
            self.finish(db, second, 66, "passed")
            result = forecast.report(db)
            groups = {g["phase"]: g for g in result["groups"]}
            self.assertEqual(groups["development"]["next"]["estimate_seconds"], 30)
            self.assertEqual(groups["repair"]["next"]["estimate_seconds"], 3.5)
            self.assertEqual((groups["repair"]["scored"], groups["repair"]["mae_seconds"]), (1, 1))
            self.assertEqual(groups[None]["kind"], "test")
            self.assertEqual(result["legacy_mixed"]["recorded"], 0)

    def test_readonly_bb43d05_split_preserves_original_pooled_errors_after_upgrade(self):
        with patch.object(forecast, "setup"):
            self.initialize()
        specs = ["tests/test_value.py"]
        with ledger.session(self.path) as db:
            db.db.execute("""CREATE TABLE dispatch_forecasts (
                operation INTEGER PRIMARY KEY REFERENCES dispatch_operations(id),
                estimate_seconds REAL, samples INTEGER NOT NULL, basis TEXT NOT NULL,
                low_seconds REAL, high_seconds REAL, actual_seconds REAL, absolute_error_seconds REAL)""")
            dev = self.seed(db, 0, stamp(0), stamp(10), kind="edit", tests=specs)
            fix = self.seed(db, 1, stamp(10), stamp(12), kind="edit", tests=specs)
            pending = self.submit(db, 2, "chosen", specs)
            db.db.execute("DROP TABLE edit_phases")
            db.db.executemany("""INSERT INTO edit_repairs(attempt,root,parent,generation,maximum)
                VALUES(?,?,?,?,2)""", [(dev, dev, None, 0), (fix, dev, dev, 1), (pending, dev, fix, 2)])
            for key, estimate, actual in ((dev, 20, 10), (fix, 10, 2)):
                prior = dict(estimate_seconds=estimate, samples=1, basis="kind_model",
                             low_seconds=None, high_seconds=None, actual_seconds=actual,
                             absolute_error_seconds=abs(actual - estimate))
                db.db.execute("""INSERT INTO dispatch_forecasts SELECT id,?,1,'kind_model',NULL,NULL,?,?
                    FROM dispatch_operations WHERE attempt=?""", (estimate, actual, abs(actual - estimate), key))
                db.db.execute("INSERT INTO dispatch_policy(attempt,decision) VALUES(?,?)",
                              (key, json.dumps(dict(kind="edit", decision="start", forecast=prior))))
                db.db.execute("UPDATE edits SET stage='failed',snapshot=? WHERE attempt=?", ("c" * 40, key))
                db.db.execute("UPDATE dispatch_jobs SET limits=? WHERE attempt=?",
                              (json.dumps({"limit_mode": "portable"}), key))
        with ledger.session(self.path, readonly=True) as db:
            self.assertEqual(forecast.phase_for(db, dev), "development")
            self.assertEqual(forecast.phase_for(db, fix), "repair")
            report = forecast.report(db)
            self.assertEqual((report["operations"], report["recorded"], report["scored"]), (2, 0, 0))
            self.assertIsNone(report["mae_seconds"])
            self.assertEqual((report["legacy_mixed"]["scored"], report["legacy_mixed"]["mae_seconds"]),
                             (2, 9))
            groups = {g["phase"]: g for g in report["groups"]}
            self.assertEqual(groups["development"]["next"]["estimate_seconds"], 10)
            self.assertEqual(groups["repair"]["next"]["estimate_seconds"], 2)
            self.assertEqual(groups["repair"]["legacy_mixed"]["mae_seconds"], 8)
            queued, = report["queued"]
            self.assertEqual((queued["phase"], queued["forecast"]["estimate_seconds"]), ("repair", 2))
            old = operations.describe(db, fix)
            self.assertEqual(old["decision"]["forecast"], old["operations"][0]["forecast"])
            self.assertTrue(old["decision"]["forecast"]["legacy_mixed"])
            self.assertEqual(old["operations"][0]["forecast"]["estimate_seconds"], 10)
            self.assertIsNone(forecast.annotate_decision(None, "repair"))
            self.assertEqual(forecast.annotate_decision(dict(old["decision"]), "repair"), old["decision"])
            self.assertIsNone(forecast.annotate_decision({"kind": "test"}, "repair")["phase"])
            self.assertEqual(db.db.total_changes, 0)
        with ledger.session(self.path) as db:
            operations.setup(db)
            operations.setup(db)
            self.assertEqual(forecast.report(db), report)
            self.assertEqual(operations.describe(db, fix), old)
            self.assertEqual(self.start(db, pending, 20), queued["forecast"])
            self.finish(db, pending, 24)
            upgraded = forecast.report(db)
            self.assertEqual((upgraded["scored"], upgraded["mae_seconds"]), (1, 2))
            self.assertEqual(upgraded["legacy_mixed"], report["legacy_mixed"])
            self.assertEqual(db.db.execute("PRAGMA user_version").fetchone()[0], 3)

    def test_phase_resolution_is_batched_and_generation_overrides_default(self):
        self.initialize()
        specs = ["tests/test_value.py"]
        with ledger.session(self.path) as db:
            for i in range(20):
                root = self.seed(db, i, stamp(0), stamp(11), tests=specs, kind="edit")
                child = self.submit(db, i + 20, "chosen", specs)
                db.db.executemany("""INSERT INTO edit_repairs(attempt,root,parent,generation,maximum)
                    VALUES(?,?,?,?,1)""", [(root, root, None, 0), (child, root, root, 1)])
            sql = []
            db.db.set_trace_callback(sql.append)
            try:
                with patch.object(forecast, "phase_for", side_effect=AssertionError("per-row lookup")):
                    report = forecast.report(db)
                    self.assertIsNone(operations.next_operation(db, self.args, None))
            finally:
                db.db.set_trace_callback(None)
            self.assertEqual(len(report["queued"]), 20)
            self.assertTrue(all(q["phase"] == "repair" and q["forecast"]["samples"] == 0
                                for q in report["queued"]))
            self.assertEqual(sum("FROM dispatch_operations o JOIN dispatch_jobs j" in q for q in sql), 2)
            self.assertNotIn("private-", json.dumps(report))

    def test_legacy_observations_are_available_before_upgrade_without_invented_scores(self):
        with patch.object(forecast, "setup"):
            self.initialize()
        with ledger.session(self.path) as db:
            old = self.seed(db, 0, stamp(0), stamp(11))
            key = self.submit(db, 1, "chosen")
        with ledger.session(self.path, readonly=True) as db:
            result = forecast.report(db)
            self.assertEqual(result["recorded"], 0)
            self.assertIsNone(result["coverage"])
            self.assertIsNone(result["mae_seconds"])
            self.assertEqual(result["groups"][0]["next"]["estimate_seconds"], 11)
            self.assertEqual(result["queued"][0]["forecast"]["estimate_seconds"], 11)
            self.assertEqual(db.db.total_changes, 0)
        with ledger.session(self.path) as db:
            operations.setup(db)
            operations.setup(db)
            self.assertEqual(db.db.execute("PRAGMA user_version").fetchone()[0], 3)
            legacy = operations.describe(db, old)["operations"][0]["forecast"]
            self.assertEqual((legacy["basis"], legacy["actual_seconds"]), ("unrecorded", 11))
            self.assertIsNone(legacy["estimate_seconds"])
            self.assertEqual(self.start(db, key, 20)["estimate_seconds"], 11)
            self.finish(db, key, 33)
            report = forecast.report(db)
            self.assertEqual((report["operations"], report["recorded"], report["scored"]), (2, 1, 1))
            self.assertEqual((report["coverage"], report["mae_seconds"]), (1, 2))

    def test_profile_multisets_and_explicit_models_stay_separate(self):
        self.initialize()
        with ledger.session(self.path) as db:
            self.seed(db, 0, stamp(0), stamp(8), kind="test", state="passed",
                      tests=["pytest:tests/a.py", "node:tests/b.js"])
            self.seed(db, 1, stamp(0), stamp(30), kind="test", state="passed", tests=["pytest:tests/a.py"])
            self.seed(db, 2, stamp(0), stamp(45), kind="build-test", state="passed", tests=["go"])
            self.seed(db, 3, stamp(0), stamp(123))
            signatures = {
                "pair": forecast.signature("test", None, '["node:tests/x.js","pytest:tests/y.py"]'),
                "double": forecast.signature("test", None, '["pytest:tests/x.py","pytest:tests/y.py"]'),
                "cargo": forecast.signature("build-test", None, '["cargo"]'),
                "go": forecast.signature("build-test", None, '["go"]'),
                "other": forecast.signature("review", "other"),
                "edit": forecast.signature("edit", "chosen"),
            }
            rows = forecast.predict(db, signatures, stamp(200))
            self.assertEqual({name: row["estimate_seconds"] for name, row in rows.items()},
                             dict(pair=8, double=None, cargo=None, go=45, other=None, edit=None))

    def test_scored_failure_does_not_train_next_build_test(self):
        self.initialize()
        with ledger.session(self.path) as db:
            self.seed(db, 0, stamp(0), stamp(3), kind="build-test", state="passed", tests=["go"])
            key = self.submit(db, 1, "other", tests=["go"])
            self.start(db, key, 5)
            self.finish(db, key, 10)
            queued, = forecast.report(db)["queued"]
            self.assertEqual((queued["kind"], queued["profiles"]), ("build-test", ["go"]))
            prediction = self.start(db, key, 11)
            self.assertEqual(queued["forecast"], prediction)
            self.assertEqual((prediction["basis"], prediction["estimate_seconds"]), ("kind_profiles", 3))
            self.finish(db, key, 20, "failed")
            group = next(g for g in forecast.report(db)["groups"] if g["kind"] == "build-test")
            self.assertEqual((group["scored"], group["mae_seconds"]), (1, 6))
            self.assertEqual((group["next"]["samples"], group["next"]["estimate_seconds"]), (1, 3))

    def test_excludes_future_invalid_and_unsuccessful_records(self):
        self.initialize()
        with ledger.session(self.path) as db:
            self.seed(db, 0, stamp(1), stamp(4))
            self.seed(db, 1, stamp(10), stamp(60))
            self.seed(db, 2, stamp(10), stamp(32), state="uncertain")
            self.seed(db, 3, stamp(10), stamp(34), state="failed")
            self.seed(db, 4, stamp(10), stamp(35), state="cancelled")
            self.seed(db, 5, stamp(20), stamp(15))
            self.seed(db, 6, stamp(20), stamp(20))
            self.seed(db, 7, "broken", stamp(37))
            self.seed(db, 8, "2025-01-01T00:00:00", stamp(38))
            row = self.start(db, self.submit(db, 9, "chosen"), 50)
            self.assertEqual((row["samples"], row["estimate_seconds"]), (1, 3))
            measured = self.finish(db, "op9", 49)["operations"][0]["forecast"]
            self.assertIsNone(measured["actual_seconds"])
            self.assertIsNone(measured["absolute_error_seconds"])

    def test_window_limits_history_and_resists_an_outlier(self):
        self.initialize()
        with ledger.session(self.path) as db:
            for index in range(35):
                duration = 999 if index < 4 or index == 34 else index
                self.seed(db, index, stamp(index * 1000), stamp(index * 1000 + duration))
            row = self.start(db, self.submit(db, 35, "chosen"), 45000)
            self.assertEqual(row["samples"], 31)
            self.assertEqual((row["estimate_seconds"], row["low_seconds"], row["high_seconds"]),
                             (19, 11.5, 26.5))

    def test_empty_ledger_and_second_project_have_no_shared_history(self):
        self.initialize()
        with ledger.session(self.path) as db:
            self.seed(db, 0, stamp(1), stamp(10))
            self.assertEqual(forecast.report(db)["groups"][0]["next"]["samples"], 1)
        other = self.root / "separate.db"
        with ledger.session(other, initialize=True) as db:
            result = forecast.report(db)
            self.assertEqual((result["operations"], result["groups"], result["queued"]), (0, [], []))
            self.assertIsNone(result["coverage"])
            self.assertIsNone(result["mae_seconds"])
            self.assertIsNone(forecast.predict(db, {"op": forecast.signature("review", "chosen")},
                                                stamp(20))["op"]["estimate_seconds"])
