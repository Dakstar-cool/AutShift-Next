# SPDX-License-Identifier: Apache-2.0
"""Only a public deterministic fixture. No real app server, login or private corpus."""

from contextlib import contextmanager, nullcontext
import json
import os
from pathlib import Path
import sys
import tempfile
import time
from types import SimpleNamespace
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "benchmarks"))
import shift_trials as trials
import plain_codex
import trial_arms


def fixture(root):
    tasks = []
    for name in ("baskets", "parcels", "invoices"):
        t = dict(id=name, file=f"{name}.py", prompt=f"Fix total in {name}.py to sum all amounts.",
                 check=f"tests/test_{name}.py", audit=f"audit/test_extra_{name}.py",
                 regression=f"audit/test_empty_{name}.py")
        tasks.append(t)
        for path, body in (("seed/" + t["file"], "def total(values): return 0\n"),
                           ("oracle/" + t["file"], "def total(values): return sum(values)\n"),
                           ("seed/" + t["check"], "[2, 3], 5"), (t["audit"], "[7, -9], -2"),
                           (t["regression"], "[], 0")):
            if "test_" in path:
                body = ("import unittest\nfrom " + name + " import total\n"
                        "class Gate(unittest.TestCase):\n"
                        "    def test_total(self):\n"
                        "        values, expected = " + body + "\n"
                        "        self.assertEqual(total(values), expected)\n")
            dest = root / path
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_text(body, encoding="utf-8")
    (root / "suite.json").write_text(json.dumps(dict(name="PublicDemo", tasks=tasks)), encoding="utf-8")
    return trials.trial_suite.load(root)


def main(out):
    if os.getenv("GITHUB_ACTIONS") != "true" or os.getenv("RUNNER_ENVIRONMENT") != "github-hosted":
        raise RuntimeError("only run on GitHub-hosted CI")
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp).resolve()
        suite = fixture(root)
        # This marker passes the path checks. No executable can be launched.
        marker = root / ("codex.exe" if os.name == "nt" else "codex")
        marker.touch(mode=0o700)
        args = SimpleNamespace(suite=root, output=out, model="fixture", effort="low", codex=marker,
                               portable=os.name != "nt", rounds=1, timeout=30, budget_s=120)
        prompts = {trial_arms.prompt(t): t for t in suite.tasks}
        observed = []

        class Fake:
            def __init__(self, cwd, *_):
                self.cwd = cwd

            def _rpc(self, *a, **k):
                return {"rateLimits": {"primary": {"usedPercent": 25, "resetsAt": int(time.time()) + 3600}}}

            def require_chatgpt(self):
                pass

            def enabled_servers(self, cwd):
                return []

            def catalog_model(self, model, *, effort):
                if model != args.model or effort != args.effort:
                    raise RuntimeError("model mismatch")
                return model

            def open(self, cwd, thread=None, *, model, writable):
                if thread or not writable or model != args.model or Path(cwd) != self.cwd:
                    raise RuntimeError("unexpected thread settings")
                return "thread-" + self.cwd.name

            def start(self, thread, prompt, *, effort, collect_usage):
                self.task = prompts[prompt]
                if not collect_usage or effort != args.effort:
                    raise RuntimeError("turn mismatch")
                if any((self.cwd / t.audit).exists() or (self.cwd / t.tests()[1]).exists() for t in suite.tasks):
                    raise RuntimeError("audit leak")
                if any((self.cwd / f).read_bytes() != content for f, content in suite.seed.items()):
                    raise RuntimeError("seed drift")
                observed.append(self.task.id)
                return "turn-" + self.task.id

            def wait(self, *a):
                (self.cwd / self.task.file).write_bytes(suite.oracle[self.task.file])
                return dict(status="completed", text="fixture")

            def usage(self, *a):
                return None

        @contextmanager
        def worker(config):
            proc = SimpleNamespace(limits=dict(cpu_percent=config.cpu_percent, memory_mib=config.memory_mib),
                                   stdin=SimpleNamespace(close=lambda: None), wait=lambda timeout: 0)
            yield proc, Fake(config.cwd)

        with patch.object(trials.dispatcher, "worker", worker), \
                patch.object(trials.dispatcher, "check_worker", trials.dispatcher.check_limits), \
                patch.object(plain_codex, "_process", lambda cmd, cwd: nullcontext(cwd)), \
                patch.object(plain_codex, "_Client", Fake), patch.object(plain_codex, "_hints", lambda _: set()):
            data = trials.compare(args, suite, simulated=True)
        for row in data["runs"]:
            print(row["arm"], row["status"], row["accepted"], flush=True)
            if (row["status"] != "ok" or len(row["accepted"]) != 3 or row["attempts"] != 3
                    or row["quota_min_pct"] != 75 or not row["probe_samples"] or row["usage"] is not None):
                raise RuntimeError("incorrect trial result")
        if not data["complete"] or len(data["runs"]) != 4 or any(observed.count(t.id) != 4 for t in suite.tasks):
            raise RuntimeError("incomplete trial")
        stored = json.loads((out / "results.json").read_bytes())
        if any(s["pairs"] != 1 for s in stored["summary"]["paired_vs_plain"].values()):
            raise RuntimeError("unmatched control")
        if "ИМИТАЦИЯ" not in (out / "comparison.ru.md").read_text(encoding="utf-8"):
            raise RuntimeError("missing simulation label")


if __name__ == "__main__":
    main(Path(sys.argv[1]))
