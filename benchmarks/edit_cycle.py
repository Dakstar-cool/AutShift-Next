# SPDX-License-Identifier: Apache-2.0
"""Time a scripted edit from ledger creation through local Git integration.

Run with Python 3.12+ -I -B against trusted scripts and a private local lab.
Use separate on the baseline and combined on the candidate. Alternate the
order across pairs. Each sample has an independent checkout and database.
Only the model is simulated. Both test files must pass in both worktrees.
"""

from contextlib import contextmanager
import json
import os
from pathlib import Path
import sys
from types import SimpleNamespace


HERE = Path(__file__).resolve()
DEFAULT = HERE.parents[1] / "skills/autshift/scripts"
CHECKS = ["tests/test_value.py", "tests/test_double.py"]
BEFORE = b"N = 0\n"
AFTER = b"N = 2\n"
BRIEF = "Set N to 2 in value.py."
SPEC = """import unittest
import value

class Behavior(unittest.TestCase):
    def test_result(self):
        self.assertEqual(value.N * {factor}, {expected})
"""


def require(condition, message):
    if not condition:
        raise RuntimeError(message)


def invoke(scripts, action, argv):
    """Run inside each timed Python invocation. The parent starts the clock."""
    root = Path.cwd()
    sys.path.insert(0, scripts)
    stats = dict(git_calls=0, python_supervisors=0, tests=[], turns=0)

    def audit(event, args):
        if event != "subprocess.Popen":
            return
        exe, command = args[:2]
        if not exe:
            if isinstance(command, str):  # Windows passes a rendered command line.
                exe = command[1:].partition('"')[0] if command.startswith('"') else command.partition(" ")[0]
            else:
                exe = command[0]
        if os.path.basename(os.fsdecode(exe)).casefold() in ("git", "git.exe"):
            stats["git_calls"] += 1
        elif os.name == "posix" and exe == sys.executable and "--supervise" in command:
            stats["python_supervisors"] += 1
        else:
            raise RuntimeError("unexpected command in offline benchmark")

    @contextmanager
    def worker(args):
        proc = SimpleNamespace(limits=dict(cpu_percent=args.cpu_percent, memory_mib=args.memory_mib),
                               stdin=SimpleNamespace(close=lambda: None), wait=lambda timeout: 0)

        def start(thread, prompt):
            target = args.cwd.resolve(strict=True)
            require(target.parent == root and target.name.startswith("as-w-") and BRIEF in prompt,
                    "expected an isolated edit with the supplied brief")
            source = target / "value.py"
            require(not stats["turns"] and source.read_bytes() == BEFORE, "unexpected model request")
            stats["turns"] += 1
            source.write_bytes(AFTER)
            return "turn-1"

        yield proc, SimpleNamespace(catalog_model=lambda model: model, start=start,
                                    open=lambda *a, **kw: "thread-1",
                                    wait=lambda *a: {"status": "completed", "text": "edited"})

    sys.addaudithook(audit)
    if action == "init":
        import shift as cli
    else:
        import dispatcher as cli
        import process_host
        cli.worker = worker
        launch = process_host.limited_process

        @contextmanager
        def count_tests(command, cwd, *args, **kwargs):
            require(command[0] == sys.executable and "--worker" in command,
                    "expected Python unittest worker")
            with launch(command, cwd, *args, **kwargs) as proc:
                stats["tests"].append([str(cwd), command[-1]])
                yield proc

        process_host.limited_process = count_tests
    if action == "combined":
        import edit_cycle as cycle
        result = cycle.run(cycle.cli(argv))
    else:
        sys.argv = [cli.__file__, *argv]
        result = cli.run(cli.cli())
    print(json.dumps([result, stats], allow_nan=False))


def commands(root, mode):
    db = ["--db", root / "queue.db"]
    plan = root / "plan.json"
    cwd = ["--cwd", root / "source"]
    codex = ["--codex", root / ("codex.exe" if os.name == "nt" else "codex"), "--allow-edits"]
    attempt = ["--attempt", "edit1"]
    branch = ["--branch", "tested"]
    edit = [*attempt, "--task", "value", "--model", "benchmark", "--prompt-file", root / "brief.txt",
            "--allow-file", "value.py", "--check", CHECKS[0], "--check", CHECKS[1]]
    limits = ["--cpu-percent", "25", "--memory-mib", "2048", "--timeout", "45"]
    if os.name == "posix":
        limits.append("--portable")
    if mode == "combined":
        return {"combined": [*db, "--plan-file", plan, *cwd, *edit, *branch, *codex, *limits]}
    return {
        "init": [*db, "init", "--plan", plan],
        "submit-edit": [*db, "submit-edit", "--plan", "1", *cwd, *edit],
        "serve": [*db, "serve", *cwd, *codex, *limits, "--drain", "--jobs", "1", "--execution", "auto"],
        "result": [*db, "result", *attempt],
        "integrate": [*db, "integrate", *attempt, *branch, *limits],
    }


def sample(root, scripts, mode):
    import subprocess
    from time import perf_counter

    repo = root / "source"
    env = {k: v for k, v in os.environ.items() if not k.upper().startswith("GIT_")}
    env.update(GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=os.devnull, GIT_ALLOW_PROTOCOL="",
               GIT_AUTHOR_DATE="2001-01-01T00:00:00Z", GIT_COMMITTER_DATE="2001-01-01T00:00:00Z")

    def git(*args):
        command = ["git", "-c", "core.hooksPath=" + os.devnull, "-c", "user.name=Benchmark",
                   "-c", "user.email=bench@example.invalid", *args]
        return subprocess.run(command, cwd=repo, env=env, capture_output=True, check=True,
                              timeout=30, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0)).stdout.strip().decode("ascii")

    (repo / "tests").mkdir(parents=True)
    for i, name in enumerate(CHECKS, 1):
        (repo / name).write_bytes(SPEC.format(factor=i, expected=2 * i).encode())
    (repo / "value.py").write_bytes(BEFORE)
    git("init", "-q", "-b", "main")
    git("add", ".")
    git("commit", "-qm", "base")
    base = git("rev-parse", "HEAD")
    plan = dict(v=1, plan=1, goal="value", tasks=[dict(id="value", required=["check"],
                depends_on=[], priority=2, resources={"memory_mib": 512})])
    (root / "plan.json").write_bytes(json.dumps(plan).encode())
    (root / "brief.txt").write_bytes(BRIEF.encode())
    (root / ("codex.exe" if os.name == "nt" else "codex")).touch(mode=0o700)
    calls = {key: [sys.executable, "-I", "-B", HERE, "--invoke", scripts, key, *argv]
             for key, argv in commands(root, mode).items()}
    outputs, stages = {}, {}
    begin = start = perf_counter()
    for key, argv in calls.items():
        proc = subprocess.run(argv, cwd=root, env=env, capture_output=True, timeout=180,
                              creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        end = perf_counter()
        if proc.returncode:
            raise RuntimeError(f"{key} failed ({proc.returncode}): {proc.stderr.decode(errors='replace')}")
        outputs[key] = proc.stdout
        stages[key] = end - start
        start = end
    wall = end - begin

    # Validate outside the timed interval. Compare Git trees, independent of commit timestamps.
    receipts, counters = {}, []
    for key, raw in outputs.items():
        receipts[key], counts = json.loads(raw)
        counters.append(counts)
    if mode == "combined":
        combined = receipts["combined"]
        service, result, integration = combined["service"], combined["result"], combined["integration"]
    else:
        service, result, integration = receipts["serve"], receipts["result"], receipts["integrate"]
    edit = result["edit"]
    require(service["state"] == "stopped" and service["exit_reason"] == "empty"
            and result["execution"]["route"] == "direct" and edit["stage"] == "passed"
            and edit["files"] == ["value.py"] and edit["revision"] == base
            and sum(c["turns"] for c in counters) == 1, "unexpected worker result")
    require(integration and integration["stage"] == "integrated" and integration["attempts"] == ["edit1"]
            and integration["candidate"] == git("rev-parse", "refs/heads/autshift/tested")
            and integration["worktree"] != edit["worktree"], "unexpected integration")
    checks = dict(reason="passed", passed=True, count=2, skipped=0)
    tests = [entry for c in counters for entry in c["tests"]]
    require(all(r["checks"] == checks and r["tests"] == CHECKS for r in (edit, integration))
            and tests == [[r["worktree"], name] for r in (edit, integration) for name in CHECKS],
            "expected both unittest files in each isolated worktree")
    tree = git("rev-parse", integration["candidate"] + "^{tree}")
    require(tree == git("rev-parse", edit["snapshot"] + "^{tree}")
            and git("diff", "--name-only", base, tree) == "value.py"
            and git("show", tree + ":value.py") == AFTER.decode().strip()
            and git("rev-parse", "HEAD") == base and git("branch", "--show-current") == "main"
            and not git("status", "--porcelain"), "unexpected tree or source checkout")
    supervisors = sum(c["python_supervisors"] for c in counters)
    return dict(wall_seconds=wall, stages_seconds=stages, git_calls=sum(c["git_calls"] for c in counters),
                python_calls=len(calls) + len(tests) + supervisors, python_cli=len(calls),
                python_tests=len(tests), python_supervisors=supervisors, tree=tree,
                edit_checks=edit["checks"], integration_checks=integration["checks"])


def main():
    import argparse
    import shutil
    from statistics import median
    import tempfile

    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument("--scripts", type=Path, default=DEFAULT)
    parser.add_argument("--mode", choices=("separate", "combined"), required=True)
    parser.add_argument("--lab", type=Path, help="parent of temporary sample directories")
    parser.add_argument("--runs", type=int, default=1)
    options = parser.parse_args()
    scripts = options.scripts.resolve(strict=True)
    needed = ["dispatcher.py", "shift.py"] + (["edit_cycle.py"] if options.mode == "combined" else [])
    if options.runs < 1 or not shutil.which("git") or not all((scripts / n).is_file() for n in needed):
        parser.error("expected a positive run count, Git and a trusted scripts directory")
    if options.lab is not None:
        options.lab.mkdir(parents=True, exist_ok=True)
    runs = []
    for _ in range(options.runs):
        with tempfile.TemporaryDirectory(prefix="as-cycle-", dir=options.lab) as directory:
            runs.append(sample(Path(directory).resolve(), scripts, options.mode))
    require(len({row["tree"] for row in runs}) == 1, "inconsistent final trees")
    summary = {k: median(row[k] for row in runs) for k, v in runs[0].items() if isinstance(v, (int, float))}
    print(json.dumps(dict(mode=options.mode, python=sys.version.split()[0], platform=sys.platform,
                          checks=CHECKS, runs=runs, median=summary), sort_keys=True, allow_nan=False))


if __name__ == "__main__":
    if sys.argv[1:2] == ["--invoke"]:
        invoke(sys.argv[2], sys.argv[3], sys.argv[4:])
    else:
        main()
