# SPDX-License-Identifier: Apache-2.0
"""Forward an explicit dispatcher action to an already running, trusted Linux Lima VM.

Use the same instance and guest paths for the whole queue. The guest enforces
the quotas. Nothing here limits the macOS hypervisor or native Mac processes.
"""

import argparse
import json
import os
from pathlib import Path, PurePosixPath
import re
import subprocess
import sys
import uuid

if __name__ == "__main__":
    sys.path.insert(0, str(Path(__file__).resolve().parent))

import brief_context
import shift_budget
import test_runner
import worktrees


_PYTHON = ["/usr/bin/python3", "-I", "-B"]
_PREFLIGHT = b"""import sys
if sys.platform != "linux" or sys.version_info < (3, 12):
    sys.exit(4)
print("autshift-linux")
"""
# Fixed guest code. All paths and action arguments travel separately in argv.
# DelegateSubgroup keeps the service root empty for cgroup v2 domain controllers.
_SYSTEMD_BOOTSTRAP = """import os
from pathlib import Path, PurePosixPath
import sys

try:
    unit, script, *args = sys.argv[1:]
    location = Path(script).resolve(strict=True)
    scripts = (location.parent if location.name == "dispatcher.py"
               else location.parents[1] / "skills/autshift/scripts")
    sys.path.insert(0, str(scripts))
    import linux_quota as quota

    lines = Path("/proc/self/cgroup").read_text(encoding="utf-8").splitlines()
    relative, = [line[3:] for line in lines if line.startswith("0::")]
    group = PurePosixPath(relative)
    if (group.anchor != "/" or ".." in group.parts or str(group) != relative
            or group.parts[-2:] != (unit, "manager")):
        sys.exit(4)
    root = PurePosixPath("/sys/fs/cgroup", *group.parts[1:-1])
    with quota._directory(root) as fd, quota._directory(root / "manager") as manager:
        mount = quota._mount_id(fd)
        quota._check_mount(mount)
        if (quota._mount_id(manager) != mount
                or quota._read(manager, "cgroup.procs").split() != [str(os.getpid())]
                or quota._read(fd, "cgroup.type") != "domain"
                or quota._read(fd, "cgroup.procs")
                or not {"cpu", "memory"} <= set(quota._read(fd, "cgroup.controllers").split())):
            sys.exit(4)
        with quota._writer(fd, "cgroup.subtree_control") as stream:
            quota._send(stream, "+cpu +memory")
        quota._check_parent(fd)
    python = "/usr/bin/python3"
    os.execv(python, [python, "-I", "-B", script, *args, "--cgroup-root", str(root)])
except (ImportError, OSError, RuntimeError, ValueError):
    sys.exit(4)
"""
_LIMITS = {"--cpu-percent", "--memory-mib", "--timeout"}
_TESTS = {"--test", "--check"}
_CONTEXT = {"--context-file", "--context-lines", "--context-symbol"}
_FLAGS = {"--allow-edits", "--stopped", "--adaptive", "--usage", "--drain", "--compact"}
_PATHS = {"--cwd", "--codex", "--cgroup-root", "--prompt-file", "--repair-file", "--pool-dir"}
_SUBMIT = {"--cwd", "--prompt-file", "--plan", "--task", "--attempt"}
_HOST_LIMITS = _LIMITS | {"--jobs", "--reserve-mib", "--codex-reserve-percent"}
_WORKER_PATHS = {"--cwd", "--codex", "--cgroup-root"}
_WORKER = (_WORKER_PATHS,
           _HOST_LIMITS | {"--profile", "--idle", "--allow-edits", "--adaptive", "--usage", "--drain",
                           "--check-jobs", "--execution", "--activity", "--pool-dir", "--pool-slots",
                           "--wait-reset", "--io-mib-s", "--model-limit"})
_NO_LEDGER = {"check", "capacity"}
# Required and optional public options. Never forward the internal serve token.
_ACTIONS = {
    "check": ({"--cwd", "--cgroup-root"}, _LIMITS | _TESTS),
    "capacity": (_WORKER_PATHS | {"--profile"}, _HOST_LIMITS),
    "submit": (_SUBMIT, _CONTEXT | {"--candidate", "--resume-from", "--model"}),
    "submit-edit": (_SUBMIT | {"--allow-file"}, _TESTS | _CONTEXT | {
        "--model", "--check-cpu", "--check-memory-mib", "--max-repairs", "--repair-file", "--phase", "--compact"}),
    "integrate": ({"--branch", "--attempt", "--cgroup-root"}, _LIMITS | _TESTS),
    "integration": ({"--branch"}, set()),
    "recover-integration": ({"--branch"}, set()),
    "serve": _WORKER,
    "start": _WORKER,
    "forecast": (set(), set()),
    "status": (set(), set()),
    "activity": ({"--mode"}, set()),
    "result": ({"--attempt"}, set()),
    "pause": ({"--attempt"}, set()),
    "resume": ({"--attempt"}, set()),
    "priority": ({"--attempt", "--level"}, set()),
    "interrupt": ({"--attempt"}, set()),
    "steer": ({"--attempt", "--prompt-file"}, set()),
    "shutdown": (set(), set()),
    "recover": ({"--attempt", "--stopped"}, set()),
    "retry-checks": ({"--attempt", "--stopped", "--cgroup-root"}, {"--timeout"}),
}


class _Parser(argparse.ArgumentParser):
    def error(self, message):
        # argparse diagnostics can contain the value of an unknown argument.
        raise ValueError("invalid wrapper arguments, see --help")


def _absolute(value, name=None):
    path = PurePosixPath(value)
    if (path.anchor != "/" or ".." in path.parts or str(path) != value
            or not path.name or (name and path.name != name)
            or not value.isprintable() or "\\" in value):
        raise ValueError("expected a canonical absolute path")
    return value


def _validate(args, probe, systemd_user):
    if probe:
        if systemd_user and not args:
            return "probe"
        if systemd_user:
            raise ValueError("the systemd user probe takes no arguments after --")
        if len(args) != 2 or args[0] != "--cgroup-root":
            raise ValueError("probe requires only --cgroup-root PATH")
        _absolute(args[1])
        return "probe"
    if len(args) >= 3 and args[0] == "--db" and args[2] not in _NO_LEDGER:
        _absolute(args[1])
        args = args[2:]
    elif not args or args[0] not in _NO_LEDGER:
        raise ValueError("use --db FILE before the action except for check and capacity")
    action = args[0]
    if action not in _ACTIONS:
        raise ValueError("unknown dispatcher action")
    required, optional = _ACTIONS[action]
    if systemd_user:
        if action not in ("check", "capacity", "serve", "integrate", "retry-checks"):
            raise ValueError("--systemd-user requires a foreground execution action")
        required = required - {"--cgroup-root"}
    repeatable = _TESTS | _CONTEXT | {"--model-limit"} | ({"--attempt"} if action == "integrate" else {"--allow-file"})
    context = {key: [] for key in _CONTEXT}
    editable, tests = [], []
    profile = reserve = None
    seen = set()
    options = iter(args[1:])
    for key in options:
        if key == "--reuse-process" and action in ("start", "serve"):
            # Even without an explicit root, --systemd-user supplies one at exec.
            raise ValueError("the Lima worker requires cgroups and cannot reuse processes")
        if key not in required | optional or (key in seen and key not in repeatable):
            raise ValueError("unsupported or repeated dispatcher option")
        seen.add(key)
        if key in _FLAGS:
            continue
        value = next(options, "")
        if not value or value.startswith("-") or not value.isprintable():
            raise ValueError("expected a separate dispatcher option value")
        if key in _PATHS:
            _absolute(value)
        elif key in ("--mode", "--activity") and value not in ("auto", "idle", "active"):
            raise ValueError("invalid presence override")
        elif key == "--profile":
            profile = shift_budget.PROFILES.get(value)
            if profile is None:
                raise ValueError("invalid shift profile")
        elif key == "--codex-reserve-percent":
            if not re.fullmatch(r"[0-9]{1,3}", value):
                raise ValueError("invalid Codex reserve")
            reserve = int(value)
        elif key == "--execution" and value not in ("auto", "direct", "orchestrated"):
            raise ValueError("invalid execution mode")
        elif key == "--phase" and value not in ("development", "repair"):
            raise ValueError("invalid edit phase")
        elif key in _CONTEXT:
            context[key].append(value)
        elif key == "--allow-file":
            editable.append(value)
        elif key in _TESTS:
            tests.append(value)
    if reserve is not None and (profile is None or not profile.codex_reserve_percent <= reserve <= 100):
        raise ValueError("Codex reserve requires a compatible shift profile")
    if "--cgroup-root" in required - seen:
        raise ValueError("execution requires --cgroup-root PATH")
    if not required <= seen or (action in ("check", "submit-edit") and not seen & _TESTS):
        raise ValueError("missing required dispatcher option")
    # Syntax only. Resolve guest paths and read selected files only in the guest.
    if seen & _CONTEXT:
        brief_context._requests(context["--context-file"], context["--context-lines"], context["--context-symbol"])
    if editable:
        worktrees.validate_paths(editable)
    if tests:
        test_runner.validate_tests(tests)
    return action


def _command(argv):
    parser = _Parser(description=__doc__, allow_abbrev=False,
                     epilog="After -- supply dispatcher arguments or --cgroup-root PATH for the probe. "
                            "Omit --cgroup-root with --systemd-user. Keep the -- separator.")
    parser.add_argument("--limactl", required=True, help="absolute path to the trusted Mac limactl")
    parser.add_argument("--instance", required=True, help="running local Linux instance")
    parser.add_argument("--systemd-user", action="store_true",
                        help="use a transient user service for check, capacity, serve, integrate, retry-checks "
                             "or probe in a systemd 254+ guest with CPU and memory delegation")
    program = parser.add_mutually_exclusive_group(required=True)
    program.add_argument("--guest-dispatcher", help="absolute Linux path to dispatcher.py")
    program.add_argument("--guest-probe", help="absolute Linux path to tests/probe_limits.py")
    split = argv.index("--") if "--" in argv else len(argv)
    host = parser.parse_args(argv[:split])
    if split == len(argv):
        raise ValueError("missing -- separator")
    keys = [arg.partition("=")[0] for arg in argv[:split] if arg.startswith("--")]
    if len(keys) != len(set(keys)):
        raise ValueError("duplicate wrapper option")
    if sys.platform != "darwin":
        raise ValueError("this launcher requires a macOS host")
    if not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_-]{0,62}", host.instance):
        raise ValueError("invalid Lima instance name")
    lima = _absolute(host.limactl, "limactl")
    if (not os.path.isfile(lima) or not os.access(lima, os.X_OK)
            or PurePosixPath(os.path.realpath(lima)).name != "limactl"):
        raise OSError("limactl is unavailable")
    probe = host.guest_probe is not None
    script = (_absolute(host.guest_probe, "probe_limits.py") if probe
              else _absolute(host.guest_dispatcher, "dispatcher.py"))
    args = argv[split + 1:]
    action = _validate(args, probe, host.systemd_user)
    # Lima shell quotes each argument itself. Never join or pre-quote them.
    prefix = [lima, "shell", "--tty=false", "--workdir", "/", host.instance, "--"]
    command = [*_PYTHON, script, *args]
    if host.systemd_user:
        unit = "autshift-" + uuid.uuid4().hex + ".service"
        command = [
            "/usr/bin/systemd-run", "--user", "--quiet", "--collect", "--wait", "--pipe",
            "--property=Delegate=yes", "--property=DelegateSubgroup=manager",
            "--expand-environment=no", "--no-ask-password", "--working-directory=/",
            "--unit=" + unit, "--description=AutShift guest worker", "--",
            *_PYTHON, "-c", _SYSTEMD_BOOTSTRAP, unit, script, *args,
        ]
    return prefix, command, action


def _unique(pairs):
    obj = dict(pairs)
    if len(obj) != len(pairs):
        raise ValueError("duplicate key")
    return obj


def _checks_passed(checks):
    """Validate the test_runner summary, including zero-test and timeout failures."""
    if (not isinstance(checks, dict) or type(checks.get("passed")) is not bool
            or not isinstance(checks.get("reason"), str) or not checks["reason"]
            or checks["passed"] != (checks["reason"] == "passed")
            or any(type(checks.get(k)) is not int or checks[k] < 0 for k in ("count", "skipped"))
            or (checks["passed"] and checks["count"] == 0)):
        raise ValueError
    return checks["passed"]


def _confirm(action, obj, code, *, args):
    if action != "probe" and "--cgroup-root" not in _ACTIONS[action][0]:
        return  # A receipt read may legitimately describe a failed integration.
    if obj.get("limit_mode") != "linux_cgroup_v2" or type(obj.get("hard_limits")) is not bool:
        raise ValueError
    if action in ("probe", "check", "retry-checks", "integrate") and code not in (0, 1):
        raise ValueError  # Input errors, conflicts and transport errors have no result document.
    if action == "probe":
        # A failed load probe may report a failure before initial quota setup.
        if obj.get("passed") is not (code == 0) or (not code and not obj["hard_limits"]):
            raise ValueError
        return
    if not obj["hard_limits"]:
        raise ValueError
    if action == "capacity":
        name = args[args.index("--profile") + 1]
        reserve = (int(args[args.index("--codex-reserve-percent") + 1]) if "--codex-reserve-percent" in args
                   else shift_budget.PROFILES[name].codex_reserve_percent)
        if (code or obj.get("profile") != name or obj.get("codex_reserve_percent") != reserve
                or not all(isinstance(obj.get(k), dict) for k in ("account", "host", "available"))
                or not all(type(obj["account"].get(k)) is bool for k in ("known", "allowed"))):
            raise ValueError
    elif action in ("start", "serve"):
        drain = "--drain" in args
        # A finite batch can finish before start observes the worker PID.
        if action == "start" and obj.get("state") == "started":
            if code or type(obj.get("pid")) is not int or obj["pid"] <= 1 or "exit_reason" in obj:
                raise ValueError
            return
        if code or obj.get("state") != "stopped" or "pid" in obj or (action == "start" and not drain):
            raise ValueError
        if drain:
            if obj.get("exit_reason") not in ("empty", "idle", "shutdown", "pending"):
                raise ValueError
        elif "exit_reason" in obj:
            raise ValueError
    elif action == "check":
        if _checks_passed(obj) != (code == 0):
            raise ValueError
    elif action in ("integrate", "retry-checks"):
        success = "integrated" if action == "integrate" else "passed"
        if obj.get("stage") != ("failed" if code else success):
            raise ValueError
        checks = obj.get("checks")
        if code == 0:
            if obj.get("error") is not None or not _checks_passed(checks):
                raise ValueError
        else:
            # A merge may fail before testing. A checkout or ref may change after a pass.
            if not isinstance(obj.get("error"), str) or not obj["error"]:
                raise ValueError
            if checks is not None:
                _checks_passed(checks)


def main(argv=None):
    try:
        prefix, args, action = _command(sys.argv[1:] if argv is None else argv)
        env = {key: os.environ[key] for key in ("HOME", "LIMA_HOME") if key in os.environ}
        env["PATH"] = "/usr/bin:/bin:/usr/sbin:/sbin:/opt/homebrew/bin:/usr/local/bin"
        transport = dict(env=env, shell=False, close_fds=True, capture_output=True, cwd="/")
        check = subprocess.run([*prefix, *_PYTHON, "-"], input=_PREFLIGHT, timeout=30, **transport)
        if check.returncode or check.stdout.strip() != b"autshift-linux":
            print("Check the running Lima guest and Linux /usr/bin/python3 >= 3.12.", file=sys.stderr)
            return check.returncode or 4
        # The guest owns worker deadlines. In particular serve can span many jobs.
        reply = subprocess.run([*prefix, *args], stdin=subprocess.DEVNULL, **transport)
    except ValueError as exc:
        print(f"Invalid input: {exc}", file=sys.stderr)
        return 2
    except (OSError, subprocess.SubprocessError):
        print("Lima transport unavailable. Inspect the guest before retrying.", file=sys.stderr)
        return 4

    try:
        obj = json.loads(reply.stdout.decode("utf-8"), object_pairs_hook=_unique)
        if not isinstance(obj, dict) or not obj or {"host_system", "guest_system"} & obj.keys():
            raise ValueError
        _confirm(action, obj, reply.returncode, args=args)
        obj.update(host_system="Darwin", guest_system="Linux")
        output = json.dumps(obj, sort_keys=True, allow_nan=False)
    except (ValueError, RecursionError):
        print("No confirmed guest result. Inspect the guest before retrying.", file=sys.stderr)
        return reply.returncode or 4
    print(output)
    return reply.returncode


if __name__ == "__main__":
    sys.exit(main())
