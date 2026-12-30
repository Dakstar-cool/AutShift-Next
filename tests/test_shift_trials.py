# SPDX-License-Identifier: Apache-2.0
"""Trial control flow without a Codex account or an external project."""

from contextlib import redirect_stderr
from io import StringIO
import itertools
import json
import os
from pathlib import Path
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

BENCHMARKS = Path(__file__).resolve().parents[1] / "benchmarks"
with patch.object(sys, "path", [str(BENCHMARKS), *sys.path]):
    import shift_trials as trials


def row(arm, number, **fields):
    return dict(arm=arm, round=number, status="ok", attempts=1, failures=0, regressions=0,
                interventions=0, accepted=["abc"], wall_s=10, base="same", hold=False) | fields


class TrialControls(unittest.TestCase):
    def setUp(self):
        temp = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.args = SimpleNamespace(suite=temp / "private", output=temp / "output", model="sample",
                                    effort="low", rounds=4, budget_s=90, timeout=30, portable=os.name != "nt",
                                    live=False)
        self.suite = SimpleNamespace(name="demo", tasks=[SimpleNamespace(id="abc", file="abc.py")],
                                     fingerprint="a" * 64, seed={"abc.py": b"private text"})
        self.calibrate = self.enterContext(patch.object(trials.trial_suite, "calibrate", return_value={}))

    def test_require_explicit_permission_outside_hosted_actions(self):
        args = ["--suite", "example", "--model", "sample", "--codex", str(Path.cwd() / "codex"),
                "--output", "new", *trials.trial_arms.flags(self.args)]
        with redirect_stderr(StringIO()), patch.dict(os.environ, {"GITHUB_ACTIONS": "true"}):
            self.assertRaises(SystemExit, trials.options, args)
            self.assertRaises(SystemExit, trials.options, args + ["--live"])
            self.assertFalse(trials.options(args + ["--calibrate-only"]).live)
        with self.assertRaises(ValueError):
            trials.compare(self.args, self.suite)
        self.calibrate.assert_not_called()

    def test_balanced_orders_reports_and_no_reuse(self):
        with patch.object(trials, "measure", side_effect=lambda arm, n, *_: row(arm, n)):
            data = trials.compare(self.args, self.suite, simulated=True)
            self.assertTrue(data["complete"])
            self.assertEqual(len(data["runs"]), 16)
            with self.assertRaises(FileExistsError):
                trials.compare(self.args, self.suite, simulated=True)
        arms = set(trials.ORDER[0])
        self.assertEqual(arms, {"plain", "night", "autonomous", "hybrid"})
        for order in (*trials.ORDER, *zip(*trials.ORDER)):
            self.assertEqual(set(order), arms)
        self.assertEqual({pair for order in trials.ORDER for pair in itertools.pairwise(order)},
                         set(itertools.permutations(arms, 2)))
        content = (self.args.output / "results.json").read_text(encoding="utf-8")
        self.assertNotIn("private text", content)
        self.assertEqual(json.loads(content)["summary"]["paired_vs_plain"]["hybrid"]["pairs"], 4)

    def test_hold_or_uncertain_never_restarts_and_saves_partial_report(self):
        for index, values in enumerate((dict(status="quota"), dict(hold=True),
                                        dict(status="failed", error_type="RuntimeError"))):
            self.args.output = self.args.output.with_name("result-" + str(index))
            with patch.object(trials, "measure", return_value=row("plain", 1, **values)) as measure:
                trials.compare(self.args, self.suite, simulated=True)
                measure.assert_called_once()
            stored = json.loads((self.args.output / "results.json").read_bytes())
            self.assertFalse(stored["complete"])
            self.assertEqual(len(stored["runs"]), 1)

    def test_quota_unknown_denied_and_model_specific_reserve(self):
        def reading(used):
            return trials.account_budget.normalize(dict(rateLimits={"primary": {"usedPercent": 1}},
                                                         rateLimitsByLimitId={"sample": {
                                                             "primary": {"usedPercent": used}}}))

        allowed = trials.trial_arms.available
        self.assertFalse(allowed(trials.account_budget.normalize({}), "sample", 50))
        self.assertFalse(allowed(reading(50), "sample", 50))
        self.assertTrue(allowed(reading(49), "sample", 50))
        self.assertFalse(allowed(dict(known=True, allowed=False, remaining_percent=99), "sample", 50))
        with patch.object(trials.trial_arms, "prepare", return_value="base"), \
                patch.object(trials, "probe", return_value=reading(90)), \
                patch.object(trials.trial_arms, "shift") as send:
            result = trials.measure("night", 1, self.suite, self.args, {}, None, True)
            self.assertEqual((result["status"], result["attempts"]), ("quota", 0))
            send.assert_not_called()

    def test_late_acceptance_excluded_from_all_comparisons(self):
        def fake(repo, suite, args, current, deadline):
            current.update(attempts=1, accepted=["abc"])
            return {}, []

        with patch.object(trials.trial_arms, "prepare", return_value="base"), \
                patch.object(trials, "probe", return_value=dict(known=True, allowed=True, remaining_percent=80)), \
                patch.object(trials.trial_arms, "plain", side_effect=fake), \
                patch.object(trials.trial_meter, "Meter") as meter:
            sample = meter.return_value.__enter__.return_value
            sample.started, sample.wall = 0, 100
            sample.metrics.return_value = {"wall_s": 100}
            result = trials.measure("plain", 1, self.suite, self.args, {}, None, True)
            self.assertEqual(result["status"], "timeout")
            self.assertEqual(result["late"], ["abc"])
            self.assertEqual(result["accepted"], [])
            self.assertEqual(result["failures"], 1)

    def test_usage_missing_or_cumulative_once_per_task(self):
        usage = trials.trial_meter.usage
        counts = dict(totalTokens=50, inputTokens=40, cachedInputTokens=10, outputTokens=10,
                      reasoningOutputTokens=4)
        self.assertIsNone(usage([]))
        self.assertIsNone(usage([counts, None]))
        self.assertEqual(usage([counts, counts]), {k: 2 * v for k, v in counts.items()})
