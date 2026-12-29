# SPDX-License-Identifier: Apache-2.0
"""Read a local capacity snapshot. Run with python -I -B from the project."""

import argparse
import csv
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys

try:
    import psutil
except (ImportError, OSError):
    psutil = None


def memory_mib():
    if psutil is None:
        return None
    try:
        mem = psutil.virtual_memory()
        return {"available": mem.available // 2**20, "total": mem.total // 2**20}
    except (OSError, psutil.Error, NotImplementedError):
        return None


def cpu_samples(interval=0.7, *, affinity=False):
    if psutil is None:
        return None
    try:
        if affinity and hasattr(os, "sched_getaffinity"):
            cores = os.sched_getaffinity(0)
            samples = []
            for _ in range(3):
                load = psutil.cpu_percent(interval=interval, percpu=True)
                if not cores or max(cores) >= len(load) or cores != os.sched_getaffinity(0):
                    return None
                samples.append(sum(load[i] for i in cores) / len(cores))
            return samples
        return [psutil.cpu_percent(interval=interval) for _ in range(3)]
    except (OSError, psutil.Error, NotImplementedError):
        return None


def volume_summary(locations):
    """Group paths on the same filesystem without exposing the paths."""
    volumes = {}
    unknown = []
    for role, path in locations:
        if not path or (os.name == "nt" and str(path).startswith(("\\\\", "//"))):
            unknown.append(role)
            continue
        try:
            path = Path(path).resolve(strict=True)
            device = path.stat().st_dev
            usage = shutil.disk_usage(path)
        except (OSError, RuntimeError):
            unknown.append(role)
            continue
        # A quota can make available space differ across paths on one volume.
        group = volumes.setdefault(device, {
            "volume": path.drive or f"volume-{len(volumes) + 1}",
            "roles": [], "free_mib": usage.free // 2**20,
            "total_mib": usage.total // 2**20,
        })
        group["roles"].append(role)
        group["free_mib"] = min(group["free_mib"], usage.free // 2**20)
    return list(volumes.values()), unknown


def nvidia_snapshot():
    """Query trusted system locations only. Absence of telemetry is inconclusive."""
    if sys.platform == "win32":
        paths = [Path(os.environ.get("SystemRoot", "C:/Windows")) / "System32/nvidia-smi.exe",
                 Path(os.environ.get("ProgramFiles", "C:/Program Files")) /
                 "NVIDIA Corporation/NVSMI/nvidia-smi.exe"]
    else:
        paths = [Path("/usr/bin/nvidia-smi"), Path("/usr/local/bin/nvidia-smi")]
    try:
        exe = next((p for p in paths if p.is_absolute() and p.is_file()), None)
        if exe is None:
            return None
        result = subprocess.run(
            [str(exe), "--query-gpu=utilization.gpu,memory.free,memory.total",
             "--format=csv,noheader,nounits"],
            stdin=subprocess.DEVNULL, capture_output=True, timeout=4, check=True,
            creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0,
            text=True, encoding="utf-8", errors="replace",
        )
        readings = []
        for busy, free, total in csv.reader(result.stdout.splitlines()):
            reading = {"busy_percent": int(busy), "free_mib": int(free), "total_mib": int(total)}
            if not 0 <= reading["busy_percent"] <= 100:
                return None
            if reading["total_mib"] <= 0:
                return None
            if not 0 <= reading["free_mib"] <= reading["total_mib"]:
                return None
            readings.append(reading)
        return readings or None
    except (OSError, subprocess.SubprocessError, ValueError, csv.Error):
        return None


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--path", action="append", default=[],
                        help="Additional existing local directory, e.g. a build cache")
    parser.add_argument("--nvidia", action="store_true", help="Query local NVIDIA GPUs")
    args = parser.parse_args()
    temp = os.getenv("TMPDIR") or os.getenv("TEMP") or os.getenv("TMP")
    if not temp and os.name == "posix":
        temp = "/tmp"
    locations = [("project", "."), ("temp", temp)]
    locations.extend((f"extra-{i}", path) for i, path in enumerate(args.path, 1))
    samples = cpu_samples()
    volumes, unknown = volume_summary(locations)
    snapshot = {
        "logical_cpus": os.cpu_count(),
        "cpu_busy_percent_samples": samples,
        "memory_mib": memory_mib(),
        "volumes": volumes,
        "unknown_locations": unknown,
    }
    if args.nvidia:
        snapshot["nvidia"] = nvidia_snapshot()
    snapshot["time_utc"] = datetime.now(timezone.utc).isoformat(timespec="seconds")
    print(json.dumps(snapshot))


if __name__ == "__main__":
    main()
