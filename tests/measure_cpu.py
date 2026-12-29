# SPDX-License-Identifier: Apache-2.0
"""Short sequential CPU-cap measurements. No worker outside the private job."""

import json
import os
from pathlib import Path
import statistics
import sys

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent / "skills/autshift/scripts"))
from winjob import limited_process


WORK = """
import json, time
steps = 0
sample = range(8192)
start = time.perf_counter()
start_cpu = time.process_time()
while time.perf_counter() - start < 2.5:
    total = sum(sample)
    steps += 1
elapsed_cpu = time.process_time() - start_cpu
elapsed = time.perf_counter() - start
assert total == 33550336
print(json.dumps(dict(cpu_s=elapsed_cpu, wall_s=elapsed,
                      ratio=elapsed_cpu / elapsed, steps=steps)))
"""

print(json.dumps(dict(windows=str(sys.getwindowsversion()), python=sys.version,
                      logical_cpus=os.cpu_count(), process_cpus=getattr(os, "process_cpu_count", lambda: None)())))
samples = {1: [], 25: []}
for cap in (1, 25, 25, 1):
    with limited_process([sys.executable, "-I", "-B", "-c", WORK], HERE, cap, 128) as p:
        p.stdin.close()
        if p.wait(timeout=15):
            raise RuntimeError("benchmark worker failed")
        observed = json.loads(p.stdout.read())
        print(json.dumps(dict(limits=p.limits, **observed)), flush=True)
        samples[cap].append(observed["ratio"])
print(json.dumps({cap: statistics.mean(ratios) for cap, ratios in samples.items()}))
