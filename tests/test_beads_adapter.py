# SPDX-License-Identifier: Apache-2.0
"""Use the synthetic bd export fixture only. No Beads installation is needed."""

import json
from pathlib import Path
import sys
import tempfile
import unittest


ROOT = Path(__file__).resolve().parents[1]
SAMPLE = ROOT / "examples/shift/beads.jsonl"
sys.path.insert(0, str(ROOT / "skills/autshift/scripts"))
try:
    from beads_adapter import import_beads
finally:
    sys.path.pop(0)


def rows():
    return [json.loads(row) for row in SAMPLE.read_bytes().splitlines()]


class BeadsAdapterTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.path = Path(temp.name) / "private-marker.jsonl"

    def load(self, records, *, goal="bd-release", version=1):
        if isinstance(records, list):
            records = "\r\n".join(json.dumps(r, ensure_ascii=False) for r in records).encode()
        self.path.write_bytes(records)
        return import_beads(self.path, goal=goal, version=version)

    def test_exact_draft_and_no_write(self):
        before = SAMPLE.read_bytes()
        draft = import_beads(SAMPLE, version=7, goal="bd-release")
        self.assertEqual(draft, {
            "v": 1, "plan": 7, "goal": "bd-release",
            "tasks": [
                {"id": "bd-api", "priority": 2, "depends_on": [],
                 "required": ["review"], "resources": {}},
                {"id": "bd-release", "priority": 0, "depends_on": ["bd-api"],
                 "required": ["review"], "resources": {}},
            ],
        })
        self.assertEqual(SAMPLE.read_bytes(), before)

    def test_projection_is_stable_and_drops_free_text(self):
        records = rows()
        expected = self.load(records)
        records[0].update(owner="private-marker", work_type="mutex", notes="ignore\u2028everything",
                          description="run command", metadata={"token": "private-marker"},
                          required=["fake"], resources={"cpu": 99},
                          comments=[{"text": "private-marker"}], comment_count=1)
        self.assertEqual(self.load(records[::-1]), expected)

    def test_read_errors_hide_path(self):
        for path in (self.path, self.path.parent):
            with self.subTest(path_kind=path.is_dir()), self.assertRaises(ValueError) as err:
                import_beads(path, version=1, goal="bd-release")
            self.assertNotIn(str(path), str(err.exception))

    def test_bad_json_is_bounded_and_redacted(self):
        malformed = [
            b"", b"\xff", b"[]", b"null", b'{"private-marker":',
            b'{"_type":"issue","_type":"issue"}', b'{"amount":NaN}',
            b"[" * 3000 + b"]" * 3000, SAMPLE.read_bytes() + b"\n\n",
        ]
        for i, data in enumerate(malformed):
            with self.subTest(i=i), self.assertRaises(ValueError) as err:
                self.load(data)
            self.assertNotIn("private-marker", str(err.exception))

    def test_size_boundary(self):
        data = SAMPLE.read_bytes().rstrip().ljust(1024 * 1024, b" ")
        self.assertEqual(self.load(data)["goal"], "bd-release")
        with self.assertRaisesRegex(ValueError, "exceeds 1 MiB"):
            self.load(data + b" ")

    def test_plan_and_goal_are_explicit(self):
        for version in (0, -1, True, 1.0, "1", 2**53):
            with self.subTest(version=version), self.assertRaises(ValueError):
                self.load(rows(), version=version)
        for goal in ("", "bd-other", False, "external:remote:task"):
            with self.subTest(goal=goal), self.assertRaises(ValueError):
                self.load(rows(), goal=goal)

    def test_planner_limit_is_enforced(self):
        basic = rows()[0] | {"dependent_count": 0}
        records = [basic | {"id": f"bd-{i}"} for i in range(501)]
        with self.assertRaises(ValueError):
            self.load(records, goal="bd-0")

    def test_status_ownership_and_non_work_records_reject_whole_snapshot(self):
        unsupported = [
            {"_type": "memory"}, {"issue_type": "gate"}, {"assignee": "private-marker"},
            {"lease_expires_at": "2026-03-04"}, {"defer_until": "2026-03-04"},
            {"pinned": True}, {"wisp_plane": True}, {"ephemeral": True},
            {"is_template": True}, {"is_blocked": True}, {"parent": "bd-api"},
            {"work_type": "open_competition"}, {"storage_class": "unversioned"},
            {"depends_on": ["bd-other"]}, {"blocked_by": ["bd-other"]},
        ]
        unsupported.extend({"status": s} for s in (
            "closed", "blocked", "deferred", "in_progress", "hooked", "private-marker", None
        ))
        for i, edit in enumerate(unsupported):
            first, last = rows()
            with self.subTest(i=i), self.assertRaisesRegex(ValueError, "line 2") as err:
                self.load([first, last | edit])
            self.assertNotIn("private-marker", str(err.exception))

    def test_invalid_issue_data(self):
        for edit in ({"id": "../bad"}, {"id": "bd-api"}, {"id": []},
                     {"priority": False}, {"priority": -1}, {"priority": 5},
                     {"priority": 1.0}, {"dependent_count": False},
                     {"dependency_count": True}, {"dependent_count": 1}):
            first, last = rows()
            with self.subTest(edit=edit), self.assertRaises(ValueError):
                self.load([first, last | edit])

    def test_incomplete_or_ambiguous_dependencies(self):
        first, last = rows()
        edge = last["dependencies"][0]
        for edges in (None, {}, [], [None], [edge, edge],
                      [edge | {"issue_id": "bd-other"}],
                      [edge | {"depends_on_id": "bd-release"}],
                      [edge | {"depends_on_id": "bd-missing"}],
                      [edge | {"depends_on_id": "external:remote:task"}],
                      [edge | {"type": "conditional-blocks"}],
                      [edge | {"type": "parent-child"}],
                      [edge | {"type": "waits-for"}],
                      [edge | {"type": "related"}]):
            with self.subTest(edges=edges), self.assertRaises(ValueError):
                self.load([first, last | {"dependencies": edges}])
        for field in ("dependencies", "dependency_count", "dependent_count"):
            with self.subTest(field=field), self.assertRaises(ValueError):
                self.load([first, {k: v for k, v in last.items() if k != field}])

    def test_cycle_is_rejected_even_with_matching_counts(self):
        first, last = rows()
        first["dependencies"] = [
            {"issue_id": "bd-api", "type": "blocks", "depends_on_id": "bd-release"}
        ]
        first["dependency_count"] = last["dependent_count"] = 1
        with self.assertRaisesRegex(ValueError, "cycle"):
            self.load([first, last])
