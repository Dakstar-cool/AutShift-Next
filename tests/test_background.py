# SPDX-License-Identifier: Apache-2.0
"""Exercise the platform launchers using local Python stand-ins only."""

import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
from types import SimpleNamespace
import unittest
from unittest.mock import patch
from uuid import uuid4


ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "skills/autshift/scripts"))
try:
    import background
finally:
    sys.path.pop(0)


# Only this Python probe runs. The fake codex.exe is never executed.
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


POSIX_PROBE = r"""
import json
import os
from pathlib import Path
import sys
import time

db = Path(sys.argv[2])
status = db.read_text(encoding="ascii")
if status == "after-parent":
    deadline = time.monotonic() + 10
    while not db.with_suffix(".ready").is_file():
        if time.monotonic() > deadline:
            sys.exit(98)
        time.sleep(0.02)
    status = 0
payload = {
    "args": sys.argv[1:], "pid": os.getpid(), "session": os.getsid(0),
    "stdio": [os.path.samestat(os.fstat(fd), os.stat(os.devnull)) for fd in (0, 1, 2)],
    "isolated": sys.flags.isolated, "no_bytecode": sys.dont_write_bytecode,
}
pending = db.with_suffix(".pending")
pending.write_text(json.dumps(payload), encoding="ascii")
pending.replace(db.with_suffix(".json"))
sys.exit(int(status))
"""


class InputTests(unittest.TestCase):
    def test_execution_mode_and_process_reuse_reach_serve_without_a_shell(self):
        args = ["db", "codex", "repo", 50, 512, 30, 2, uuid4().hex]
        for system, platform, options in [
                ("nt", "win32", {}), ("posix", "darwin", {"portable": True}),
                ("posix", "linux", {"cgroup_root": "/sys/fs/cgroup/guest"})]:
            with self.subTest(platform=platform), patch.object(sys, "platform", platform), \
                    patch.object(background, "os", SimpleNamespace(name=system)), \
                    patch.object(background, "_path", side_effect=lambda p, **kw: p), \
                    patch.object(background, "_posix_path", side_effect=lambda p, **kw: p), \
                    patch.object(subprocess, "Popen") as start, \
                    patch.multiple(subprocess, create=True, STARTUPINFO=lambda: SimpleNamespace(dwFlags=0),
                                   STARTF_USESHOWWINDOW=1, SW_HIDE=0, CREATE_NO_WINDOW=0x08000000):
                for mode in ("orchestrated", "auto", "direct"):
                    for reuse in ((False,) if "cgroup_root" in options else (False, True)):
                        background.launch(*args, **options, execution=mode, reuse_process=reuse)
                        argv = start.call_args.args[0]
                        self.assertEqual(argv.count("--execution"), int(mode != "orchestrated"))
                        if mode != "orchestrated":
                            self.assertEqual(argv[argv.index("--execution") + 1], mode)
                        self.assertEqual(argv.count("--reuse-process"), int(reuse))
                        self.assertFalse(start.call_args.kwargs["shell"])
                        if "cgroup_root" in options:
                            self.assertEqual(argv[-2:], ["--cgroup-root", options["cgroup_root"]])

    def test_rejects_nonliteral_modes_and_nonboolean_reuse(self):
        args = ["db", "codex", "repo", 50, 512, 30, 2, uuid4().hex]
        with patch.object(background, "_path", side_effect=AssertionError("path resolved before validation")):
            for mode in (False, None, "auto --allow-edits", "DIRECT", "direct\n", [], "--token"):
                with self.subTest(mode=mode), self.assertRaises(ValueError):
                    background._arguments(*args, execution=mode)
            for reuse in (0, 1, None, "yes", "false", []):
                with self.subTest(reuse=reuse), self.assertRaises(ValueError):
                    background._arguments(*args, reuse_process=reuse)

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
                background._arguments("", "", "", *limits)

    def test_no_implicit_or_unsupported_portable_execution(self):
        args = ["", "", "", 50, 512, 30, 2, uuid4().hex]
        with patch.object(subprocess, "Popen") as start:
            for name, platform, portable in [("posix", "linux", False), ("posix", "darwin", False),
                                             ("other", "linux", True), ("other", "other", False),
                                             ("nt", "win32", True), ("posix", "other", True)]:
                with self.subTest(name=name, platform=platform, portable=portable), \
                        patch.object(background, "os", SimpleNamespace(name=name)), \
                        patch.object(sys, "platform", platform), self.assertRaises(OSError):
                    background.launch(*args, portable=portable)
            with self.assertRaises(ValueError):
                background.launch(*args, portable="yes")
            start.assert_not_called()

    def test_portable_arguments_and_detachment_without_shell(self):
        db, codex, cwd = "/tmp/local db", "/opt/bin/codex", "/tmp/project & $data"
        token = uuid4().hex
        for platform in ("linux", "darwin"):
            with self.subTest(platform=platform), patch.object(sys, "platform", platform), \
                    patch.object(background, "os", SimpleNamespace(name="posix")), \
                    patch.object(background, "_posix_path", side_effect=lambda p, **kw: p), \
                    patch.object(subprocess, "Popen") as start:
                child = background.launch(db, codex, cwd, 50, 512, 30, 2, token, 3, True, portable=True)
                self.assertIs(child, start.return_value)
                argv = start.call_args.args[0]
                self.assertEqual(argv[:4], [sys.executable, "-I", "-B",
                                            str(Path(background.__file__).resolve().with_name("dispatcher.py"))])
                self.assertEqual(argv[4:], [
                    "--db", db, "serve", "--codex", codex, "--cwd", cwd, "--cpu-percent", "50",
                    "--memory-mib", "512", "--timeout", "30", "--idle", "2", "--token", token,
                    "--jobs", "3", "--allow-edits", "--portable",
                ])
                options = start.call_args.kwargs
                self.assertFalse(options["shell"])
                self.assertTrue(options["start_new_session"] and options["close_fds"])
                for stream in ("stdin", "stdout", "stderr"):
                    self.assertEqual(options[stream], subprocess.DEVNULL)


@unittest.skipUnless(os.name == "posix" and sys.platform in ("linux", "darwin"), "POSIX launcher")
class PosixLaunchTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.project = self.root / "проект & 'sample' $HOME; echo ignored"
        self.project.mkdir()
        self.script = self.root / "dispatcher.py"
        self.script.write_text(POSIX_PROBE, encoding="ascii")
        self.db = self.root / "sample database.db"
        self.db.write_text("37", encoding="ascii")
        self.codex = self.root / "codex"
        self.codex.touch(mode=0o700)
        self.args = [str(self.db), str(self.codex), str(self.project), 55, 768, 60, 10, uuid4().hex]
        self.enterContext(patch.object(background, "__file__", str(self.root / "background.py")))

    def check_probe(self, pid, codex, expected_db="37"):
        result = json.loads(self.db.with_suffix(".json").read_text(encoding="ascii"))
        self.assertEqual(result["args"], [
            "--db", str(self.db), "serve", "--codex", str(codex), "--cwd", str(self.project),
            "--cpu-percent", "55", "--memory-mib", "768", "--timeout", "60",
            "--idle", "10", "--token", self.args[-1], "--portable",
        ])
        self.assertEqual((result["pid"], result["session"]), (pid, pid))
        self.assertEqual(result["stdio"], [True] * 3)
        self.assertTrue(result["isolated"] and result["no_bytecode"])
        self.assertEqual(self.db.read_text(encoding="ascii"), expected_db)
        self.assertFalse(list(self.project.iterdir()))

    def test_native_and_npm_symlink_return_pollable_exit_status(self):
        shim = self.root / "codex.js"
        for executable in (self.codex, shim):
            if executable == shim:
                self.codex.rename(shim)
                self.codex.symlink_to(shim)
            with self.subTest(executable=executable), background.launch(*self.args, portable=True) as child:
                self.assertIsInstance(child, subprocess.Popen)
                self.assertEqual(child.wait(timeout=10), 37)
                self.assertEqual(child.poll(), 37)
                self.check_probe(child.pid, executable)

    def test_dispatcher_continues_after_original_parent_exits(self):
        self.db.write_text("after-parent", encoding="ascii")
        launcher = """
import json, sys
sys.path.insert(0, sys.argv[1])
import background
background.__file__ = sys.argv[2]
child = background.launch(*json.loads(sys.argv[3]), portable=True)
print(child.pid)
"""
        parent = subprocess.run(
            [sys.executable, "-I", "-B", "-c", launcher, str(ROOT / "skills/autshift/scripts"),
             background.__file__, json.dumps(self.args)],
            capture_output=True, check=True, timeout=10,
        )
        self.db.with_suffix(".ready").touch()
        deadline = time.monotonic() + 10
        while not self.db.with_suffix(".json").is_file() and time.monotonic() < deadline:
            time.sleep(0.02)
        self.check_probe(int(parent.stdout), self.codex, "after-parent")

    def test_refuse_commands_and_bad_paths_before_starting(self):
        fake = self.root / "alternate"
        fake.touch(mode=0o700)
        with patch.object(subprocess, "Popen") as start:
            for index, value in ((0, "relative.db"), (0, str(self.project)),
                                 (2, str(self.db)), (2, str(self.root / "missing"))):
                args = self.args.copy()
                args[index] = value
                with self.subTest(index=index, value=value), self.assertRaises(ValueError):
                    background.launch(*args, portable=True)
            for bad in ("codex", f"{self.codex} --version", f"{self.codex}; echo bad",
                        str(fake), "//remote/bin/codex", "/missing/\ncodex", "/bad\x00/codex"):
                with self.subTest(bad=bad), self.assertRaises(ValueError):
                    background.launch(self.args[0], bad, *self.args[2:], portable=True)
            self.codex.chmod(0o600)
            with self.assertRaises(ValueError):
                background.launch(*self.args, portable=True)
            self.codex.rename(self.root / "disabled")
            self.codex.symlink_to(fake)
            with self.assertRaises(ValueError):
                background.launch(*self.args, portable=True)
            start.assert_not_called()


@unittest.skipUnless(os.name == "nt", "Windows console flags")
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
                    self.assertEqual(child.args, [
                        str(Path(sys.executable).resolve()), "-I", "-B",
                        str(self.db.with_name("dispatcher.py")), *expected,
                    ])
                    self.assertEqual(child.wait(timeout=15), status)
                    self.assertEqual(child.poll(), status)
                result = json.loads(self.db.with_suffix(".json").read_text(encoding="ascii"))
                self.assertEqual(result["args"], expected)
                self.assertEqual(result["visible"], [False] * 8)
                self.assertTrue(result["isolated"] and result["no_bytecode"])

    def test_parallel_flags_are_explicit_and_bounded(self):
        argv = background._arguments(*self.args, 2, True)
        self.assertEqual(argv[-3:], ["--jobs", "2", "--allow-edits"])
        for jobs, edits in [(0, True), (9, False), (True, False), (2, "true")]:
            with self.assertRaises(ValueError):
                background._arguments(*self.args, jobs, edits)

    def test_missing_interpreter_is_reported_directly(self):
        missing = str(self.root / "not-installed.exe")
        with patch.object(background, "_arguments", return_value=[missing]):
            with self.assertRaises(FileNotFoundError):
                background.launch(*self.args)

    def test_launch_error_does_not_fall_back_to_another_command(self):
        with patch.object(subprocess, "Popen", side_effect=PermissionError("unavailable")) as start:
            with self.assertRaises(PermissionError):
                background.launch(*self.args)
            start.assert_called_once()

    def test_direct_hidden_launch_closes_descriptors_and_redirects_stdio(self):
        with patch.object(subprocess, "Popen") as start:
            self.assertIs(background.launch(*self.args), start.return_value)
            start.assert_called_once()
            start.return_value.wait.assert_not_called()
        self.assertEqual(start.call_args.args, (background._arguments(*self.args),))
        opts = start.call_args.kwargs
        self.assertFalse(opts["shell"])
        self.assertTrue(opts["close_fds"])
        self.assertEqual(opts["cwd"], self.db.parent)
        for stream in ("stdin", "stdout", "stderr"):
            self.assertEqual(opts[stream], subprocess.DEVNULL)
        self.assertEqual(opts["creationflags"], subprocess.CREATE_NO_WINDOW)
        self.assertTrue(opts["startupinfo"].dwFlags & subprocess.STARTF_USESHOWWINDOW)
        self.assertEqual(opts["startupinfo"].wShowWindow, subprocess.SW_HIDE)

    def test_reject_renamed_executable_and_expansion_before_spawning(self):
        with patch.object(subprocess, "Popen") as start:
            for index, value in ((1, str(self.db)), (0, str(self.root / "%TEMP%.db")),
                                 (2, str(self.db)), (1, "codex.exe")):
                args = self.args.copy()
                args[index] = value
                with self.subTest(index=index, value=value), self.assertRaises(ValueError):
                    background.launch(*args)
            start.assert_not_called()
