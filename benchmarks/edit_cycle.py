# SPDX-License-Identifier: Apache-2.0
"""Time a scripted edit from ledger creation through local Git integration.

Run with Python 3.12+ -I -B against trusted scripts and a private local lab.
Use --mode combined --baseline OLD --candidate NEW --pairs 5 for alternating
pairs, or --mode separate|combined --scripts DIR for single-version runs.
Each sample has an independent checkout and database.
Only the model is simulated. Both test files must pass in both worktrees.
For paired runs, git_by_command counts direct launches and git_seconds
includes process startup, waiting and output collection for those commands.
Add --files 4096 to paired runs for a deterministic 4096-file checkout and
disjoint checkout, snapshot and source inspection timings. linked_seconds
is contained in checkout_seconds, and snapshot_git_seconds_by_command breaks
down Git time within the snapshot. non_checkout_seconds excludes both
checkouts and the two test batches from total wall time.
"""

from contextlib import contextmanager, nullcontext
import json
import os
from pathlib import Path
import sys
from types import SimpleNamespace


HERE = Path(__file__).resolve()
DEFAULT = HERE.parents[1] / "skills/autshift/scripts"
SIDES = ("baseline", "candidate")
PHASES = ("prepare", "edit_and_check", "integration")
GIT_COMMANDS = frozenset("""
    add cat-file check-ref-format checkout-index cherry-pick commit-tree config diff
    diff-index diff-tree for-each-ref ls-files ls-tree merge-base merge-tree read-tree
    rev-parse show-ref status symbolic-ref update-index update-ref worktree write-tree
""".split())
CHECKS = ["tests/test_value.py", "tests/test_double.py"]
MIN_FILES = 1 + len(CHECKS)
MAX_FILES = 16384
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


def git_launch(executable, command):
    """Only recover the executable from a Windows Popen audit string."""
    if not executable:
        if isinstance(command, str):
            executable = command[1:].partition('"')[0] if command.startswith('"') else command.partition(" ")[0]
        else:
            executable = command[0]
    return os.path.basename(os.fsdecode(executable)).casefold() in ("git", "git.exe")


def git_command(command):
    """Classify Git's argv before Windows renders it. Only report known subcommands."""
    if not isinstance(command, (list, tuple)) or not command:
        return None
    if not git_launch(None, command):
        return None
    tokens = iter(command[1:])
    for token in tokens:
        name = os.fsdecode(token)
        if name in ("-C", "-c"):
            next(tokens, None)  # A directory or config value can itself look like a subcommand.
        elif name not in ("--no-pager", "--no-optional-locks", "--literal-pathspecs"):
            return name if name in GIT_COMMANDS else "other"
    return "other"


@contextmanager
def measure_git(stats, repo=None, in_snapshot=None):
    """Observe synchronous run calls only inside the paired child, after CLI imports."""
    import subprocess
    from time import perf_counter

    original = subprocess.run
    counts = stats["git_by_command"] = {}
    durations = stats["git_seconds_by_command"] = {}
    stats["git_seconds"] = 0.0
    if repo is not None:
        stats["source_status_seconds"] = stats["linked_status_seconds"] = 0.0
    if in_snapshot is not None:
        snapshot_durations = stats["snapshot_git_seconds_by_command"] = {}
        stats["snapshot_git_calls"] = 0

    def timed(*args, **kwargs):
        command = args[0] if args else kwargs.get("args")
        name = git_command(command)
        if name is None:
            return original(*args, **kwargs)
        start = perf_counter()
        try:
            return original(*args, **kwargs)
        finally:
            elapsed = perf_counter() - start
            stats["git_seconds"] += elapsed
            durations[name] = durations.get(name, 0.0) + elapsed
            counts[name] = counts.get(name, 0) + 1
            if in_snapshot is not None and in_snapshot():
                stats["snapshot_git_calls"] += 1
                snapshot_durations[name] = snapshot_durations.get(name, 0.0) + elapsed
            if name == "status" and repo is not None:
                # Both scripts invoke status with an absolute -C path. Do not log paths.
                require(os.fsdecode(command[1]) == "-C", "expected a status working directory")
                path = Path(os.fsdecode(command[2]))
                require(path == repo or (path.parent == repo.parent and path.name.startswith(("as-w-", "as-i-"))),
                        "unexpected status working directory")
                stats["source_status_seconds" if path == repo else "linked_status_seconds"] += elapsed

    subprocess.run = timed
    try:
        yield
    finally:
        subprocess.run = original
    # The independent Popen audit hook remains the sole source of git_calls.
    # Fail closed if a runner starts bypassing subprocess.run or passing strings.
    require(sum(counts.values()) == stats["git_calls"], "incomplete Git command accounting")
    if in_snapshot is not None:
        stats["snapshot_git_seconds"] = sum(snapshot_durations.values(), 0.0)


@contextmanager
def measure_stages(stats, repo, wt, sources):
    """Time top-level operations and the initial clean check inside each checkout."""
    from time import perf_counter

    active = None
    counts = stats["stage_counts"] = {}
    seconds = stats["stage_seconds"] = {}

    def observe(func, stage):
        def timed(*args, **kwargs):
            nonlocal active
            parent = active
            if stage == "linked":
                if parent != "checkout" or kwargs.get("clean") is not True:
                    return func(*args, **kwargs)
            elif parent or (stage == "source" and args[0] != repo):
                return func(*args, **kwargs)
            active = stage
            start = perf_counter()
            try:
                result = func(*args, **kwargs)
            finally:
                elapsed = perf_counter() - start
                active = parent
                seconds[stage] = seconds.get(stage, 0.0) + elapsed
                counts[stage] = counts.get(stage, 0) + 1
            if stage == "checkout":
                require(counts.get("linked") == counts["checkout"], "expected one clean check per checkout")
            return result
        return timed

    # base() can check the source in process. Publication can call
    # git_candidate() directly, and nested source checks belong to their caller.
    hooks = [(wt, "_checkout", "checkout"), (wt, "_linked", "linked"), (wt, "snapshot", "snapshot"),
             (wt, "base", "source"), (sources, "git_candidate", "source")]
    originals = []
    try:
        for module, name, stage in hooks:
            func = getattr(module, name)
            originals.append((module, name, func))
            setattr(module, name, observe(func, stage))
        # Nested source checks during snapshot belong to the snapshot itself.
        yield lambda: active == "snapshot"
    finally:
        for module, name, func in originals:
            setattr(module, name, func)


def invoke(scripts, action, argv, *, paired=False, stages=False):
    """Run inside each timed Python invocation. The parent starts the clock."""
    from time import perf_counter

    root = Path.cwd()
    sys.path.insert(0, scripts)
    stats = dict(git_calls=0, python_supervisors=0, tests=[], turns=0, batches=[])

    def audit(event, args):
        if event != "subprocess.Popen":
            return
        exe, command = args[:2]
        if git_launch(exe, command):
            stats["git_calls"] += 1
        elif os.name == "posix" and (exe or command[0]) == sys.executable and "--supervise" in command:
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
        import test_runner

        run_checks = test_runner.run

        def timed_checks(*args, **kwargs):
            start = perf_counter()
            receipt = run_checks(*args, **kwargs)
            stats["batches"].append(perf_counter() - start)
            return receipt

        test_runner.run = timed_checks
        timings = nullcontext()
        repo = None
        if stages:
            import worktrees
            repo = root / "source"
            timings = measure_stages(stats, repo, worktrees, worktrees.sources)
        with timings as in_snapshot, measure_git(stats, repo, in_snapshot) if paired else nullcontext():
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


def fixture(repo, files):
    """Create tracked paths outside the timed interval, with some shared blobs."""
    names = {"value.py", *CHECKS}
    (repo / "tests").mkdir(parents=True)
    for i, name in enumerate(CHECKS, 1):
        (repo / name).write_bytes(SPEC.format(factor=i, expected=2 * i).encode())
    (repo / "value.py").write_bytes(BEFORE)
    for i in range(files - MIN_FILES):
        folder, offset = divmod(i, 64)
        name = f"pkg{folder:03d}/item{offset:02d}.txt"
        path = repo / name
        if not offset:
            path.parent.mkdir()
        path.write_bytes(f"value {i % 1024:04d}".encode().ljust(511, b".") + b"\n")
        names.add(name)
    return names


def sample(root, scripts, mode, *, paired=False, files=None):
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
                              timeout=90 if files and files >= 1024 else 30,
                              creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0)).stdout.strip().decode("ascii")

    names = fixture(repo, files if files is not None else MIN_FILES)
    git("init", "-q", "-b", "main")
    git("add", ".")
    git("commit", "-qm", "base")
    base = git("rev-parse", "HEAD")
    if files is not None:
        require(len(names) == files and set(git("ls-tree", "-r", "--name-only", base).splitlines()) == names,
                "unexpected fixture paths")
    plan = dict(v=1, plan=1, goal="value", tasks=[dict(id="value", required=["check"],
                depends_on=[], priority=2, resources={"memory_mib": 512})])
    (root / "plan.json").write_bytes(json.dumps(plan).encode())
    (root / "brief.txt").write_bytes(BRIEF.encode())
    (root / ("codex.exe" if os.name == "nt" else "codex")).touch(mode=0o700)
    entry = "--invoke-stages" if files is not None else "--invoke-paired" if paired else "--invoke"
    calls = {key: [sys.executable, "-I", "-B", HERE, entry, scripts, key, *argv]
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
    row = dict(wall_seconds=wall, stages_seconds=stages, git_calls=sum(c["git_calls"] for c in counters),
                python_calls=len(calls) + len(tests) + supervisors, python_cli=len(calls),
                python_tests=len(tests), python_supervisors=supervisors, tree=tree,
                edit_checks=edit["checks"], integration_checks=integration["checks"])
    if paired:
        # Confirm actual checkout contents as well as the committed trees.
        for item, commit in ((edit, edit["snapshot"]), (integration, integration["candidate"])):
            target = Path(item["worktree"])
            require(target.parent == root and (target / "value.py").read_bytes() == AFTER
                    and all((target / name).read_bytes() == (repo / name).read_bytes() for name in CHECKS),
                    "unexpected worktree contents")
            if files is not None:
                require(git("-C", str(target), "rev-parse", "HEAD") == commit
                        and not git("-C", str(target), "status", "--porcelain", "--untracked-files=all"),
                        "unexpected final worktree")
        phases = {name + "_seconds": combined["timing_ms"][name] / 1000 for name in PHASES}
        batches = counters[0]["batches"]
        require(row["git_calls"] > 0 and min(phases.values()) >= 0 and sum(phases.values()) <= wall + 0.000002
                and len(batches) == 2 and min(batches) > 0 and sum(batches) < wall, "invalid measurements")
        git_seconds = counters[0]["git_seconds"]
        require(0 < git_seconds <= wall, "invalid Git duration")
        row.update(phases, base=base, checks_seconds=sum(batches), outside_checks_seconds=wall - sum(batches),
                   git_by_command=counters[0]["git_by_command"], git_seconds=git_seconds,
                   git_seconds_by_command=counters[0]["git_seconds_by_command"])
        if files is not None:
            timed, counts = counters[0]["stage_seconds"], counters[0]["stage_counts"]
            # The linked checks are already included in checkout.
            targeted = timed["checkout"] + timed["snapshot"] + timed["source"]
            require(counts["checkout"] == counts["linked"] == 2 and counts["snapshot"] == 1 and counts["source"] > 0
                    and 0 < timed["linked"] <= timed["checkout"]
                    and 0 <= counters[0]["snapshot_git_calls"] <= row["git_calls"]
                    and 0 <= counters[0]["snapshot_git_seconds"] <= timed["snapshot"]
                    and min(timed.values()) > 0 and targeted <= row["outside_checks_seconds"],
                    "invalid stage measurements")
            row.update(files=files, checkouts=counts["checkout"], snapshots=counts["snapshot"],
                       source_inspections=counts["source"], checkout_seconds=timed["checkout"],
                       non_checkout_seconds=row["outside_checks_seconds"] - timed["checkout"],
                       snapshot_seconds=timed["snapshot"], source_seconds=timed["source"],
                       snapshot_git_seconds_by_command=counters[0]["snapshot_git_seconds_by_command"],
                       snapshot_git_calls=counters[0]["snapshot_git_calls"],
                       snapshot_git_seconds=counters[0]["snapshot_git_seconds"],
                       linked_checks=counts["linked"], linked_seconds=timed["linked"],
                       source_status_seconds=counters[0]["source_status_seconds"],
                       linked_status_seconds=counters[0]["linked_status_seconds"], targeted_seconds=targeted)
    return row


def compare(paths, lab, pairs, files=None):
    """Keep process startup in the measurement, fixture setup and verification outside it."""
    import hashlib
    import shutil
    from statistics import median
    import subprocess
    import tempfile

    def fingerprint(folder):
        digest = hashlib.sha256()
        for path in sorted(folder.glob("*.py")):
            digest.update(path.name.encode("utf-8") + b"\0")
            digest.update(hashlib.sha256(path.read_bytes()).digest())
        return digest.hexdigest()

    def identity():
        return {key: fingerprint(path) for key, path in paths.items()}

    git = shutil.which("git")
    version = subprocess.check_output([git, "--version"], text=True, timeout=30,
                                      creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0)).strip()
    before = identity()
    runs = []
    for i in range(pairs):
        for side in (SIDES if i % 2 == 0 else SIDES[::-1]):
            with tempfile.TemporaryDirectory(prefix="as-cycle-", dir=lab) as directory:
                row = sample(Path(directory).resolve(), paths[side], "combined", paired=True, files=files)
            require(before == identity() and git == shutil.which("git"), "scripts or Git changed")
            require(not runs or all(row[key] == runs[0][key] for key in
                                    ("base", "tree", "python_tests", "edit_checks", "integration_checks")),
                    "inconsistent input, output or test evidence")
            runs.append(dict(pair=i + 1, side=side, **row))
    metrics = [k for k, v in row.items() if isinstance(v, (int, float))]
    summary = {s: {k: median(r[k] for r in runs if r["side"] == s) for k in metrics} for s in SIDES}
    old, new = summary["baseline"], summary["candidate"]
    savings = {k: 100 * (1 - new[k] / old[k]) for k in metrics if old[k]}
    return dict(git_version=version, scripts_sha256=before, pairs=pairs, runs=runs,
                median=summary, reduction_percent=savings)


def main():
    import argparse
    import shutil
    from statistics import median
    import tempfile

    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument("--scripts", type=Path)
    parser.add_argument("--mode", choices=("separate", "combined"), required=True)
    parser.add_argument("--lab", type=Path, help="parent of temporary sample directories")
    parser.add_argument("--runs", type=int)
    for side in SIDES:
        parser.add_argument("--" + side, type=Path, metavar="SCRIPTS")
    parser.add_argument("--pairs", type=int, help="alternating combined cycles per version (default 5)")
    parser.add_argument("--files", type=int, help=f"paired fixture size including tests ({MIN_FILES}..{MAX_FILES})")
    options = parser.parse_args()
    paired = options.baseline is not None or options.candidate is not None or options.pairs is not None
    if options.files is not None and (not paired or not MIN_FILES <= options.files <= MAX_FILES):
        parser.error(f"--files requires paired runs and a total of {MIN_FILES}..{MAX_FILES} files")
    if paired:
        if (options.mode != "combined" or not options.baseline or not options.candidate
                or options.scripts is not None or options.runs is not None):
            parser.error("use --mode combined --baseline OLD --candidate NEW [--pairs N] for paired runs")
        paths = {side: getattr(options, side).resolve() for side in SIDES}
        count = options.pairs if options.pairs is not None else 5
    else:
        paths = {"single": (options.scripts or DEFAULT).resolve()}
        count = options.runs if options.runs is not None else 1
    needed = ["dispatcher.py", "shift.py"] + (["edit_cycle.py"] if options.mode == "combined" else [])
    if count < 1 or not shutil.which("git") or not all((p / n).is_file() for p in paths.values() for n in needed):
        parser.error("expected a positive run count, Git and a trusted scripts directory")
    if options.lab is not None:
        options.lab.mkdir(parents=True, exist_ok=True)
    if paired:
        results = compare(paths, options.lab, count, files=options.files)
    else:
        runs = []
        for _ in range(count):
            with tempfile.TemporaryDirectory(prefix="as-cycle-", dir=options.lab) as directory:
                runs.append(sample(Path(directory).resolve(), paths["single"], options.mode))
        require(len({row["tree"] for row in runs}) == 1, "inconsistent final trees")
        summary = {k: median(row[k] for row in runs) for k, v in runs[0].items() if isinstance(v, (int, float))}
        results = dict(runs=runs, median=summary)
    print(json.dumps(dict(mode=options.mode, python=sys.version.split()[0], platform=sys.platform,
                          checks=CHECKS, **results), sort_keys=True, allow_nan=False))


if __name__ == "__main__":
    if sys.argv[1:2] in (["--invoke"], ["--invoke-paired"], ["--invoke-stages"]):
        invoke(sys.argv[2], sys.argv[3], sys.argv[4:], paired=sys.argv[1] != "--invoke",
               stages=sys.argv[1] == "--invoke-stages")
    else:
        main()
