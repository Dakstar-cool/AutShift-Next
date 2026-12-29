# SPDX-License-Identifier: Apache-2.0
"""Replay compiler and test results without running external commands."""

import json
from pathlib import Path
import sys
import unittest
from unittest.mock import Mock, call, patch


SCRIPTS = Path(__file__).resolve().parents[1] / "skills/autshift/scripts"
with patch.object(sys, "path", [str(SCRIPTS), *sys.path]):
    import native_profiles


def events(*entries):
    rows = []
    for action, package, *test in entries:
        row = {"Action": action, "Package": package}
        if test:
            row["Test"] = test[0]
        if action == "output":
            row["Output"] = '{"Action":"pass","Test":"not an event"}\n'
        rows.append(json.dumps(row).encode())
    return b"\n".join(rows) + b"\n"


def target(passed, failed=0, ignored=0):
    total = passed + failed + ignored
    status = "FAILED" if failed else "ok"
    plural = "" if total == 1 else "s"
    return (
        f"running {total} test{plural}\r\n"
        f"test result: {status}. {passed} passed; {failed} failed; "
        f"{ignored} ignored; 0 measured; 0 filtered out; finished in 0.02s\r\n"
    ).encode()


class NativeProfiles(unittest.TestCase):
    def setUp(self):
        self.scratch = Path("temporary results")
        self.execute = Mock()
        self.junit = Mock(return_value=("passed", 1, 0))

    def check(self, kind, output=b"", code=0):
        self.execute.return_value = (code, output)
        return native_profiles.run(kind, self.scratch, self.execute, self.junit)

    def test_ctest_uses_scratch_for_build_and_report(self):
        self.assertEqual(self.check("ctest", b"x" * (256 * 1024)), ("passed", 1, 0))
        build = str(self.scratch / "build")
        report = self.scratch / "tests.xml"
        self.assertEqual(self.execute.call_args_list, [
            call("cmake", "-S", ".", "-B", build, "-DCMAKE_BUILD_TYPE=Debug",
                 "-DFETCHCONTENT_FULLY_DISCONNECTED=ON"),
            call("cmake", "--build", build, "--config", "Debug", "--parallel", "1"),
            call("ctest", "--test-dir", build, "-C", "Debug", "--parallel", "1",
                 "--output-junit", str(report)),
        ])
        self.junit.assert_called_once_with([report])

    def test_ctest_stops_after_configuration_or_build_failure(self):
        for successes in (0, 1):
            with self.subTest(successes=successes):
                self.execute.reset_mock()
                self.execute.side_effect = [(0, b"")] * successes + [(2, b"private diagnostic")]
                self.assertEqual(self.check("ctest"), ("build_failed", 0, 0))
                self.assertEqual(self.execute.call_count, successes + 1)
                self.junit.assert_not_called()

    def test_ctest_needs_both_report_and_exit_status(self):
        self.execute.side_effect = [(0, b""), (0, b""), (8, b"failed")]
        self.assertEqual(self.check("ctest"), ("test_failed", 1, 0))
        self.execute.side_effect = None
        for result in (("no_tests", 0, 0), ("all_skipped", 1, 1), ("runner_error", 0, 0)):
            self.junit.return_value = result
            self.assertEqual(self.check("ctest"), result)

    def test_go_interleaved_packages_and_skip(self):
        data = events(("start", "a"), ("start", "b"), ("run", "a", "TestOwner"),
                      ("pause", "a", "TestOwner"), ("run", "b", "TestOwner"),
                      ("skip", "b", "TestOwner"), ("pass", "b"), ("cont", "a", "TestOwner"),
                      ("pass", "a", "TestOwner"), ("pass", "a"))
        self.assertEqual(self.check("go", data), ("passed", 2, 1))
        self.execute.assert_called_once_with("go", "test", "-mod=readonly", "-json", "-count=1", "./...")
        self.junit.assert_not_called()

    def test_go_summary_and_output_are_not_tests(self):
        data = events(("start", "a"), ("output", "a"), ("pass", "a"), ("start", "b"), ("skip", "b"))
        self.assertEqual(self.check("go", data), ("no_tests", 0, 0))
        data = events(("start", "a"), ("run", "a", "TestA"), ("skip", "a", "TestA"), ("pass", "a"))
        self.assertEqual(self.check("go", data), ("all_skipped", 1, 1))

    def test_go_passing_parent_does_not_mask_skipped_subtests(self):
        data = events(("start", "a"), ("run", "a", "TestA"), ("run", "a", "TestA/case"),
                      ("skip", "a", "TestA/case"), ("pass", "a", "TestA"), ("pass", "a"))
        self.assertEqual(self.check("go", data), ("all_skipped", 1, 1))

    def test_go_parent_failure_overrides_passing_subtest(self):
        data = events(("start", "a"), ("run", "a", "TestA"), ("run", "a", "TestA/case"),
                      ("pass", "a", "TestA/case"), ("fail", "a", "TestA"), ("pass", "a"))
        self.assertEqual(self.check("go", data), ("test_failed", 1, 0))

    def test_go_nested_subtests_are_scoped_by_package_and_path_component(self):
        data = events(("start", "a"), ("start", "b"), ("run", "b", "TestA"),
                      ("run", "a", "TestA"), ("run", "a", "TestA/group"),
                      ("run", "a", "TestA/group/slow"), ("skip", "a", "TestA/group/slow"),
                      ("run", "a", "TestA/group/fast"), ("pass", "a", "TestA/group/fast"),
                      ("pass", "a", "TestA/group"), ("pass", "a", "TestA"),
                      ("run", "b", "TestAnother"), ("run", "b", "TestAnother/case"),
                      ("skip", "b", "TestAnother/case"), ("pass", "b", "TestAnother"),
                      ("pass", "b", "TestA"), ("pass", "a"), ("pass", "b"))
        self.assertEqual(self.check("go", data), ("passed", 4, 2))

    def test_go_failures_and_build_errors(self):
        data = events(("start", "a"), ("run", "a", "TestA"), ("fail", "a", "TestA"), ("fail", "a"))
        self.assertEqual(self.check("go", data, 1), ("test_failed", 1, 0))
        self.assertEqual(self.check("go", data), ("test_failed", 1, 0))
        data = b'{"Action":"build-fail","ImportPath":"a"}\n'
        self.assertEqual(self.check("go", data, 1), ("build_failed", 0, 0))
        self.assertEqual(self.check("go", b"# private compiler details", 2), ("build_failed", 0, 0))

    def test_go_missing_termination_and_invalid_events_fail_closed(self):
        for data in (b"", b"\xff", b"[]", events(("start", "a"), ("pass", "a", "TestA")),
                     events(("start", "a"), ("run", "a", "TestA"), ("pass", "a")),
                     events(("start", "a"), ("run", "a", "TestA"), ("pass", "a", "TestA"))):
            with self.subTest(data=data):
                self.assertEqual(self.check("go", data), ("runner_error", 0, 0))

    def test_cargo_aggregates_targets_and_ignored_tests(self):
        data = b"Finished test profile\n" + target(1) + target(2, ignored=1) + target(0)
        self.assertEqual(self.check("cargo", data), ("passed", 4, 1))
        self.execute.assert_called_once_with("cargo", "test", "--frozen", "--target-dir",
                                             str(self.scratch / "target"))
        self.junit.assert_not_called()
        self.assertEqual(self.check("cargo", target(0)), ("no_tests", 0, 0))
        self.assertEqual(self.check("cargo", target(0, ignored=1)), ("all_skipped", 1, 1))

    def test_cargo_rejects_build_and_harness_failures(self):
        self.assertEqual(self.check("cargo", b"could not compile", 101), ("build_failed", 0, 0))
        self.assertEqual(self.check("cargo", target(1), 101), ("test_failed", 1, 0))
        self.assertEqual(self.check("cargo", target(1, failed=1)), ("test_failed", 2, 0))
        for data in (b"", b"test okay", target(1) + b"running 3 tests\n",
                     target(1).replace(b"1 passed", b"3 passed"), target(1).split(b"\n", 1)[1]):
            with self.subTest(data=data):
                self.assertEqual(self.check("cargo", data), ("runner_error", 0, 0))

    def test_log_parsers_reject_possible_truncation_even_with_passing_tail(self):
        valid = {
            "go": events(("start", "a"), ("run", "a", "TestA"),
                         ("pass", "a", "TestA"), ("pass", "a")),
            "cargo": b"Finished test profile\n" + target(1),
        }
        limit = 256 * 1024
        for kind, data in valid.items():
            # Leading spaces remain valid JSON whitespace or Cargo log text.
            self.assertEqual(self.check(kind, data.rjust(limit - 1)), ("passed", 1, 0))
            for size in (limit, limit + 1):
                with self.subTest(kind=kind, size=size):
                    self.assertEqual(self.check(kind, data.rjust(size)), ("runner_error", 0, 0))

    def test_unknown_profile_cannot_supply_a_command(self):
        with self.assertRaises(ValueError):
            self.check("cargo build")
        self.execute.assert_not_called()
