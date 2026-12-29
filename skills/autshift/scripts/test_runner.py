# SPDX-License-Identifier: Apache-2.0
"""Run explicit checks in a trusted, quiescent worktree as the operator."""

import os
from pathlib import Path
import struct
import sys

if __name__ == "__main__":
    import importlib.util
    import unittest

    sys.path.insert(0, str(Path(__file__).resolve().parent))
    import unittest_paths
else:
    from contextlib import ExitStack
    import subprocess
    import time

    import build_profiles
    import process_host


_REASONS = ("passed", "no_tests", "all_skipped", "no_passes", "test_failed", "test_error")
_FRAME = struct.Struct("<BII")  # reason index, tests run and skips. Never transport test output.


def _profiles(tests):
    if not isinstance(tests, list) or not 1 <= len(tests) <= 16:
        raise ValueError("specify 1 to 16 checks")
    seen = set()
    profiles = []
    for name in tests:
        profile = build_profiles.parse(name)
        key = (profile.kind, tuple(p.casefold() for p in profile.inputs),
               profile.task.casefold(), profile.selector.casefold())
        if key in seen:
            raise ValueError("duplicate check")
        seen.add(key)
        profiles.append(profile)
    return profiles


def validate_tests(tests: list[str], *, test_jobs=1) -> list[str]:
    """Validate profiles before reserving work. Preserve legacy path spellings."""
    _job_count(_profiles(tests), test_jobs)
    return list(tests)


def job_options(jobs):
    return {"test_jobs": jobs} if jobs != 1 else {}


def _job_count(profiles, test_jobs):
    if type(test_jobs) is not int or not 1 <= test_jobs <= 4:
        raise ValueError("expected 1..4 test jobs")
    if test_jobs > 1 and any(p.kind != "unittest" for p in profiles):
        raise ValueError("multiple test jobs require independent unittest files")
    return min(test_jobs, len(profiles))


def _width(profiles, test_jobs, cpu_percent, memory_mib):
    width = _job_count(profiles, test_jobs)
    if (type(cpu_percent) is not int or not width <= cpu_percent <= 100
            or type(memory_mib) is not int or memory_mib < width):
        raise ValueError("invalid test limits, allow at least 1% CPU and 1 MiB per concurrent test")
    return width


def validate_jobs(tests, test_jobs, cpu_percent, memory_mib):
    """Check the selected profiles and budget before reserving work."""
    return _width(_profiles(tests), test_jobs, cpu_percent, memory_mib)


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
    class _Result(unittest.TestResult):
        successes = 0

        def addSuccess(self, test):
            super().addSuccess(test)
            self.successes += 1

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


def _launch(root, name, cpu_percent, memory_mib, cgroup_root):
    argv = [sys.executable, "-I", "-B", str(Path(__file__).resolve()), "--worker", name]
    return process_host.limited_process(argv, root, cpu_percent, memory_mib, cgroup_root=cgroup_root)


def _collect(proc, deadline):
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


def _one(root, name, cpu_percent, memory_mib, deadline, cgroup_root):
    with _launch(root, name, cpu_percent, memory_mib, cgroup_root) as proc:
        proc.stdin.close()
        return _collect(proc, deadline)


def _wave(root, profiles, cpu_percent, memory_mib, deadline, cgroup_root):
    """Each child has its own process tree, quota and tiny bounded result frame."""
    size = len(profiles)
    with ExitStack() as stack:
        running = []
        for profile in profiles:
            for name in profile.inputs:
                if issue := _check_path(root, name):
                    return [(issue, 0, 0)]
            if time.monotonic() >= deadline:
                return [("timeout", 0, 0)]
            if size == 1:
                if profile.kind == "unittest":
                    return [_one(root, profile.inputs[0], cpu_percent, memory_mib, deadline, cgroup_root)]
                return [build_profiles.run(root, profile, cpu_percent, memory_mib, deadline, cgroup_root)]
            proc = stack.enter_context(_launch(root, profile.inputs[0], cpu_percent // size,
                                               memory_mib // size, cgroup_root))
            proc.stdin.close()
            running.append(proc)
        # All are already executing. Waiting in input order makes failure
        # selection reproducible. Closing the stack reaps every child on error.
        return [_collect(proc, deadline) for proc in running]


def run(cwd: Path, tests: list[str], cpu_percent: int, memory_mib: int, timeout: int,
        *, cgroup_root=None, identify_failure=False, test_jobs=1) -> dict:
    """Run explicit profiles under a shared deadline. Stop after the first failed wave."""
    profiles = _profiles(tests)
    width = _width(profiles, test_jobs, cpu_percent, memory_mib)
    if type(timeout) is not int or not 1 <= timeout <= 86400:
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
        for offset in range(0, len(profiles), width):
            batch = profiles[offset:offset + width]
            results = _wave(root, batch, cpu_percent, memory_mib, deadline, cgroup_root)
            count += sum(ran for _, ran, _ in results)
            skipped += sum(ignored for _, _, ignored in results)
            if time.monotonic() > deadline:
                return summary("timeout")
            for index, (reason, ran, ignored) in enumerate(results):
                if reason == "passed":
                    continue
                # Never authorize repair if a sibling's result is inconclusive.
                if (identify_failure and reason == "test_failed" and ran > ignored >= 0
                        and batch[index].kind in build_profiles.REPAIR_PROFILES
                        and all(kind in ("passed", "test_failed") and n > s >= 0
                                for kind, n, s in results)):
                    return summary(reason) | {"failed_check": tests[offset + index]}
                return summary(reason)
    except subprocess.TimeoutExpired:
        return summary("timeout")
    except (OSError, RuntimeError, ValueError, OverflowError):
        return summary("runner_error")
    return summary("passed")


if __name__ == "__main__":
    if len(sys.argv) != 3 or sys.argv[1] != "--worker":
        sys.exit(2)
    try:
        selected = unittest_paths.parse(sys.argv[2])
    except ValueError:
        sys.exit(2)
    if _check_path(Path.cwd().resolve(strict=True), selected):
        sys.exit(2)
    sys.exit(_worker(selected))
