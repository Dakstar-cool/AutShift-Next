# SPDX-License-Identifier: Apache-2.0
"""Time a finite adaptive batch with scripted edits, real Git, SQLite and unittest.

Run once per trusted scripts directory with Python 3.12+ -I -B. Each sample
has a fresh repository. Setup, submission, verification and cleanup are outside
the timed serve call. No Codex installation, account, network or psutil needed.
"""

import argparse
from contextlib import contextmanager
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import shutil
from statistics import median
import subprocess
import sys
import tempfile
from time import perf_counter
from types import SimpleNamespace
from unittest.mock import patch


DEFAULT = Path(__file__).resolve().parents[1] / "skills/autshift/scripts"
CHECK = "tests/test_value.py"
SPEC = """import unittest
import value

class Behavior(unittest.TestCase):
    def test_value(self):
        self.assertEqual(value.N, 2, 'private assertion detail')
"""


def require(condition, message):
    if not condition:
        raise RuntimeError(message)


class GitCalls:
    """Count direct Git launches from Python, including sources.git_candidate."""

    count = 0

    def audit(self, event, args):
        if event != "subprocess.Popen":
            return
        exe, argv = args[:2]
        if not exe:
            if isinstance(argv, str):  # Windows passes a rendered command line.
                exe = argv[1:].partition('"')[0] if argv.startswith('"') else argv.partition(" ")[0]
            else:
                exe = argv[0]
        if Path(os.fsdecode(exe)).name.casefold() in ("git", "git.exe"):
            self.count += 1


def prepare(repo):
    (repo / "tests").mkdir(parents=True)
    (repo / CHECK).write_bytes(SPEC.encode())
    (repo / "value.py").write_bytes(b"N = 0\n")
    env = {k: v for k, v in os.environ.items() if not k.upper().startswith("GIT_")}
    env.update(GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=os.devnull, GIT_ALLOW_PROTOCOL="")
    for args in (["init", "-q", "-b", "main"], ["add", "."], ["commit", "-qm", "base"]):
        subprocess.run(["git", "-c", "core.hooksPath=" + os.devnull, "-c", "user.name=Benchmark",
                        "-c", "user.email=bench@example.invalid", *args], cwd=repo, env=env,
                       capture_output=True, check=True, timeout=30)


def sample(root, options, git):
    import dispatcher
    import ledger
    import operations
    import test_runner
    import worktrees

    repo, db = root / "source", root / "queue.db"
    prepare(repo)
    base = worktrees.base(repo)
    brief, hint = root / "brief.txt", root / "hint.txt"
    brief.write_bytes(b"Implement the requested value.")
    hint.write_bytes(b"Keep the public name and correct its value.")
    with ledger.session(db, initialize=True) as store:
        store.apply(dict(v=1, plan=1, goal="value", tasks=[
            dict(id="value", priority=2, resources={"memory_mib": 512},
                 required=["check"], depends_on=[])]))

    def parse(*args):
        with patch.object(sys, "argv", ["dispatcher.py", "--db", str(db), *args]):
            return dispatcher.cli()

    dispatcher.run(parse(
        "submit-edit", "--task", "value", "--attempt", "first", "--model", "benchmark",
        "--plan", "1", "--cwd", str(repo), "--allow-file", "value.py", "--check", CHECK,
        "--prompt-file", str(brief), "--max-repairs", "1", "--repair-file", str(hint)))
    args = parse("serve", "--cwd", str(repo), "--codex", str(root / "unused"),
                 "--allow-edits", "--adaptive", "--jobs", "1", "--check-jobs", "1",
                 "--idle", str(options.idle), "--timeout", "45",
                 *(["--portable"] if os.name == "posix" else []),
                 *(["--drain"] if options.drain else []))
    dispatcher.check_limits(args)

    def snapshot(*_):
        return dict(time_utc=operations.stamp(), logical_cpus=os.cpu_count() or 1,
                    cpu_busy_percent_samples=[0, 0, 0], memory_mib={"available": 7000, "total": 8192})

    turns, checks = [], []
    model_seconds = 0.0

    @contextmanager
    def worker(launch):
        index = len(turns)
        proc = SimpleNamespace(limits=dict(cpu_percent=launch.cpu_percent, memory_mib=launch.memory_mib),
                               stdin=SimpleNamespace(close=lambda: None), wait=lambda timeout: 0)

        def start(thread, prompt):
            nonlocal model_seconds
            begin = perf_counter()
            source = launch.cwd / "value.py"
            turns.append((launch.cwd, source.read_text(encoding="utf-8"), prompt))
            source.write_bytes((b"N = 1\n", b"N = 2\n")[index])
            model_seconds += perf_counter() - begin
            return f"turn-{index}"

        yield proc, SimpleNamespace(catalog_model=lambda model: model, start=start,
                                    open=lambda *a, **kw: f"thread-{index}",
                                    wait=lambda *a: {"status": "completed", "text": "edited"})

    run_checks = test_runner.run

    def timed_checks(*args, **kwargs):
        begin = perf_counter()
        result = run_checks(*args, **kwargs)
        checks.append((perf_counter() - begin, result))
        return result

    with (patch.object(dispatcher, "worker", worker), patch.object(operations, "snapshot", snapshot),
          patch.object(test_runner, "run", timed_checks)):
        before = git.count
        start = perf_counter()
        stopped = dispatcher.serve(args)
        wall = perf_counter() - start
        end = datetime.now(timezone.utc)
        git_calls = git.count - before

    require(stopped["state"] == "stopped" and len(turns) == 2, "expected exactly two edits")
    if options.drain:
        require(stopped.get("exit_reason") == "empty", "dispatcher did not exit on an empty queue")
    require(turns[0][0] != turns[1][0] and [t[1] for t in turns] == ["N = 0\n", "N = 1\n"],
            "repair did not start in a fresh worktree from the failed snapshot")
    require(hint.read_text(encoding="utf-8") in turns[1][2] and "private assertion detail" not in turns[1][2],
            "unexpected repair instructions")
    require([(r["reason"], r["count"], r["skipped"]) for _, r in checks]
            == [("test_failed", 1, 0), ("passed", 1, 0)], "expected one failed and one passed check")
    first = dispatcher.run(parse("result", "--attempt", "first"))
    key = first["repair"]["latest"]
    last = dispatcher.run(parse("result", "--attempt", key))
    require(first["repair"]["reason"] == "superseded" and first["edit"]["checks"]["failed_check"] == CHECK
            and last["repair"]["attempts"] == ["first", key] and last["repair"]["reason"] == "passed"
            and last["edit"]["stage"] == "passed" and last["thread"] != first["thread"],
            "repair receipts do not match")
    with ledger.session(db, readonly=True) as store:
        events = store.db.execute("SELECT attempt,at FROM events WHERE action='edit_finished' ORDER BY seq")
        receipts = events.fetchall()
    require([r["attempt"] for r in receipts] == ["first", key] and worktrees.base(repo) == base,
            "unexpected final ledger or source checkout")
    # Event time is the UTC timestamp of the last edit receipt, just before commit.
    # This interval includes final bookkeeping and the dispatcher's idle wait.
    tail = (end - datetime.fromisoformat(receipts[-1]["at"])).total_seconds()
    check_seconds = sum(elapsed for elapsed, _ in checks)
    overhead = wall - check_seconds - model_seconds
    require(0 <= tail <= overhead + 0.05, "inconsistent wall and ledger clocks")
    return dict(wall_seconds=wall, check_seconds=check_seconds, model_seconds=model_seconds,
                overhead_seconds=overhead, exit_after_result_seconds=tail, git_calls=git_calls)


def main():
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument("--scripts", type=Path, default=DEFAULT, help="absolute trusted scripts directory")
    parser.add_argument("--drain", action="store_true", help="pass --drain to the selected dispatcher")
    parser.add_argument("--idle", type=int, default=5)
    parser.add_argument("--runs", type=int, default=1)
    options = parser.parse_args()
    if options.runs < 1 or not 1 <= options.idle <= 86400:
        parser.error("use positive --runs and --idle in 1..86400")
    if not options.scripts.is_absolute() or not (options.scripts / "dispatcher.py").is_file():
        parser.error("expected an absolute scripts directory containing dispatcher.py")
    if not shutil.which("git"):
        parser.error("Git is required")
    sys.path.insert(0, str(options.scripts.resolve(strict=True)))
    git = GitCalls()
    sys.addaudithook(git.audit)
    runs = []
    for _ in range(options.runs):
        with tempfile.TemporaryDirectory(prefix="as-batch-") as directory:
            runs.append(sample(Path(directory).resolve(), options, git))
    summary = {k: median(row[k] for row in runs) for k in runs[0]}
    print(json.dumps(dict(python=sys.version.split()[0], platform=sys.platform,
                          drain=options.drain, idle_seconds=options.idle, runs=runs, median=summary),
                     sort_keys=True, allow_nan=False))


if __name__ == "__main__":
    main()
