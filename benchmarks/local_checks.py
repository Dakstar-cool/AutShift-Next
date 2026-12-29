# SPDX-License-Identifier: Apache-2.0
"""Time the same independent unittest files with two trusted AutShift runners.

Use a quiescent checkout and tests suitable for simultaneous execution. Each
sample starts a fresh Python process. Only test_runner.run is timed, including
its isolated workers. No model or package installation is required.
"""

import argparse
import hashlib
import json
import os
from pathlib import Path
from statistics import median
import subprocess
import sys
from time import perf_counter


HERE = Path(__file__).resolve()
SIDES = ("baseline", "candidate")


def parse():
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    for side in SIDES:
        parser.add_argument("--" + side, type=Path, required=True, metavar="SCRIPTS")
    parser.add_argument("--cwd", type=Path, required=True, help="trusted checkout")
    parser.add_argument("--check", action="append", required=True, metavar="tests/test_NAME.py",
                        help="independent unittest file, repeat for each file")
    parser.add_argument("--pairs", type=int, default=5)
    parser.add_argument("--test-jobs", type=int, choices=range(1, 5), default=2,
                        help="maximum concurrent candidate workers")
    parser.add_argument("--cpu-percent", type=int, default=40)
    parser.add_argument("--memory-mib", type=int, default=1536)
    parser.add_argument("--timeout", type=int, default=120, help="seconds per batch")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--portable", action="store_true", help="accept POSIX groups without hard limits")
    mode.add_argument("--cgroup-root", type=Path, help="absolute delegated Linux cgroup v2 domain")
    parser.add_argument("--sample", choices=SIDES, help=argparse.SUPPRESS)
    args = parser.parse_args()
    width = min(args.test_jobs, len(args.check))
    if args.pairs < 1 or len(args.check) > 16 or not args.cwd.is_dir():
        parser.error("provide a trusted checkout, 1..16 checks and a positive pair count")
    if not (width <= args.cpu_percent <= 100 and width <= args.memory_mib <= 2**30
            and 1 <= args.timeout <= 86400):
        parser.error("allow positive CPU and memory per worker and a timeout of 1..86400 seconds")
    args.cwd = args.cwd.resolve(strict=True)
    for side in SIDES:
        path = getattr(args, side)
        if not (path / "test_runner.py").is_file():
            parser.error(f"missing test_runner.py in {side} scripts")
        setattr(args, side, path.resolve(strict=True))
    return args


def fingerprint(scripts):
    digest = hashlib.sha256()
    for path in sorted(scripts.glob("*.py")):
        digest.update(path.name.encode("utf-8") + b"\0")
        digest.update(hashlib.sha256(path.read_bytes()).digest())
    return digest.hexdigest()


def inputs(root, names, runner):
    hashes = []
    for name in names:
        if runner._check_path(root, name):
            raise ValueError("invalid test input")
        with (root / name).open("rb") as stream:
            hashes.append(hashlib.file_digest(stream, "sha256").hexdigest())
    return hashes


def observe(runner):
    """Capture each actual worker verdict, including its original file identity."""
    records = []
    # Older runners collect the result inside _one. New runners split the
    # launch and collection so multiple workers can run under one deadline.
    method = "_collect" if hasattr(runner, "_collect") else "_one"
    original = getattr(runner, method)

    def measured(*args, **kwargs):
        name = args[0].args[-1] if method == "_collect" else args[1]
        result = original(*args, **kwargs)
        records.append((name, result))
        return result

    setattr(runner, method, measured)
    return records


def sample(args):
    sys.path.insert(0, str(getattr(args, args.sample)))
    import build_profiles
    import dispatcher
    import test_runner

    candidate = args.sample == "candidate"
    args.jobs = min(args.test_jobs, len(args.check)) if candidate else 1
    dispatcher.check_limits(args)
    profiles = [build_profiles.parse(spec) for spec in test_runner.validate_tests(args.check)]
    if any(profile.kind != "unittest" for profile in profiles):
        raise ValueError("only unittest files can be compared")
    names = [profile.inputs[0] for profile in profiles]
    before = inputs(args.cwd, names, test_runner)
    records = observe(test_runner)
    options = {"test_jobs": args.test_jobs} if candidate else {}
    start = perf_counter()
    result = test_runner.run(args.cwd, args.check, args.cpu_percent, args.memory_mib, args.timeout,
                             cgroup_root=args.cgroup_root, **options)
    seconds = perf_counter() - start
    if before != inputs(args.cwd, names, test_runner):
        raise RuntimeError("test input changed")
    observed = dict(records)
    if len(records) != len(names) or set(observed) != set(names):
        raise RuntimeError("unexpected worker set")
    files = []
    for name, digest in zip(names, before, strict=True):
        reason, count, skipped = observed[name]
        if reason != "passed" or count < 1 or skipped < 0:
            raise RuntimeError("expected a successful check in each file")
        files.append(dict(sha256=digest, count=count, skipped=skipped))
    count = sum(row["count"] for row in files)
    skipped = sum(row["skipped"] for row in files)
    if result != dict(passed=True, reason="passed", count=count, skipped=skipped) or seconds <= 0:
        raise RuntimeError("inconsistent batch result")
    return dict(seconds=seconds, files=files, count=count, skipped=skipped)


def compare(args):
    def scripts():
        return {side: fingerprint(getattr(args, side)) for side in SIDES}

    before = scripts()
    runs, files = [], None
    for i in range(args.pairs):
        for side in (SIDES if i % 2 == 0 else SIDES[::-1]):
            command = [sys.executable, "-I", "-B", HERE, "--sample", side, *sys.argv[1:]]
            proc = subprocess.run(command, stdin=subprocess.DEVNULL, capture_output=True,
                                  creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
                                  timeout=args.timeout + 120)
            if proc.returncode:
                # Never echo project logs or the subprocess command line.
                print(f"{side} sample {i + 1} failed.", file=sys.stderr)
                raise RuntimeError("failed sample")
            row = json.loads(proc.stdout)
            current = row.pop("files")
            if scripts() != before or (files is not None and current != files):
                raise RuntimeError("scripts, tests or per-file counts changed")
            files = current
            runs.append(dict(pair=i + 1, side=side, **row))
    times = {s: median(r["seconds"] for r in runs if r["side"] == s) for s in SIDES}
    mode = "portable" if args.portable else "linux_cgroup_v2" if args.cgroup_root else "windows_job"
    return dict(python=sys.version.split()[0], platform=sys.platform, limit_mode=mode,
                cpu_percent=args.cpu_percent, memory_mib=args.memory_mib, timeout=args.timeout,
                test_jobs=args.test_jobs, pairs=args.pairs, scripts_sha256=before,
                files=files, runs=runs, median_seconds=times,
                reduction_percent=100 * (1 - times["candidate"] / times["baseline"]))


def main():
    try:
        args = parse()
        result = sample(args) if args.sample else compare(args)
        print(json.dumps(result, sort_keys=True, allow_nan=False))
    except Exception as exc:
        print(f"Local comparison failed ({type(exc).__name__}).", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
