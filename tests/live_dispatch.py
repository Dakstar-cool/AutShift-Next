# SPDX-License-Identifier: Apache-2.0
"""Explicit opt-in. Sends two AutShift source excerpts to Codex and interrupts a follow-up."""

import argparse
import json
from pathlib import Path
import shutil
import subprocess
import sys
import time

SCRIPTS = Path(__file__).resolve().parents[1] / "skills/autshift/scripts"


def check(ok, message):
    if not ok:
        raise RuntimeError(message)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--live", action="store_true", required=True)
    parser.add_argument("--codex", required=True)
    parser.add_argument("--lab", required=True, type=Path, help="new, private test directory")
    args = parser.parse_args()
    root = args.lab.resolve()
    root.mkdir()
    cwd = root / "checkout"
    cwd.mkdir()
    db = root / "trial.db"

    def call(script, *tail):
        output = subprocess.check_output(
            [sys.executable, "-I", "-B", str(SCRIPTS / script), "--db", str(db), *tail],
            cwd=root, timeout=30)
        return json.loads(output)

    def dispatch(*tail):
        return call("dispatcher.py", *tail)

    def wait_for(attempt, state):
        deadline = time.monotonic() + 180
        while time.monotonic() < deadline:
            value = dispatch("result", "--attempt", attempt)
            if value["state"] == state:
                return value
            if value["state"] not in ("queued", "starting", "running"):
                raise RuntimeError(f"{attempt}: {value['state']} {value['error']}")
            time.sleep(0.25)
        raise TimeoutError("no confirmed worker result")

    for name in ("ledger.py", "winjob.py", "verify.py", "planning.py"):
        shutil.copyfile(SCRIPTS / name, cwd / name)
    plan = {"v": 1, "plan": 1, "goal": "ledger", "tasks": [
        {"id": key, "required": ["review"], "depends_on": [], "resources": {}, "priority": 1}
        for key in ("ledger", "windows", "followup")]}
    (root / "plan.json").write_text(json.dumps(plan), encoding="utf-8")
    call("shift.py", "init", "--plan", str(root / "plan.json"))

    def submit(name, prompt, *extra):
        path = root / (name + ".txt")
        path.write_text("Read-only AutShift code review. No tools, no other files, no edits. "
                        "Use the supplied source only. " + prompt, encoding="utf-8")
        dispatch("submit", "--cwd", str(cwd), "--plan", "1", "--task", name,
                 "--attempt", name, "--prompt-file", str(path), *extra)

    code = (cwd / "ledger.py").read_text(encoding="utf-8")
    submit("ledger", "Trace Ledger.finish for completed and failed. Does completion verify work? "
           "Name the resulting literal states, the method required to verify, and one concrete "
           "regression test. Use at most 85 English words.\n" + code[code.index("    def finish("):])
    code = (cwd / "winjob.py").read_text(encoding="utf-8")
    submit("windows", "Audit the Windows launch order. Can worker code run before limit checks? "
           "Identify the exact creation flag, verification helper, resumption function, and one "
           "concrete failure-path test. Use at most 85 English words.\n" + code)
    dispatch("start", "--cwd", str(cwd), "--codex", args.codex, "--idle", "30",
             "--timeout", "120", "--cpu-percent", "25", "--memory-mib", "2048")
    try:
        first = wait_for("ledger", "completed")
        check(all(s in first["answer"].lower() for s in ("review", "failed", "accept")),
              "inspect the first review")
        print("PASS ledger review", flush=True)
        wait_for("windows", "running")
        steer = root / "steer.txt"
        steer.write_text("Also include the exact flag name enabling the CPU hard cap.",
                         encoding="utf-8")
        dispatch("steer", "--attempt", "windows", "--prompt-file", str(steer))
        second = wait_for("windows", "completed")
        check(all(s in second["answer"] for s in ("CREATE_SUSPENDED", "_verify", "ResumeThread")),
              "inspect the second review")
        check(second["delivery"] == "steer_ack", "steering was not acknowledged")
        check(first["thread"] != second["thread"], "expected separate chats")
        print("PASS Windows review and steering", flush=True)
        submit("followup", "Expand the ledger test into a table of 5 adversarial event sequences "
               "with step-by-step expected outcomes.", "--resume-from", "ledger")
        live = wait_for("followup", "running")
        check(live["thread"] == first["thread"] and live["turn"] != first["turn"],
              "expected a new turn on the first chat")
        dispatch("interrupt", "--attempt", "followup")
        final = wait_for("followup", "interrupted")
        check(final["delivery"] == "interrupt_ack", "interrupt was not acknowledged")
        for record in (first, second, final):
            check(record["limits"] == {"cpu_percent": 25, "memory_mib": 2048,
                                       "cpu_hard_cap": True, "job_memory": True,
                                       "kill_on_close": True}, "unexpected OS limits")
        print("PASS resume, interrupt and OS limits", flush=True)
    finally:
        dispatch("shutdown")
    deadline = time.monotonic() + 15
    while dispatch("status")["active"]:
        check(time.monotonic() < deadline, "still active")
        time.sleep(0.25)
    result = call("shift.py", "show", "--candidate", "test")
    states = {row["task"]: row["state"] for row in result["tasks"]}
    check(states == {"ledger": "review", "windows": "review", "followup": "interrupted"},
          "wrong ledger state")
    print("PASS clean shutdown; both reviews still require independent acceptance")


if __name__ == "__main__":
    main()
