# SPDX-License-Identifier: Apache-2.0
"""Purely synthetic rows for deadline accounting and matched comparisons."""

from copy import deepcopy
import importlib.util
import json
from pathlib import Path
import unittest


SOURCE = Path(__file__).resolve().parents[1] / "benchmarks/trial_report.py"
SPEC = importlib.util.spec_from_file_location("trial_report", SOURCE)
report = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(report)


def trial(*rows, rounds=2, simulated=False):
    return dict(suite="AutShift", simulated=simulated, model="gpt-5.6-luna", effort="medium",
                fingerprint="a" * 64, rounds=rounds, tasks=["first", "second"], budget_s=600, runs=list(rows))


def row(arm, number, wall=120, **fields):
    return dict(arm=arm, round=number, wall_s=wall, accepted=["first", "second"], attempts=2,
                failures=0, regressions=0, status="ok", cpu_peak_pct=65, free_min_mib=3500,
                rss_peak_mib=450, quota_min_pct=75, interactive_p95_ms=20, wait_s=10,
                interventions=0, human_minutes=None,
                usage=dict(totalTokens=100, inputTokens=80, cachedInputTokens=30,
                           outputTokens=20, reasoningOutputTokens=5)) | fields


class TrialReportTests(unittest.TestCase):
    def test_partial_deadline_work_counts_but_never_becomes_a_full_success(self):
        data = trial(row("night", 1, 100, wait_s=30), row("night", 2, 620, status="timeout",
                     accepted=["first"], failures=1, cpu_peak_pct=97, free_min_mib=3000,
                     rss_peak_mib=650, quota_min_pct=22, interactive_p95_ms=30))
        arm = report.summary(data)["arms"]["night"]
        self.assertEqual((arm["planned"], arm["accepted"], arm["accepted_pct"]), (4, 3, 75))
        self.assertEqual((arm["full_successes"], arm["success_pct"], arm["unattended_full"]), (1, 50, 1))
        self.assertEqual(arm["statuses"]["timeout"], 1)
        self.assertEqual(arm["goodput_per_h"], 15)
        self.assertEqual(arm["wall_median_s"], 360)
        self.assertEqual((arm["wait_s"], arm["wait_total_s"]), (20, 40))
        self.assertEqual(arm["interactive_p95_ms"], 25)
        self.assertEqual((arm["cpu_peak_pct"], arm["free_min_mib"], arm["rss_peak_mib"],
                          arm["quota_min_pct"]), (97, 3000, 650, 22))
        self.assertIsNone(arm["human_minutes"])

    def test_pair_by_round_instead_of_position_or_ratio_of_medians(self):
        # -50%, +25% give -12.5% paired median, while the ratio of medians is +10%.
        data = trial(row("plain", 2, 400), row("hybrid", 1, 50, interactive_p95_ms=10),
                     row("hybrid", 2, 500, usage=None, interactive_p95_ms=None), row("plain", 1, 100))
        pair = report.summary(data)["paired_vs_plain"]["hybrid"]
        self.assertEqual(pair["rounds"], [1, 2])
        self.assertEqual((pair["wall_delta_pct"], pair["wall_saved_s"]), (-12.5, -25))
        self.assertEqual((pair["latency_pairs"], pair["interactive_p95_delta_pct"]), (1, -50))
        self.assertEqual((pair["token_pairs"], pair["tokens_delta_pct"]), (1, 0))

    def test_only_clean_paired_successes_contribute_to_effect(self):
        rows = [row("plain", n, failures=int(n == 1)) for n in range(1, 8)]
        rows.extend([row("night", 1), row("night", 2, regressions=1), row("night", 3, interventions=1),
                     row("night", 4, accepted=["first"]), row("night", 5, status="failed"),
                     row("night", 6, status="quota", accepted=[]), row("night", 7, status="blocked")])
        result = report.summary(trial(*rows, rounds=7))
        pair = result["paired_vs_plain"]["night"]
        self.assertEqual(pair["pairs"], 0)
        self.assertIsNone(pair["wall_delta_pct"])
        self.assertEqual(result["arms"]["night"]["unattended_full"], 1)
        self.assertEqual(result["arms"]["night"]["interventions"], 1)
        self.assertEqual(result["arms"]["night"]["regressions"], 1)
        self.assertEqual(result["arms"]["plain"]["full_successes"], 7)
        self.assertEqual(result["arms"]["plain"]["clean_successes"], 6)

    def test_missing_usage_is_unknown_and_caches_are_never_counted_twice(self):
        data = trial(row("plain", 1), row("plain", 2), row("autonomous", 1),
                     row("autonomous", 2, usage=None, wait_s=None, cpu_peak_pct=None))
        arms = report.summary(data)["arms"]
        self.assertEqual(arms["plain"]["usage"], dict(
            totalTokens=200, inputTokens=160, cachedInputTokens=60, uncachedInputTokens=100,
            outputTokens=40, reasoningOutputTokens=10, tokens_per_accepted=50))
        self.assertEqual(arms["autonomous"]["usage_runs"], 1)
        self.assertIsNone(arms["autonomous"]["usage"])
        self.assertIsNone(arms["autonomous"]["wait_total_s"])
        self.assertEqual(arms["autonomous"]["sensor_runs"]["cpu_peak_pct"], 1)
        self.assertIn("65 (1/2)", report.markdown(data))

    def test_missing_and_zero_baselines_are_not_zero_cost_or_infinite_speed(self):
        data = trial(row("plain", 1, 0, accepted=[], status="blocked", usage=None),
                     row("plain", 2, interactive_p95_ms=0), row("hybrid", 2))
        result = report.summary(data)
        self.assertEqual(result["arms"]["night"]["missing"], 2)
        self.assertIsNone(result["arms"]["night"]["goodput_per_h"])
        self.assertIsNone(result["arms"]["night"]["usage"])
        self.assertIsNone(result["paired_vs_plain"]["hybrid"]["interactive_p95_delta_pct"])
        json.dumps(result, allow_nan=False)

    def test_only_consistent_public_profile_limits_are_shown(self):
        first = dict(cpu_percent=85, reserve_mib=2048, token="SECRET")
        data = trial(row("night", 1, settings=first), row("night", 2, settings=first | {"cpu_percent": 60}))
        self.assertEqual(report.summary(data)["arms"]["night"]["settings"], {"reserve_mib": 2048})
        page = report.markdown(data)
        self.assertIn("Настройки запусков", page)
        self.assertIn("2048", page)
        self.assertNotIn("SECRET", page)

    def test_non_numeric_private_data_is_not_projected_into_reports(self):
        data = trial(row("plain", 1, accepted=["SECRET-id"], prompt="SECRET-brief",
                         thread="SECRET-thread", error="SECRET-error"), simulated=True)
        data.update(tasks=["SECRET-id"], fingerprint="SECRET-fingerprint", suite="SECRET-suite",
                    model="SECRET-model", effort="SECRET-effort")
        original = deepcopy(data)
        text = report.markdown(data)
        self.assertNotIn("SECRET", text + json.dumps(report.summary(data)))
        self.assertTrue(text.startswith("# ИМИТАЦИЯ"))
        self.assertIn("Время работы человека не измерялось", text)
        self.assertIn("Повторных пар недостаточно", text)
        self.assertIn("Есть пропуски", text)
        self.assertEqual(original, data)

    def test_invalid_assignments_missing_metadata_or_impossible_counters_are_rejected(self):
        base = row("plain", 1)
        for data in (trial(base, base), trial(row("other", 2)), trial(row("plain", 3)),
                     trial(base | {"accepted": ["first", "first"]}), trial(base | {"accepted": ["unknown"]}),
                     trial(base | {"wall_s": float("nan")}), trial(base | {"interventions": True}),
                     trial(base | {"usage": base["usage"] | {"cachedInputTokens": 81}}),
                     trial(base, simulated=None)):
            with self.subTest(data=data), self.assertRaises(ValueError):
                report.summary(data)
