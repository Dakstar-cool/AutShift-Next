# SPDX-License-Identifier: Apache-2.0
"""Launch one installed dispatcher without a Windows console or in a new POSIX session."""

import os
from pathlib import Path
import re
import subprocess
import sys


def _check_path(value):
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


def _check_posix_path(value):
    if (not isinstance(value, (str, Path)) or not Path(value).is_absolute()
            or str(value).startswith("//") or re.search(r"[\x00-\x1f\x7f]", str(value))):
        raise ValueError("expected an absolute local path without control characters")


def _posix_path(value, *, directory=False, codex=False):
    _check_posix_path(value)
    raw = Path(value)
    try:
        path = raw.resolve(strict=True)
    except (OSError, RuntimeError):
        raise ValueError("cannot resolve a required dispatcher path") from None
    _check_posix_path(path)
    if not (path.is_dir() if directory else path.is_file()):
        raise ValueError("unexpected dispatcher path type")
    # npm commonly links bin/codex to the executable JavaScript shim.
    if codex and (raw.name not in ("codex", "codex.js") or path.name not in ("codex", "codex.js")
                  or not os.access(path, os.X_OK)):
        raise ValueError("expected the installed executable codex or codex.js")
    return str(path)


def _arguments(db, codex, cwd, cpu_percent, memory_mib, timeout, idle, token, jobs=1, allow_edits=False,
               *, portable=False, cgroup_root=None, adaptive=False, check_jobs=None, usage=False,
               reserve_mib=None, drain=False, execution="orchestrated", reuse_process=False,
               profile=None, codex_reserve_percent=None, activity=None, pool_dir=None,
               pool_slots=None, model_limit=None, wait_reset=None, io_mib_s=None):
    numbers = (cpu_percent, memory_mib, timeout, idle)
    if any(type(n) is not int or n <= 0 for n in numbers) or cpu_percent > 100:
        raise ValueError("expected positive integer limits with CPU at most 100 percent")
    if not isinstance(token, str) or not re.fullmatch("[0-9a-f]{32}", token):
        raise ValueError("expected a lowercase hexadecimal dispatcher token")
    if type(jobs) is not int or not 1 <= jobs <= 8 or type(allow_edits) is not bool:
        raise ValueError("invalid slot count or edit permission")
    extra = ["--jobs", str(jobs)] if jobs != 1 or profile is not None else []
    if type(adaptive) is not bool or type(usage) is not bool or type(drain) is not bool:
        raise ValueError("invalid scheduler flags")
    if type(execution) is not str or execution not in ("auto", "direct", "orchestrated"):
        raise ValueError("invalid execution mode")
    if type(reuse_process) is not bool:
        raise ValueError("invalid process reuse flag")
    if execution != "orchestrated":
        extra.extend(("--execution", execution))
    if reuse_process:
        extra.append("--reuse-process")
    if drain:
        extra.append("--drain")
    if usage:
        extra.append("--usage")
    if adaptive:
        extra.append("--adaptive")
    if profile is not None:
        if not adaptive or profile not in ("night", "autonomous", "hybrid"):
            raise ValueError("invalid shift profile")
        extra.extend(("--profile", profile))
    if codex_reserve_percent is not None:
        if profile is None or type(codex_reserve_percent) is not int or not 0 <= codex_reserve_percent <= 100:
            raise ValueError("invalid Codex reserve")
        extra.extend(("--codex-reserve-percent", str(codex_reserve_percent)))
    for key, value in (("--activity", activity), ("--pool-dir", pool_dir), ("--pool-slots", pool_slots),
                       ("--wait-reset", wait_reset), ("--io-mib-s", io_mib_s)):
        if value is not None:
            if not profile:
                raise ValueError("runtime controls require a profile")
            extra.extend((key, str(value)))
    for mapping in model_limit or ():
        extra.extend(("--model-limit", mapping))
    if reserve_mib is not None:
        if not adaptive or type(reserve_mib) is not int or not 256 <= reserve_mib <= 2**30:
            raise ValueError("invalid host memory reserve")
        extra.extend(("--reserve-mib", str(reserve_mib)))
    if check_jobs is not None:
        if not adaptive or type(check_jobs) is not int or not 1 <= check_jobs <= jobs:
            raise ValueError("invalid check slot count")
        extra.extend(("--check-jobs", str(check_jobs)))
    if allow_edits:
        extra.append("--allow-edits")
    script = Path(__file__).resolve().with_name("dispatcher.py")
    if cgroup_root is not None and (portable or sys.platform != "linux"):
        raise ValueError("cgroups require a Linux host without --portable")
    if portable or cgroup_root is not None:
        if portable:
            extra.append("--portable")
        else:
            extra.extend(("--cgroup-root", _posix_path(cgroup_root, directory=True)))
        path = _posix_path
        executable = _posix_path(codex, codex=True)
    else:
        path = _path
        executable = _path(codex, name="codex.exe")
    interpreter = path(sys.executable)
    # Resolving a venv's bin/python link would lose its installed test tools.
    return [
        sys.executable if portable or cgroup_root is not None else interpreter, "-I", "-B", path(str(script)),
        "--db", path(db), "serve", "--codex", executable,
        "--cwd", path(cwd, directory=True), "--cpu-percent", str(cpu_percent),
        "--memory-mib", str(memory_mib), "--timeout", str(timeout),
        "--idle", str(idle), "--token", token, *extra,
    ]


def launch(db, codex, cwd, cpu_percent, memory_mib, timeout, idle, token, jobs=1, allow_edits=False,
           portable=False, cgroup_root=None, adaptive=False, check_jobs=None, usage=False,
           reserve_mib=None, drain=False, execution="orchestrated", reuse_process=False,
           profile=None, codex_reserve_percent=None, activity=None, pool_dir=None,
           pool_slots=None, model_limit=None, wait_reset=None, io_mib_s=None):
    """Return the dispatcher process. The caller verifies readiness against the ledger token."""
    if type(portable) is not bool:
        raise ValueError("invalid portable option")
    if portable or cgroup_root is not None:
        if os.name != "posix" or sys.platform not in ("linux", "darwin"):
            raise OSError("portable background dispatch requires Linux or macOS")
        options = {"start_new_session": True}
    elif os.name == "nt":
        startup = subprocess.STARTUPINFO()
        startup.dwFlags |= subprocess.STARTF_USESHOWWINDOW
        startup.wShowWindow = subprocess.SW_HIDE
        options = {"startupinfo": startup, "creationflags": subprocess.CREATE_NO_WINDOW}
    else:
        raise OSError("background dispatch requires Windows, --cgroup-root on Linux or explicit --portable")
    argv = _arguments(db, codex, cwd, cpu_percent, memory_mib, timeout, idle, token,
                      jobs, allow_edits, portable=portable, cgroup_root=cgroup_root,
                      adaptive=adaptive, check_jobs=check_jobs, usage=usage, reserve_mib=reserve_mib,
                      drain=drain, execution=execution, reuse_process=reuse_process,
                      profile=profile, codex_reserve_percent=codex_reserve_percent, activity=activity,
                      pool_dir=pool_dir, pool_slots=pool_slots, model_limit=model_limit,
                      wait_reset=wait_reset, io_mib_s=io_mib_s)
    return subprocess.Popen(
        argv, cwd=Path(__file__).resolve().parent, shell=False, close_fds=True,
        stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        **options,
    )
