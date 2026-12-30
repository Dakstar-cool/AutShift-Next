# SPDX-License-Identifier: Apache-2.0
"""Matched, disposable Codex trials on a trusted frozen Python corpus. No live default."""

import argparse
import hashlib
import json
import os
from pathlib import Path
import platform
import re
import sys
import tempfile
import time
from datetime import datetime, timezone

HERE = Path(__file__).resolve().parent
SCRIPTS = HERE.parent / "skills/autshift/scripts"
sys.path[:0] = [str(SCRIPTS), str(HERE)]

import account_budget
import dispatcher
import trial_arms
import trial_meter
import trial_report
import trial_suite


# Each arm occupies each position once; each directed adjacency appears once.
ORDER = (("plain", "night", "hybrid", "autonomous"),
         ("night", "autonomous", "plain", "hybrid"),
         ("autonomous", "hybrid", "night", "plain"),
         ("hybrid", "plain", "autonomous", "night"))


def options(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument("--suite", type=Path, required=True, help="directory with suite.json")
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--live", action="store_true", help="allow real Codex calls and trusted test execution")
    mode.add_argument("--calibrate-only", action="store_true", help="run trusted controls without Codex")
    parser.add_argument("--output", type=Path, help="new directory outside the suite")
    parser.add_argument("--model")
    parser.add_argument("--codex", type=Path)
    parser.add_argument("--effort", choices=("low", "medium", "high"), default="low")
    parser.add_argument("--rounds", default=4, type=int)
    parser.add_argument("--budget-s", default=900, type=int, help="deadline for the entire arm, in seconds")
    parser.add_argument("--timeout", default=240, type=int, help="timeout per turn, in seconds")
    parser.add_argument("--portable", action="store_true", help="accept POSIX process groups without hard limits")
    args = parser.parse_args(argv)
    if not 1 <= args.rounds <= 12 or not 1 <= args.timeout <= args.budget_s <= 86400:
        parser.error("require 1..12 rounds and 1 <= timeout <= budget-s <= 86400")
    if args.portable != (os.name == "posix"):
        parser.error("pass --portable on Linux/macOS only")
    if args.live:
        if (not args.output or not args.codex or not args.codex.is_absolute()
                or not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_.-]{0,95}", args.model or "")):
            parser.error("--live requires --output, --model and an absolute --codex path")
        if os.environ.get("GITHUB_ACTIONS"):
            parser.error("no live sessions on GitHub Actions")
    return args


def probe(repo, args):
    config = dispatcher.cli(["capacity", "--profile", "hybrid", "--codex", str(args.codex),
                             "--cwd", str(repo), *trial_arms.flags(args)])
    dispatcher.check_worker(config)
    return account_budget.read(config)


def measure(arm, number, suite, args, counts, expected_base, simulated):
    row = dict(arm=arm, round=number, started_utc=datetime.now(timezone.utc).isoformat(),
               status="ok", attempts=0, failures=0, regressions=0,
               interventions=0, human_minutes=None, accepted=[], usage=None, wait_s=None,
               quota_min_pct=None, wall_s=0, checks={})
    with tempfile.TemporaryDirectory(prefix="trial-") as tmp:
        repo = Path(tmp).resolve() / "repo"
        row["base"] = trial_arms.prepare(repo, suite)
        if expected_base and expected_base != row["base"]:
            raise RuntimeError("seed commit mismatch")
        before = probe(repo, args)
        row["quota_before_pct"] = before["remaining_percent"]
        trial_arms.minimum(row, row["quota_before_pct"])
        if not trial_arms.available(before, args.model, 50):
            row["status"] = "quota"
            return row
        dispatch = trial_arms.plain if arm == "plain" else trial_arms.shift
        with trial_meter.Meter(suite.seed[suite.tasks[0].file]) as meter:
            try:
                changes, passed = dispatch(repo, suite, args, row, meter.started + args.budget_s)
                row["integrated"] = [t.id for t in passed]
                if passed:
                    trial_suite.accept(suite, changes, passed, counts, row)
            except Exception as exc:
                if simulated:
                    raise
                row["status"] = "timeout" if isinstance(exc, TimeoutError) else "failed"
                row["error_type"] = type(exc).__name__
                row["usage"] = None
        row.update(meter.metrics())
        if meter.wall > args.budget_s:
            row["status"] = "timeout"
            row["late"] = row["accepted"]
            row["accepted"] = []
        row["failures"] = max(0, row["attempts"] - len(row["accepted"]))
        if row["status"] == "ok" and len(row["accepted"]) != len(suite.tasks):
            row["status"] = "failed"
        after = probe(repo, args)
        row["quota_after_pct"] = after["remaining_percent"]
        trial_arms.minimum(row, row["quota_after_pct"])
        row["hold"] = not trial_arms.available(after, args.model, 50)
    return row


def save(out, data):
    results = dict(data, summary=trial_report.summary(data))
    for name, value in (("results.json", json.dumps(results, ensure_ascii=False, indent=2, allow_nan=False)),
                        ("comparison.ru.md", trial_report.markdown(data))):
        temp = out / (name + ".tmp")
        temp.write_text(value, encoding="utf-8")
        temp.replace(out / name)


def code_digest():
    digest = hashlib.sha256()
    for path in sorted([*SCRIPTS.glob("*.py"), *HERE.glob("trial_*.py"), HERE / "plain_codex.py",
                        HERE / "shift_trials.py"]):
        digest.update(path.name.encode() + b"\0" + hashlib.sha256(path.read_bytes()).digest())
    return digest.hexdigest()


def compare(args, suite, *, simulated=False):
    if not simulated and not args.live:
        raise ValueError("live calls require explicit opt-in")
    out = args.output.resolve()
    if out.is_relative_to(args.suite.resolve()) or out.is_relative_to(HERE.parent):
        raise ValueError("keep reports outside the suite and source checkout")
    out.mkdir(mode=0o700, exist_ok=False)
    data = dict(suite=suite.name, simulated=simulated, model=args.model, effort=args.effort,
                tasks=[t.id for t in suite.tasks], rounds=args.rounds, budget_s=args.budget_s,
                timeout_s=args.timeout, fingerprint=suite.fingerprint, code_sha256=code_digest(),
                os=platform.system(), arch=platform.machine(), python=platform.python_version(),
                limit_mode="portable" if args.portable else "windows_job",
                runs=[], complete=False, calibration=trial_suite.calibrate(suite))
    save(out, data)
    for index in range(args.rounds):
        for arm in ORDER[index % 4]:
            print(f"round {index + 1}/{args.rounds} {arm}", flush=True)
            row = measure(arm, index + 1, suite, args, data["calibration"],
                          data["runs"][0]["base"] if data["runs"] else None, simulated)
            data["runs"].append(row)
            # Never repeat an ambiguous turn or work through unknown/depleted quota.
            more = len(data["runs"]) < args.rounds * len(ORDER[0])
            if row["status"] == "quota" or (more and row.get("hold")) or row.get("error_type"):
                data["stop"] = "quota" if row["status"] == "quota" or row.get("hold") else "exception"
                save(out, data)
                return data
            save(out, data)
    data["complete"] = True
    save(out, data)
    return data


def main():
    args = options()
    for key in list(os.environ):
        if key.upper().startswith(("AUTPLAY_", "GIT_")):
            del os.environ[key]
    suite = trial_suite.load(args.suite)
    if args.calibrate_only:
        print(json.dumps(dict(fingerprint=suite.fingerprint, checks=trial_suite.calibrate(suite))))
        return 0
    if dispatcher.operations.resources.psutil is None:
        raise RuntimeError("live comparisons require psutil in the active interpreter")
    data = compare(args, suite)
    print("report", args.output.resolve() / "comparison.ru.md")
    if not data["complete"]:
        print("stopped", data["stop"])
        return 2
    return 0 if all(row["status"] == "ok" for row in data["runs"]) else 1


if __name__ == "__main__":
    sys.exit(main())
