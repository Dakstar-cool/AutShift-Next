# SPDX-License-Identifier: Apache-2.0
"""Use disposable local lock files and synthetic account balances only."""

from concurrent.futures import ThreadPoolExecutor
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
from threading import Barrier
import unittest
from unittest.mock import patch


SCRIPTS = Path(__file__).resolve().parents[1] / "skills/autshift/scripts"
with patch.object(sys, "path", [str(SCRIPTS), *sys.path]):
    import shared_budget


CHILD = """
import json, os, sys
from pathlib import Path
sys.path.insert(0, sys.argv[1])
import shared_budget
with shared_budget.Pool(Path.cwd(), 2, 45) as child:
    decision = child.acquire("other", 90)
    print(json.dumps([decision, child.summary()]), flush=True)
    os._exit(0)
"""


class SharedBudgetTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()

    def test_strictest_live_policy_and_equal_names_in_separate_dispatchers(self):
        with shared_budget.Pool(self.root, 4, 20) as night:
            with shared_budget.Pool(self.root, 2, 50) as hybrid:
                self.assertEqual(night.summary(), {"slots": 2, "active": 0, "reserve_percent": 50})
                self.assertEqual(night.acquire("sensitive-name", 50), "shared_reserve")
                self.assertIsNone(night.acquire("sensitive-name", 70))
                self.assertIsNone(hybrid.acquire("sensitive-name", 70))
                self.assertEqual(night.acquire("next", 90), "shared_busy")
                self.assertEqual(hybrid.summary()["active"], 2)
                for path in self.root.iterdir():
                    self.assertNotIn("sensitive-name", path.name)
                    self.assertEqual(path.stat().st_size, 0)
            self.assertEqual(night.summary(), {"slots": 4, "active": 1, "reserve_percent": 20})
            self.assertIsNone(night.acquire("next", 70))
        with shared_budget.Pool(self.root, 3, 10) as later:
            self.assertEqual(later.summary(), {"slots": 3, "active": 0, "reserve_percent": 10})

    def test_single_turn_admission_protects_against_peer_with_older_balance(self):
        with shared_budget.Pool(self.root, 4, 20) as first, shared_budget.Pool(self.root, 3, 30) as peer:
            self.assertIsNone(first.acquire("low", 40))
            self.assertEqual(peer.summary()["slots"], 1)
            self.assertEqual(peer.acquire("parallel", 90), "shared_busy")
            first.release("low")
            first.release("low")
            self.assertIsNone(peer.acquire("single", 90, serial=True))
            self.assertEqual(first.acquire("unexpected", 70), "shared_busy")
            peer.release("single")
            self.assertIsNone(first.acquire("normal", 41))
            self.assertIsNone(peer.acquire("second", 41))

    def test_rejects_bad_readings_and_unregistered_or_duplicate_attempts(self):
        pool = shared_budget.Pool(self.root, 2, 30)
        self.assertEqual(pool.acquire("attempt", 95), "shared_stale")
        with pool:
            for value in (None, True, 101, -1, "80"):
                with self.subTest(value=value):
                    self.assertEqual(pool.acquire("attempt", value), "shared_stale")
            self.assertIsNone(pool.acquire("attempt", 75))
            self.assertEqual(pool.acquire("attempt", 75), "shared_busy")
            self.assertEqual(pool.summary()["active"], 1)
        self.assertEqual(pool.acquire("attempt", 95), "shared_stale")

    def test_admission_does_not_wait_behind_another_local_decision(self):
        with shared_budget.Pool(self.root, 3, 20) as pool:
            with shared_budget._guard(self.root):
                self.assertEqual(pool.acquire("blocked", 95), "shared_busy")
            self.assertIsNone(pool.acquire("retry", 95))

    def test_concurrent_acquisition_and_release_from_different_threads(self):
        start = Barrier(4)
        with shared_budget.Pool(self.root, 1, 25) as pool, ThreadPoolExecutor(max_workers=4) as threads:
            def take(key):
                start.wait(timeout=10)
                return pool.acquire(key, 80)

            keys = ["first", "second", "third", "fourth"]
            decisions = list(threads.map(take, keys))
            self.assertEqual(decisions.count(None), 1)
            self.assertEqual(decisions.count("shared_busy"), 3)
            pool.release(keys[decisions.index(None)])
            self.assertEqual(pool.summary()["active"], 0)

    def test_process_exit_without_cleanup_releases_turn_and_reserve(self):
        with shared_budget.Pool(self.root, 3, 25) as parent:
            self.assertIsNone(parent.acquire("active", 80))
            result = subprocess.run(
                [sys.executable, "-I", "-B", "-c", CHILD, str(SCRIPTS)],
                cwd=self.root, stdin=subprocess.DEVNULL, capture_output=True, timeout=20, check=True,
                creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0,
            )
            decision, state = json.loads(result.stdout)
            self.assertIsNone(decision)
            self.assertEqual(state, {"active": 2, "slots": 2, "reserve_percent": 45})
            self.assertEqual(parent.summary(), {"active": 1, "slots": 3, "reserve_percent": 25})
            self.assertIsNone(parent.acquire("next", 40))

    def test_invalid_budget_configuration(self):
        for slots, reserve in ((0, 0), (9, 20), (1, -1), (2, 101), (True, 20), (1, 2.5)):
            with self.subTest(slots=slots, reserve=reserve), self.assertRaises(ValueError):
                shared_budget.Pool(self.root, slots, reserve)
        with self.assertRaises(ValueError):
            shared_budget.Pool(Path("."), 2, 20)
        with self.assertRaises(ValueError):
            shared_budget.Pool(self.root / "missing", 2, 20)
