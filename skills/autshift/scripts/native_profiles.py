# SPDX-License-Identifier: Apache-2.0
"""Fixed native test commands for trusted projects. Never return compiler or test output."""

import json
from pathlib import Path
import re


_TAIL_LIMIT = 256 * 1024
_INVALID = ("runner_error", 0, 0)
_CARGO_START = re.compile(rb"running ([0-9]{1,9}) tests?")
_CARGO_END = re.compile(
    rb"test result: (ok|FAILED)\. ([0-9]{1,9}) passed; ([0-9]{1,9}) failed; "
    rb"([0-9]{1,9}) ignored; ([0-9]{1,9}) measured; [0-9]+ filtered out"
    rb"(?:; finished in [^\r\n]+)?"
)


def _summary(count, skipped):
    if not count:
        return "no_tests", 0, 0
    return ("all_skipped" if skipped == count else "passed"), count, skipped


def _ctest(scratch, execute, junit):
    build = str(scratch / "build")
    report = scratch / "tests.xml"
    for args in (
        ("-S", ".", "-B", build, "-DCMAKE_BUILD_TYPE=Debug", "-DFETCHCONTENT_FULLY_DISCONNECTED=ON"),
        ("--build", build, "--config", "Debug", "--parallel", "1"),
    ):
        code, _ = execute("cmake", *args)
        if code:
            return "build_failed", 0, 0
    code, _ = execute("ctest", "--test-dir", build, "-C", "Debug", "--parallel", "1",
                      "--output-junit", str(report))
    reason, count, skipped = junit([report])
    if code and reason == "passed":
        reason = "test_failed"
    return reason, count, skipped


def _go(code, data):
    # Events from different packages can interleave. A package pass alone proves
    # nothing about the number of tests, and an output string is never an event.
    packages = set()
    running = {}  # (package, test) -> whether the test is still a leaf
    count = skipped = 0
    failed = build_failed = False
    try:
        for line in data.splitlines():
            event = json.loads(line)
            if not isinstance(event, dict):
                return _INVALID
            action = event.get("Action")
            if action in ("build-output", "build-fail"):
                build_failed |= action == "build-fail"
                continue
            package, test = event.get("Package"), event.get("Test")
            if not isinstance(package, str) or not package:
                return _INVALID
            if action == "start" and not test:
                packages.add(package)
                continue
            if package not in packages:
                return _INVALID
            if action in ("output", "pause", "cont", "bench"):
                continue
            if test is None:
                if action not in ("pass", "fail", "skip"):
                    return _INVALID
                packages.remove(package)
                build_failed |= bool(event.get("FailedBuild"))
                failed |= action == "fail"
                continue
            if not isinstance(test, str) or not test:
                return _INVALID
            key = (package, test)
            if action == "run" and key not in running:
                # Go emits a result for each enclosing test. A passing parent
                # must not turn a suite of skipped subtests into a success.
                if "/" in test:
                    for owner, name in running:
                        if owner == package and test.startswith(name + "/"):
                            running[owner, name] = False
                running[key] = True
            elif action in ("pass", "skip", "fail") and key in running:
                if running.pop(key):
                    count += 1
                    skipped += action == "skip"
                failed |= action == "fail"
            else:
                return _INVALID
    except (ValueError, RecursionError):
        # Older Go versions may write compiler diagnostics outside the JSON stream.
        return ("build_failed", 0, 0) if code and not count else _INVALID
    if build_failed or (code and not count and not running):
        return "build_failed", count, skipped
    if code or failed:
        return "test_failed", count, skipped
    if running or packages or not data:
        return _INVALID
    return _summary(count, skipped)


def _cargo(code, data):
    # Stable libtest emits one summary per target, including ignored tests and
    # separate doctest targets. Require complete, matching start and end records.
    expected = None
    count = skipped = 0
    failed = complete = False
    for line in data.splitlines():
        if start := _CARGO_START.fullmatch(line):
            if expected is not None:
                return _INVALID
            expected = int(start[1])
        elif line.startswith(b"test result:"):
            result = _CARGO_END.fullmatch(line)
            if not result:
                return _INVALID
            passed, failures, ignored, measured = map(int, result.groups()[1:])
            if expected != passed + failures + ignored + measured:
                return _INVALID
            count += passed + failures + ignored
            skipped += ignored
            failed |= result[1] == b"FAILED" or failures > 0
            complete = True
            expected = None
    if code and not complete and expected is None:
        return "build_failed", 0, 0
    if code or failed:
        return "test_failed", count, skipped
    if expected is not None or not complete:
        return _INVALID
    return _summary(count, skipped)


def run(kind: str, scratch: Path, execute, junit) -> tuple[str, int, int]:
    """Use the caller's bounded executor, working directory and report reader."""
    if kind == "ctest":
        return _ctest(scratch, execute, junit)
    if kind == "go":
        code, data = execute("go", "test", "-mod=readonly", "-json", "-count=1", "./...")
    elif kind == "cargo":
        code, data = execute("cargo", "test", "--frozen", "--target-dir", str(scratch / "target"))
    else:
        raise ValueError("unsupported native test profile")
    # Exactly a full tail is indistinguishable from truncated output.
    if len(data) >= _TAIL_LIMIT:
        return _INVALID
    return _go(code, data) if kind == "go" else _cargo(code, data)
