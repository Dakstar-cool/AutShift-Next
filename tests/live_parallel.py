# SPDX-License-Identifier: Apache-2.0
"""Explicit live reproduction on a local clone of AutShift before the two fixes."""

import argparse
from datetime import datetime
import json
import os
from pathlib import Path
import subprocess
import sys
import time

ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ROOT / "skills/autshift/scripts"
BRIEFS = ROOT / "examples/parallel"
BASE = "f091163918850eaaa557df9af9a0f3a1bd5a0c9f"
TASKS = (("finite-json", "finite1", "finite.txt", "verify"),
         ("gpu-telemetry", "gpu1", "gpu.txt", "resources"))


def require(condition, message):
    if not condition:
        raise RuntimeError(message)


def git(cwd, *args):
    env = {k: v for k, v in os.environ.items() if not k.upper().startswith("GIT_")}
    env.update(GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM="1", GIT_NO_LAZY_FETCH="1",
               GIT_ALLOW_PROTOCOL="file", GIT_TERMINAL_PROMPT="0", GIT_NO_REPLACE_OBJECTS="1")
    return subprocess.check_output(
        ["git", "-c", "core.hooksPath=" + os.devnull, "-c", "core.fsmonitor=false", *args],
        cwd=cwd, env=env, stdin=subprocess.DEVNULL, timeout=60, text=True).strip()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    modes = parser.add_mutually_exclusive_group(required=True)
    modes.add_argument("--prepare-only", action="store_true", help="create a fresh lab without Codex")
    modes.add_argument("--inspect", action="store_true", help="verify an existing completed run offline")
    modes.add_argument("--live", action="store_true", help="send briefs and execute generated tests")
    parser.add_argument("--lab", required=True, type=Path)
    parser.add_argument("--codex", type=Path, help="absolute path to the native codex.exe for --live")
    args = parser.parse_args()
    if args.live and not (args.codex and args.codex.is_absolute() and args.codex.is_file()):
        parser.error("--live requires --codex with an absolute executable path")
    lab = args.lab.resolve()
    repo = lab / "repo"
    db = lab / "parallel.db"

    def call(*tail, script="dispatcher.py", timeout=60):
        output = subprocess.check_output(
            [sys.executable, "-I", "-B", str(SCRIPTS / script), "--db", str(db), *tail],
            cwd=lab, timeout=timeout)
        return json.loads(output)

    if not args.inspect:
        require(not lab.is_relative_to(ROOT), "keep the lab outside this checkout")
        require(git(ROOT, "rev-parse", "--verify", BASE + "^{commit}") == BASE,
                "use a full local clone with the baseline commit")
        lab.mkdir()
        git(lab, "clone", "--quiet", "--local", "--no-hardlinks", "--no-checkout", str(ROOT), str(repo))
        git(repo, "remote", "remove", "origin")
        git(repo, "switch", "--quiet", "--detach", BASE)
        call("init", "--plan", str(BRIEFS / "plan.json"), script="shift.py")
        for task, attempt, brief, module in TASKS:
            test = f"tests/test_{module}.py"
            call("submit-edit", "--plan", "1", "--task", task, "--attempt", attempt,
                 "--prompt-file", str(BRIEFS / brief), "--cwd", str(repo),
                 "--allow-file", f"skills/autshift/scripts/{module}.py",
                 "--allow-file", test, "--test", test)
        if args.prepare_only:
            print("Two jobs queued. No model or tests started.")
            return

    if args.live:
        call("start", "--allow-edits", "--jobs", "2", "--cwd", str(repo), "--codex", str(args.codex),
             "--cpu-percent", "40", "--memory-mib", "2048", "--timeout", "200", "--idle", "8")
        deadline = time.monotonic() + 540
        while True:
            status = call("status")
            if not status["active"]:
                break
            if time.monotonic() >= deadline:
                call("shutdown")
                raise TimeoutError("draining the dispatcher; inspect status and results")
            time.sleep(1)
        require(all(j.get("edit_stage") == "passed" for j in status["jobs"]),
                "at least one worker failed; inspect each result before retrying")
        call("integrate", "--branch", "input-validation", "--attempt", "finite1", "--attempt", "gpu1",
             "--test", "tests/test_planning.py", "--test", "tests/test_ledger.py",
             "--cpu-percent", "40", "--memory-mib", "2048", "--timeout", "120", timeout=300)

    events = call("history", "--limit", "500", script="shift.py")["events"]
    jobs = [call("result", "--attempt", row[1]) for row in TASKS]
    for key in ("thread", "turn"):
        require(len({j[key] for j in jobs if j[key]}) == 2, "expected two distinct chats and turns")
    require(len({j["edit"]["worktree"] for j in jobs}) == 2, "expected two worktrees")
    for job in jobs:
        edit = job["edit"]
        require(job["state"] == "completed" and edit["stage"] == "integrated"
                and edit["checks"]["passed"] and set(edit["files"]) == set(edit["paths"])
                and edit["revision"] == BASE, "worker result mismatch")
        require(job["limits"]["cpu_percent"] == 20 and job["limits"]["memory_mib"] == 1024,
                "wrong slot limits")
    times = {(e["attempt"], e["action"]): datetime.fromisoformat(e["at"]) for e in events}
    overlap = (min(times[j["attempt"], "worker_checks_started"] for j in jobs)
               - max(times[j["attempt"], "start"] for j in jobs)).total_seconds()
    require(overlap > 0, "no overlap observed in the ledger")
    receipt = call("integration", "--branch", "input-validation")
    require(receipt["stage"] == "integrated" and receipt["checks"]["passed"], "integration failed")
    require(git(repo, "rev-parse", "refs/heads/autshift/input-validation") == receipt["candidate"],
            "integration ref mismatch")
    require(git(repo, "rev-parse", "HEAD") == BASE and not git(repo, "status", "--porcelain"),
            "source checkout changed")
    print(json.dumps({"overlap_before_local_checks_s": round(overlap, 2),
                      "worker_tests": [j["edit"]["checks"]["count"] for j in jobs],
                      "combined_tests": receipt["checks"]["count"], "candidate": receipt["candidate"]}))


if __name__ == "__main__":
    main()
