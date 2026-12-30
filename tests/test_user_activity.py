# SPDX-License-Identifier: Apache-2.0
"""Use fake counters only. No desktop, input events or system commands are needed."""

import ctypes
import os
from pathlib import Path
import subprocess
import sys
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch


SCRIPTS = Path(__file__).resolve().parents[1] / "skills/autshift/scripts"
with patch.object(sys, "path", [str(SCRIPTS), *sys.path]):
    import user_activity as activity


class ActivityTests(unittest.TestCase):
    def test_return_is_immediate_and_recovery_requires_long_inactivity(self):
        watcher = activity.Activity()
        with patch.object(activity, "_idle_seconds", side_effect=[301, 80, 60, 299, None, 100, 300, 0]):
            readings = [watcher.update() for _ in range(8)]
        self.assertEqual([r["state"] for r in readings],
                         ["idle", "idle", "active", "active", "unknown", "active", "idle", "active"])
        self.assertEqual([r["reduced"] for r in readings],
                         [False, False, True, True, True, True, False, True])
        self.assertTrue(all(set(r) == {"state", "reduced", "mode"} for r in readings))

    def test_manual_overrides_do_not_touch_the_desktop(self):
        watcher = activity.Activity()
        with patch.object(activity, "_idle_seconds") as read:
            for mode in ("active", "idle"):
                self.assertEqual(watcher.update(mode), dict(mode=mode, state=mode, reduced=mode == "active"))
            with self.assertRaises(ValueError):
                watcher.update("unrecognized")
        read.assert_not_called()

    def test_unavailable_or_invalid_measurements_preserve_the_reduction(self):
        watcher = activity.Activity()
        with patch.object(activity, "_idle_seconds", return_value=None):
            self.assertEqual(watcher.update(), dict(mode="auto", state="unknown", reduced=False))
        watcher.update("active")
        for unavailable in (OSError(), subprocess.TimeoutExpired("probe", 0.5), None, False,
                            -1, float("nan"), float("inf"), sys.float_info.max):
            with self.subTest(unavailable=unavailable), patch.object(
                    activity, "_idle_seconds", side_effect=[unavailable]):
                self.assertEqual(watcher.update(), dict(mode="auto", state="unknown", reduced=True))

    def test_windows_uses_unsigned_elapsed_ticks_and_rejects_bad_readings(self):
        activity._windows_counters.cache_clear()
        self.addCleanup(activity._windows_counters.cache_clear)

        def fill(pointer):
            self.assertEqual(pointer._obj.size, 8)
            pointer._obj.tick = 0xFFFFFF00
            return 1

        lib = SimpleNamespace(GetLastInputInfo=Mock(side_effect=fill), GetTickCount=Mock(return_value=744))
        with patch.object(ctypes, "WinDLL", create=True, return_value=lib):
            self.assertEqual(activity._windows(), 1)
            lib.GetTickCount.return_value = 0xFFFFFEFF
            self.assertIsNone(activity._windows())
            lib.GetLastInputInfo.side_effect = None
            lib.GetLastInputInfo.return_value = 0
            self.assertIsNone(activity._windows())

    def test_macos_reads_only_the_combined_elapsed_time(self):
        activity._macos_counter.cache_clear()
        self.addCleanup(activity._macos_counter.cache_clear)
        read = Mock(return_value=65.5)
        with patch.object(ctypes, "CDLL", return_value=SimpleNamespace(
                CGEventSourceSecondsSinceLastEventType=read)):
            self.assertEqual(activity._macos(), 65.5)
            read.assert_called_once_with(0, 0xFFFFFFFF)

    def test_linux_desktop_requires_a_local_foreground_session_and_valid_hint(self):
        fields = dict(Type="wayland", Active="yes", Remote="no", IdleHint="yes",
                      IdleSinceHintMonotonic="2000000")
        with patch.dict(os.environ, {"WAYLAND_DISPLAY": "wayland-0"}), \
                patch.object(activity.time, "monotonic_ns", return_value=305_000_000_000), \
                patch.object(activity.subprocess, "run") as run:
            for change, expected in (({}, 303), ({"IdleHint": "no"}, 0), ({"Remote": "yes"}, None),
                                     ({"Active": "no"}, None), ({"Type": "tty"}, None),
                                     ({"IdleSinceHintMonotonic": "0"}, None),
                                     ({"IdleSinceHintMonotonic": "305000001"}, None)):
                with self.subTest(change=change):
                    run.return_value.stdout = "\n".join(f"{k}={v}" for k, v in (fields | change).items())
                    self.assertEqual(activity._linux(), expected)
            self.assertEqual(run.call_args.args[0][:3], ["/usr/bin/loginctl", "show-session", "self"])
            self.assertLessEqual(run.call_args.kwargs["timeout"], 1)

    def test_headless_or_remote_session_skips_the_probe(self):
        with patch.dict(os.environ, {"SSH_CONNECTION": "remote"}, clear=True), \
                patch.object(activity.subprocess, "run") as run:
            self.assertIsNone(activity._idle_seconds())
            self.assertIsNone(activity._linux())
            run.assert_not_called()
