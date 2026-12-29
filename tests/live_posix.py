# SPDX-License-Identifier: Apache-2.0
"""Opt in to one read-only Codex review of AutShift's real scheduler on Linux or macOS.

Uses an existing local ChatGPT login. The normal Codex client may retain the
chat. The temporary review directory and the answer are not exported.
"""

import argparse
from datetime import datetime, timedelta, timezone
import hashlib
import json
import os
from pathlib import Path
import platform
import subprocess
import sys
import tempfile
from types import SimpleNamespace
from unittest.mock import patch


SCRIPTS = Path(__file__).resolve().parents[1] / "skills/autshift/scripts"
sys.path.insert(0, str(SCRIPTS))
import dispatcher
import planning
import verify


# Review changes to this file before allowing a different copy to leave the machine.
SOURCE_SHA256 = "524b411713a444f944225ffdcb6ab5718979acd164b7de7d6c1324abda60355c"
NOW = datetime(2026, 12, 29, 12, tzinfo=timezone.utc)
EXPECTED = {
    "fresh": [("bundle", True, "start", []), ("metrics", False, "wait", ["insufficient_memory_mib"]),
              ("notes", False, "start", [])],
    "stale": [("bundle", True, "inspect", ["snapshot_stale"]), ("metrics", False, "inspect", ["snapshot_stale"]),
              ("notes", False, "start", [])],
}


class Parser(argparse.ArgumentParser):
    def error(self, message):
        # argparse can echo unrecognized arguments and local paths.
        self.exit(2, "Invalid options. Use --help. An explicit --live is required.\n")


def options(argv):
    parser = Parser(description=__doc__, allow_abbrev=False)
    parser.add_argument("--live", action="store_true", required=True,
                        help="send the reviewed scheduler source and synthetic inputs to Codex")
    parser.add_argument("--codex", required=True, type=Path, help="absolute path to installed codex or codex.js")
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--portable", action="store_true", help="accept execution without hard CPU or memory limits")
    mode.add_argument("--cgroup-root", type=Path, help="absolute delegated cgroup v2 directory on Linux")
    parser.add_argument("--expect-arch", choices=("arm64", "x86_64"))
    parser.add_argument("--cpu-percent", type=int, default=25)
    parser.add_argument("--memory-mib", type=int, default=2048)
    parser.add_argument("--timeout", type=int, default=180, help="seconds for the review turn")
    return parser.parse_args(argv)


def require(condition):
    if not condition:
        raise RuntimeError("live review check failed")


def host(args):
    machine = platform.machine().lower()
    arch = {"aarch64": "arm64", "amd64": "x86_64"}.get(machine, machine)
    require(sys.platform in ("linux", "darwin") and arch in ("arm64", "x86_64"))
    require(args.expect_arch is None or args.expect_arch == arch)
    if args.cgroup_root is not None:
        require(sys.platform == "linux" and args.cgroup_root.is_absolute() and args.cgroup_root.is_dir())
    return {"os": "Linux" if sys.platform == "linux" else "macOS", "arch": arch}


def review_case():
    def task(key, deps=(), *, priority=1, **resources):
        return dict(id=key, required=["review"], depends_on=list(deps), priority=priority, resources=resources)

    plan = dict(v=1, plan=1, goal="release", tasks=[
        task("release", ["bundle", "publish"]), task("metrics", priority=0, memory_mib=1024),
        task("publish", ["signoff"]), task("signoff", ["legal"]), task("legal"),
        task("bundle", priority=4, memory_mib=2048), task("reserved", memory_mib=512), task("notes"),
    ])
    states = {row["id"]: "open" for row in plan["tasks"]}
    states.update(signoff="verified", legal="review", bundle="failed", reserved="assigned")
    snapshots = {
        key: {"time_utc": (NOW - timedelta(seconds=age)).isoformat(),
              "memory_mib": {"available": 4096, "total": 8192}}
        for key, age in (("fresh", 30), ("stale", 31))
    }
    expected = {}
    for key, snapshot in snapshots.items():
        rows = planning.recommend(plan, states, snapshot, now=NOW)
        require([(row["task"], row["for_goal"], row["decision"], row["reasons"])
                 for row in rows] == EXPECTED[key])
        expected[key] = rows
    inputs = dict(plan=plan, states=states, now=NOW.isoformat(), snapshots=snapshots)
    return inputs, expected


def brief(cwd):
    source = (SCRIPTS / "planning.py").read_bytes()
    require(hashlib.sha256(source).hexdigest() == SOURCE_SHA256)
    inputs, expected = review_case()
    (cwd / "planning.py").write_bytes(source)
    prompt = (
        "Review AutShift planning.recommend for scheduler regressions. Use only the source and "
        "synthetic inputs below. No tools, commands, edits, other files or external data. "
        "Trace dependency readiness including indirect ancestors, scheduling priority, "
        "reservations and snapshot expiry. All inputs pass schema validation. For each of "
        "the two snapshots, compute the exact ordered return value of recommend(plan, states, "
        "snapshot, now=datetime.fromisoformat(now)). Return just one JSON object with keys "
        "fresh and stale, each containing the full list of returned dictionaries. "
        "Trace the code literally. Check which states are in READY, whether an ancestor "
        "blocks a verified intermediate, the strict greater-than test for age, the "
        "memory reserve for the OS, already assigned tasks and each earlier start. "
        "If needs is empty follow the empty-needs branch even for stale data. "
        "Preserve task, for_goal, decision and reasons on every row. "
        "No markdown or additional explanation.\n\nplanning.py:\n" + source.decode("utf-8") +
        "\n\nInputs:\n" + json.dumps(inputs) +
        "\n\nBefore answering, trace the complete set and the ready set separately in "
        "topological order. Test each immediate dependency against the computed complete "
        "set, never directly against states. Only output rows iterated by the final "
        "ranked loop. Use the same ready set for both fresh and stale. Return JSON only."
    )
    return prompt, expected


def verify_answer(answer, expected):
    require(isinstance(answer, str) and len(answer) <= 8192)
    parsed = json.loads(answer, object_pairs_hook=verify.unique_object)
    # Canonical serialization also distinguishes JSON booleans from integers.
    require(json.dumps(parsed, sort_keys=True, allow_nan=False) == json.dumps(expected, sort_keys=True))


def _differences(answer, expected):
    """Return only schema keys and indices, never model-provided data."""
    try:
        rows = json.loads(answer, object_pairs_hook=verify.unique_object)
        if not isinstance(rows, dict) or set(rows) != set(expected):
            return ["keys"]
        differences = []
        for key, reference in expected.items():
            if not isinstance(rows[key], list) or len(rows[key]) != len(reference):
                differences.append(key + ".length")
                continue
            for index, row in enumerate(reference):
                for field, value in row.items():
                    if rows[key][index].get(field) != value:
                        differences.append(f"{key}.{index}.{field}")
        return differences or ["shape"]
    except (ValueError, TypeError, AttributeError, RecursionError):
        return ["format"]


def verify_history(history, thread, turn, answer):
    require(history["id"] == thread and len(history["turns"]) == 1)
    row = history["turns"][0]
    require(row["id"] == turn and row["status"] == "completed" and row.get("error") is None)
    require(all(item["type"] in ("userMessage", "reasoning", "agentMessage") for item in row["items"]))
    final = [item["text"] for item in row["items"]
             if item["type"] == "agentMessage" and item.get("phase") in (None, "final_answer")]
    require(final and final[-1] == answer)


def main(argv=None):
    args = options(argv)
    stage = "platform"
    try:
        result = host(args)
        stage = "prepare"
        with tempfile.TemporaryDirectory(prefix="autshift-review-") as directory:
            cwd = Path(directory).resolve(strict=True)
            job = SimpleNamespace(cwd=cwd, codex=args.codex, cpu_percent=args.cpu_percent,
                                  memory_mib=args.memory_mib, timeout=args.timeout,
                                  portable=args.portable, cgroup_root=args.cgroup_root)
            dispatcher.check_worker(job)
            prompt, expected = brief(cwd)
            # Keep the existing local CLI login. Do not pass unrelated credentials,
            # API keys, proxy settings or remote endpoints to the child processes.
            env = {key: os.environ[key] for key in ("PATH", "HOME", "CODEX_HOME", "USER", "LANG",
                   "LC_ALL", "LC_CTYPE", "XDG_RUNTIME_DIR", "DBUS_SESSION_BUS_ADDRESS") if key in os.environ}
            standard = dispatcher.server_args

            def source_only(exe):
                return [*standard(exe), "--disable", "shell_tool", "-c", "skills.include_instructions=false"]

            with patch.dict(os.environ, env, clear=True), patch.object(dispatcher, "server_args", source_only):
                stage = "login_status"
                subprocess.run([str(job.codex), "login", "status"], cwd=cwd, shell=False, timeout=20,
                               check=True, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                               stderr=subprocess.DEVNULL)
                stage = "worker"
                with dispatcher.worker(job) as (proc, client):
                    stage = "limits"
                    hard = args.cgroup_root is not None
                    require(proc.limits["cpu_percent"] == args.cpu_percent
                            and proc.limits["memory_mib"] == args.memory_mib
                            and proc.limits["cpu_hard_cap"] is hard and proc.limits["memory_enforced"] is hard)
                    stage = "thread"
                    thread = client.open(str(cwd), model=client.catalog_model(), writable=False)
                    stage = "turn"
                    turn = client.start(thread, prompt)
                    response = client.wait(thread, turn, args.timeout)
                    require(response["status"] == "completed")
                    stage = "history"
                    verify_history(client.read(thread), thread, turn, response["text"])
                    stage = "review"
                    verify_answer(response["text"], expected)
                    stage = "shutdown"
                    proc.stdin.close()
                    require(proc.wait(timeout=10) == 0)
            stage = "workspace"
            source = cwd / "planning.py"
            require(list(cwd.iterdir()) == [source] and not source.is_symlink()
                    and hashlib.sha256(source.read_bytes()).hexdigest() == SOURCE_SHA256)
    except (Exception, KeyboardInterrupt):
        error = {"passed": False, "stage": stage}
        if stage == "review":
            error["mismatch"] = _differences(response.get("text"), expected)
        print(json.dumps(error), file=sys.stderr)
        return 1
    print(json.dumps({**result, "passed": True, "review_cases": len(expected),
                      "limit_mode": "linux_cgroup_v2" if hard else "portable", "hard_limits": hard}))
    return 0


if __name__ == "__main__":
    sys.exit(main())
