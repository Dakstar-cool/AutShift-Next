# SPDX-License-Identifier: Apache-2.0
"""Verify the account gate input without a login, network access or model calls."""

from contextlib import nullcontext
import json
from pathlib import Path
import subprocess
import sys
import unittest
from unittest.mock import Mock, patch

from test_codex_api import Server, codex_api


SCRIPTS = Path(__file__).resolve().parents[1] / "skills/autshift/scripts"
with patch.object(sys, "path", [str(SCRIPTS), *sys.path]):
    import account_budget
    import dispatcher


def snapshot(**changes):
    return dict(limitId="codex", primary=dict(usedPercent=30, windowDurationMins=300,
                                              resetsAt=2000), secondary=None) | changes


def report(bucket=None, **changes):
    return account_budget.normalize(dict(rateLimits=bucket or snapshot()) | changes, now=1000)


class AccountBudgetTests(unittest.TestCase):
    def test_prefer_codex_bucket_tightest_window_only_public_fields(self):
        codex = snapshot(secondary=dict(usedPercent=86, windowDurationMins=10080, resetsAt=9000),
                         credits={"balance": "secret"}, limitName="private")
        result = report(snapshot(primary=dict(usedPercent=95)), ordinaryUsageAllowed=True,
                        accountId="private", rateLimitResetCredits={"credits": [{"id": "secret"}]},
                        rateLimitsByLimitId={"codex": codex, "other": snapshot(primary=dict(usedPercent=100))})
        self.assertEqual(result, dict(known=True, allowed=True, remaining_percent=14, reason=None,
                                     windows=[dict(remaining_percent=70, duration_mins=300, resets_at=2000),
                                              dict(remaining_percent=14, duration_mins=10080, resets_at=9000)]))

    def test_legacy_missing_permission_and_optional_window_metadata(self):
        for mapping in (None, {}, {"other": {}}):
            result = report(dict(secondary=dict(usedPercent=0)), rateLimitsByLimitId=mapping)
            self.assertTrue(result["allowed"])
            self.assertEqual(result["windows"], [dict(remaining_percent=100, duration_mins=None,
                                                      resets_at=None)])

    def test_authoritative_denial_overrides_remaining(self):
        for result in (report(ordinaryUsageAllowed=False), report(snapshot(spendControlReached=True)),
                       report(snapshot(rateLimitReachedType="workspace_member_usage_limit_reached"))):
            self.assertFalse(result["allowed"])
            self.assertEqual(result["reason"], "account_denied")
            self.assertEqual(result["remaining_percent"], 70)

    def test_explicit_unknown_permission_cannot_be_inferred(self):
        for permission in (None, 1, 0, "yes"):
            result = report(ordinaryUsageAllowed=permission)
            self.assertFalse(result["known"])
            self.assertFalse(result["allowed"])

    def test_exhausted_or_overdrawn_is_zero_even_with_credits(self):
        for used in (100, 115):
            result = report(snapshot(secondary=dict(usedPercent=used), credits={"unlimited": True}))
            self.assertEqual(result["remaining_percent"], 0)
            self.assertFalse(result["allowed"])
            self.assertEqual(result["reason"], "account_exhausted")

    def test_expired_window_invalidates_entire_reading(self):
        for reset in (999, 1000):
            result = report(snapshot(secondary=dict(usedPercent=0, resetsAt=reset)))
            self.assertEqual(result["reason"], "account_stale")
            self.assertIsNone(result["remaining_percent"])
            self.assertFalse(result["allowed"])

    def test_no_fallback_to_optimistic_remaining_on_invalid_data(self):
        for result in (account_budget.normalize(None), report(snapshot(primary=None)),
                       report(snapshot(limitId="other")), report(snapshot(spendControlReached=1)),
                       report(rateLimitsByLimitId=[]), report(rateLimitsByLimitId={"codex": None})):
            self.assertFalse(result["known"])
            self.assertFalse(result["allowed"])
            self.assertEqual(result["windows"], [])
        for invalid in ("private", {}, dict(usedPercent=True), dict(usedPercent=-1), dict(usedPercent=1.5),
                        dict(usedPercent=1, windowDurationMins=0), dict(usedPercent=0, resetsAt=True),
                        dict(usedPercent=2, resetsAt=10**30), dict(usedPercent=1, windowDurationMins="70")):
            result = report(snapshot(secondary=invalid))
            self.assertFalse(result["allowed"])
            self.assertIsNone(result["remaining_percent"])

    def test_reuse_client_requests_only_limits_with_bounded_deadline(self):
        client = Mock()
        client._rpc.return_value = {"rateLimits": snapshot(primary=dict(usedPercent=20))}
        with patch.object(account_budget.time, "monotonic", return_value=123):
            result = account_budget.read_client(client)
        client._rpc.assert_called_once_with("account/rateLimits/read", None, end=128)
        self.assertEqual(len(client.method_calls), 1)
        self.assertEqual(result["remaining_percent"], 80)

    def test_stdio_read_only_rpc_accepts_response_without_thread_or_turn(self):
        server = Server()
        self.addCleanup(server.emit, b"")
        server.replies["account/rateLimits/read"] = {"rateLimits": snapshot(primary=dict(usedPercent=8))}
        client = codex_api.Client(server, timeout=1)
        client.require_chatgpt()
        self.assertEqual(account_budget.read_client(client)["remaining_percent"], 92)
        self.assertEqual([entry["method"] for entry in server.sent], [
            "initialize", "initialized", "account/read", "account/rateLimits/read"])
        self.assertIsNone(server.sent[-1]["params"])

    def test_standalone_worker_checks_exit_status(self):
        proc, client, args = Mock(), Mock(), object()
        client._rpc.return_value = {"rateLimits": snapshot(primary=dict(usedPercent=30))}
        for status in (0, 1):
            proc.wait.return_value = status
            with patch.object(dispatcher, "worker", return_value=nullcontext((proc, client))) as factory:
                result = account_budget.read(args)
            factory.assert_called_once_with(args)
            self.assertEqual(result["allowed"], status == 0)
            proc.wait.assert_called_with(timeout=5)
        self.assertEqual(proc.stdin.close.call_count, 2)

    def test_failed_rpc_or_worker_does_not_expose_details_or_close_blocked_writer(self):
        proc, client = Mock(), Mock()
        for exc in (RuntimeError("secret"), TimeoutError("secret"), subprocess.TimeoutExpired("secret", 5)):
            client._rpc.side_effect = exc
            with patch.object(dispatcher, "worker", return_value=nullcontext((proc, client))):
                result = account_budget.read(object())
            self.assertEqual(result["reason"], "account_unavailable")
            self.assertNotIn("secret", json.dumps(result))
            with patch.object(dispatcher, "worker", side_effect=exc):
                self.assertEqual(account_budget.read(object()), result)
        proc.stdin.close.assert_not_called()
        proc.wait.assert_not_called()
