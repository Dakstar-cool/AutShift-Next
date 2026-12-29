# SPDX-License-Identifier: Apache-2.0
"""Explicit opt-in. Send two selected AutShift functions to two real read-only Codex chats."""

import argparse
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import time


SCRIPTS = Path(__file__).resolve().parents[1] / "skills/autshift/scripts"
CASES = (
    ("bounds", "planning.py:_integer",
     "For _integer(True), _integer(-1), _integer(0), _integer(2**53), _integer(2, 1, 2), "
     "return each Boolean result in order.", [False, False, True, False, True]),
    ("context", "verify.py:validate_context",
     'For {"plan":1,"epoch":1}, {"plan":true,"epoch":1}, {"plan":2,"epoch":0}, '
     '{"plan":1,"epoch":2.0} and {"plan":2,"epoch":3}, return true when validate_context '
     "accepts the object and false when it raises. Interpret inputs as JSON decoded by Python.",
     [True, False, False, False, True]),
)


def check(condition, message):
    if not condition:
        raise RuntimeError(message)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--live", required=True, action="store_true")
    parser.add_argument("--codex", required=True, type=Path)
    parser.add_argument("--model")
    parser.add_argument("--lab", required=True, type=Path, help="new, private directory")
    parser.add_argument("--portable", action="store_true", help="explicitly accept POSIX soft isolation")
    args = parser.parse_args()
    if args.portable != (os.name == "posix"):
        parser.error("--portable is required only on POSIX")
    if not args.codex.is_absolute() or not args.codex.is_file():
        parser.error("expected an installed absolute Codex path")
    lab = args.lab.resolve()
    lab.mkdir(mode=0o700)
    cwd = lab / "review"
    cwd.mkdir()
    db = lab / "trial.db"

    def call(*tail, script="dispatcher.py"):
        data = subprocess.check_output(
            [sys.executable, "-I", "-B", str(SCRIPTS / script), "--db", str(db), *tail],
            cwd=lab, stdin=subprocess.DEVNULL, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        return json.loads(data)

    plan = dict(v=1, plan=1, goal=CASES[0][0], tasks=[
        dict(id=name, required=["review"], depends_on=[], resources={}, priority=1)
        for name, *_ in CASES])
    (lab / "plan.json").write_text(json.dumps(plan), encoding="utf-8")
    call("init", "--plan", "plan.json", script="shift.py")
    for name, symbol, question, _ in CASES:
        file = symbol.split(":")[0]
        shutil.copyfile(SCRIPTS / file, cwd / file)
        brief = lab / f"{name}.txt"
        brief.write_text("Use only the supplied source. No tools or edits. " + question +
                         " Output only a JSON array of five booleans. No Markdown.", encoding="utf-8")
        call("submit", "--cwd", str(cwd), "--plan", "1", "--task", name,
             "--attempt", name, "--prompt-file", str(brief), "--context-symbol", symbol,
             *(["--model", args.model] if args.model else []))

    start = time.monotonic()
    receipt = call("serve", "--cwd", str(cwd), "--codex", str(args.codex), "--drain", "--jobs", "1",
                   "--execution", "auto", "--reuse-process", "--timeout", "120", "--usage",
                   *(["--portable"] if args.portable else []))
    duration = round(time.monotonic() - start, 3)
    check(receipt["exit_reason"] == "empty", "queue did not drain, inspect status before any further work")
    rows = [call("result", "--attempt", name) for name, *_ in CASES]
    for row, (_, _, _, expected) in zip(rows, CASES):
        check(row["state"] == "completed", "incomplete review")
        answers = json.loads(row["answer"])
        check(answers == expected and all(type(value) is bool for value in answers), "wrong review result")
        record = row["execution"]
        check(record["route"] == "orchestrated" and record["sent_bytes"] < record["full_bytes"],
              "expected a batch with a reduced context")
    for field in ("thread", "turn"):
        check(rows[0][field] and rows[0][field] != rows[1][field], "expected independent chats and turns")
    first, second = [row["execution"] for row in rows]
    for field in ("pid", "process_id"):
        check(first[field] and first[field] == second[field], "expected one shared worker")
    check(not first["reused"] and first["launches"] in (1, 2) and second["reused"] and not second["launches"],
          "worker launch count mismatch")
    check(not call("status")["active"], "dispatcher still active")
    print(json.dumps(dict(reviews=2, answers=10, serving_processes=1, launches=first["launches"],
                          serve_seconds=duration, usage=[row["schedule"].get("usage") for row in rows],
                          sent_bytes=sum(row["execution"]["sent_bytes"] for row in rows),
                          full_bytes=sum(row["execution"]["full_bytes"] for row in rows))))


if __name__ == "__main__":
    main()
