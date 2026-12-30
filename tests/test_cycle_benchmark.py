# SPDX-License-Identifier: Apache-2.0
"""Pair ordering and measurement integrity without a live worker or slow timing assertions."""

import importlib.util
import io
import json
from pathlib import Path
import subprocess
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch


SOURCE = Path(__file__).resolve().parents[1] / "benchmarks/edit_cycle.py"
SPEC = importlib.util.spec_from_file_location("cycle_benchmark", SOURCE)
bench = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(bench)


def result(seconds, calls):
    return dict(base="initial", tree="same", edit_checks={"passed": True},
                integration_checks={"passed": True}, python_tests=4, git_calls=calls,
                wall_seconds=seconds, python_supervisors=0)


class GitMeasurements(unittest.TestCase):
    def test_windows_rendered_and_posix_audit_events(self):
        argv = [str(Path("Program Files") / "Git" / "GIT.EXE"), "-C", "folder name", "status"]
        rendered = subprocess.list2cmdline(argv)
        self.assertTrue(bench.git_launch(None, rendered))
        self.assertTrue(bench.git_launch(None, "git status"))
        self.assertTrue(bench.git_launch(b"/bin/git", [b"git", b"status"]))
        self.assertFalse(bench.git_launch("other", rendered))
        self.assertFalse(bench.git_launch(None, 'python.exe "git status"'))
        self.assertEqual(bench.git_command(argv), "status")
        self.assertIsNone(bench.git_command(rendered))

    def test_counts_only_git_and_never_uses_paths_or_arguments_as_labels(self):
        stats = {"git_calls": 3}
        with patch("time.perf_counter", side_effect=[1, 2, 4, 6, 8, 11]), \
                patch.object(subprocess, "run") as original:
            with bench.measure_git(stats):
                command = ["git", "-C", "status", "-c", "private.setting=a b", "ls-tree", "private-ref"]
                self.assertIs(subprocess.run(command), original.return_value)
                subprocess.run(args=[b"git", b"--no-pager", b"ls-tree", b"HEAD"])
                subprocess.run(["python", "git", "config"])
                subprocess.run(["git.exe", "private-alias", "cat-file"])
            self.assertIs(subprocess.run, original)
            self.assertEqual(original.call_count, 4)
        self.assertEqual(stats, {"git_calls": 3, "git_seconds": 6,
                                 "git_seconds_by_command": {"ls-tree": 3, "other": 3},
                                 "git_by_command": {"ls-tree": 2, "other": 1}})

    def test_missing_launch_and_exceptions_restore_runner(self):
        original = subprocess.run
        with self.assertRaisesRegex(RuntimeError, "incomplete Git"), bench.measure_git({"git_calls": 1}):
            pass
        self.assertIs(subprocess.run, original)
        with self.assertRaisesRegex(ValueError, "failed"), bench.measure_git({"git_calls": 0}):
            raise ValueError("failed")
        self.assertIs(subprocess.run, original)

    def test_status_time_is_split_between_source_and_both_worktrees(self):
        stats = {"git_calls": 4}
        repo = Path("lab/source").absolute()
        with patch("time.perf_counter", side_effect=[1, 2, 4, 6, 8, 11, 12, 16]), \
                patch.object(subprocess, "run"), bench.measure_git(stats, repo):
            for path in (repo, repo.parent / "as-w-private", repo.parent / "as-i-private"):
                subprocess.run(["git", "-C", str(path), "-c", "core.fsmonitor=false", "status"])
            subprocess.run(["git", "-C", str(repo), "rev-parse", "HEAD"])
        self.assertEqual(stats["source_status_seconds"], 1)
        self.assertEqual(stats["linked_status_seconds"], 5)
        self.assertEqual(stats["git_seconds_by_command"], {"status": 6, "rev-parse": 4})
        self.assertNotIn("private", json.dumps(stats))

    def test_snapshot_git_time_includes_nested_calls_and_excludes_other_stages(self):
        stats = {"git_calls": 5}
        repo = Path("lab/source").absolute()
        git = SimpleNamespace(git_candidate=lambda root: subprocess.run(["git", "-C", root, "status"]))
        wt = SimpleNamespace(base=lambda root: git.git_candidate(root), _linked=None, _checkout=None)

        def snapshot():
            wt.base(repo)
            for name in ("private-file", "other-file"):
                subprocess.run(["git", "update-index", "--", name])

        wt.snapshot = snapshot
        with patch("time.perf_counter", side_effect=[1, 2, 3, 4, 5, 6, 8, 9, 12, 13, 14, 20]), \
                patch.object(subprocess, "run"), bench.measure_stages(stats, repo, wt, git) as active, \
                bench.measure_git(stats, repo, active):
            subprocess.run(["git", "update-index", "--", "private-file"])
            wt.snapshot()
            subprocess.run(["git", "-C", repo, "status"])
        self.assertEqual(stats["stage_seconds"], {"snapshot": 10})
        self.assertEqual(stats["snapshot_git_calls"], 3)
        self.assertEqual(stats["snapshot_git_seconds"], 6)
        self.assertEqual(stats["snapshot_git_seconds_by_command"], {"status": 1, "update-index": 5})
        self.assertEqual(stats["git_seconds"], 13)
        self.assertEqual(stats["git_seconds_by_command"], {"status": 7, "update-index": 6})
        self.assertNotIn("private", json.dumps(stats))

    def test_empty_snapshot_breakdown_does_not_count_other_git_commands(self):
        stats = {"git_calls": 1}
        with patch.object(subprocess, "run"), bench.measure_git(stats, in_snapshot=lambda: False):
            subprocess.run(["git", "write-tree"])
        self.assertEqual(stats["snapshot_git_calls"], 0)
        self.assertEqual(stats["snapshot_git_seconds"], 0.0)
        self.assertEqual(stats["snapshot_git_seconds_by_command"], {})

    def test_disjoint_stages_include_direct_and_in_process_source_reads(self):
        source = Path("source")
        git = SimpleNamespace(git_candidate=lambda root: root)
        wt = SimpleNamespace(base=lambda root: git.git_candidate(root),
                             snapshot=lambda root: wt.base(root),
                             _linked=lambda root, clean=False: wt.base(root),
                             _checkout=lambda root: wt._linked(root, clean=True))
        functions = (wt.base, wt._checkout, wt._linked, wt.snapshot, git.git_candidate)
        stats = {}
        with patch("time.perf_counter", side_effect=[1, 2, 3, 4, 5, 9, 10, 15, 16, 22, 23, 24, 26, 28]), \
                bench.measure_stages(stats, source, wt, git):
            self.assertEqual(wt._checkout(source), source)
            self.assertEqual(wt.snapshot(source), source)
            self.assertEqual(wt.base(source), source)
            self.assertEqual(git.git_candidate(source), source)
            self.assertEqual(wt.base(Path("worker")), Path("worker"))
            self.assertEqual(wt._checkout(source), source)
            # A final clean check during publication is outside either checkout.
            self.assertEqual(wt._linked(Path("worker"), clean=True), Path("worker"))
        self.assertEqual(stats["stage_counts"], {"checkout": 2, "linked": 2, "snapshot": 1, "source": 2})
        self.assertEqual(stats["stage_seconds"], {"checkout": 8, "linked": 3, "snapshot": 4, "source": 11})
        self.assertEqual((wt.base, wt._checkout, wt._linked, wt.snapshot, git.git_candidate), functions)

    def test_each_checkout_requires_one_clean_linked_check(self):
        git = SimpleNamespace(git_candidate=lambda root: root)
        wt = SimpleNamespace(base=lambda root: root, snapshot=lambda root: root,
                             _linked=lambda **kwargs: None)
        for flags in ([], [False], [True, True]):
            wt._checkout = lambda: [wt._linked(clean=flag) for flag in flags]
            with self.subTest(flags=flags), self.assertRaisesRegex(RuntimeError, "one clean check"), \
                    bench.measure_stages({}, Path("source"), wt, git):
                wt._checkout()


class CycleBenchmark(unittest.TestCase):
    def setUp(self):
        private = tempfile.TemporaryDirectory()
        self.addCleanup(private.cleanup)
        self.root = Path(private.name)
        self.paths = {name: self.root / name for name in bench.SIDES}
        for folder in self.paths.values():
            folder.mkdir()
            (folder / "main.py").write_bytes(b"pass")
        git = patch("subprocess.check_output", return_value="git version test")
        git.start()
        self.addCleanup(git.stop)

    def test_interleaved_medians_use_matching_sides(self):
        slower, faster = result(12, 40), result(9, 30)
        with patch.object(bench, "sample", side_effect=[slower, faster, faster, slower, result(90, 40), faster]):
            data = bench.compare(self.paths, self.root, 3)
        self.assertEqual([(r["pair"], r["side"]) for r in data["runs"]],
                         [(1, "baseline"), (1, "candidate"), (2, "candidate"),
                          (2, "baseline"), (3, "baseline"), (3, "candidate")])
        self.assertEqual(data["median"]["baseline"]["wall_seconds"], 12)
        self.assertEqual(data["reduction_percent"]["wall_seconds"], 25)
        self.assertEqual(data["reduction_percent"]["git_calls"], 25)
        self.assertNotIn("python_supervisors", data["reduction_percent"])

    def test_rejects_changed_inputs_or_results(self):
        for field in ("base", "tree", "edit_checks", "integration_checks", "python_tests"):
            first = result(1, 1)
            with self.subTest(field=field), patch.object(bench, "sample", side_effect=[first, first | {field: None}]):
                with self.assertRaisesRegex(RuntimeError, "inconsistent"):
                    bench.compare(self.paths, self.root, 1)

    def test_rejects_scripts_changed_mid_run(self):
        def mutate(*args, **kwargs):
            (self.paths["candidate"] / "main.py").write_bytes(b"changed")
            return result(1, 1)

        with patch.object(bench, "sample", side_effect=mutate), self.assertRaisesRegex(RuntimeError, "changed"):
            bench.compare(self.paths, self.root, 1)

    def test_original_cli_uses_single_version(self):
        for mode in ("separate", "combined"):
            output = io.StringIO()
            args = [str(SOURCE), "--mode", mode, "--scripts", str(bench.DEFAULT), "--runs", "2"]
            with self.subTest(mode=mode), patch.object(sys, "argv", args), patch.object(sys, "stdout", output), \
                    patch.object(bench, "sample", return_value=result(1, 9)) as run:
                bench.main()
                self.assertEqual(run.call_count, 2)
                self.assertEqual(json.loads(output.getvalue())["median"]["git_calls"], 9)

    def test_fixture_includes_tests_in_total_and_reproduces_bytes(self):
        first, second = self.root / "first", self.root / "second"
        names = bench.fixture(first, 69)
        self.assertEqual(names, bench.fixture(second, 69))
        self.assertEqual(len(names), 69)
        self.assertTrue({"value.py", *bench.CHECKS, "pkg001/item01.txt"} <= names)
        self.assertEqual(names, {p.relative_to(first).as_posix() for p in first.rglob("*") if p.is_file()})
        for path in names:
            data = (first / path).read_bytes()
            self.assertEqual(data, (second / path).read_bytes())
            if path.startswith("pkg"):
                self.assertEqual(len(data), 512)

    def test_files_option_applies_to_every_pair_and_rejects_bad_sizes(self):
        args = [str(SOURCE), "--mode", "combined", "--files"]
        paired = ["--baseline", str(bench.DEFAULT), "--candidate", str(bench.DEFAULT), "--pairs", "1"]
        for params in (["4096"], ["2", *paired], ["16385", *paired]):
            with self.subTest(params=params), patch.object(sys, "argv", args + params), \
                    patch.object(sys, "stderr", io.StringIO()), self.assertRaises(SystemExit):
                bench.main()
        with patch.object(sys, "argv", [*args, "4096", *paired]), patch.object(sys, "stdout", io.StringIO()), \
                patch.object(bench, "sample", return_value=result(1, 9)) as run:
            bench.main()
            self.assertEqual([call.kwargs["files"] for call in run.call_args_list], [4096, 4096])
