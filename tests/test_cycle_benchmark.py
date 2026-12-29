# SPDX-License-Identifier: Apache-2.0
"""Pair ordering and measurement integrity without a live worker or slow timing assertions."""

import importlib.util
import io
import json
from pathlib import Path
import sys
import tempfile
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
