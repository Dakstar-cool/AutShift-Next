# SPDX-License-Identifier: Apache-2.0
"""Launch one installed Windows dispatcher. The returned host relays its exit code."""

import ctypes
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import time


def _wscript():
    # Neither PATH nor an environment-supplied SystemRoot selects the interpreter.
    directory = ctypes.create_unicode_buffer(32768)
    size = ctypes.WinDLL("kernel32", use_last_error=True).GetSystemDirectoryW(
        directory, len(directory)
    )
    if not 0 < size < len(directory):
        raise OSError("cannot locate the Windows system directory")
    return Path(directory.value) / "wscript.exe"


def _check_path(value):
    # WScript.Shell.Run expands %variables% even inside double quotes.
    if not isinstance(value, str) or not re.fullmatch(r'[A-Za-z]:[\\/][^%":<>|?*\x00-\x1f]*', value):
        raise ValueError("expected an absolute local path without expansion or special characters")


def _path(value, *, directory=False, name=None):
    _check_path(value)
    try:
        path = Path(value).resolve(strict=True)
    except (OSError, RuntimeError):
        raise ValueError("cannot resolve a required dispatcher path") from None
    _check_path(str(path))
    if not (path.is_dir() if directory else path.is_file()):
        raise ValueError("unexpected dispatcher path type")
    if name and path.name.lower() != name:
        raise ValueError("expected the installed codex.exe application")
    return str(path)


def _command(db, codex, cwd, cpu_percent, memory_mib, timeout, idle, token, jobs=1, allow_edits=False):
    numbers = (cpu_percent, memory_mib, timeout, idle)
    if any(type(n) is not int or n <= 0 for n in numbers) or cpu_percent > 100:
        raise ValueError("expected positive integer limits with CPU at most 100 percent")
    if not isinstance(token, str) or not re.fullmatch("[0-9a-f]{32}", token):
        raise ValueError("expected a lowercase hexadecimal dispatcher token")
    if type(jobs) is not int or not 1 <= jobs <= 8 or type(allow_edits) is not bool:
        raise ValueError("invalid slot count or edit permission")
    extra = ["--jobs", str(jobs)] if jobs != 1 else []
    if allow_edits:
        extra.append("--allow-edits")
    script = Path(__file__).resolve().with_name("dispatcher.py")
    return subprocess.list2cmdline([
        _path(sys.executable), "-I", "-B", _path(str(script)),
        "--db", _path(db), "serve", "--codex", _path(codex, name="codex.exe"),
        "--cwd", _path(cwd, directory=True), "--cpu-percent", str(cpu_percent),
        "--memory-mib", str(memory_mib), "--timeout", str(timeout),
        "--idle", str(idle), "--token", token, *extra,
    ])


def launch(db, codex, cwd, cpu_percent, memory_mib, timeout, idle, token, jobs=1, allow_edits=False):
    """Wait only for WSH to load the one-use script, never for dispatcher readiness."""
    if os.name != "nt":
        raise OSError("background dispatch requires Windows")
    command = _command(db, codex, cwd, cpu_percent, memory_mib, timeout, idle, token, jobs, allow_edits)
    host = _wscript()
    root = _path(tempfile.gettempdir(), directory=True)
    with tempfile.TemporaryDirectory(prefix="autshift-", dir=root) as folder:
        script = Path(folder) / "launch.js"
        # ASCII JSON escapes Unicode and backslashes as a single JScript literal.
        # Remove it before starting the child. No command or flags come from WSH arguments.
        script.write_text(
            "try {\n"
            '  var shell = new ActiveXObject("WScript.Shell");\n'
            f"  var command = {json.dumps(command, ensure_ascii=True)};\n"
            '  new ActiveXObject("Scripting.FileSystemObject").DeleteFile(WScript.ScriptFullName);\n'
            "  WScript.Quit(shell.Run(command, 0, true));\n"
            "} catch (error) { WScript.Quit(127); }\n",
            encoding="ascii",
        )
        startup = subprocess.STARTUPINFO()
        startup.dwFlags |= subprocess.STARTF_USESHOWWINDOW
        startup.wShowWindow = subprocess.SW_HIDE
        process = subprocess.Popen(
            [str(host), "//B", "//NoLogo", "//E:JScript", str(script)],
            cwd=host.parent, shell=False, stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            startupinfo=startup, creationflags=subprocess.CREATE_NO_WINDOW,
        )
        deadline = time.monotonic() + 5
        while script.exists() and process.poll() is None:
            if time.monotonic() >= deadline:
                # Whichever side removes the script owns the decision to launch.
                try:
                    script.unlink()
                except FileNotFoundError:
                    break
                # Only this not-yet-started host is ours to stop.
                process.terminate()
                process.wait(timeout=5)
                raise TimeoutError("Windows Script Host did not load the dispatcher launcher")
            time.sleep(0.01)
        return process
