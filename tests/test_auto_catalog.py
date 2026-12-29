# SPDX-License-Identifier: Apache-2.0
"""Check automatic effort negotiation against a scripted, account-free peer."""

from pathlib import Path
import unittest
from unittest.mock import patch

from test_codex_api import Server, codex_api


def entry(model, *levels, hidden=False, default=False):
    return dict(model=model, isDefault=default, hidden=hidden,
                supportedReasoningEfforts=[{"reasoningEffort": level} for level in levels])


class AutoCatalogTests(unittest.TestCase):
    def setUp(self):
        self.peer = Server()
        self.addCleanup(self.peer.emit, b"")
        self.client = codex_api.Client(self.peer, timeout=2)

    def test_selects_only_from_the_chosen_visible_model_in_one_lookup(self):
        self.peer.replies["model/list"] = {"data": [
            entry("secret", "low", default=True, hidden=True),
            entry("base", "high", "medium", default=True),
            entry("other", "xhigh", "low", "high")]}
        self.assertEqual(self.client.catalog_effort(preferred="low"), ("base", "medium"))
        self.assertEqual(self.peer.calls("model/list"), [{"includeHidden": False, "limit": 100, "cursor": None}])
        self.assertEqual(self.client.catalog_effort("other", preferred="medium"), ("other", "high"))
        self.assertEqual(self.client.catalog_effort("other", preferred="low"), ("other", "low"))
        with self.assertRaises(RuntimeError):
            self.client.catalog_effort("secret", preferred="low")
        with self.assertRaises(RuntimeError):
            self.client.catalog_effort("missing", preferred="medium")
        self.assertFalse(self.peer.calls("thread/start") or self.peer.calls("turn/start"))

    def test_nearest_level_does_not_depend_on_catalog_order(self):
        for preference, levels, expected in (
                ("low", ["high", "medium"], "medium"),
                ("low", ["high"], "high"),
                ("medium", ["low", "high"], "high"),
                ("medium", ["high", "medium", "low"], "medium"),
                ("medium", ["low"], "low"),
                ("high", ["low", "medium"], "medium"),
                ("high", ["low"], "low"),
                ("high", ["medium", "high", "max"], "high")):
            with self.subTest(preference=preference, levels=levels):
                self.peer.replies["model/list"] = {"data": [entry("choice", *levels)]}
                self.assertEqual(self.client.catalog_effort("choice", preferred=preference), ("choice", expected))

    def test_unknown_or_malformed_support_omits_override_but_explicit_level_fails(self):
        selected = entry("base", default=True)
        self.peer.replies["model/list"] = {"data": [selected, entry("other", "low")]}
        del selected["supportedReasoningEfforts"]
        self.assertEqual(self.client.catalog_effort(preferred="low"), ("base", None))
        for options in (None, {}, [], ["low"], [{"reasoningEffort": "xhigh"}],
                        [{"reasoningEffort": "low"}, {}], [{"reasoningEffort": ["low"]}]):
            with self.subTest(options=options):
                selected["supportedReasoningEfforts"] = options
                self.assertEqual(self.client.catalog_effort(preferred="low"), ("base", None))
                with self.assertRaises(RuntimeError):
                    self.client.catalog_model(effort="low")
        self.peer.settings["model"] = "base"
        model, level = self.client.catalog_effort(preferred="high")
        thread = self.client.open(Path.cwd(), model=model)
        self.client.start(thread, "review", effort=level)
        self.assertNotIn("effort", self.peer.calls("turn/start")[0])

    def test_invalid_preference_fails_before_network_or_turn(self):
        for value in (None, "auto", "xhigh", "HIGH", "", [], False):
            with self.subTest(value=value), self.assertRaises(ValueError):
                self.client.catalog_effort(preferred=value)
        with self.assertRaises(ValueError):
            self.client.catalog_model(effort="auto")
        thread = self.client.open(Path.cwd())
        with self.assertRaises(ValueError):
            self.client.start(thread, "review", effort="auto")
        self.assertFalse(self.peer.calls("model/list") or self.peer.calls("turn/start"))

    def test_one_bounded_pass_through_paginated_catalog(self):
        pages = [{"data": [entry("other", "low")], "nextCursor": "next"},
                 {"data": [entry("chosen", "medium")], "nextCursor": "unused"}]
        with patch.object(self.client, "_rpc", side_effect=pages) as rpc:
            self.assertEqual(self.client.catalog_effort("chosen", preferred="low"), ("chosen", "medium"))
            self.assertEqual([call.args[1]["cursor"] for call in rpc.call_args_list], [None, "next"])
        with patch.object(self.client, "_rpc", return_value={"data": [], "nextCursor": "loop"}) as rpc:
            with self.assertRaises(RuntimeError):
                self.client.catalog_effort(preferred="medium")
            self.assertEqual(rpc.call_count, 10)

    def test_invalid_model_id_and_rpc_errors_do_not_become_default_effort(self):
        self.peer.replies["model/list"] = {"data": [entry("bad model", "high", default=True)]}
        with self.assertRaises(ValueError):
            self.client.catalog_effort(preferred="high")
        self.peer.fail.add("model/list")
        with self.assertRaisesRegex(RuntimeError, "rejected"):
            self.client.catalog_effort(preferred="high")
        self.assertFalse(self.peer.calls("thread/start") or self.peer.calls("turn/start"))
