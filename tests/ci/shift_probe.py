# SPDX-License-Identifier: Apache-2.0
"""Hosted demonstration with real worktrees and tests, simulated model turns and account windows."""

from contextlib import contextmanager
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
from types import SimpleNamespace
from unittest.mock import patch


ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "skills/autshift/scripts"))
import account_budget
import dispatcher
import ledger


CHECK = """import time
import unittest
import {name}

class Fixture(unittest.TestCase):
    def test_patch(self):
        memory = bytearray(12 * 1024 * 1024)
        self.assertEqual({name}.total([2, 4, 6]), 12)
        self.assertEqual({name}.total([]), 0)
        time.sleep(1.2)
        self.assertEqual(memory[0], 0)
"""


def main(output):
    if os.getenv("GITHUB_ACTIONS") != "true" or os.getenv("RUNNER_ENVIRONMENT") != "github-hosted":
        raise RuntimeError("run this example only on a GitHub-hosted runner")
    names = ("checkout", "shipping", "receipt", "refund")
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp).resolve()
        db, repo, brief = root / "queue.db", root / "repo", root / "brief.txt"
        (repo / "tests").mkdir(parents=True)
        brief.write_text("Sum the input amounts.", encoding="utf-8")
        for name in names:
            (repo / f"{name}.py").write_bytes(b"def total(values): return 0\n")
            (repo / "tests" / f"test_{name}.py").write_text(CHECK.format(name=name), encoding="utf-8")
        for cmd in (["init", "-q", "-b", "main"], ["add", "."], ["commit", "-qm", "base"]):
            subprocess.run(["git", "-c", "user.name=CI", "-c", "user.email=ci@example.invalid", *cmd],
                           cwd=repo, check=True, timeout=15)
        with ledger.session(db, initialize=True) as store:
            store.apply(dict(v=1, plan=1, goal=names[0], tasks=[
                dict(id=k, priority=2, resources={"memory_mib": 512}, depends_on=[], required=["proof"])
                for k in names]))

        def parse(*parts):
            with patch.object(sys, "argv", ["dispatcher.py", "--db", str(db), *map(str, parts)]):
                return dispatcher.cli()

        paths = {}
        for name in names:
            receipt = dispatcher.run(parse(
                "submit-edit", "--task", name, "--attempt", name, "--plan", "1", "--cwd", repo,
                "--allow-file", f"{name}.py", "--prompt-file", brief, "--check", f"tests/test_{name}.py"))
            paths[Path(receipt["worktree"])] = name

        def quota():
            return {"rateLimits": {"primary": {"usedPercent": 25, "resetsAt": int(time.time()) + 3600}}}

        @contextmanager
        def worker(args):
            name = paths[args.cwd]
            def edit(*_):
                (args.cwd / f"{name}.py").write_bytes(b"def total(values): return sum(values)\n")
                return dict(status="completed", text="fixture")
            yield (SimpleNamespace(limits=dict(cpu_percent=args.cpu_percent, memory_mib=args.memory_mib),
                                   stdin=SimpleNamespace(close=lambda: None), wait=lambda timeout: 0),
                   SimpleNamespace(catalog_model=lambda _: "fixture", open=lambda *a, **k: "chat-" + name,
                                   start=lambda *a, **k: "turn-" + name, wait=edit, usage=lambda *a: None,
                                   _rpc=lambda *a, **k: quota()))

        args = parse("serve", "--cwd", repo, "--codex", root / "unused", "--profile", "autonomous",
                     "--activity", "idle", "--check-jobs", "1", "--jobs", "1", "--drain",
                     "--idle", "20", "--allow-edits", "--portable")
        with patch.object(dispatcher, "worker", worker), \
                patch.object(account_budget, "read", side_effect=lambda a: account_budget.normalize(quota())):
            result = dispatcher.serve(args)
        status = dispatcher.run(parse("status"))
        if result["exit_reason"] != "empty" or any(j["edit_stage"] != "passed" for j in status["jobs"]):
            raise RuntimeError("expected four verified worktrees")
        report = status["resources"]
        print(json.dumps({k: v for k, v in report.items() if k != "recent"}))
        if report["scored"] < 2 or report["cpu_scored"] < 2:
            raise RuntimeError("expected held-out measurements after two cold starts")
        page = dispatcher.run(parse("dashboard"))
        label = "Демонстрация в Linux · Git и тесты реальные, ответы Codex и лимиты смоделированы"
        output.write_text(page.replace("<main>", "<main><aside>" + label + "</aside>"), encoding="utf-8")


if __name__ == "__main__":
    main(Path(sys.argv[1]))
