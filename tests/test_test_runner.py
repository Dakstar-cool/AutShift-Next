# SPDX-License-Identifier: Apache-2.0
"""Use disposable unittest files. No agent, network or repository mutation."""

import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch


SCRIPTS = Path(__file__).resolve().parents[1] / "skills/autshift/scripts"
with patch.object(sys, "path", [str(SCRIPTS), *sys.path]):
    import test_runner as runner


FIRST = "tests/test_first.py"
SECOND = "tests/sub_dir/test_second.py"
PASS = """
import unittest

class Cases(unittest.TestCase):
    def test_isolation(self):
        import sys
        self.assertTrue(sys.flags.isolated)
        self.assertTrue(sys.dont_write_bytecode)
"""


class SelectionTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory(prefix="local test worktree ")
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        (self.root / "tests/sub_dir").mkdir(parents=True)

    def save(self, body, name=FIRST):
        (self.root / name).write_text(body, encoding="utf-8")

    def check(self, *files, timeout=15):
        return runner.run(self.root, list(files or (FIRST,)), 60, 256, timeout)

    def test_allow_only_explicit_unique_relative_paths(self):
        valid = [FIRST, SECOND] + [f"tests/test_more_{i}.py" for i in range(14)]
        selected = runner.validate_tests(valid)
        self.assertEqual(selected, valid)
        self.assertIsNot(selected, valid)
        for invalid in [[], (FIRST,), FIRST, [None], [FIRST, FIRST],
                        [FIRST, "tests/test_FIRST.py"], valid + ["tests/test_extra.py"]]:
            with self.subTest(invalid=invalid), self.assertRaises(ValueError):
                runner.validate_tests(invalid)
        for name in ("tests/test_.py", "tests/test.py", "tests/test_*.py", "tests//test_a.py",
                     "tests/../test_a.py", "./tests/test_a.py", "tests/CON/test_a.py",
                     "tests/test_a.py:stream", "tests/test_a.py\n", "tests/test_a.py && other",
                     "tests/test_a.py extra", "/tests/test_a.py", r"tests\test_a.py",
                     "D:/tests/test_a.py", "--help", "test_a.py", "tests/test_?.py"):
            with self.subTest(name=name), self.assertRaises(ValueError):
                runner.validate_tests([name])

    def test_all_paths_are_checked_before_the_first_launch(self):
        self.save(PASS)
        with patch.object(runner.winjob, "limited_process") as start:
            self.assertEqual(self.check(FIRST, SECOND), {
                "passed": False, "reason": "missing", "count": 0, "skipped": 0,
            })
            with patch.object(Path, "is_symlink", return_value=True):
                self.assertEqual(self.check(FIRST)["reason"], "unsafe_path")
            start.assert_not_called()

    def test_external_hard_link_is_refused(self):
        # Some Windows containers forbid even an in-directory hard link.
        self.save(PASS, "external.py")
        try:
            os.link(self.root / "external.py", self.root / FIRST)
        except PermissionError:
            self.skipTest("hard links blocked by this environment")
        self.assertEqual(self.check()["reason"], "unsafe_path")

    def test_launch_errors_are_redacted_and_no_unbounded_fallback(self):
        self.save(PASS)
        with patch.object(runner.winjob, "limited_process", side_effect=OSError("private detail")):
            self.assertEqual(self.check(), {
                "passed": False, "count": 0, "skipped": 0, "reason": "runner_error",
            })

    def test_invalid_budget_is_rejected(self):
        self.save(PASS)
        for limits in [(0, 256, 1), (101, 256, 1), (1, False, 1), (1, 256, -1), (1, 256, 1.0)]:
            with self.subTest(limits=limits), self.assertRaises(ValueError):
                runner.run(self.root, [FIRST], *limits)

    @unittest.skipUnless(sys.platform == "win32", "requires Windows jobs")
    def test_selected_files_only_and_large_binary_output(self):
        self.save(PASS + """
    def test_noise(self):
        import os
        import local_module
        for fd in (1, 2):
            os.write(fd, b'private detail' * 200000)
        self.assertEqual(local_module.answer, 42)

    @unittest.skip("optional")
    def test_optional(self):
        pass
""")
        self.save("answer = 42", "local_module.py")
        self.save(PASS, SECOND)
        self.save("raise RuntimeError('not requested')", "tests/test_unselected.py")
        self.assertEqual(self.check(FIRST, SECOND), {
            "passed": True, "count": 4, "skipped": 1, "reason": "passed",
        })
        self.assertFalse(list(self.root.rglob("*.pyc")))

    @unittest.skipUnless(sys.platform == "win32", "requires Windows jobs")
    def test_empty_or_all_skipped_file_cannot_hide_behind_another_pass(self):
        self.save(PASS)
        for body, reason in [
            ("import unittest", "no_tests"),
            (PASS.replace("class Cases", "@unittest.skip('private detail')\nclass Cases"),
             "all_skipped"),
            ("import unittest\nraise unittest.SkipTest('private detail')", "all_skipped"),
            (PASS.replace("    def test_", "    @unittest.expectedFailure\n    def test_")
             + "        self.fail('expected')\n", "no_passes"),
        ]:
            self.save(body, SECOND)
            with self.subTest(reason=reason):
                result = self.check(FIRST, SECOND)
                self.assertFalse(result["passed"])
                self.assertEqual(result["reason"], reason)
                self.assertNotIn("private detail", json.dumps(result))

    @unittest.skipUnless(sys.platform == "win32", "requires Windows jobs")
    def test_failures_crashes_and_forged_stdout(self):
        for body, reason in [
            (PASS + "        self.fail('private detail')\n", "test_failed"),
            (PASS + "        raise ValueError('private detail')\n", "test_error"),
            ("raise SystemExit(0)", "test_error"),
            ("import os\nos._exit(37)", "runner_error"),
            ("import os\nos.write(1, b'OK 100 tests')\nos._exit(0)", "runner_error"),
        ]:
            self.save(body)
            with self.subTest(reason=reason):
                result = self.check()
                self.assertFalse(result["passed"])
                self.assertEqual(result["reason"], reason)
                self.assertNotIn("private detail", json.dumps(result))

    @unittest.skipUnless(sys.platform == "win32", "requires Windows jobs")
    def test_timeout_stops_before_next_file(self):
        self.save("import time\ntime.sleep(30)\n")
        self.save("from pathlib import Path\nPath('unexpected').touch()\n", SECOND)
        result = self.check(FIRST, SECOND, timeout=1)
        self.assertEqual(result["reason"], "timeout")
        self.assertFalse(result["passed"])
        self.assertFalse((self.root / "unexpected").exists())
