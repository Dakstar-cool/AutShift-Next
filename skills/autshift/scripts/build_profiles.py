# SPDX-License-Identifier: Apache-2.0
"""Closed build/test profiles for trusted code. No user command templates."""

from dataclasses import dataclass
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
import time
from xml.etree import ElementTree

import native_profiles
import process_host


# Only these profiles identify exact test inputs and distinguish observed failures.
REPAIR_PROFILES = ("unittest", "pytest", "node")
_FILE = re.compile(r"(?:[a-zA-Z0-9_][a-zA-Z0-9_-]*/)*[a-zA-Z0-9_][a-zA-Z0-9_.-]*")
_DEVICE = re.compile(r"con|prn|aux|nul|(?:com|lpt)[0-9]", re.I)
_GRADLE = re.compile(
    r"(?P<modules>(?:[A-Za-z0-9_][A-Za-z0-9_-]*:)*)"
    r"(?P<task>test(?:[A-Z][A-Za-z0-9_]*)?)"
    r"(?:#(?P<selector>[A-Za-z_][A-Za-z0-9_]*(?:\.[A-Za-z_][A-Za-z0-9_]*)*))?"
)
_MANIFESTS = {"go": ("go.mod",), "cargo": ("Cargo.toml", "Cargo.lock"),
              "ctest": ("CMakeLists.txt",)}
_WRAPPER = "gradle/wrapper/gradle-wrapper.jar"
_REPORT_BYTES = 16 * 1024 * 1024


@dataclass(frozen=True)
class Profile:
    kind: str
    inputs: tuple[str, ...]
    task: str = ""
    selector: str = ""


def parse(spec: str) -> Profile:
    if not isinstance(spec, str) or len(spec) > 512:
        raise ValueError("invalid check")
    if spec in _MANIFESTS:
        return Profile(spec, _MANIFESTS[spec])
    kind, sep, target = spec.partition(":")
    if not sep or kind == "unittest":
        name = target if sep else spec
        if re.fullmatch(r"tests/(?:[A-Za-z0-9_-]+/)*test_[A-Za-z0-9_-]+\.py", name):
            if not any(_DEVICE.fullmatch(p) for p in name.split("/")):
                return Profile("unittest", (name,))
            raise ValueError("invalid device name")
        else:
            raise ValueError("expected tests/.../test_name.py or a named check")
    if kind == "gradle":
        task = _GRADLE.fullmatch(target)
        if task and not any(_DEVICE.fullmatch(p) for p in task["modules"].split(":")):
            return Profile(kind, (_WRAPPER, "gradle/wrapper/gradle-wrapper.properties"),
                           task["modules"] + task["task"], task["selector"] or "")
    else:
        suffixes = {"pytest": (".py",), "node": (".js", ".cjs", ".mjs")}
        if (kind in suffixes and target.endswith(suffixes[kind]) and _FILE.fullmatch(target)
                and not any(_DEVICE.fullmatch(p.split(".")[0]) for p in target.split("/"))):
            return Profile(kind, (target,))
    raise ValueError("expected unittest, pytest, node, gradle, ctest, go or cargo check")


def _documents(files):
    """Bound total XML and reject linked reports, DTDs and wide encodings."""
    budget = _REPORT_BYTES
    for report in files:
        if (report.is_symlink() or not report.is_file() or report.stat().st_nlink != 1
                or report.stat().st_size > budget):
            raise ValueError("unsafe report")
        with report.open("rb") as stream:
            raw = stream.read(budget + 1)
        budget -= len(raw)
        if budget < 0 or b"<!DOCTYPE" in raw or b"\0" in raw:
            raise ValueError("unsupported report")
        document = ElementTree.fromstring(raw)
        if document.tag not in ("testsuite", "testsuites"):
            raise ValueError("unknown report")
        yield document


def junit(files):
    """Count real cases, excluding skips as evidence. Only a clean report proves a pass."""
    count = skipped = 0
    try:
        for document in _documents(files):
            for node in document.iter():
                if node.tag in ("error", "failure"):
                    return "test_failed", 0, 0
                if node.tag in ("testsuite", "testsuites"):
                    if int(node.get("failures", "0")) or int(node.get("errors", "0")):
                        return "test_failed", 0, 0
                if node.tag == "testcase":
                    count += 1
                    if node.find("skipped") is not None or node.get("status", "").lower() in (
                            "notrun", "disabled", "skipped"):
                        skipped += 1
    except (ElementTree.ParseError, OSError, LookupError, ValueError):
        return "runner_error", 0, 0
    return ("passed" if count > skipped else "all_skipped" if count else "no_tests"), count, skipped


def _pytest_result(code, report):
    """Use a fresh private report. Exit 1 alone also covers fixture errors."""
    if code == 0:
        return junit([report])
    if code == 5:
        return "no_tests", 0, 0
    invalid = ("test_error", 0, 0)
    if code != 1:
        return invalid
    try:
        document, = _documents([report])
        # Pytest writes one suite. Count actual failures attached to runnable
        # cases, rejecting mixed setup, collection or teardown errors.
        suite = document
        if document.tag == "testsuites":
            suite, = document
        if (suite.tag != "testsuite" or suite.find(".//testsuite") is not None
                or document.find(".//error") is not None):
            return invalid
        cases = suite.findall("testcase")
        if len(cases) != len(document.findall(".//testcase")):
            return invalid
        failures = skipped = 0
        for case in cases:
            if case.get("status", "run") != "run":
                return invalid
            fail, skip = len(case.findall("failure")), len(case.findall("skipped"))
            if fail + skip > 1:
                return invalid
            failures += fail
            skipped += skip
        if (not failures or failures != len(document.findall(".//failure"))
                or skipped != len(document.findall(".//skipped"))):
            return invalid
        counts = dict(tests=len(cases), skipped=skipped, failures=failures, errors=0)
        for node in (document, suite):
            if any(int(node.get(key, value)) != value for key, value in counts.items()):
                return invalid
        return "test_failed", len(cases), skipped
    except (ElementTree.ParseError, OSError, LookupError, ValueError):
        return invalid


def _node_result(code, raw):
    frame = re.fullmatch(rb"([0-9]{1,9}) ([0-9]{1,9}) ([0-9]{1,9})", raw)
    if frame:
        count, skipped, failures = map(int, frame.groups())
        if code == 1 and 0 < failures <= count - skipped:
            return "test_failed", count, skipped
        if code == 0 and not failures and skipped <= count:
            return ("passed" if count > skipped else "all_skipped" if count else "no_tests",
                    count, skipped)
    return "runner_error", 0, 0


def _reports(root, task):
    *modules, name = task.split(":")
    folder = root
    for component in (*modules, "build", "test-results", name):
        folder /= component
        if folder.is_symlink() or folder.is_junction():
            raise ValueError("linked report path")
    reports = {}
    for path in folder.glob("TEST-*.xml"):
        if path.is_symlink() or not path.is_file() or path.stat().st_nlink != 1:
            raise ValueError("unsafe report")
        stat = path.stat()
        reports[path] = stat.st_ino, stat.st_mtime_ns, stat.st_size
    return reports


def _gradle(root, profile, execute):
    previous = _reports(root, profile.task)
    selector = ["--tests", profile.selector] if profile.selector else []
    code, _ = execute("java", "-Xmx64m", "-Xms64m", "-Dorg.gradle.appname=gradlew",
                      "-jar", str(root / _WRAPPER), "--offline", "--no-daemon",
                      "--no-parallel", "--console=plain", "--max-workers=1",
                      "--dependency-verification=strict", "--no-build-cache",
                      "-Pkotlin.compiler.execution.strategy=in-process",
                      ":" + profile.task, "--rerun", *selector)
    if code:
        return "test_failed", 0, 0
    fresh = [path for path, stamp in _reports(root, profile.task).items()
             if previous.get(path) != stamp]
    return junit(fresh)


def _tool(command, root):
    if command == "python":
        return sys.executable
    found = shutil.which(command)
    if not found or not Path(found).is_absolute():
        raise FileNotFoundError(command)
    path = Path(found)
    if path.resolve(strict=True).is_relative_to(root) or (os.name == "nt" and path.suffix.lower() != ".exe"):
        raise ValueError("install the native tool outside the checkout")
    # Keep the executable name for multicall binaries such as rustup's cargo proxy.
    return str(path)


def run(root, profile, cpu_percent, memory_mib, deadline, cgroup_root=None):
    def execute(tool, *args):
        argv = [_tool(tool, root), *args]
        if deadline <= time.monotonic():
            raise subprocess.TimeoutExpired(argv, 0)
        with process_host.limited_process(argv, root, cpu_percent, memory_mib, merge_stderr=True,
                                          cgroup_root=cgroup_root) as proc:
            proc.stdin.close()
            return process_host.capture_tail(proc, max(0, deadline - time.monotonic()))

    try:
        if profile.kind == "gradle":
            return _gradle(root, profile, execute)
        with tempfile.TemporaryDirectory(prefix="autshift-check-") as directory:
            scratch = Path(directory).resolve()
            report = scratch / "result.xml"
            if profile.kind == "pytest":
                worker = Path(__file__).resolve().with_name("pytest_worker.py")
                code, _ = execute("python", "-I", "-B", str(worker), "-p", "no:cacheprovider",
                                  "-q", "--junitxml=" + str(report), "--", profile.inputs[0])
                return _pytest_result(code, report)
            if profile.kind == "node":
                code, raw = execute("node", str(Path(__file__).with_name("node_tests.cjs").resolve()),
                                    profile.inputs[0])
                return _node_result(code, raw)
            return native_profiles.run(profile.kind, scratch, execute, junit)
    except FileNotFoundError:
        return "tool_missing", 0, 0
