# SPDX-License-Identifier: Apache-2.0
"""Compare fresh Codex App Server startup in two trusted AutShift scripts directories.

Use an installed, signed-in Codex and a trusted existing project. Each sample
checks the account, MCP configuration and requested visible model through the
selected dispatcher. It never opens a thread or sends a turn. "Cold" means a
fresh process. Filesystem, network and profile caches are left alone.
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
    parser.add_argument("--codex", type=Path, required=True, help="absolute installed executable path")
    parser.add_argument("--cwd", type=Path, required=True)
    parser.add_argument("--model", required=True, help="exact visible model ID")
    parser.add_argument("--pairs", type=int, default=5)
    parser.add_argument("--cpu-percent", type=int, default=40)
    parser.add_argument("--memory-mib", type=int, default=1536)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--portable", action="store_true")
    mode.add_argument("--cgroup-root", type=Path)
    parser.add_argument("--sample", choices=SIDES, help=argparse.SUPPRESS)
    args = parser.parse_args()
    if args.pairs < 1 or not args.model.strip():
        parser.error("use a positive pair count and a visible model ID")
    if not args.codex.is_absolute() or not args.codex.is_file() or not args.cwd.is_dir():
        parser.error("provide an installed Codex executable and an existing trusted project")
    args.cwd = args.cwd.resolve(strict=True)
    for side in SIDES:
        path = getattr(args, side)
        if not (path / "dispatcher.py").is_file():
            parser.error(f"missing dispatcher.py in {side} scripts")
        setattr(args, side, path.resolve(strict=True))
    return args


def sample(args):
    sys.path.insert(0, str(getattr(args, args.sample)))
    # Preload the worker's lazy imports in both versions before timing.
    import dispatcher
    import codex_api
    import process_host

    args.jobs, args.timeout = 1, 300
    dispatcher.check_worker(args)
    start = perf_counter()
    with dispatcher.worker(args) as (proc, client):
        selected = client.catalog_model(args.model)
        ready = perf_counter()
        proc.stdin.close()
        code = proc.wait(timeout=5)
    closed = perf_counter()
    if selected != args.model or code != 0:
        raise RuntimeError("model selection or graceful exit failed")
    launches = proc.autshift_starts
    if type(launches) is not int or launches < 1:
        raise RuntimeError("missing launch count")
    return dict(start_seconds=ready - start, close_seconds=closed - ready,
                total_seconds=closed - start, launches=launches)


def fingerprint(scripts):
    digest = hashlib.sha256()
    for path in sorted(scripts.glob("*.py")):
        digest.update(path.name.encode("utf-8") + b"\0")
        digest.update(hashlib.sha256(path.read_bytes()).digest())
    return digest.hexdigest()


def compare(args):
    before = {side: fingerprint(getattr(args, side)) for side in SIDES}
    runs = []
    for i in range(args.pairs):
        order = SIDES if i % 2 == 0 else SIDES[::-1]
        for side in order:
            command = [sys.executable, "-I", "-B", HERE, "--sample", side, *sys.argv[1:]]
            proc = subprocess.run(command, stdin=subprocess.DEVNULL, capture_output=True,
                                  creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0), timeout=600)
            if proc.returncode:
                # Never echo credentials, paths, RPC errors or raw subprocess output.
                raise RuntimeError(f"{side} sample {i + 1} failed")
            data = json.loads(proc.stdout)
            runs.append(dict(pair=i + 1, side=side, **data))
    if any(fingerprint(getattr(args, s)) != before[s] for s in SIDES):
        raise RuntimeError("scripts changed during comparison")
    fields = ("start_seconds", "close_seconds", "total_seconds", "launches")
    summaries = {side: {key: median(r[key] for r in runs if r["side"] == side) for key in fields}
                 for side in SIDES}
    mode = "portable" if args.portable else "linux_cgroup_v2" if args.cgroup_root else "windows_job"
    return dict(python=sys.version.split()[0], platform=sys.platform, model=args.model,
                pairs=args.pairs, cpu_percent=args.cpu_percent, memory_mib=args.memory_mib,
                limit_mode=mode, scripts_sha256=before, runs=runs, median=summaries)


def main():
    try:
        args = parse()
        result = sample(args) if args.sample else compare(args)
        print(json.dumps(result, sort_keys=True, allow_nan=False))
    except Exception as exc:
        # Do not publish exception messages from imported code or partial pairs.
        print(f"Server comparison failed ({type(exc).__name__}).", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
