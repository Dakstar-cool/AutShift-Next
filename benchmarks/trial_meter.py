# SPDX-License-Identifier: Apache-2.0
"""Common sampling for a whole arm, including the plain sequential client."""

import ast
import math
import threading
import time


class Meter:
    interval = 0.25

    def __init__(self, source):
        self.source = source
        self.stop = threading.Event()
        self.thread = threading.Thread(target=self.sample, daemon=True)
        self.cpu, self.free, self.rss, self.delay = [], [], [], []
        self.missed = 0

    def sample(self):
        import psutil

        process = psutil.Process()
        psutil.cpu_percent()
        expected = time.perf_counter()
        while not self.stop.is_set():
            # Simple editor proxy: wake a thread and parse the same pristine module.
            ast.parse(self.source)
            self.delay.append(1000 * (time.perf_counter() - expected))
            try:
                if len(self.delay) > 1:
                    self.cpu.append(psutil.cpu_percent())
                self.free.append(psutil.virtual_memory().available // 2**20)
                total = process.memory_info().rss
                for child in process.children(recursive=True):
                    try:
                        total += child.memory_info().rss
                    except psutil.NoSuchProcess:
                        pass
                self.rss.append(total / 2**20)
            except (psutil.Error, OSError):
                self.missed += 1
            expected = time.perf_counter() + self.interval
            self.stop.wait(max(0, expected - time.perf_counter()))

    def __enter__(self):
        ast.parse(self.source)
        self.thread.start()
        self.started = time.perf_counter()
        return self

    def __exit__(self, *exc):
        self.wall = time.perf_counter() - self.started
        self.stop.set()
        self.thread.join()

    def metrics(self):
        p95 = sorted(self.delay)[math.ceil(.95 * len(self.delay)) - 1] if self.delay else None
        return dict(wall_s=round(self.wall, 6), cpu_peak_pct=max(self.cpu, default=None),
                    free_min_mib=min(self.free, default=None), rss_peak_mib=max(self.rss, default=None),
                    interactive_p95_ms=p95, probe_samples=len(self.delay), missed_samples=self.missed)


def usage(samples):
    if not samples or any(item is None for item in samples):
        return None
    return {key: sum(item[key] for item in samples)
            for key in ("totalTokens", "inputTokens", "cachedInputTokens", "outputTokens",
                        "reasoningOutputTokens")}
