# SPDX-License-Identifier: Apache-2.0
"""Offline checks for the native chat evidence. No network or model calls."""

from pathlib import Path
import sys
import unittest
from unittest.mock import patch


with patch.object(sys, "path", [str(Path(__file__).resolve().parent), *sys.path]):
    import live_local_codex as live


class LocalAnswerTests(unittest.TestCase):
    def test_extract_real_budget_split(self):
        prompt = live.problem()
        self.assertIn("per_job.cpu_percent //= slots", prompt)
        self.assertIn("per_job.memory_mib //= slots", prompt)

    def test_accept_one_equivalent_python_expression(self):
        for text in ("total//slots", "return (total // slots)", "Use `total // slots`.",
                     "Example\n```python\ndef per_slot(total, slots):\n    return total // slots\n```"):
            with self.subTest(text=text):
                live.verify_expression(text)

    def test_reject_incorrect_ambiguous_or_executable_answers(self):
        for text in ("", "total / slots", "slots // total", "total // slots + 1",
                     "`total // slots` or `total / slots`", "total // slots\nprint(42)",
                     "```py\ntotal // slots\n```\n```py\n2\n```",
                     "def per_slot(slots, total): return total // slots",
                     "@decorate\ndef per_slot(total, slots): return total // slots",
                     "def per_slot(total, slots):\n    do_something()\n    return total // slots"):
            with self.subTest(text=text), self.assertRaises((RuntimeError, ValueError, SyntaxError)):
                live.verify_expression(text)
