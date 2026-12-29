# SPDX-License-Identifier: Apache-2.0
"""Forward an explicit dispatcher action to an already running, trusted Linux Lima VM.

Use the same instance and guest paths for the whole queue. The guest enforces
the quotas. Nothing here limits the macOS hypervisor or native Mac processes.
"""

import argparse
import json
import os
from pathlib import PurePosixPath
import re
import subprocess
import sys


_PYTHON = ["/usr/bin/python3", "-I", "-B"]
_PREFLIGHT = b"""import sys
if sys.platform != "linux" or sys.version_info < (3, 12):
    sys.exit(4)
print("autshift-linux")
"""
_LIMITS = {"--cpu-percent", "--memory-mib", "--timeout"}
_TESTS = {"--test", "--check"}
_FLAGS = {"--allow-edits", "--stopped"}
_PATHS = {"--cwd", "--codex", "--cgroup-root", "--prompt-file"}
_SUBMIT = {"--cwd", "--prompt-file", "--plan", "--task", "--attempt"}
_WORKER = ({"--cwd", "--codex", "--cgroup-root"}, _LIMITS | {"--jobs", "--idle", "--allow-edits"})
# Required and optional public options. Never forward the internal serve token.
_ACTIONS = {
    "check": ({"--cwd", "--cgroup-root"}, _LIMITS | _TESTS),
    "submit": (_SUBMIT, {"--candidate", "--resume-from", "--model"}),
    "submit-edit": (_SUBMIT | {"--allow-file"}, _TESTS | {"--model"}),
    "integrate": ({"--branch", "--attempt", "--cgroup-root"}, _LIMITS | _TESTS),
    "integration": ({"--branch"}, set()),
    "recover-integration": ({"--branch"}, set()),
    "serve": _WORKER,
    "start": _WORKER,
    "status": (set(), set()),
    "result": ({"--attempt"}, set()),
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


def _validate(args, probe):
    if probe:
        if len(args) != 2 or args[0] != "--cgroup-root":
            raise ValueError("probe requires only --cgroup-root PATH")
        _absolute(args[1])
        return True
    if len(args) >= 3 and args[0] == "--db" and args[2] != "check":
        _absolute(args[1])
        args = args[2:]
    elif not args or args[0] != "check":
        raise ValueError("use --db FILE before the action except for check")
    action = args[0]
    if action not in _ACTIONS:
        raise ValueError("unknown dispatcher action")
    required, optional = _ACTIONS[action]
    repeatable = _TESTS | ({"--attempt"} if action == "integrate" else {"--allow-file"})
    seen = set()
    options = iter(args[1:])
    for key in options:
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
    if "--cgroup-root" in required - seen:
        raise ValueError("execution requires --cgroup-root PATH")
    if not required <= seen or (action in ("check", "submit-edit") and not seen & _TESTS):
        raise ValueError("missing required dispatcher option")
    return "--cgroup-root" in required


def _command(argv):
    parser = _Parser(description=__doc__, allow_abbrev=False,
                     epilog="After -- supply guest dispatcher arguments or --cgroup-root PATH for the probe.")
    parser.add_argument("--limactl", required=True, help="absolute path to the trusted Mac limactl")
    parser.add_argument("--instance", required=True, help="running local Linux instance")
    program = parser.add_mutually_exclusive_group(required=True)
    program.add_argument("--guest-dispatcher", help="absolute Linux path to dispatcher.py")
    program.add_argument("--guest-probe", help="absolute Linux path to tests/probe_limits.py")
    split = argv.index("--") if "--" in argv else len(argv)
    host = parser.parse_args(argv[:split])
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
    enforce = _validate(args, probe)
    # Lima shell quotes each argument itself. Never join or pre-quote them.
    prefix = [lima, "shell", "--tty=false", "--workdir", "/", host.instance, "--", *_PYTHON]
    return prefix, [script, *args], enforce, probe


def _unique(pairs):
    obj = dict(pairs)
    if len(obj) != len(pairs):
        raise ValueError("duplicate key")
    return obj


def main(argv=None):
    try:
        prefix, args, enforce, probe = _command(sys.argv[1:] if argv is None else argv)
        env = {key: os.environ[key] for key in ("HOME", "LIMA_HOME") if key in os.environ}
        env["PATH"] = "/usr/bin:/bin:/usr/sbin:/sbin:/opt/homebrew/bin:/usr/local/bin"
        transport = dict(env=env, shell=False, close_fds=True, capture_output=True, cwd="/")
        check = subprocess.run([*prefix, "-"], input=_PREFLIGHT, timeout=30, **transport)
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
        if enforce and obj.get("limit_mode") != "linux_cgroup_v2":
            raise ValueError
        # A failed load probe reports the stage even when initial quota setup failed.
        if probe and (obj.get("passed") is not (reply.returncode == 0)
                      or type(obj.get("hard_limits")) is not bool):
            raise ValueError
        if enforce and not (probe and reply.returncode) and obj.get("hard_limits") is not True:
            raise ValueError
        obj.update(host_system="Darwin", guest_system="Linux")
        output = json.dumps(obj, sort_keys=True, allow_nan=False)
    except (ValueError, RecursionError):
        print("No confirmed guest result. Inspect the guest before retrying.", file=sys.stderr)
        return reply.returncode or 4
    print(output)
    return reply.returncode


if __name__ == "__main__":
    sys.exit(main())
