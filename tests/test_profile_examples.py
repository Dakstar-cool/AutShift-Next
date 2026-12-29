# SPDX-License-Identifier: Apache-2.0
"""Exercise the fixed profiles with tiny offline projects and real toolchains."""

import json
import os
from pathlib import Path
import shutil
import sys
import tempfile
from textwrap import dedent
import unittest
from unittest.mock import patch


SCRIPTS = Path(__file__).resolve().parents[1] / "skills/autshift/scripts"
with patch.object(sys, "path", [str(SCRIPTS), *sys.path]):
    import test_runner


class ProfileExamples(unittest.TestCase):
    def setUp(self):
        project = tempfile.TemporaryDirectory(prefix="profile example ")
        self.addCleanup(project.cleanup)
        self.root = Path(project.name).resolve()

    def require(self, *tools):
        for tool in tools:
            if not shutil.which(tool):
                self.skipTest(f"{tool} is not on PATH")

    def write(self, name, body):
        path = self.root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(dedent(body).lstrip(), encoding="utf-8")

    def check(self, profile):
        result = test_runner.run(self.root, [profile], cpu_percent=50, memory_mib=2048, timeout=90)
        self.assertNotIn("private diagnostic", json.dumps(result))
        return result

    def assert_one_pass(self, profile):
        result = self.check(profile)
        self.assertTrue(result["passed"], result)
        self.assertEqual(result["reason"], "passed")
        self.assertEqual((result["count"], result["skipped"]), (1, 0))

    def test_node_waits_for_every_prerequisite(self):
        self.require("node")
        self.write("tests/order.test.mjs", """
            import test from 'node:test';
            import assert from 'node:assert/strict';

            const ready = states => states.every(state => state === 'verified');
            test('release waits for both tasks', () => {
                assert.equal(ready(['verified', 'review']), false);
                assert.equal(ready(['verified', 'verified']), true);
                console.log('private diagnostic');
            });
        """)
        self.assert_one_pass("node:tests/order.test.mjs")

    def test_node_skipped_only_is_not_a_pass(self):
        self.require("node")
        self.write("tests/order.test.mjs", """
            import test from 'node:test';
            test.skip('private diagnostic', () => {});
        """)
        result = self.check("node:tests/order.test.mjs")
        self.assertFalse(result["passed"], result)
        self.assertEqual(result["skipped"], 1)

    def test_node_wrong_priority_fails(self):
        self.require("node")
        self.write("tests/order.test.mjs", """
            import test from 'node:test';
            import assert from 'node:assert/strict';

            test('priority zero comes first', () => {
                const queue = [0, 4].sort((a, b) => b - a);
                assert.equal(queue[0], 0, 'private diagnostic');
            });
        """)
        result = self.check("node:tests/order.test.mjs")
        self.assertFalse(result["passed"], result)
        self.assertNotEqual(result["reason"], "passed")

    def test_ctest_refuses_overcommitted_memory(self):
        self.require("cmake", "ctest")
        # A Visual Studio generator can find MSVC even outside a developer prompt.
        if os.name != "nt" and not any(shutil.which(c) for c in ("c++", "g++", "clang++")):
            self.skipTest("C++ compiler unavailable")
        self.write("CMakeLists.txt", """
            cmake_minimum_required(VERSION 3.16)
            project(memory_budget LANGUAGES CXX)
            enable_testing()
            add_executable(memory_budget budget.cpp)
            add_test(NAME fits_within_budget COMMAND memory_budget)
        """)
        self.write("budget.cpp", """
            bool fits(unsigned used, unsigned request, unsigned limit) {
                return used <= limit && request <= limit - used;
            }

            int main() {
                if (!fits(256, 768, 1024)) return 1;
                if (fits(256, 769, 1024)) return 2;
                if (fits(1025, 1, 1024)) return 3;
                return 0;
            }
        """)
        self.assert_one_pass("ctest")

    def test_go_rejects_stale_owner(self):
        self.require("go")
        self.write("go.mod", "module example.invalid/ledger\n\ngo 1.18\n")
        self.write("owner_test.go", """
            package ledger

            import "testing"

            type owner struct {
                name string
                epoch int
            }

            func TestOnlyCurrentOwnerCanFinish(t *testing.T) {
                current := owner{"worker", 3}
                canFinish := func(sender owner) bool { return sender == current }
                if !canFinish(current) || canFinish(owner{"worker", 2}) || canFinish(owner{"other", 3}) {
                    t.Fatal("wrong owner accepted")
                }
            }
        """)
        with patch.dict(os.environ, GOTOOLCHAIN="local", GOWORK="off", GOPROXY="off",
                        GOSUMDB="off", GOENV="off", GOFLAGS=""):
            self.assert_one_pass("go")

    def test_cargo_rejects_stale_evidence(self):
        self.require("cargo", "rustc")
        self.write("Cargo.toml", """
            [package]
            name = "evidence"
            version = "0.1.0"
            edition = "2021"

            [lib]
            doctest = false
        """)
        self.write("Cargo.lock", """
            version = 3

            [[package]]
            name = "evidence"
            version = "0.1.0"
        """)
        self.write("src/lib.rs", """
            pub fn verified(candidate: &str, tested: &str, passed: bool) -> bool {
                passed && candidate == tested
            }

            #[test]
            fn evidence_belongs_to_the_candidate() {
                assert!(verified("v2", "v2", true));
                assert!(!verified("v2", "v1", true));
                assert!(!verified("v2", "v2", false));
            }
        """)
        with patch.dict(os.environ, CARGO_NET_OFFLINE="true"):
            self.assert_one_pass("cargo")
