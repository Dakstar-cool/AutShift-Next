# SPDX-License-Identifier: Apache-2.0
"""Closed specifications, fail-closed reports and cross-profile deadlines."""

import importlib.util
import json
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch


SCRIPTS = Path(__file__).resolve().parents[1] / "skills/autshift/scripts"
with patch.object(sys, "path", [str(SCRIPTS), *sys.path]):
    import build_profiles as profiles
    import test_runner


SINGLE = "<testsuite tests='1'><testcase name='ok'/></testsuite>"
GRADLE = "gradle:apps:mobile:testDebugUnitTest#org.example.OrderTest"


class ProfileTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory(prefix="checks with spaces ")
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()

    def save(self, name, body=""):
        path = self.root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(body, encoding="utf-8")
        return path

    def check(self, *specs, timeout=30):
        return test_runner.run(self.root, list(specs), 50, 1024, timeout)

    def test_strict_selection_and_duplicate_aliases(self):
        valid = ["unittest:tests/-old/test_go.py", "pytest:pkg/test_api.py", "node:src/test.cjs",
                 "go", "cargo", "ctest", GRADLE, "gradle:test"]
        self.assertEqual(test_runner.validate_tests(valid), valid)
        for bad in ["python", "node:../test.js", "node:--eval.js", "pytest:-q", "pytest:file.py::func",
                    "pytest:pkg/Nul.py", "pytest:C:/temp/test.py", "node:./tests/test.js",
                    "node:tests/bad.mjs;id", "go:./...", "ctest:", "cargo --release", "gradle:clean",
                    "gradle:test#*", "gradle:apps:test --scan", "gradle:../test", "gradle:aux:test",
                    "unittest:pkg/test_foo.py", "pytest:" + "a" * 512 + ".py"]:
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                test_runner.validate_tests([bad])
        with self.assertRaises(ValueError):
            test_runner.validate_tests(["tests/test_a.py", "unittest:tests/test_A.py"])

    def test_validates_whole_batch_before_starting_any_process(self):
        self.save("tests/queue.mjs")
        self.save("Cargo.toml")
        with patch.object(profiles.process_host, "limited_process") as start:
            self.assertEqual(self.check("node:tests/queue.mjs", "cargo")["reason"], "missing")
            start.assert_not_called()

    def test_unavailable_executable_and_timeout_do_not_pass(self):
        self.save("tests/test.mjs")
        with patch.object(shutil, "which", return_value=None):
            self.assertEqual(self.check("node:tests/test.mjs")["reason"], "tool_missing")
        self.save("tests/test.py")
        with patch.object(profiles, "_tool", return_value=sys.executable), \
                patch.object(profiles.process_host, "limited_process",
                             side_effect=subprocess.TimeoutExpired("private", 1)) as start:
            result = self.check("node:tests/test.mjs", "pytest:tests/test.py")
            self.assertEqual(result["reason"], "timeout")
            self.assertNotIn("private", json.dumps(result))
            self.assertEqual(start.call_count, 1)

    def test_malformed_stale_failed_and_skipped_reports(self):
        for body, reason in [
            ("<testsuite/>", "no_tests"),
            ("<testsuite tests='99' />", "no_tests"),
            ("<testsuite><testcase><skipped/></testcase></testsuite>", "all_skipped"),
            ("<testsuite><testcase status='notrun'/></testsuite>", "all_skipped"),
            ("<testsuite errors='1'><testcase/></testsuite>", "test_failed"),
            ("<testsuite><testcase><failure/></testcase></testsuite>", "test_failed"),
            ("<other><testcase/></other>", "runner_error"),
            ("<!DOCTYPE x>" + SINGLE, "runner_error"),
            ("<testsuite>", "runner_error"),
        ]:
            with self.subTest(body=body):
                self.assertEqual(profiles.junit([self.save("test.xml", body)])[0], reason)
        with patch.object(profiles, "_REPORT_BYTES", len(SINGLE) + 1):
            self.assertEqual(profiles.junit([self.save("a.xml", SINGLE),
                                             self.save("b.xml", SINGLE)])[0], "runner_error")

    def test_gradle_uses_task_filter_and_only_fresh_results(self):
        profile = profiles.parse(GRADLE)
        stale = self.save("apps/mobile/build/test-results/testDebugUnitTest/TEST-old.xml", SINGLE)
        def execute(tool, *args):
            self.assertEqual(tool, "java")
            self.assertIn("--no-daemon", args)
            self.assertIn("--offline", args)
            self.assertEqual(args[-4:], (":apps:mobile:testDebugUnitTest", "--rerun",
                                         "--tests", "org.example.OrderTest"))
            (stale.parent / "TEST-new.xml").write_text(SINGLE, encoding="utf-8")
            return 0, b"private"
        self.assertEqual(profiles._gradle(self.root, profile, lambda *a: (0, b"ok"))[0], "no_tests")
        self.assertEqual(profiles._gradle(self.root, profile, execute), ("passed", 1, 0))
        self.assertEqual(profiles._gradle(self.root, profile, lambda *a: (1, b"private"))[0], "test_failed")

    @unittest.skipUnless(shutil.which("node"), "requires Node")
    def test_node_empty_suite_and_nested_skips_do_not_pass(self):
        for source in ["// empty", "require('node:test').todo('later')",
                       "const {describe,it}=require('node:test');describe('s',()=>it.skip('later',()=>{}))"]:
            self.save("nested/check.cjs", source)
            with self.subTest(source=source):
                result = self.check("node:nested/check.cjs")
                self.assertIn(result["reason"], ("no_tests", "all_skipped"), result)
                self.assertFalse(result["passed"])

    @unittest.skipUnless(shutil.which("node"), "requires Node")
    def test_real_node_timeout_stops_before_next_profile(self):
        self.save("delay.cjs", "setTimeout(()=>{},30000)")
        self.save("tests/test_later.py", "open('later','w').close()")
        result = self.check("node:delay.cjs", "tests/test_later.py", timeout=1)
        self.assertEqual(result["reason"], "timeout")
        self.assertFalse((self.root / "later").exists())

    @unittest.skipUnless(importlib.util.find_spec("pytest"), "requires pytest")
    def test_pytest_mixed_with_unittest_and_no_false_success(self):
        self.save("tests/test_gate.py", "import unittest\nclass Gate(unittest.TestCase):\n"
                  "    def test_ready(self): self.assertTrue(True)\n")
        self.save("local_contract.py", "current = 42")
        for code, reason in [("import local_contract\ndef test_one(): assert local_contract.current == 42", "passed"),
                             ("", "no_tests"),
                             ("def test_one(): assert False, 'private'", "test_failed"),
                             ("import pytest\ndef test_one(): pytest.skip('private')", "all_skipped")]:
            self.save("pkg/test_one.py", code)
            with self.subTest(reason=reason):
                result = self.check("tests/test_gate.py", "pytest:pkg/test_one.py")
                self.assertEqual(result["reason"], reason)
                self.assertEqual(result["passed"], reason == "passed")
                self.assertNotIn("private", str(result))
                if result["passed"]:
                    self.assertEqual(result["count"], 2)
