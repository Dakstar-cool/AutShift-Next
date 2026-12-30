# SPDX-License-Identifier: Apache-2.0
"""Short-lived estimates from sanitized, account-wide rolling windows."""

from collections import deque
from math import ceil


_MIN_SPAN = 60
_MAX_GAP = 600
_MAX_SPAN = 1800


def empty(reason, samples=0, reserve_seconds=None):
    return dict(reserve_seconds=reserve_seconds, exhaustion_seconds=None, samples=samples, reason=reason)


class History:
    """Keep only numeric observations in memory. Forecasts never grant capacity."""

    def __init__(self):
        self._points = deque(maxlen=256)
        self._windows = ()
        self._target = None
        self._errors = deque(maxlen=31)

    def accuracy(self):
        """Bound the timing error by the last two samples bracketing the crossing."""
        count = len(self._errors)
        if not count:
            return dict(scored=0, min_mae_seconds=None, max_mae_seconds=None)
        return dict(scored=count, min_mae_seconds=round(sum(x for x, _ in self._errors) / count, 3),
                    max_mae_seconds=round(sum(y for _, y in self._errors) / count, 3))

    def observe(self, data, requested, now, reserve):
        previous = self._target
        self._target = None
        rate, forecast = self._estimate(data, requested, now, reserve)
        rows = data.get("windows") or []
        if data.get("known") and rows and all(w["resets_at"] and w["resets_at"] > now for w in rows):
            identity = sorted((w["duration_mins"] or 0, w["resets_at"], w["remaining_percent"])
                              for w in rows)
            left = data["remaining_percent"]
            if previous and left <= reserve:
                before, predicted, old, when, margin = previous
                if (margin == reserve and 0 < requested - before <= _MAX_GAP and 0 <= now - when <= _MAX_GAP
                        and len(old) == len(identity)
                        and all(p[:2] == n[:2] and p[2] >= n[2] for p, n in zip(old, identity))):
                    # The true crossing was somewhere in [before, requested].
                    self._errors.append((max(0, predicted - requested, before - predicted),
                                         max(abs(predicted - before), abs(predicted - requested))))
            eta = forecast["reserve_seconds"]
            if eta and left > reserve:
                self._target = (requested, requested + eta, identity, now, reserve)
        return rate, forecast

    def _estimate(self, data, requested, now, reserve):
        """Return the historical minimum-balance rate and a per-window forecast.

        Time estimates are relative to the observation. A change to any window,
        replenishment, clock rollback or a long gap starts a fresh comparison.
        """
        points = self._points
        if not data["known"] or not data["windows"]:
            points.clear()
            return None, empty("unknown")
        remaining = data["remaining_percent"]
        reached = 0 if remaining <= reserve else None
        if remaining == 0:
            points.clear()
            return None, dict(reserve_seconds=0, exhaustion_seconds=0, samples=1, reason="exhausted")
        if not data["allowed"]:
            points.clear()
            return None, empty("denied", 1, reached)
        if any(w["resets_at"] is None for w in data["windows"]):
            points.clear()
            return None, empty("reset_unknown", 1, reached)
        # A reordering of primary and secondary is harmless. Never mix the
        # drop in a five-hour balance with the time left in a weekly window.
        rows = sorted((w["duration_mins"] or 0, w["resets_at"], w["remaining_percent"])
                      for w in data["windows"])
        windows = tuple((length, reset) for length, reset, _ in rows)
        balances = tuple(left for _, _, left in rows)
        if any(reset <= now for _, reset in windows):
            points.clear()
            return None, empty("stale")
        if (windows != self._windows or points and (
                not 0 < requested - points[-1][0] <= _MAX_GAP or now < points[-1][1]
                or now - points[-1][1] > _MAX_GAP
                or any(left > old for left, old in zip(balances, points[-1][2])))):
            points.clear()
        self._windows = windows
        while points and requested - points[0][0] > _MAX_SPAN:
            points.popleft()
        points.append((requested, now, balances))
        started, _, original = points[0]
        elapsed = requested - started
        if elapsed < _MIN_SPAN:
            return None, empty("insufficient_history", len(points), reached)

        # Retain the old aggregate rate for CLI consumers. The earliest reserve
        # and exhaustion can be driven by two different windows.
        rate = round((min(original) - min(balances)) * 3600 / elapsed, 2)

        def seconds(threshold):
            estimates = []
            for (_, reset), left, old in zip(windows, balances, original):
                if left <= threshold:
                    return 0
                if old > left:
                    estimate = ceil((left - threshold) * elapsed / (old - left))
                    if estimate < reset - now:
                        estimates.append(estimate)
            return min(estimates, default=None)

        until_reserve, until_empty = seconds(reserve), seconds(0)
        reason = None
        if balances == original:
            reason = "no_change"
        elif until_reserve is None:
            reason = "reset_before_reserve"
        elif until_empty is None:
            reason = "reset_before_exhaustion"
        return rate, dict(reserve_seconds=until_reserve, exhaustion_seconds=until_empty,
                          samples=len(points), reason=reason)
