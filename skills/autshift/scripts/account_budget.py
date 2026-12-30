# SPDX-License-Identifier: Apache-2.0
"""Read sanitized account-wide Codex windows without opening a thread or turn."""

import subprocess
import time


class _Reading(dict):
    """Keep non-default limits out of dict copies, JSON reports and ledger rows.

    Only the dispatcher can match a requested model to a limit. The map contains
    numeric window summaries and fixed reason codes, never raw bucket payloads.
    """

    __slots__ = ("by_limit_id", "default_model", "catalog_failed")

    def __init__(self, account):
        super().__init__(account)
        self.by_limit_id = {}
        self.default_model = None
        self.catalog_failed = False


def _unknown(reason):
    return dict(known=False, allowed=False, remaining_percent=None, windows=[], reason=reason)


def normalize(reply, *, now=None):
    """Expose the shared bucket and keep independent quotas for exact lookups."""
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
    now = time.time() if now is None else now
    bucket = (buckets or {}).get("codex", reply.get("rateLimits"))
    reading = _Reading(_bucket(bucket, "codex", permission, now))
    reading.by_limit_id = {key: _bucket(value, key, permission, now)
                           for key, value in (buckets or {}).items()
                           if isinstance(key, str) and key and key != "codex"}
    return reading


def _bucket(bucket, key, permission, now):
    if not isinstance(bucket, dict) or bucket.get("limitId") not in (None, key):
        return _unknown("account_unknown" if permission else "account_denied")
    capped = bucket.get("spendControlReached")
    if capped is not None and type(capped) is not bool:
        return _unknown("account_unknown")
    denied = not permission or capped or bucket.get("rateLimitReachedType") is not None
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


def resolve_default(data, client, args):
    """Resolve the default in the same authenticated session only if its quota may differ."""
    if not data["known"] or not (getattr(data, "by_limit_id", None) or getattr(args, "model_limit_ids", None)):
        return data
    if not isinstance(data, _Reading):
        data = _Reading(data)
    try:
        model = client.catalog_model(None)
        if not isinstance(model, str) or not model:
            raise ValueError("unavailable default")
        data.default_model = model
    except (OSError, RuntimeError, ValueError, TypeError, KeyError, AttributeError, subprocess.SubprocessError):
        data.default_model = None
        data.catalog_failed = True
    return data


def read(args):
    """Use dispatcher-validated worker settings and its normal quota and MCP checks."""
    import dispatcher

    try:
        with dispatcher.worker(args) as (proc, client):
            result = resolve_default(read_client(client), client, args)
            # A timed-out writer may still own the stdin lock. Let the process
            # host stop that tree before attempting to close the streams.
            if result["reason"] != "account_unavailable" and not getattr(result, "catalog_failed", False):
                proc.stdin.close()
                if proc.wait(timeout=5) != 0:
                    return _unknown("account_unavailable")
            return result
    except (OSError, RuntimeError, ValueError, KeyError, TypeError, AttributeError,
            subprocess.SubprocessError):
        return _unknown("account_unavailable")
