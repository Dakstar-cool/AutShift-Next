# SPDX-License-Identifier: Apache-2.0
"""Read sanitized account-wide Codex windows without opening a thread or turn."""

import subprocess
import time


def _unknown(reason):
    return dict(known=False, allowed=False, remaining_percent=None, windows=[], reason=reason)


def normalize(reply, *, now=None):
    """Keep only the shared Codex bucket. Other buckets may apply to unrelated models."""
    if not isinstance(reply, dict):
        return _unknown("account_unknown")
    # CLI 0.147 lacks this field. On newer servers an explicit null means
    # availability is unknown, even just after the advertised time of reset.
    permission = reply.get("ordinaryUsageAllowed", True)
    if type(permission) is not bool:
        return _unknown("account_unknown")
    buckets = reply.get("rateLimitsByLimitId")
    if buckets is not None and not isinstance(buckets, dict):
        return _unknown("account_unknown")
    bucket = (buckets or {}).get("codex", reply.get("rateLimits"))
    if not isinstance(bucket, dict) or bucket.get("limitId") not in (None, "codex"):
        return _unknown("account_unknown" if permission else "account_denied")
    capped = bucket.get("spendControlReached")
    if capped is not None and type(capped) is not bool:
        return _unknown("account_unknown")
    denied = not permission or capped or bucket.get("rateLimitReachedType") is not None
    now = time.time() if now is None else now
    windows = []
    for key in ("primary", "secondary"):
        window = bucket.get(key)
        if window is None:
            continue
        if not isinstance(window, dict):
            return _unknown("account_unknown")
        used = window.get("usedPercent")
        reset = window.get("resetsAt")
        duration = window.get("windowDurationMins")
        if (type(used) is not int or used < 0
                or reset is not None and (type(reset) is not int or not 0 <= reset <= 253402300799)
                or duration is not None and (type(duration) is not int or duration < 1)):
            return _unknown("account_unknown")
        if reset is not None and reset <= now:
            return _unknown("account_stale")
        windows.append(dict(remaining_percent=max(0, 100 - used), resets_at=reset, duration_mins=duration))
    if not windows:
        return _unknown("account_denied" if denied else "account_unknown")
    remaining = min(w["remaining_percent"] for w in windows)
    reason = "account_denied" if denied else "account_exhausted" if not remaining else None
    return dict(known=True, allowed=reason is None, remaining_percent=remaining, windows=windows, reason=reason)


def read_client(client):
    """Use an idle, authenticated client. Discard it on account_unavailable."""
    try:
        # Null params work with both 0.147 and newer thread-aware servers.
        reply = client._rpc("account/rateLimits/read", None, end=time.monotonic() + 5)
    except (OSError, RuntimeError, ValueError, TypeError, subprocess.SubprocessError):
        return _unknown("account_unavailable")
    return normalize(reply)


def read(args):
    """Use dispatcher-validated worker settings and its normal quota and MCP checks."""
    import dispatcher

    try:
        with dispatcher.worker(args) as (proc, client):
            result = read_client(client)
            # A timed-out writer may still own the stdin lock. Let the process
            # host stop that tree before attempting to close the streams.
            if result["reason"] != "account_unavailable":
                proc.stdin.close()
                if proc.wait(timeout=5) != 0:
                    return _unknown("account_unavailable")
            return result
    except (OSError, RuntimeError, ValueError, KeyError, TypeError, AttributeError,
            subprocess.SubprocessError):
        return _unknown("account_unavailable")
