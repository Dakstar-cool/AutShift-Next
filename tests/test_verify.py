# SPDX-License-Identifier: Apache-2.0
"""Exercise the verification CLI using only temporary, synthetic inputs."""

import json
from pathlib import Path
import runpy
import subprocess
import sys
import tempfile
import unittest


SCRIPT = Path(__file__).resolve().parents[1] / "skills/autshift/scripts/verify.py"


def documents():
    identity = dict(task="AP-03", plan=4, attempt="a7", epoch=2)
    plan = dict(v=1, **identity, required=["api", "android"])
    context = dict(**identity, candidate="build-114")
    checks = [{"criterion": "api", "evidence": "ci-311"},
              {"criterion": "android", "evidence": "ci-312"}]
    report = dict(v=1, **context, checks=checks)
    records = [dict(id=item["evidence"], **context, criterion=item["criterion"],
                    outcome="passed") for item in checks]
    return {"plan": plan, "report": report, "evidence": {"v": 1, "records": records}}


class VerifyTests(unittest.TestCase):
    def assert_verdict(self, docs, verified=None, *, candidate="build-114"):
        """None expects invalid input. An empty list expects no verified criteria."""
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            args = [sys.executable, "-I", "-B", str(SCRIPT)]
            before = {}
            for name, value in docs.items():
                path = root / (name + ".json")
                raw = value if isinstance(value, str) else json.dumps(value, ensure_ascii=False)
                path.write_text(raw, encoding="utf-8")
                before[path] = (path.read_bytes(), path.stat().st_mtime_ns)
                args.extend(["--" + name, str(path)])
            result = subprocess.run(
                [*args, "--candidate", candidate], cwd=root, capture_output=True,
                stdin=subprocess.DEVNULL, encoding="utf-8", timeout=15,
            )
            self.assertEqual(set(root.iterdir()), set(before))
            for path, original in before.items():
                self.assertEqual((path.read_bytes(), path.stat().st_mtime_ns), original)

        if verified is None:
            self.assertEqual(result.returncode, 2, result)
            self.assertEqual(result.stdout, "")
            self.assertTrue(result.stderr.strip())
            return
        remaining = [key for key in docs["plan"]["required"] if key not in verified]
        self.assertEqual(result.returncode, 1 if remaining else 0, result)
        verdict = json.loads(result.stdout)
        self.assertEqual(verdict["status"], "incomplete" if remaining else "verified")
        self.assertEqual(verdict["verified"], verified)
        self.assertEqual(verdict["remaining"], remaining)
        self.assertIsInstance(verdict["reasons"], list)
        self.assertTrue(all(isinstance(code, str) and code for code in verdict["reasons"]))
        if remaining:
            self.assertTrue(verdict["reasons"])
        self.assertEqual(set(verdict["issues"]), set(remaining))
        self.assertEqual(verdict["reasons"], sorted(set(verdict["issues"].values())))
        return verdict

    def test_exact_reasons_and_context_for_mixed_results(self):
        docs = documents()
        docs["report"]["checks"].pop()
        docs["evidence"]["records"][0]["outcome"] = "skipped"
        result = self.assert_verdict(docs, [])
        self.assertEqual(result["issues"], {"api": "skipped", "android": "missing_check"})
        self.assertEqual(result["reasons"], ["missing_check", "skipped"])
        stale = self.assert_verdict(docs, [], candidate="build-115")
        self.assertEqual(stale["reasons"], ["report_mismatch"])
        self.assertEqual(stale["candidate"], "build-115")

    def test_complete_partial_and_empty_reports_follow_plan_order(self):
        docs = documents()
        checks = docs["report"]["checks"]
        checks.reverse()
        self.assert_verdict(docs, ["api", "android"])
        checks.pop()
        self.assert_verdict(docs, ["android"])
        checks.clear()
        self.assert_verdict(docs, [])

    def test_wrong_report_invalidates_all_but_wrong_record_only_its_criterion(self):
        for field, value in dict(task="AP-04", plan=3, attempt="a6", epoch=1,
                                 candidate="build-113").items():
            with self.subTest(field=field):
                docs = documents()
                docs["report"][field] = value
                self.assert_verdict(docs, [])
                docs = documents()
                docs["evidence"]["records"][0][field] = value
                self.assert_verdict(docs, ["android"])
        self.assert_verdict(documents(), [], candidate="build-115")

    def test_missing_failed_or_skipped_evidence_does_not_count(self):
        for outcome in ("failed", "skipped"):
            with self.subTest(outcome=outcome):
                docs = documents()
                docs["evidence"]["records"][0]["outcome"] = outcome
                self.assert_verdict(docs, ["android"])
        docs = documents()
        docs["report"]["checks"][0]["evidence"] = "ci-999"
        self.assert_verdict(docs, ["android"])
        first, second = docs["report"]["checks"]
        first["evidence"], second["evidence"] = "ci-312", "ci-311"
        self.assert_verdict(docs, [])

    def test_unreferenced_failure_blocks_only_the_same_context(self):
        docs = documents()
        records = docs["evidence"]["records"]
        records.append(dict(records[0], id="ci-313", outcome="failed"))
        self.assert_verdict(docs, ["android"])
        records[-1]["candidate"] = "build-113"
        self.assert_verdict(docs, ["api", "android"])

    def test_invalid_shapes_duplicates_and_unrequested_criteria(self):
        for name, patch in [
            ("plan", {"v": True}), ("plan", {"required": []}),
            ("plan", {"required": ["api", "api"]}), ("report", {"checks": {}}),
            ("report", {"checks": [{"criterion": "web", "evidence": "ci-311"}]}),
            ("evidence", {"records": None}),
        ]:
            with self.subTest(name=name, patch=patch):
                docs = documents()
                docs[name].update(patch)
                self.assert_verdict(docs)
        for name, field, key in [("report", "checks", "criterion"),
                                 ("report", "checks", "evidence"),
                                 ("evidence", "records", "id")]:
            with self.subTest(field=field):
                docs = documents()
                items = docs[name][field]
                items[1][key] = items[0][key]
                self.assert_verdict(docs)

    def test_unknown_command_is_rejected_without_side_effects(self):
        docs = documents()
        docs["evidence"]["records"][0]["command"] = "echo unexpected > canary.txt"
        self.assert_verdict(docs)

    def test_malformed_duplicate_keys_and_oversized_valid_json(self):
        raw = json.dumps(documents()["plan"])
        for name, text in [("malformed", "{"), ("duplicate", '{"v":1,' + raw[1:]),
                           ("oversized", raw.ljust(1024 * 1024 + 1))]:
            with self.subTest(case=name):
                docs = documents()
                docs["plan"] = text
                self.assert_verdict(docs)

    def test_read_json_rejects_overflow_and_preserves_finite_numbers(self):
        module = runpy.run_path(str(SCRIPT))
        read_json = module["read_json"]
        invalid_input = module["InvalidInput"]
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "value.json"
            for raw in ("1e9999", "-1e9999", '{"outer": [0, {"value": 1e9999}]}'):
                with self.subTest(raw=raw):
                    path.write_text(raw, encoding="utf-8")
                    with self.assertRaises(invalid_input) as raised:
                        read_json(path, "value")
                    self.assertEqual(str(raised.exception), "non-finite JSON number")

            path.write_text('{"float": 1.25, "integer": 7, "negative": -2}', encoding="utf-8")
            self.assertEqual(read_json(path, "value"),
                             {"float": 1.25, "integer": 7, "negative": -2})
