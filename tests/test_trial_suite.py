# SPDX-License-Identifier: Apache-2.0
"""Use a tiny disposable corpus. Never execute its contents or contact a model."""

import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch


ROOT = Path(__file__).resolve().parents[1]
with patch.object(sys, "path", [str(ROOT / "skills/autshift/scripts"), str(ROOT / "benchmarks"), *sys.path]):
    import trial_suite as corpus
    import trial_arms as arms


def outcome(passed, count=1):
    return dict(passed=passed, count=count, skipped=0, reason="passed" if passed else "test_failed")


class Fixture(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.spec = dict(name="mini", tasks=[])
        for key in ("alpha", "beta"):
            task = dict(id=key, file=f"{key}.py", prompt=f"Repair {key}.",
                        check=f"tests/test_{key}_public.py", audit=f"audit/test_{key}_hidden.py",
                        regression=f"audit/test_{key}_history.py")
            self.spec["tasks"].append(task)
            for path, data in (("seed/" + task["file"], b"VALUE = 0\n"),
                               ("oracle/" + task["file"], b"VALUE = 1\n"),
                               ("seed/" + task["check"], b"# visible\n"),
                               (task["audit"], b"# private audit\n"),
                               (task["regression"], b"# regression\n")):
                target = self.root / path
                target.parent.mkdir(exist_ok=True, parents=True)
                target.write_bytes(data)
        self.spec_file = self.root / "suite.json"
        self.write(self.spec)

    def write(self, spec):
        self.spec_file.write_text(json.dumps(spec), encoding="utf-8")


class LoadTests(Fixture):
    def test_seed_contains_only_visible_inputs_and_is_frozen(self):
        suite = corpus.load(self.root)
        self.assertEqual([task.id for task in suite.tasks], ["alpha", "beta"])
        self.assertEqual(set(suite.seed), {"alpha.py", "beta.py", "tests/test_alpha_public.py",
                                           "tests/test_beta_public.py"})
        self.assertEqual(set(suite.oracle), {"alpha.py", "beta.py"})
        self.assertEqual(set(suite.hidden), {path for task in suite.tasks for path in task.tests()[1:]})
        self.assertTrue(set(suite.hidden).isdisjoint(suite.seed))
        (self.root / "seed/alpha.py").write_bytes(b"changed")
        (self.root / "audit/test_alpha_hidden.py").write_bytes(b"changed")
        self.assertEqual(suite.seed["alpha.py"], b"VALUE = 0\n")
        self.assertEqual(suite.hidden["tests/test_alpha_hidden.py"], b"# private audit\n")

    def test_fingerprint_covers_all_input_groups_and_manifest_semantics(self):
        original = corpus.load(self.root).fingerprint
        self.assertRegex(original, r"^[0-9a-f]{64}$")
        self.spec_file.write_text(json.dumps(self.spec, sort_keys=True, indent=2), encoding="utf-8-sig")
        self.assertEqual(corpus.load(self.root).fingerprint, original)
        for path in ("seed/alpha.py", "seed/tests/test_beta_public.py", "audit/test_alpha_hidden.py",
                     "audit/test_beta_history.py", "oracle/beta.py"):
            with self.subTest(path=path):
                target = self.root / path
                data = target.read_bytes()
                target.write_bytes(data + b"# changed\n")
                self.assertNotEqual(corpus.load(self.root).fingerprint, original)
                target.write_bytes(data)
        self.spec["tasks"][0]["prompt"] += " Extra requirement."
        self.write(self.spec)
        self.assertNotEqual(corpus.load(self.root).fingerprint, original)

    def test_size_names_and_prompts_are_bounded(self):
        for override in (dict(name="../mini"), dict(tasks=[]), dict(tasks=self.spec["tasks"] * 7)):
            with self.subTest(fields=override.keys()), self.assertRaises(ValueError):
                self.write(self.spec | override)
                corpus.load(self.root)
        for prompt in ("   ", "one\0two", "\ufeffunexpected", "я" * (30 * 1024 + 1)):
            with self.subTest(length=len(prompt)), self.assertRaises(ValueError):
                self.spec["tasks"][0]["prompt"] = prompt
                self.write(self.spec)
                corpus.load(self.root)

    def test_tasks_must_have_distinct_ids_sources_and_materialized_checks(self):
        first, second = self.spec["tasks"]
        for change in (dict(id=first["id"]), dict(file=first["file"]), dict(check=first["check"]),
                       dict(audit=first["audit"]), dict(regression=second["audit"]),
                       dict(audit="audit/test_alpha_public.py")):
            with self.subTest(change=change), self.assertRaises(ValueError):
                self.write(self.spec | {"tasks": [first, second | change]})
                corpus.load(self.root)

    def test_reject_unsafe_paths_before_reading_any_fixture_file(self):
        task = self.spec["tasks"][0]
        for override in (dict(file="../alpha.py"), dict(file="/absolute.py"), dict(file="aux.py"),
                         dict(check="tests/../test_public.py"), dict(audit="tests/test_public.py"),
                         dict(regression=r"audit\test_history.py")):
            self.write(self.spec | {"tasks": [task | override]})
            with self.subTest(change=override), patch.object(corpus, "read_file", wraps=corpus.read_file) as read:
                with self.assertRaises(ValueError):
                    corpus.load(self.root)
                self.assertEqual([call.args[1] for call in read.call_args_list], ["suite.json"])

    def test_identical_seed_and_oracle_are_rejected(self):
        (self.root / "oracle/alpha.py").write_bytes((self.root / "seed/alpha.py").read_bytes())
        with self.assertRaises(ValueError):
            corpus.load(self.root)

    def test_linked_inputs_are_not_frozen(self):
        try:
            os.link(self.root / "audit/test_beta_hidden.py", self.root / "alias")
        except (OSError, NotImplementedError):
            self.skipTest("hard links unavailable")
        with self.assertRaises(ValueError):
            corpus.load(self.root)

    def test_linked_parent_directory_is_rejected(self):
        original = self.root / "audit"
        original.rename(self.root / "hidden")
        try:
            original.symlink_to(self.root / "hidden", target_is_directory=True)
        except (OSError, NotImplementedError):
            self.skipTest("directory symlinks unavailable")
        with self.assertRaises(ValueError):
            corpus.load(self.root)


class GateTests(Fixture):
    def setUp(self):
        super().setUp()
        self.suite = corpus.load(self.root)
        self.counts = {task.id: dict(visible=1, audit=2, regression=3) for task in self.suite.tasks}
        self.checks = self.enterContext(patch.object(corpus, "checks", side_effect=self.probe))

    def probe(self, root, names):
        name, = names
        task, = [task for task in self.suite.tasks if name in task.tests()]
        index = task.tests().index(name)
        fixed = (root / task.file).read_bytes() == self.suite.oracle[task.file]
        return outcome(fixed or index == 2, count=index + 1)

    def test_calibration_checks_both_baselines_and_counts(self):
        self.assertEqual(corpus.calibrate(self.suite), self.counts)
        self.assertEqual(self.checks.call_count, 12)

    def test_bad_calibration_rejects_uninformative_or_unstable_checks(self):
        for index, replacement in ((0, outcome(True)), (1, outcome(True, 2)), (2, outcome(False, 3)),
                                   (7, outcome(False, 2)), (8, outcome(True, 4))):
            with self.subTest(index=index):
                broken = [outcome(False), outcome(False, 2), outcome(True, 3)]
                fixed = [outcome(True, count) for count in (1, 2, 3)]
                results = broken * 2 + fixed * 2
                results[index] = replacement
                self.checks.side_effect = results
                with self.assertRaises(ValueError):
                    corpus.calibrate(self.suite)

    def test_inconclusive_results_must_not_look_like_a_detected_bug(self):
        for result in (outcome(False, 0), outcome(False) | {"skipped": 1},
                       outcome(False) | {"reason": "test_error"}):
            self.checks.side_effect = [result]
            with self.subTest(result=result), self.assertRaises(RuntimeError):
                corpus.calibrate(self.suite)

    def test_candidate_cannot_replace_checks_or_escape_materialization(self):
        task = self.suite.tasks[0]
        with patch.object(corpus, "materialize") as write:
            for change in ({task.check: b"replaced"}, {task.tests()[1]: b"replaced"},
                           {"../escape.py": b"unexpected"}, {task.file: "text"}):
                with self.subTest(change=change), self.assertRaises(ValueError):
                    corpus.evaluate(self.suite, change, (task,))
            write.assert_not_called()
        self.checks.assert_not_called()

    def test_each_gate_sees_fresh_files_and_the_joint_result(self):
        roots = set()

        def verify(root, names):
            self.assertNotIn(root, roots)
            roots.add(root)
            self.assertFalse((root / "oracle").exists())
            for name, value in (self.suite.seed | self.suite.hidden | self.suite.oracle).items():
                self.assertEqual((root / name).read_bytes(), value)
            result = self.probe(root, names)
            (root / "alpha.py").write_bytes(b"contaminated")
            return result

        self.checks.side_effect = verify
        row = dict(accepted=[], regressions=0)
        corpus.accept(self.suite, self.suite.oracle, self.suite.tasks, self.counts, row)
        self.assertEqual(len(roots), 6)
        self.assertTrue(all(not root.exists() for root in roots))
        self.assertEqual(row["accepted"], ["alpha", "beta"])
        self.assertEqual(row["regressions"], 0)

    def test_audit_failure_regression_and_count_drift_fail_only_the_affected_task(self):
        for key, result, regressions in (("audit", outcome(False, 2), 0),
                                         ("audit", outcome(False, 2) | {"reason": "test_error"}, 0),
                                         ("regression", outcome(False, 3), 1),
                                         ("visible", outcome(True, 2), 0)):
            with self.subTest(key=key):
                alpha = dict(visible=outcome(True), audit=outcome(True, 2), regression=outcome(True, 3))
                self.checks.side_effect = [*(alpha | {key: result}).values(), *alpha.values()]
                row = dict(accepted=[], regressions=0)
                corpus.accept(self.suite, self.suite.oracle, self.suite.tasks, self.counts, row)
                self.assertEqual(row["accepted"], ["beta"])
                self.assertEqual(row["regressions"], regressions)
                self.assertEqual(row["checks"]["alpha"][key], result)


class PlainFileTests(Fixture):
    def setUp(self):
        super().setUp()
        self.suite = corpus.load(self.root)
        self.task = self.suite.tasks[0]
        self.repo = self.root / "disposable"
        corpus.materialize(self.repo, self.suite.seed)
        self.git = self.enterContext(patch.object(arms, "git"))

    def read(self):
        return arms.plain_file(self.repo, self.suite, self.task, "base")

    def test_only_the_requested_module_may_change(self):
        self.git.side_effect = [b"base\n", b"", b""] * 2
        (self.repo / self.task.file).write_bytes(b"new")
        self.assertEqual(self.read(), b"new")
        (self.repo / self.task.check).write_bytes(b"replaced")
        with self.assertRaises(ValueError):
            self.read()

    def test_untracked_files_commits_and_staged_changes_are_rejected(self):
        for results in ([b"other\n"], [b"base\n", b"", b"new.py\0"],
                        [b"base\n", subprocess.CalledProcessError(1, ["git", "diff"])]):
            self.git.side_effect = results
            with self.subTest(results=results), self.assertRaises((ValueError, subprocess.CalledProcessError)):
                self.read()
