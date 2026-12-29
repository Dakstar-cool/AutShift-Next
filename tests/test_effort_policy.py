# SPDX-License-Identifier: Apache-2.0
"""Verify complexity signals independently of the model catalog."""

import json
from pathlib import Path
import sys
import unittest
from unittest.mock import patch

SCRIPTS = Path(__file__).resolve().parents[1] / "skills/autshift/scripts"
with patch.object(sys, "path", [str(SCRIPTS), *sys.path]):
    import effort_policy


def recommend(brief="Fix typo", *, files=1, checks=("tests/test_file.py",), sources=0,
              excerpt="", dependencies=0, generation=0, phase="development", continued=False):
    edit = dict(paths=json.dumps([f"private/security{i}.py" for i in range(files)]),
                tests=json.dumps(checks)) if files else None
    context = dict(files=sources, selected_bytes=len(excerpt.encode()),
                   prompt_bytes=len(brief.encode())) if sources else None
    task = dict(depends_on=list(range(dependencies)), priority=100)
    return effort_policy.recommend(brief + excerpt, context=context, edit=edit, task=task,
                                   phase=phase, generation=generation, continued=continued)


class EffortPolicyTests(unittest.TestCase):
    def test_operator_language_and_word_boundaries(self):
        for brief, tier, reason in (
                ("Fix authors and revalidate", "low", "bounded_scope"),
                ("Исправь отступ", "low", "bounded_scope"),
                ("Check backward compatibility", "medium", "data_boundary"),
                ("Добавь ВАЛИДАЦИЮ", "medium", "data_boundary"),
                ("Prevent a RACE CONDITION", "high", "sensitive_change"),
                ("Проверь права доступа", "high", "sensitive_change")):
            with self.subTest(brief=brief):
                self.assertEqual(recommend(brief), dict(preferred=tier, signals=[reason]))

    def test_only_operator_brief_counts_for_keywords(self):
        # A byte offset applied to a Unicode string would include part of the excerpt.
        self.assertEqual(recommend("Проверь опечатку", files=0, sources=1,
                                   excerpt="security parser private_source"),
                         dict(preferred="low", signals=["bounded_scope"]))
        self.assertEqual(recommend(files=0),
                         dict(preferred="medium", signals=["unknown_review_scope"]))

    def test_independent_utf8_byte_thresholds(self):
        for channel, lower, upper in (("brief", 1024, 4096), ("excerpt", 4096, 16384)):
            for size, tier in ((lower, "low"), (lower + 1, "medium"),
                               (upper, "medium"), (upper + 1, "high")):
                with self.subTest(channel=channel, size=size):
                    content = "я" * (size // 2) + "x" * (size % 2)
                    result = recommend(sources=1, **{channel: content})
                    self.assertEqual(result["preferred"], tier)
                    self.assertEqual(result["signals"], ["bounded_scope" if tier == "low" else "large_input"])

    def test_scope_thresholds(self):
        for field, moderate, large, signal in (
                ("files", 2, 5, "multiple_files"), ("sources", 2, 5, "multiple_files"),
                ("dependencies", 1, 3, "dependencies"), ("checks", 3, 6, "many_checks")):
            for n, tier in ((moderate - 1, "low"), (moderate, "medium"),
                            (large - 1, "medium"), (large, "high")):
                with self.subTest(field=field, n=n):
                    value = [f"tests/test_{i}.py" for i in range(n)] if field == "checks" else n
                    self.assertEqual(recommend(**{field: value}),
                                     dict(preferred=tier, signals=["bounded_scope" if tier == "low" else signal]))

    def test_project_build_and_targeted_tests(self):
        self.assertEqual(recommend(checks=("node:test.js", "pytest:tests/test_one.py")),
                         dict(preferred="low", signals=["bounded_scope"]))
        self.assertEqual(recommend(checks=("go", "cargo")),
                         dict(preferred="medium", signals=["project_build"]))

    def test_repair_continuation_and_highest_signal_win(self):
        for flags, tier, signals in (
                (dict(phase="repair"), "medium", ["repair"]),
                (dict(generation=1), "medium", ["repair"]),
                (dict(continued=True), "medium", ["continuation"]),
                (dict(phase="repair", generation=2), "high", ["repeated_repair"]),
                (dict(brief="Validate auth", generation=1, continued=True), "high",
                 ["sensitive_change", "data_boundary", "repair", "continuation"])):
            with self.subTest(flags=flags):
                self.assertEqual(recommend(**flags), dict(preferred=tier, signals=signals))


if __name__ == "__main__":
    unittest.main()
