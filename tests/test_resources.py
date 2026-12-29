# SPDX-License-Identifier: Apache-2.0
import json
from pathlib import Path
import runpy
import subprocess
import sys
from types import SimpleNamespace
import unittest
from unittest.mock import patch


SCRIPT = Path(__file__).resolve().parents[1] / "skills/autshift/scripts/resources.py"
probe = runpy.run_path(str(SCRIPT))


class ResourceTests(unittest.TestCase):
    def test_shared_volume_uses_lower_available_space(self):
        readings = [SimpleNamespace(total=100 << 20, free=n << 20) for n in (50, 20)]
        with patch("shutil.disk_usage", side_effect=readings):
            volumes, unknown = probe["volume_summary"]([
                ("project", SCRIPT.parent.parent), ("cache", SCRIPT.parent),
            ])
        self.assertEqual(unknown, [])
        self.assertEqual(len(volumes), 1)
        self.assertEqual(volumes[0]["roles"], ["project", "cache"])
        self.assertEqual(volumes[0]["free_mib"], 20)

    def test_unknown_paths_do_not_leak_into_output(self):
        volumes, unknown = probe["volume_summary"]([
            ("missing", SCRIPT / "not-a-directory"), ("unset", None),
        ])
        self.assertEqual(volumes, [])
        self.assertEqual(unknown, ["missing", "unset"])

    def test_cli_without_site_packages(self):
        result = subprocess.check_output(
            [sys.executable, "-I", "-B", "-S", str(SCRIPT), "--path", "."],
            cwd=SCRIPT.parent, timeout=15,
        )
        snapshot = json.loads(result)
        self.assertIsNone(snapshot["cpu_busy_percent_samples"])
        self.assertIsNone(snapshot["memory_mib"])
        self.assertNotIn("nvidia", snapshot)
        project = next(v for v in snapshot["volumes"] if "project" in v["roles"])
        self.assertIn("extra-1", project["roles"])

    @patch.object(Path, "is_file", return_value=True)
    @patch("subprocess.run")
    def test_gpu_zero_free_memory_is_a_valid_reading(self, run, _):
        run.return_value.stdout = "18, 123, 1024\n92, 0, 2048\n"
        self.assertEqual(probe["nvidia_snapshot"](), [
            {"busy_percent": 18, "free_mib": 123, "total_mib": 1024},
            {"busy_percent": 92, "free_mib": 0, "total_mib": 2048},
        ])

    @patch.object(Path, "is_file", return_value=True)
    @patch("subprocess.run")
    def test_gpu_invalid_busy_percent_is_unknown(self, run, _):
        for output in ("-1, 0, 1024\n", "101, 0, 1024\n"):
            with self.subTest(output=output):
                run.return_value.stdout = output
                self.assertIsNone(probe["nvidia_snapshot"]())

    @patch.object(Path, "is_file", return_value=True)
    @patch("subprocess.run")
    def test_gpu_invalid_total_memory_is_unknown(self, run, _):
        for output in ("50, 0, 0\n", "50, 0, -1\n"):
            with self.subTest(output=output):
                run.return_value.stdout = output
                self.assertIsNone(probe["nvidia_snapshot"]())

    @patch.object(Path, "is_file", return_value=True)
    @patch("subprocess.run")
    def test_gpu_invalid_free_memory_is_unknown(self, run, _):
        for output in ("50, -1, 1024\n", "50, 1025, 1024\n"):
            with self.subTest(output=output):
                run.return_value.stdout = output
                self.assertIsNone(probe["nvidia_snapshot"]())

    @patch.object(Path, "is_file", return_value=True)
    @patch("subprocess.run")
    def test_gpu_mixed_valid_and_invalid_rows_are_unknown(self, run, _):
        run.return_value.stdout = "50, 0, 1024\n50, 1025, 1024\n"
        self.assertIsNone(probe["nvidia_snapshot"]())

    @patch.object(Path, "is_file", return_value=True)
    @patch("subprocess.run")
    def test_gpu_valid_boundary_readings(self, run, _):
        run.return_value.stdout = "0, 0, 1\n100, 1, 1\n"
        self.assertEqual(probe["nvidia_snapshot"](), [
            {"busy_percent": 0, "free_mib": 0, "total_mib": 1},
            {"busy_percent": 100, "free_mib": 1, "total_mib": 1},
        ])

    @patch("subprocess.run")
    def test_unavailable_gpu_is_unknown(self, run):
        with patch.object(Path, "is_file", return_value=False):
            self.assertIsNone(probe["nvidia_snapshot"]())
            run.assert_not_called()
        with patch.object(Path, "is_file", return_value=True):
            run.return_value.stdout = "N/A, N/A, N/A\n"
            self.assertIsNone(probe["nvidia_snapshot"]())
            run.side_effect = subprocess.TimeoutExpired("nvidia-smi", 4)
            self.assertIsNone(probe["nvidia_snapshot"]())
