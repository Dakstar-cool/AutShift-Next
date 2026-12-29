# SPDX-License-Identifier: Apache-2.0
"""Verify overlapping local checks, including per-process limits and failure boundaries."""

from contextlib import contextmanager
from pathlib import Path
import subprocess
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch


SCRIPTS = Path(__file__).resolve().parents[1] / "skills/autshift/scripts"
with patch.object(sys, "path", [str(SCRIPTS), *sys.path]):
    import test_runner as runner


TESTS = [f"tests/test_file_{i}.py" for i in range(5)]
PASS = ("passed", 1, 0)
FAIL = ("test_failed", 1, 0)


class ParallelChecks(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        (self.root / "tests").mkdir()
        for path in TESTS:
            (self.root / path).touch()
        self.launched, self.closed, self.waited = [], [], []

    def simulate(self, results, *, on_launch=None):
        @contextmanager
        def launch(argv, cwd, cpu, memory, *, cgroup_root):
            self.assertEqual(cwd, self.root)
            self.assertEqual(argv[0:3], [sys.executable, "-I", "-B"])
            self.assertEqual(argv[-2], "--worker")
            name = argv[-1]
            self.launched.append((name, cpu, memory, cgroup_root))
            if on_launch:
                on_launch(name)
            try:
                yield SimpleNamespace(args=argv, stdin=Mock())
            finally:
                self.closed.append(name)

        def collect(proc, deadline):
            proc.stdin.close.assert_called_once_with()
            self.waited.append((proc.args[-1], deadline, len(self.launched)))
            entry = results[len(self.waited) - 1]
            if isinstance(entry, BaseException):
                raise entry
            return entry

        self.enterContext(patch.object(runner.process_host, "limited_process", launch))
        self.enterContext(patch.object(runner, "_collect", collect))

    def check(self, tests=TESTS, jobs=2):
        return runner.run(self.root, tests, 31, 513, 25, test_jobs=jobs,
                          cgroup_root=self.root / "delegated", identify_failure=True)

    def test_budget_and_profile_validation_precedes_launch(self):
        for jobs in (False, 0, 5, 1.0, "2", None):
            with self.subTest(jobs=jobs), self.assertRaises(ValueError):
                runner.validate_jobs(TESTS, jobs, 31, 513)
        for cpu, memory in ((1, 2), (2, 1), (False, 2), (12, 0), (101, 2)):
            with self.subTest(cpu=cpu, memory=memory), self.assertRaises(ValueError):
                runner.validate_jobs(TESTS, 2, cpu, memory)
        self.assertEqual(runner.validate_jobs(TESTS[:1], 4, 1, 1), 1)
        self.assertEqual(runner.validate_jobs(TESTS[:3], 4, 3, 3), 3)
        for tests in (["go"], [TESTS[0], "pytest:tests/test_b.py"], [TESTS[0], "unittest:" + TESTS[0]]):
            with self.subTest(tests=tests), self.assertRaises(ValueError):
                self.check(tests)

    def test_limits_follow_wave_size_and_deadline_never_resets(self):
        self.simulate([PASS, ("passed", 3, 1), PASS, PASS, PASS])
        receipt = self.check()
        self.assertEqual(receipt, dict(reason="passed", passed=True, skipped=1, count=7))
        self.assertEqual(self.launched, [
            (name, 15, 256, self.root / "delegated") for name in TESTS[:4]
        ] + [(TESTS[-1], 31, 513, self.root / "delegated")])
        self.assertEqual([size for _, _, size in self.waited], [2, 2, 4, 4, 5])
        self.assertEqual(len({deadline for _, deadline, _ in self.waited}), 1)
        self.assertCountEqual(self.closed, TESTS)

    def test_failure_reports_first_assertion_in_input_order_and_stops_future_waves(self):
        self.simulate([PASS, FAIL, FAIL, PASS])
        tests = TESTS.copy()
        tests[1] = "unittest:" + tests[1]
        self.assertEqual(self.check(tests, 4), dict(reason="test_failed", passed=False,
                                                   count=4, skipped=0, failed_check=tests[1]))
        self.assertCountEqual(self.closed, TESTS[:4])

    def test_incomplete_sibling_cannot_authorize_repair(self):
        self.simulate([FAIL, ("runner_error", 0, 0)])
        self.assertEqual(self.check(), dict(reason="test_failed", passed=False, count=1, skipped=0))
        self.assertCountEqual(self.closed, TESTS[:2])

    def test_timeout_reaps_all_workers_without_another_wave(self):
        self.simulate([subprocess.TimeoutExpired("private", 1)])
        self.assertEqual(self.check(), dict(reason="timeout", passed=False, count=0, skipped=0))
        self.assertCountEqual(self.closed, TESTS[:2])

    def test_preflight_validates_entire_batch(self):
        self.simulate([])
        (self.root / TESTS[-1]).unlink()
        self.assertEqual(self.check()["reason"], "missing")
        self.assertFalse(self.launched)

    def test_recheck_before_each_process_closes_previous_sibling(self):
        self.simulate([], on_launch=lambda _: (self.root / TESTS[1]).unlink())
        self.assertEqual(self.check()["reason"], "missing")
        self.assertEqual(self.closed, [TESTS[0]])

    def test_real_files_overlap_and_keep_distinct_isolated_interpreters(self):
        source = """import os, sys, time, unittest
from pathlib import Path

class TestOverlap(unittest.TestCase):
    def test_rendezvous(self):
        self.assertTrue(sys.flags.isolated and sys.dont_write_bytecode)
        Path("worker{index}").write_text(str(os.getpid()), encoding="ascii")
        end = time.monotonic() + 15
        while not Path("worker{other}").exists():
            self.assertLess(time.monotonic(), end)
            time.sleep(0.02)
"""
        for index, name in enumerate(TESTS[:2]):
            (self.root / name).write_text(source.format(index=index, other=1 - index), encoding="utf-8")
        receipt = runner.run(self.root, TESTS[:2], 60, 1024, 45, test_jobs=2)
        self.assertEqual(receipt, dict(reason="passed", passed=True, count=2, skipped=0))
        self.assertEqual(len({(self.root / f"worker{i}").read_text(encoding="ascii") for i in (0, 1)}), 2)
