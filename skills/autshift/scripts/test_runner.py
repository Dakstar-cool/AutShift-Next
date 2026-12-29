# SPDX-License-Identifier: Apache-2.0
"""Run explicit checks in a trusted, quiescent worktree as the operator."""

import importlib.util
import os
from pathlib import Path
import struct
import subprocess
import sys
import time
import unittest

if __name__ == "__main__":
    sys.path.insert(0, str(Path(__file__).resolve().parent))

import build_profiles
import process_host


_REASONS = ("passed", "no_tests", "all_skipped", "no_passes", "test_failed", "test_error")
_FRAME = struct.Struct("<BII")  # reason index, tests run and skips. Never transport test output.


def validate_tests(tests: list[str]) -> list[str]:
    """Validate profiles before reserving work. Preserve legacy path spellings."""
    if not isinstance(tests, list) or not 1 <= len(tests) <= 16:
        raise ValueError("specify 1 to 16 checks")
    seen = set()
    for name in tests:
        profile = build_profiles.parse(name)
        key = (profile.kind, tuple(p.casefold() for p in profile.inputs),
               profile.task.casefold(), profile.selector.casefold())
        if key in seen:
            raise ValueError("duplicate check")
        seen.add(key)
    return list(tests)


def _check_path(root, name):
    path = root
    for part in name.split("/"):
        path /= part
        if path.is_symlink() or path.is_junction():
            return "unsafe_path"
    if not path.is_file():
        return "missing"
    if path.stat().st_nlink != 1 or not path.resolve(strict=True).is_relative_to(root):
        return "unsafe_path"
    return None


class _Result(unittest.TestResult):
    successes = 0

    def addSuccess(self, test):
        super().addSuccess(test)
        self.successes += 1


def _suite(name, result):
    # Import the exact file, even if an installed package is also named "tests".
    path = Path.cwd() / name
    sys.path[:0] = [str(Path.cwd()), str(path.parent)]
    module_name = name[:-3].replace("/", ".")
    spec = importlib.util.spec_from_file_location(module_name, path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[module_name] = module
    spec.loader.exec_module(module)
    suite = unittest.TestLoader().loadTestsFromModule(module)
    suite.run(result)
    if result.errors or result.unexpectedSuccesses:
        return "test_error"
    if not result.wasSuccessful():
        return "test_failed"
    if result.successes:
        return "passed"
    if result.skipped and not result.expectedFailures:
        return "all_skipped"
    return "no_passes" if result.testsRun else "no_tests"


def _worker(name):
    # Preserve the result channel on a non-inheritable descriptor. Redirect the
    # OS handle before importing project code, including native stdout writes.
    output = os.dup(1)
    if os.name == "nt":
        import msvcrt
        msvcrt.setmode(output, os.O_BINARY)
    with open(os.devnull, "wb") as sink:
        os.dup2(sink.fileno(), 1)
    result = _Result()
    try:
        reason = _suite(name, result)
    except unittest.SkipTest:
        reason = "all_skipped"
    except (Exception, SystemExit):
        reason = "test_error"
    payload = _FRAME.pack(_REASONS.index(reason), result.testsRun, len(result.skipped))
    os.write(output, payload)
    os.close(output)
    return 0 if reason == "passed" else 1


def _one(root, name, cpu_percent, memory_mib, deadline, cgroup_root):
    argv = [sys.executable, "-I", "-B", str(Path(__file__).resolve()), "--worker", name]
    with process_host.limited_process(argv, root, cpu_percent, memory_mib, cgroup_root=cgroup_root) as proc:
        proc.stdin.close()
        code = proc.wait(timeout=max(0, deadline - time.monotonic()))
        # A descendant may still hold a pipe open. Do not wait for EOF. Windows
        # pipe descriptors support nonblocking reads in Python 3.12 and later.
        fd = proc.stdout.fileno()
        os.set_blocking(fd, False)
        data = os.read(fd, _FRAME.size + 1)
    if data and len(data) == _FRAME.size:
        index, count, skipped = _FRAME.unpack(data)
        if index < len(_REASONS):
            reason = _REASONS[index]
            if code == 0 and reason == "passed" and count > 0:
                return reason, count, skipped
            if code == 1 and reason != "passed":
                return reason, count, skipped
    return "runner_error", 0, 0


def run(cwd: Path, tests: list[str], cpu_percent: int, memory_mib: int, timeout: int,
        *, cgroup_root=None, identify_failure=False) -> dict:
    """Run explicit profiles under a shared deadline. Stop at the first failure."""
    profiles = [build_profiles.parse(name) for name in validate_tests(tests)]
    if (any(type(n) is not int or n <= 0 for n in (cpu_percent, memory_mib, timeout))
            or cpu_percent > 100 or timeout > 86400):
        raise ValueError("invalid test limits")
    deadline = time.monotonic() + timeout
    count = skipped = 0

    def summary(reason):
        return {"passed": reason == "passed", "count": count, "skipped": skipped, "reason": reason}

    try:
        root = cwd.resolve(strict=True)
        # Validate all paths before executing even the first test.
        for profile in profiles:
            for name in profile.inputs:
                if issue := _check_path(root, name):
                    return summary(issue)
        for spec, profile in zip(tests, profiles, strict=True):
            for name in profile.inputs:
                if issue := _check_path(root, name):
                    return summary(issue)
            if time.monotonic() >= deadline:
                return summary("timeout")
            if profile.kind == "unittest":
                result = _one(root, profile.inputs[0], cpu_percent, memory_mib, deadline, cgroup_root)
            else:
                result = build_profiles.run(root, profile, cpu_percent, memory_mib, deadline, cgroup_root)
            reason, ran, ignored = result
            count += ran
            skipped += ignored
            if time.monotonic() > deadline:
                return summary("timeout")
            if reason != "passed":
                # Only echo a validated operator-supplied spec, never a child's log.
                if (identify_failure and reason == "test_failed" and ran > ignored >= 0
                        and profile.kind in build_profiles.REPAIR_PROFILES):
                    return summary(reason) | {"failed_check": spec}
                return summary(reason)
    except subprocess.TimeoutExpired:
        return summary("timeout")
    except (OSError, RuntimeError, ValueError, OverflowError):
        return summary("runner_error")
    return summary("passed")


if __name__ == "__main__":
    if len(sys.argv) != 3 or sys.argv[1] != "--worker":
        sys.exit(2)
    profile = build_profiles.parse(sys.argv[2])
    if profile.kind != "unittest":
        sys.exit(2)
    selected = profile.inputs[0]
    if _check_path(Path.cwd().resolve(strict=True), selected):
        sys.exit(2)
    sys.exit(_worker(selected))
