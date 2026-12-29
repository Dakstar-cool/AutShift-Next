# SPDX-License-Identifier: Apache-2.0
"""Windows launcher checks with a local Python stand-in and no actual dispatcher."""

import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch
from uuid import uuid4


ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "skills/autshift/scripts"))
try:
    import background
finally:
    sys.path.pop(0)


# The only code run by the real wscript test. The fake codex.exe is never executed.
PROBE = r"""
import ctypes
import json
from pathlib import Path
import sys
import time

console = ctypes.windll.kernel32.GetConsoleWindow
console.restype = ctypes.c_void_p
visible = ctypes.windll.user32.IsWindowVisible
visible.argtypes = [ctypes.c_void_p]
samples = []
for _ in range(8):
    samples.append(bool(visible(console())))
    time.sleep(0.025)
database = Path(sys.argv[2])
rc = int(database.read_text(encoding="ascii"))
database.with_suffix(".json").write_text(json.dumps({
    "args": sys.argv[1:], "visible": samples, "isolated": sys.flags.isolated,
    "no_bytecode": sys.dont_write_bytecode,
}), encoding="ascii")
sys.exit(rc)
"""


class InputTests(unittest.TestCase):
    def test_only_absolute_local_paths_without_expansion(self):
        background._check_path(r"C:\some space\тест & 'value'")
        for value in (None, "relative.js", "C:here", r"\\machine\share\code",
                      r"\\?\C:\tools", r"C:\db:stream", r"C:\%TEMP%\dir",
                      'C:\\path" --extra', "D:\\workspace\nbad", "D:\\ab\x00cd"):
            with self.subTest(value=value), self.assertRaises(ValueError):
                background._check_path(value)

    def test_no_extra_options_through_limits_or_token(self):
        for index, value in ((0, 0), (0, 101), (0, True), (1, -5), (1, 1.0),
                             (2, "30 --other"), (3, 0), (4, None),
                             (4, "0" * 31), (4, "0" * 32 + " --other")):
            limits = [50, 512, 30, 2, uuid4().hex]
            limits[index] = value
            with self.subTest(index=index, value=value), self.assertRaises(ValueError):
                background._command("", "", "", *limits)

    @unittest.skipIf(os.name == "nt", "Windows uses the actual launcher")
    def test_no_fallback_to_a_shell(self):
        with self.assertRaises(OSError):
            background.launch("", "", "", 50, 512, 30, 2, uuid4().hex)


@unittest.skipUnless(os.name == "nt", "Windows Script Host")
class WindowsLaunchTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        project = self.root / "проект & 'sample'"
        project.mkdir()
        (project / "dispatcher.py").write_text(PROBE, encoding="ascii")
        self.db = project / "sample database.db"
        self.db.write_text("0", encoding="ascii")
        codex = project / "codex.exe"
        codex.touch()
        self.args = [str(self.db), str(codex), str(project), 55, 768, 60, 10, uuid4().hex]
        self.enterContext(patch.object(background, "__file__", str(project / "background.py")))
        self.enterContext(patch.object(background.tempfile, "gettempdir", return_value=str(self.root)))

    def test_real_hidden_dispatcher_and_exit_codes(self):
        db, codex, cwd, cpu, memory, timeout, idle, token = self.args
        expected = ["--db", db, "serve", "--codex", codex, "--cwd", cwd,
                    "--cpu-percent", str(cpu), "--memory-mib", str(memory),
                    "--timeout", str(timeout), "--idle", str(idle), "--token", token]
        for status in (0, 37):
            with self.subTest(status=status):
                self.db.write_text(str(status), encoding="ascii")
                with background.launch(*self.args) as child:
                    self.assertIsInstance(child, subprocess.Popen)
                    self.assertEqual(Path(child.args[0]).name.lower(), "wscript.exe")
                    self.assertEqual(child.args[1:3], ["//B", "//NoLogo"])
                    self.assertEqual(child.wait(timeout=15), status)
                result = json.loads(self.db.with_suffix(".json").read_text(encoding="ascii"))
                self.assertEqual(result["args"], expected)
                self.assertEqual(result["visible"], [False] * 8)
                self.assertTrue(result["isolated"] and result["no_bytecode"])
                self.assertFalse(list(self.root.glob("autshift-*")))

    def test_parallel_flags_are_explicit_and_bounded(self):
        command = background._command(*self.args, 2, True)
        self.assertTrue(command.endswith("--jobs 2 --allow-edits"))
        for jobs, edits in [(0, True), (9, False), (True, False), (2, "true")]:
            with self.assertRaises(ValueError):
                background._command(*self.args, jobs, edits)

    def test_script_launch_error_is_nonzero(self):
        missing = str(self.root / "not-installed.exe")
        with patch.object(background, "_command", return_value=subprocess.list2cmdline([missing])):
            with background.launch(*self.args) as child:
                self.assertEqual(child.wait(timeout=15), 127)
        self.assertFalse(list(self.root.glob("autshift-*")))

    def test_host_launch_error_cleans_up(self):
        with patch.object(subprocess, "Popen", side_effect=OSError("unavailable")):
            with self.assertRaises(OSError):
                background.launch(*self.args)
        self.assertFalse(list(self.root.glob("autshift-*")))

    def test_timeout_before_script_load_cleans_up_only_unstarted_host(self):
        with patch.object(subprocess, "Popen") as start, \
                patch.object(background.time, "monotonic", side_effect=[0, 6]):
            host = start.return_value
            host.poll.return_value = None
            with self.assertRaises(TimeoutError):
                background.launch(*self.args)
            host.terminate.assert_called_once_with()
            host.wait.assert_called_once_with(timeout=5)
        opts = start.call_args.kwargs
        self.assertFalse(opts["shell"])
        self.assertEqual(opts["creationflags"], subprocess.CREATE_NO_WINDOW)
        self.assertTrue(opts["startupinfo"].dwFlags & subprocess.STARTF_USESHOWWINDOW)
        self.assertEqual(opts["startupinfo"].wShowWindow, subprocess.SW_HIDE)
        self.assertFalse(list(self.root.glob("autshift-*")))

    def test_reject_renamed_executable_and_expansion_before_spawning(self):
        with patch.object(subprocess, "Popen") as start:
            for index, value in ((1, str(self.db)), (0, str(self.root / "%TEMP%.db")),
                                 (2, str(self.db)), (1, "codex.exe")):
                args = self.args.copy()
                args[index] = value
                with self.subTest(index=index, value=value), self.assertRaises(ValueError):
                    background.launch(*args)
            start.assert_not_called()
