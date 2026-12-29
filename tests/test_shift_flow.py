# SPDX-License-Identifier: Apache-2.0
"""Offline acceptance scenario. Every command starts in a separate process."""

from concurrent.futures import ThreadPoolExecutor
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest


ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "skills/autshift/scripts/shift.py"
EXAMPLES = ROOT / "examples/shift"


class ShiftFlow(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)

    def save(self, name, data):
        file = self.root / name
        file.write_text(json.dumps(data), encoding="utf-8")
        return file

    def call(self, *args, expected=0):
        db = [] if args[0] == "import-beads" else ["--db", "session.db"]
        p = subprocess.run([sys.executable, "-I", "-B", SCRIPT, *db, *args], cwd=self.root,
                           capture_output=True, timeout=30, stdin=subprocess.DEVNULL,
                           encoding="utf-8")
        if expected is None:
            return p
        self.assertEqual(p.returncode, expected, (args, p.stderr, p.stdout))
        if expected in (0, 1):
            return json.loads(p.stdout)
        self.assertFalse(p.stdout)
        self.assertTrue(p.stderr)
        self.assertNotIn("Traceback", p.stderr)

    def accept(self, assignment, candidate, expected=0, after=0, **changes):
        context = {k: v for k, v in assignment.items() if k != "required"}
        report = dict(context, candidate=candidate,
                      checks=[{"criterion": "review", "evidence": "receipt-1"}])
        record = dict(context, candidate=candidate, criterion="review",
                      id="receipt-1", outcome="passed")
        record.pop("v")
        record.update(changes)
        return self.call("accept", "--attempt", assignment["attempt"], "--candidate", candidate,
                         "--after-check", str(after),
                         "--report", self.save("report.json", report),
                         "--evidence", self.save("evidence.json", {"v": 1, "records": [record]}),
                         expected=expected)

    def test_from_import_to_verified_release_across_process_restarts(self):
        draft = self.call("import-beads", "--input", EXAMPLES / "beads.jsonl",
                          "--goal", "bd-release", "--plan", "1")
        self.assertFalse((self.root / "session.db").exists())
        self.call("init", "--plan", self.save("approved.json", draft))
        candidate = ("--candidate", "build-1")
        show = lambda: self.call("show", *candidate)
        self.assertEqual([x["task"] for x in show()["recommendations"]], ["bd-api"])
        release = ("claim", "--task", "bd-release", "--plan", "1",
                   "--owner", "human", "--attempt", "release-1", *candidate)
        self.call(*release, expected=3)

        def compete(i):
            return self.call("claim", "--task", "bd-api", "--plan", "1",
                             "--owner", f"worker-{i}", "--attempt", f"api-{i}", expected=None)

        with ThreadPoolExecutor(max_workers=2) as pool:
            rivals = list(pool.map(compete, [1, 2]))
        self.assertEqual(sorted(p.returncode for p in rivals), [0, 3], [p.stderr for p in rivals])

        # Simulate losing the response and recovering the outstanding assignment by observation.
        api = next(t for t in show()["tasks"] if t["task"] == "bd-api")
        first = api["attempt"]
        self.assertEqual((api["state"], api["epoch"]), ("assigned", 1))
        self.call("start", "--attempt", first, "--thread", "thread-1", "--turn", "turn-1")
        self.call("finish", "--attempt", first, "--outcome", "completed", expected=3)
        failed = json.loads((EXAMPLES / "turn.json").read_text(encoding="utf-8"))
        failed["params"]["turn"]["status"] = "failed"
        event = self.save("failed.json", failed)
        finish = ("finish", "--attempt", first, "--event", event)
        self.assertEqual(self.call(*finish)["state"], "failed")
        before = show()["cursor"]
        self.assertTrue(self.call(*finish)["duplicate"])
        self.assertEqual(show()["cursor"], before)
        self.call("finish", "--attempt", first, "--event", EXAMPLES / "turn.json", expected=3)
        self.accept(self.call("assignment", "--attempt", first), "build-1", expected=3)
        self.call(*release, expected=3)

        retry = ("claim", "--task", "bd-api", "--plan", "1",
                 "--owner", "new-worker", "--attempt", "retry")
        self.call(*retry, expected=3)
        self.call("stop", "--attempt", first, "--stopped")
        self.call(*retry)
        self.call("start", "--attempt", "retry")
        handoff = ("handoff", "--from-attempt", "retry", "--attempt", "manual", "--owner", "human")
        self.call(*handoff, expected=2)
        assignment = self.call(*handoff, "--stopped")["assignment"]
        self.assertEqual(assignment["epoch"], 3)
        self.call("finish", "--attempt", "retry", "--outcome", "completed", expected=3)
        self.call("start", "--attempt", "manual")
        self.call("finish", "--attempt", "manual", "--outcome", "completed")
        wrong = self.accept(assignment, "build-1", expected=1, epoch=2)
        self.assertEqual(wrong["remaining"], ["review"])
        self.call(*release, expected=3)
        self.accept(assignment, "build-1", after=wrong["check_seq"])

        next_job = self.call(*release)["assignment"]
        self.call("start", "--attempt", "release-1", "--thread", "thread-1",
                  "--turn", "turn-1", expected=3)
        self.call("start", "--attempt", "release-1", "--thread", "thread-1", "--turn", "turn-2")
        self.call("finish", "--attempt", "release-1", "--event", EXAMPLES / "turn.json", expected=2)
        completed = json.loads((EXAMPLES / "turn.json").read_text(encoding="utf-8"))
        completed["params"]["turn"]["id"] = "turn-2"
        event = self.save("completed.json", completed)
        self.call("finish", "--attempt", "release-1", "--event", event)
        self.assertFalse(show()["goal_verified"])
        self.accept(next_job, "build-1")
        self.assertTrue(show()["goal_verified"])
        self.assertIsNone(self.call("show")["goal_verified"])

        changed = self.call("show", "--candidate", "build-2")
        self.assertFalse(changed["goal_verified"])
        self.assertEqual([t["state"] for t in changed["tasks"]], ["review", "review"])
        self.accept(next_job, "build-2", expected=3)
        events = self.call("history")["events"]
        self.assertEqual(sum(e["action"] == "finish" for e in events), 3)
        self.assertEqual(sum(e["action"] == "claim" for e in events), 3)
        self.assertEqual(sum(e["action"] == "handoff" for e in events), 1)


if __name__ == "__main__":
    unittest.main(verbosity=2)
