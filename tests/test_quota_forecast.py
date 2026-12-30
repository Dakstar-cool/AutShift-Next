# SPDX-License-Identifier: Apache-2.0
"""Use synthetic account readings, an inert clock and the real admission policy."""

from contextlib import nullcontext
import json
from pathlib import Path
import sys
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch


SCRIPTS = Path(__file__).resolve().parents[1] / "skills/autshift/scripts"
with patch.object(sys, "path", [str(SCRIPTS), *sys.path]):
    import account_budget
    import dispatcher
    import shift_budget


def window(left, reset=12000, duration=300):
    return dict(usedPercent=100 - left, resetsAt=reset, windowDurationMins=duration)


def account(left=85, *, reset=12000, secondary=None, extra=None, **fields):
    shared = dict(primary=window(left, reset), secondary=secondary)
    return dict(rateLimitsByLimitId={"codex": shared, **(extra or {})}, **fields)


class QuotaTests(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch.object(sys, "path", [str(SCRIPTS), *sys.path]))
        self.wall = self.enterContext(patch.object(shift_budget.time, "time", return_value=1000))
        self.clock = self.enterContext(patch.object(shift_budget.time, "monotonic", return_value=1))
        self.args = SimpleNamespace(codex_reserve_percent=20)
        self.budget = shift_budget.Budget(self.args, None)

    def record(self, reply, at=0):
        self.wall.return_value = 1000 + at
        self.clock.return_value = 1 + at
        self.budget._record(account_budget.normalize(reply), 1 + at)
        return self.budget.account()["forecast"]


class ForecastTests(QuotaTests):
    def test_reserve_error_bounds_require_a_crossing_in_the_same_window(self):
        self.record(account(24))
        self.assertEqual(self.record(account(22), 60)["reserve_seconds"], 60)
        self.record(account(19), 100)
        # Predicted t=120, true crossing in [60,100]. Error is between 20 and 60 s.
        self.assertEqual(self.budget.account()["reserve_accuracy"],
                         dict(scored=1, min_mae_seconds=20, max_mae_seconds=60))
        self.record(account(24, reset=13000), 120)
        self.record(account(22, reset=13000), 180)
        self.record(account(19, reset=14000), 220)
        self.assertEqual(self.budget.account()["reserve_accuracy"]["scored"], 1)

    def test_linear_projection_never_opens_or_closes_gate(self):
        self.assertEqual(self.budget.account()["forecast"]["reason"], "unmeasured")
        self.assertEqual(self.record(account(80))["reason"], "insufficient_history")
        self.assertEqual(self.record(account(79), 59)["reason"], "insufficient_history")
        result = self.record(account(78), 120)
        self.assertEqual(result, dict(samples=3, reserve_seconds=3480, exhaustion_seconds=4680, reason=None))
        self.assertIsNone(self.budget.account()["gate"])
        self.assertEqual(self.budget.account()["percentage_points_per_hour"], 60.0)

    def test_different_windows_drive_reserve_and_exhaustion_even_if_reordered(self):
        self.record(account(23, secondary=window(90, 50000, 10080)))
        # 22% at 1 point/min reaches 20% in 120 s. 80% at 10 points/min
        # hits zero in 480 s, before the tighter window would be exhausted.
        data = account(22, secondary=window(80, 50000, 10080))
        shared = data["rateLimitsByLimitId"]["codex"]
        shared["primary"], shared["secondary"] = shared["secondary"], shared["primary"]
        result = self.record(data, 60)
        self.assertEqual((result["reserve_seconds"], result["exhaustion_seconds"]), (120, 480))

    def test_flat_minimum_does_not_hide_use_of_another_window(self):
        self.record(account(40, secondary=window(85, 50000, 10080)))
        result = self.record(account(40, secondary=window(80, 50000, 10080)), 60)
        self.assertEqual(self.budget.account()["percentage_points_per_hour"], 0)
        self.assertEqual(result["exhaustion_seconds"], 960)

    def test_no_change_or_reset_at_or_before_projected_event(self):
        self.record(account(80))
        result = self.record(account(80), 60)
        self.assertEqual(result, dict(samples=2, reason="no_change", reserve_seconds=None, exhaustion_seconds=None))
        self.record(account(40, reset=1320), 80)
        # 35% at 5 points/min needs 180 s to reach 20%. Reset is exactly then.
        result = self.record(account(35, reset=1320), 140)
        self.assertEqual(result["reason"], "reset_before_reserve")
        self.assertIsNone(result["reserve_seconds"])
        self.record(account(40, reset=1500), 160)
        result = self.record(account(35, reset=1500), 220)
        self.assertEqual(result["reason"], "reset_before_exhaustion")
        self.assertEqual(result["reserve_seconds"], 180)
        self.assertIsNone(result["exhaustion_seconds"])

    def test_zero_seconds_for_crossed_thresholds_without_prediction(self):
        self.assertEqual(self.record(account(20))["reserve_seconds"], 0)
        result = self.record(account(0), 5)
        self.assertEqual((result["reserve_seconds"], result["exhaustion_seconds"]), (0, 0))
        self.assertEqual(self.budget.account()["gate"], "codex_denied")
        self.assertEqual(self.record(account(80, ordinaryUsageAllowed=False), 10)["reason"], "denied")

    def test_unknown_window_reversal_gap_and_replenishment_break_history(self):
        self.record(account(82))
        self.record(account(76), 60)
        for reply, at in [(account(78), 120), (account(75, reset=13000), 190),
                          (account(74, reset=13000), 850)]:
            result = self.record(reply, at)
            self.assertEqual((result["samples"], result["reason"]), (1, "insufficient_history"))
        self.assertEqual(self.record({}, 851)["reason"], "unknown")
        self.assertEqual(self.record(account(70, reset=None), 855)["reason"], "reset_unknown")
        self.assertEqual(self.record(account(70), 920)["samples"], 1)

    def test_late_reply_is_ignored_and_stale_account_forgets_eta(self):
        self.record(account(85))
        result = self.record(account(80), 60)
        self.budget._record(account_budget.normalize(account(95)), 2)
        self.assertEqual(self.budget.account()["forecast"], result)
        self.clock.return_value += 60
        current = self.budget.account()
        self.assertIsNone(current["percentage_points_per_hour"])
        self.assertEqual(current["forecast"]["reason"], "stale")
        self.assertIsNone(current["forecast"]["exhaustion_seconds"])

    def test_status_expires_a_stored_prediction_without_modifying_the_ledger(self):
        self.record(account(85))
        self.record(account(80), 60)
        report = dict(updated_at="1970-01-01T00:17:40+00:00", host={}, account=self.budget.account())
        store = Mock()
        store.db.execute.return_value.fetchone.side_effect = [(1,), {"report": json.dumps(report)}]
        self.wall.return_value += 60
        result = shift_budget.status(store)["account"]
        self.assertEqual(result["gate"], "codex_stale")
        self.assertEqual(result["forecast"]["reason"], "stale")
        self.assertIsNone(result["forecast"]["reserve_seconds"])


class ModelLimitTests(QuotaTests):
    def test_exact_id_only_and_independent_gates(self):
        self.record(account(extra={"fast": dict(primary=window(0)), "full": dict(primary=window(75)),
                                   "low": dict(primary=window(25)), "other": dict(primary=window(15),
                                   limitName="full", normalModelSlug="full")}))
        self.assertIsNone(self.budget.account()["gate"])
        self.assertEqual(self.budget.model_gate("fast"), "codex_model_denied")
        self.assertEqual(self.budget.model_gate("low"), "codex_model_serial")
        self.assertEqual(self.budget.model_gate("other"), "codex_model_reserve")
        for model in ("full", "FAST", "fast-2", "unrelated"):
            self.assertIsNone(self.budget.model_gate(model))
            self.assertIsNone(self.budget.model_recheck_at(model))

    def test_required_alias_missing_invalid_or_stricter_than_exact(self):
        self.args.model_limit_ids = {"fast": "meter"}
        self.record(account())
        self.assertEqual(self.budget.model_gate("fast"), "codex_model_unknown")
        self.record(account(extra={"meter": dict(limitId="wrong", primary=window(80))}), 1)
        self.assertEqual(self.budget.model_gate("fast"), "codex_model_unknown")
        self.record(account(extra={"fast": dict(primary=window(50)), "meter": dict(primary=window(5))}), 2)
        self.assertEqual(self.budget.model_gate("fast"), "codex_model_reserve")
        self.record(account(extra={"fast": dict(primary=window(0)), "meter": dict(primary=window(65))}), 3)
        self.assertEqual(self.budget.model_gate("fast"), "codex_model_denied")

    def test_blocked_model_recheck_uses_constrained_window_and_requires_a_new_read(self):
        extra = {"fast": dict(primary=window(85, 1010), secondary=window(10, 1020, 10080))}
        self.record(account(extra=extra))
        self.assertEqual(self.budget.model_recheck_at("fast"), 1020)
        self.wall.return_value = 1020
        self.assertEqual(self.budget.model_gate("fast"), "codex_model_unknown")
        self.assertIsNone(self.budget.model_recheck_at("fast"))
        self.assertTrue(self.budget.account()["refresh_due"])
        self.record(account(extra={"fast": dict(primary=window(60))}), 21)
        self.assertIsNone(self.budget.model_gate("fast"))

    def test_initial_probe_resolves_default_and_never_publishes_ids(self):
        proc, client = Mock(), Mock()
        proc.wait.return_value = 0
        client._rpc.return_value = account(accountId="sensitive", extra={
            "private-model": dict(primary=window(12), credits={"balance": "secret"})})
        client.catalog_model.return_value = "private-model"
        with patch.object(dispatcher, "worker", return_value=nullcontext((proc, client))):
            data = account_budget.read(self.args)
        client.catalog_model.assert_called_once_with(None)
        self.budget._record(data, 1)
        self.assertEqual(self.budget.model_gate(None), "codex_model_reserve")
        self.assertEqual(self.budget.model_recheck_at(None), 12000)
        for text in ("sensitive", "private-model", "secret"):
            self.assertNotIn(text, json.dumps([data, self.budget.account()]))

    def test_default_lookup_only_when_needed_and_failure_is_scoped(self):
        client = Mock()
        client._rpc.return_value = account()
        self.assertTrue(self.budget.after_turn(client, {}))
        client.catalog_model.assert_not_called()
        self.assertIsNone(self.budget.model_gate(None))
        client._rpc.return_value = account(extra={"slow": dict(primary=window(80))})
        client.catalog_model.side_effect = RuntimeError("private")
        self.assertFalse(self.budget.after_turn(client, {}))
        self.assertEqual(self.budget.model_gate(None), "codex_model_unknown")
        self.assertIsNone(self.budget.model_gate("slow"))
        client.catalog_model.side_effect = None
        client.catalog_model.return_value = "slow"
        self.assertTrue(self.budget.after_turn(client, {}))
        self.assertIsNone(self.budget.model_gate(None))
