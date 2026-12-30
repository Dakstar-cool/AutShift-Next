# SPDX-License-Identifier: Apache-2.0
"""Freeze a small, trusted, offline unittest corpus. No directory copy or project discovery."""

from dataclasses import dataclass
import hashlib
import json
from pathlib import Path
import re
import stat
import tempfile

import test_runner
import worktrees


@dataclass(frozen=True)
class Task:
    id: str
    file: str
    prompt: str
    check: str
    audit: str
    regression: str

    def tests(self):
        return (self.check, "tests/" + Path(self.audit).name, "tests/" + Path(self.regression).name)


@dataclass
class Suite:
    name: str
    tasks: tuple[Task, ...]
    seed: dict[str, bytes]
    hidden: dict[str, bytes]
    oracle: dict[str, bytes]
    fingerprint: str


def read_file(root, name):
    """Only plain single-link files, including on Windows."""
    path = root
    for part in Path(name).parts:
        path /= part
        if path.is_symlink() or path.is_junction():
            raise ValueError("linked trial input")
    info = path.stat()
    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_size > 1024**2:
        raise ValueError("expected a small plain file")
    return path.read_bytes()


def load(root):
    root = root.resolve(strict=True)
    spec = json.loads(read_file(root, "suite.json").decode("utf-8-sig"))
    if not re.fullmatch(r"[a-zA-Z0-9_-]{1,48}", spec["name"]) or not 1 <= len(spec["tasks"]) <= 12:
        raise ValueError("invalid trial size or name")
    tasks = tuple(Task(**row) for row in spec["tasks"])
    if len(set(t.id for t in tasks)) != len(tasks):
        raise ValueError("duplicate task")
    files = []
    for t in tasks:
        if not (re.fullmatch("[a-z]{1,32}", t.id)
                and re.fullmatch(r"[a-z][a-z0-9_]*\.py", t.file)
                and re.fullmatch(r"tests/test_[a-z0-9_]+\.py", t.check)
                and all(re.fullmatch(r"audit/test_[a-z0-9_]+\.py", f) for f in (t.audit, t.regression))
                and t.prompt.strip() and "\0" not in t.prompt and not t.prompt.startswith("\ufeff")
                and len(t.prompt.encode()) <= 60 * 1024):
            raise ValueError("invalid trial task")
        files.extend([t.file, *t.tests()])
    worktrees.validate_paths(files)
    seed, hidden, oracle = {}, {}, {}
    for t in tasks:
        for name in (t.file, t.check):
            seed[name] = read_file(root, "seed/" + name)
        for src, dst in zip((t.audit, t.regression), t.tests()[1:]):
            hidden[dst] = read_file(root, src)
        oracle[t.file] = read_file(root, "oracle/" + t.file)
        if seed[t.file] == oracle[t.file]:
            raise ValueError("no defect in seed")
    digests = [{k: hashlib.sha256(v).hexdigest() for k, v in group.items()}
               for group in (seed, hidden, oracle)]
    packed = json.dumps([spec, digests], sort_keys=True, separators=(",", ":")).encode()
    return Suite(spec["name"], tasks, seed, hidden, oracle, hashlib.sha256(packed).hexdigest())


def materialize(root, files):
    root.mkdir(exist_ok=False)
    for name, value in files.items():
        dest = root / name
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes(value)


def checks(root, names, cpu=100, memory=2048):
    return test_runner.run(root, names, cpu, memory, 45)


def evaluate(suite, changes, tasks, *, candidate=False):
    """Run each frozen check independently against the joint result, away from the editor."""
    if not set(changes) <= {t.file for t in suite.tasks} or not all(isinstance(v, bytes) for v in changes.values()):
        raise ValueError("unapproved changes")
    results = {}
    files = suite.seed | suite.hidden | changes
    with tempfile.TemporaryDirectory() as tmp:
        base = Path(tmp).resolve()
        for task in tasks:
            results[task.id] = group = {}
            for key, name in zip(("visible", "audit", "regression"), task.tests()):
                root = base / (task.id + "-" + key)
                materialize(root, files)
                outcome = checks(root, [name])
                group[key] = outcome
                if (outcome["reason"] not in ("passed", "test_failed") or not outcome["count"]
                        or outcome["skipped"]):
                    if not candidate or outcome["reason"] in ("runner_error", "missing", "unsafe_path"):
                        raise RuntimeError(f"inconclusive {key} for {task.id}: {outcome['reason']}")
                    # A submitted implementation may raise instead of failing
                    # an assertion. Reject it without discarding the other tasks.
                    group[key] = dict(outcome, passed=False)
    return results


def calibrate(suite):
    broken = evaluate(suite, {}, suite.tasks)
    fixed = evaluate(suite, suite.oracle, suite.tasks)
    for task in suite.tasks:
        for key, result in broken[task.id].items():
            reference = fixed[task.id][key]
            if (result["passed"] != (key == "regression") or not reference["passed"]
                    or reference["count"] != result["count"]):
                raise ValueError(f"unreliable {key} gate for {task.id}")
    return {name: {k: v["count"] for k, v in group.items()} for name, group in fixed.items()}


def accept(suite, changes, tasks, counts, row):
    if set(changes) != {t.file for t in tasks}:
        raise ValueError("integrated tasks do not match changes")
    outcomes = evaluate(suite, changes, tasks, candidate=True)
    row["checks"] = outcomes
    for task in tasks:
        group = outcomes[task.id]
        if not group["regression"]["passed"]:
            row["regressions"] += 1
        if all(r["passed"] and r["count"] == counts[task.id][key] for key, r in group.items()):
            row["accepted"].append(task.id)
