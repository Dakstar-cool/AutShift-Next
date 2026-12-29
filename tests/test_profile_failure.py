# SPDX-License-Identifier: Apache-2.0
"""A nonzero process status is insufficient evidence for automatic repair."""

import importlib.util
from pathlib import Path
import shutil
import sys
import tempfile
import unittest
from unittest.mock import patch


SCRIPTS = Path(__file__).resolve().parents[1] / "skills/autshift/scripts"
with patch.object(sys, "path", [str(SCRIPTS), *sys.path]):
    import build_profiles as profiles
    import test_runner


SUITE = """<testsuites><testsuite tests="3" errors="0" failures="1" skipped="1">
  <testcase name="first"/>
  <testcase name="second"><skipped/></testcase>
  <testcase name="last"><failure message="private diagnostic"/></testcase>
</testsuite></testsuites>"""


class FailureTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.report = self.root / "result.xml"

    def test_pytest_failure_requires_consistent_exit_and_report(self):
        self.report.write_text(SUITE, encoding="utf-8")
        self.assertEqual(profiles._pytest_result(1, self.report), ("test_failed", 3, 1))
        for code in (0, 2, 3, 4, 5, 37, -1):
            with self.subTest(code=code):
                reason, ran, skipped = profiles._pytest_result(code, self.report)
                self.assertNotEqual(reason, "passed")
                self.assertEqual((ran, skipped), (0, 0))
        with patch.object(profiles, "_REPORT_BYTES", len(SUITE) - 1):
            self.assertEqual(profiles._pytest_result(1, self.report), ("test_error", 0, 0))

    def test_pytest_ambiguous_reports_never_trigger_repair(self):
        invalid = ("test_error", 0, 0)
        self.assertEqual(profiles._pytest_result(1, self.report), invalid)
        for body in (
            "", "<testsuite/>", SUITE[:-4], "<!DOCTYPE x>" + SUITE,
            SUITE.replace("failure message", "error message"),
            SUITE.replace("<skipped/>", "<error/>"),
            SUITE.replace('errors="0"', 'errors="1"'),
            SUITE.replace('failures="1"', 'failures="0"'),
            SUITE.replace('skipped="1"', 'skipped="2"'),
            SUITE.replace('tests="3"', 'tests="10"'),
            SUITE.replace("<failure ", "<skipped/><failure "),
            SUITE.replace("<failure ", "<failure/><failure "),
            SUITE.replace('name="last"', 'status="notrun"'),
            SUITE.replace("</testsuite>", "<failure/></testsuite>"),
            SUITE.replace("</testsuite>", "<skipped/></testsuite>"),
            SUITE.replace("</testsuite>", "<testsuite errors='1'/></testsuite>"),
            SUITE.replace("</testsuites>", "<testsuite/></testsuites>"),
            "<testsuite failures='1'><testcase/></testsuite>",
            "<testsuite><testcase/><failure/></testsuite>",
        ):
            with self.subTest(body=body):
                self.report.write_text(body, encoding="utf-8")
                self.assertEqual(profiles._pytest_result(1, self.report), invalid)

    def test_node_frame_requires_a_matching_assertion_count(self):
        self.assertEqual(profiles._node_result(1, b"3 1 1"), ("test_failed", 3, 1))
        for code, frame in ((1, b""), (1, b"3 2 0"), (1, b"2 2 1"), (1, b"1 0 2"),
                            (1, b"1 0 1\n"), (1, b"private diagnostic"), (0, b"1 0 1"),
                            (0, b"1 2 0"), (2, b"1 0 1"), (1, b"1 0")):
            with self.subTest(code=code, frame=frame):
                self.assertEqual(profiles._node_result(code, frame), ("runner_error", 0, 0))

    def test_completed_profile_cannot_authorize_repair_for_a_later_crash(self):
        names = ["pytest:first.py", "node:second.cjs"]
        for name in names:
            (self.root / name.split(":", 1)[1]).touch()
        with patch.object(profiles, "run", side_effect=[("passed", 1, 0), ("test_failed", 0, 0)]):
            result = test_runner.run(self.root, names, 50, 1024, 30, identify_failure=True)
        self.assertEqual(result["count"], 1)
        self.assertFalse(result["passed"])
        self.assertNotIn("failed_check", result)

    def check(self, spec, source, confirmed):
        path = self.root / spec.split(":", 1)[1]
        path.write_text(source, encoding="utf-8")
        result = test_runner.run(self.root, [spec], 50, 1024, 30, identify_failure=True)
        self.assertFalse(result["passed"], result)
        self.assertNotIn("private diagnostic", str(result))
        if confirmed:
            self.assertEqual(result["reason"], "test_failed", result)
            self.assertEqual(result.get("failed_check"), spec, result)
            self.assertEqual((result["count"], result["skipped"]), (3, 1))
        else:
            self.assertNotIn("failed_check", result)
            self.assertEqual((result["count"], result["skipped"]), (0, 0))

    @unittest.skipUnless(importlib.util.find_spec("pytest"), "requires pytest")
    def test_pytest_assertion_collection_and_fixture_errors(self):
        assertion = """import pytest
def test_ok(): pass
def test_skip(): pytest.skip()
def test_failed(): assert False, 'private diagnostic'
"""
        self.check("pytest:test_gate.py", assertion, True)
        self.check("pytest:test_gate.py", "raise RuntimeError('private diagnostic')", False)
        self.check("pytest:test_gate.py", assertion + "def test_fixture(missing_fixture): pass", False)

    @unittest.skipUnless(shutil.which("node"), "requires Node")
    def test_node_assertion_suite_crash_and_runtime_error(self):
        header = "const {test,describe}=require('node:test'),assert=require('node:assert/strict');"
        assertion = """test('ok',()=>{});
test.skip('later',()=>{});
test('wrong',()=>assert.equal(1,2,'private diagnostic'));
"""
        self.check("node:check.cjs", header + assertion, True)
        self.check("node:check.cjs", header + "describe('suite',()=>{" + assertion + "});", True)
        for body in ("console.log('1 0 1');process.exit(1);",
                     "test('oops',()=>{throw Error('private diagnostic')});",
                     assertion + "test('oops',()=>{throw Error('private diagnostic')});"):
            self.check("node:check.cjs", header + body, False)
