# SPDX-License-Identifier: Apache-2.0
"""Exercise hard CPU, memory and cleanup controls in disposable delegated Linux cgroups."""

import argparse
from contextlib import contextmanager, ExitStack
import json
import os
from pathlib import Path
import platform
import re
import select
import signal
import struct
import sys
import tempfile
import time
import traceback


sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "skills/autshift/scripts"))
import process_host


PERCENT = 25
CAP_MIB = 80
CHILD_MIB = 42
CHILDREN = {"cpu": 3, "single": 1, "joint": 2, "session": 1}

# Two gates. Only fork after confirming the controls. Only start the workload
# after the parent has observed all the children inside that same cgroup.
LOAD = r"""
import os, signal, struct, sys, time

signal.alarm(20)
mode, count, size = sys.argv[1], int(sys.argv[2]), int(sys.argv[3])
if os.read(0, 1) != b"F":
    sys.exit(2)
reader, writer = os.pipe()
children = []
for index in range(count):
    child = os.fork()
    if child:
        children.append(child)
        continue
    signal.alarm(18)
    os.close(writer)
    if mode == "session":
        os.setsid()
    if mode == "cpu":
        # A fixed-size packet fits in one atomic pipe write. Warm the clock
        # and packer before starting either side of the accounting window.
        pid = os.getpid()
        time.process_time_ns()
        os.write(1, struct.pack("!QQ", pid, 0))
    if os.read(reader, 1) != b"G":
        os._exit(3)
    if mode == "cpu":
        start = time.process_time_ns()
        until = time.monotonic_ns() + 2_500_000_000
        while time.monotonic_ns() < until:
            pass
        measurement = (time.process_time_ns() - start) // 1000
        os.write(1, struct.pack("!QQ", pid, measurement))
        # The leader consumed the host's G before releasing this child.
        # The host now holds stdin open until it has read the group counters.
        os._exit(0 if not os.read(0, 1) else 6)
    elif mode == "session":
        time.sleep(15)
        os._exit(4)
    else:
        if index:
            while not os.path.exists("sample-0"):
                time.sleep(0.01)
        payload = bytearray(size)
        for offset in range(0, size, 4096):
            payload[offset] = 1
        measurement = len(payload)
    with open(f"pending-{index}", "w", encoding="ascii") as output:
        output.write(str(measurement))
    os.replace(f"pending-{index}", f"sample-{index}")
    if mode == "joint":
        time.sleep(5)
    os._exit(0)
os.close(reader)
if os.read(0, 1) != b"G":
    sys.exit(5)
os.write(writer, b"G" * count)
os.close(writer)
if mode != "session":
    statuses = [os.waitpid(child, 0)[1] for child in children]
    sys.exit(int(any(statuses)))
"""


def require(condition):
    if not condition:
        raise RuntimeError("runtime limit verification failed")


@contextmanager
def narrow_affinity():
    original = os.sched_getaffinity(0)
    selected = set(sorted(original)[:2])
    require(selected)
    try:
        os.sched_setaffinity(0, selected)
        require(os.sched_getaffinity(0) == selected)
        yield len(selected)
    finally:
        os.sched_setaffinity(0, original)
        require(os.sched_getaffinity(0) == original)


def leaf_path(root, pid):
    rows = Path(f"/proc/{pid}/cgroup").read_text(encoding="utf-8").splitlines()
    names = [Path(row[3:]).name for row in rows if row.startswith("0::")]
    require(len(names) == 1 and re.fullmatch(r"autshift-[0-9a-f]{32}", names[0]))
    return root / names[0]


def members(leaf, count):
    deadline = time.monotonic() + 4
    while True:
        pids = {int(pid) for pid in (leaf / "cgroup.procs").read_text(encoding="ascii").split()}
        if len(pids) == count:
            return pids
        require(time.monotonic() < deadline)
        time.sleep(0.01)


def confirm_limits(leaf, limits, cores):
    quota, period = limits["cpu_quota_us"], limits["cpu_period_us"]
    require(limits["cpu_hard_cap"] is True and limits["memory_enforced"] is True
            and period > 0 and quota == cores * period * PERCENT // 100
            and limits["memory_max_bytes"] == CAP_MIB << 20)
    controls = {"cpu.max": f"{quota} {period}", "memory.max": str(CAP_MIB << 20),
                "memory.swap.max": "0", "memory.oom.group": "1"}
    for name, value in controls.items():
        require((leaf / name).read_text(encoding="ascii").strip() == value)
    return {"cpu_quota_us": quota, "cpu_period_us": period, "memory_max_bytes": CAP_MIB << 20}


def watch_session(pid, stack):
    # A pidfd distinguishes exit (even before reaping) from PID reuse.
    fd = os.pidfd_open(pid)
    stack.callback(os.close, fd)
    watcher = select.poll()
    watcher.register(fd, select.POLLIN)
    deadline = time.monotonic() + 2
    while os.getsid(pid) != pid:
        require(time.monotonic() < deadline)
        time.sleep(0.01)
    require(not watcher.poll(0))
    return lambda: any(mask & select.POLLIN for _, mask in watcher.poll(2000))


def cpu_packets(stream, expected, *, ready):
    """Wait for one packet from every observed child, with an overall deadline."""
    header = struct.Struct("!QQ")
    deadline = time.monotonic() + 10
    result = {}
    while len(result) < len(expected):
        packet = bytearray()
        while len(packet) < header.size:
            left = deadline - time.monotonic()
            require(left > 0 and select.select([stream], [], [], left)[0])
            chunk = stream.read(header.size - len(packet))
            require(chunk)
            packet.extend(chunk)
        pid, usec = header.unpack(packet)
        require(pid in expected and pid not in result and (usec == 0) == ready)
        result[pid] = usec
    return [result[pid] for pid in sorted(expected)]


def check_cpu(data, samples):
    budget = data["elapsed_usec"] * data["cpu_quota_us"] / data["cpu_period_us"]
    usage = data["usage_usec"]
    data.update(child_cpu_usec=samples, quota_utilization=round(usage / budget, 3))
    data["accounting_gap_usec"] = usage - sum(samples)
    # Account for partial periods at either edge of the measurement.
    require(data["nr_throttled"] >= 3 and budget / 2 <= usage <= budget + 2 * data["cpu_quota_us"])
    require(len(samples) == CHILDREN["cpu"] and min(samples) > 0
            and abs(sum(samples) - usage) <= max(25_000, usage // 10))


def trial(root, cores, mode, data):
    count = CHILDREN[mode]
    argv = [sys.executable, "-I", "-B", "-S", "-c", LOAD, mode, str(count), str(CHILD_MIB << 20)]
    with tempfile.TemporaryDirectory(prefix="autshift-quota-") as directory, ExitStack() as stack:
        cwd = Path(directory)
        with process_host.limited_process(argv, cwd, PERCENT, CAP_MIB, cgroup_root=root) as proc:
            leaf = leaf_path(root, proc.pid)
            data.update(confirm_limits(leaf, proc.limits, cores))
            require(members(leaf, 1) == {proc.pid})
            require(proc.stdin.write(b"F") == 1)
            proc.stdin.flush()
            group = members(leaf, count + 1)
            require(proc.pid in group)
            if mode == "cpu":
                children = group - {proc.pid}
                cpu_packets(proc.stdout, children, ready=True)
            confirm_limits(leaf, proc.limits, cores)
            before = proc.stats()
            start = time.monotonic_ns()
            require(proc.stdin.write(b"G") == 1)
            if mode == "cpu":
                samples = cpu_packets(proc.stdout, children, ready=False)
                elapsed = (time.monotonic_ns() - start) // 1000
                after = proc.stats()
                require(members(leaf, count + 1) == group)
            proc.stdin.close()
            status = proc.wait(timeout=12)
            if mode != "cpu":
                elapsed = (time.monotonic_ns() - start) // 1000
            if mode == "session":
                child, = members(leaf, 1)
                require(child in group - {proc.pid})
                exited = watch_session(child, stack)
            else:
                require(not members(leaf, 0))
            final = proc.stats()
            if mode != "cpu":
                after = final
            else:
                require(final["oom_kill"] == after["oom_kill"])
                data["teardown_cpu_usec"] = final["usage_usec"] - after["usage_usec"]
                require(data["teardown_cpu_usec"] >= 0)
            data.update(children=count, elapsed_usec=elapsed, exit_code=status,
                        memory_peak_bytes=after["memory_peak_bytes"])
            for key in ("usage_usec", "nr_throttled", "oom_kill"):
                data[key] = after[key] - before[key]
                require(data[key] >= 0)
            if mode == "joint":
                require(status == -signal.SIGKILL and data["oom_kill"] > 0)
            else:
                require(status == 0 and data["oom_kill"] == 0)
            if mode == "cpu":
                check_cpu(data, samples)
            if mode in ("single", "joint"):
                require(int((cwd / "sample-0").read_text(encoding="ascii")) == CHILD_MIB << 20)
                peak = data["memory_peak_bytes"]
                require(peak is None or peak >= CHILD_MIB << 20)
                data["child_mib"] = CHILD_MIB
        if mode == "session":
            data["setsid_child_exited"] = exited()
            require(data["setsid_child_exited"])
        # A populated cgroup cannot be removed. The host must remove only its own leaf.
        data["leaf_removed"] = not leaf.exists()
        require(data["leaf_removed"])


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument("--cgroup-root", required=True, type=Path, help="already delegated Linux cgroup v2 domain")
    root = parser.parse_args(argv).cgroup_root
    result = {"limit_mode": "linux_cgroup_v2", "hard_limits": False, "passed": False}
    stage = "platform"
    try:
        require(sys.platform == "linux" and root.is_absolute() and ".." not in root.parts and root.is_dir())
        machine = platform.machine().lower()
        result.update(arch={"aarch64": "arm64", "amd64": "x86_64"}.get(machine, machine),
                      unprivileged=os.geteuid() != 0, cpu_percent=PERCENT)
        stage = "affinity"
        with narrow_affinity() as cores:
            result["cpus"] = cores
            for stage in ("cpu", "single", "joint", "session"):
                # Retain aggregate counters even if a subsequent comparison fails.
                result[stage] = {}
                trial(root, cores, stage, result[stage])
                result["hard_limits"] = True
            stage = "restore_affinity"
        result["passed"] = True
    except (Exception, KeyboardInterrupt) as exc:
        result["failed_stage"] = stage
        frames = traceback.extract_tb(exc.__traceback__)
        location = frames[-2] if frames[-1].name == "require" and len(frames) > 1 else frames[-1]
        result.update(error=type(exc).__name__, module=Path(location.filename).name,
                      line=location.lineno, errno=getattr(exc, "errno", None))
    print(json.dumps(result, sort_keys=True))
    return 0 if result["passed"] else 1


if __name__ == "__main__":
    sys.exit(main())
