# SPDX-License-Identifier: Apache-2.0
"""Use the native Git for Windows executable only for the registered system wrapper."""

from contextlib import nullcontext
import os
from pathlib import Path
import stat
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch


SCRIPTS = Path(__file__).resolve().parents[1] / "skills/autshift/scripts"
with patch.object(sys, "path", [str(SCRIPTS), *sys.path]):
    import sources


class GitLauncherTests(unittest.TestCase):
    def setUp(self):
        temp = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.root = temp / "Program Files/Git"
        self.wrapper = self.root / "cmd/git.exe"
        self.native = self.root / "mingw64/bin/git.exe"
        for path in (self.wrapper, self.native):
            path.parent.mkdir(parents=True)
            path.touch()
        self.values = {"InstallPath": str(self.root), "CurrentVersion": "2.40.0",
                       "ProgramFilesDir": str(self.root.parent)}

        def open_key(hive, key, reserved, flags):
            self.assertEqual((hive, reserved, flags), ("HKLM", 0, 3))
            return nullcontext(key)

        def query(key, name):
            expected = (r"SOFTWARE\Microsoft\Windows\CurrentVersion" if name == "ProgramFilesDir"
                        else r"SOFTWARE\GitForWindows")
            self.assertEqual(key, expected)
            return self.values[name], 1

        registry = SimpleNamespace(HKEY_LOCAL_MACHINE="HKLM", KEY_QUERY_VALUE=1,
                                   KEY_WOW64_64KEY=2, REG_SZ=1, OpenKey=open_key, QueryValueEx=query)
        self.enterContext(patch.dict(sys.modules, winreg=registry))
        self.which = self.enterContext(patch.object(sources.shutil, "which", return_value=str(self.wrapper)))
        self.enterContext(patch.object(sys, "platform", "win32"))

    def test_registered_wrapper_uses_native_without_mutating_environment(self):
        before = os.environ.copy()
        self.assertEqual(sources.git_executable(), str(self.native))
        self.assertEqual(os.environ.copy(), before)

    def test_other_platforms_and_missing_git_never_consult_registry(self):
        with patch.object(sources, "_machine_git") as lookup:
            for name in ("darwin", "linux"):
                with patch.object(sys, "platform", name):
                    self.assertEqual(sources.git_executable(), str(self.wrapper))
            self.which.return_value = None
            self.assertIsNone(sources.git_executable())
            lookup.assert_not_called()

    def test_custom_path_and_nonstandard_install_are_preserved(self):
        for command in ("git.exe", "cmd/git.exe", str(self.root / "bin/git.exe"),
                        str(self.root / "cmd/git.cmd"), str(self.root.parent / "custom/cmd/git.exe")):
            with self.subTest(command=command):
                self.which.return_value = command
                self.assertEqual(sources.git_executable(), command)
        self.which.return_value = str(self.wrapper)
        self.values["ProgramFilesDir"] = str(self.root.parent / "other")
        self.assertEqual(sources.git_executable(), str(self.wrapper))

    def test_missing_registry_and_unrecognized_versions_keep_wrapper(self):
        with patch.dict(sys.modules, winreg=None):
            self.assertEqual(sources.git_executable(), str(self.wrapper))
        with patch.object(sys.modules["winreg"], "OpenKey", side_effect=FileNotFoundError):
            self.assertEqual(sources.git_executable(), str(self.wrapper))
        for version in ("", "2.39.9", "2.5.0", "2.40.0-beta", "unknown"):
            self.values["CurrentVersion"] = version
            self.assertEqual(sources.git_executable(), str(self.wrapper))

    def test_missing_native_and_reparse_on_either_path_keep_wrapper(self):
        real = Path.lstat
        for redirected in (self.root, self.native.parent, self.wrapper.parent, self.native, self.wrapper):
            def inspect(path):
                if path == redirected:
                    return SimpleNamespace(st_mode=real(path).st_mode,
                                           st_file_attributes=stat.FILE_ATTRIBUTE_REPARSE_POINT)
                return real(path)

            with self.subTest(redirected=redirected), patch.object(Path, "lstat", inspect):
                self.assertEqual(sources.git_executable(), str(self.wrapper))
        self.native.rename(self.native.with_name("unavailable"))
        self.assertEqual(sources.git_executable(), str(self.wrapper))
