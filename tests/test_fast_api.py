# SPDX-License-Identifier: Apache-2.0
"""Exercise the App Server fast path using only in-memory protocol fixtures."""

import json
from pathlib import Path
import unittest
from unittest.mock import patch

from test_codex_api import COUNTS, Server, codex_api, message, notice, usage_notice


DELTAS = {
    "item/agentMessage/delta", "item/plan/delta",
    "item/commandExecution/outputDelta", "item/fileChange/outputDelta",
    "item/reasoning/summaryTextDelta", "item/reasoning/textDelta",
}


class StrictPeer(Server):
    def __init__(self, *, method="initialize", code=-32602, repeat=1, ambiguous=False):
        super().__init__()
        self.reject, self.code, self.repeat, self.ambiguous = method, code, repeat, ambiguous

    def write(self, data):
        request = json.loads(data)
        if request.get("method") == self.reject and self.repeat:
            self.repeat -= 1
            self.sent.append(request)
            reply = {"id": request["id"], "error": {"code": self.code, "message": "private details"}}
            if self.ambiguous:
                reply["result"] = {}
            self.emit(reply)
            return len(data)
        return super().write(data)


class FastApiTests(unittest.TestCase):
    def connect(self, server=None):
        self.server = server or Server()
        self.addCleanup(self.server.emit, b"")
        self.client = codex_api.Client(self.server, timeout=1)
        return self.client

    def test_exact_display_opt_out_keeps_lifecycle_usage_and_approval_frames(self):
        client = self.connect()
        capabilities = self.server.calls("initialize")[0]["capabilities"]
        self.assertEqual(set(capabilities["optOutNotificationMethods"]), DELTAS)
        self.assertEqual(len(capabilities["optOutNotificationMethods"]), len(DELTAS))
        self.assertIs(capabilities["experimentalApi"], False)
        self.assertIs(capabilities["requestAttestation"], False)
        thread = client.open(Path.cwd())
        # An older peer can ignore the opt-out. Valid requests with IDs still
        # require a response even if they reuse a display notification name.
        self.server.before["turn/start"] = [
            {"method": method, "params": {"threadId": thread, "turnId": "u", "delta": "private"}}
            for _ in range(80) for method in sorted(DELTAS)
        ] + [
            {"id": 601, "method": "item/fileChange/requestApproval", "params": {}},
            {"id": 602, "method": "item/agentMessage/delta", "params": {}},
            usage_notice(),
            {"method": "item/completed", "params": {"threadId": thread, "turnId": "u",
                                                     "item": message("answer")}},
            notice(),
        ]
        self.server.thread["turns"] = [notice()["params"]["turn"]]
        with patch.object(client, "_receive", wraps=client._receive) as receive:
            turn = client.start(thread, "review", collect_usage=True)
            self.assertEqual(receive.call_count, 6)
        self.assertEqual(client.wait(thread, turn, 2), {"status": "completed", "text": "answer"})
        self.assertEqual(client.usage(thread, turn), COUNTS)
        self.assertEqual(len(self.server.calls("thread/read")), 1)
        replies = {item["id"]: item for item in self.server.sent if "method" not in item}
        self.assertEqual(replies[601]["result"], {"decision": "decline"})
        self.assertEqual(replies[602]["error"]["code"], -32601)

    def test_malformed_delta_is_not_skipped_before_json_validation(self):
        self.connect()
        self.server.before["account/read"] = [
            b'{"method":"item/plan/delta","params":{"delta":"private","delta":"bad"}}\n']
        with self.assertRaises(RuntimeError):
            self.client.require_chatgpt()

    def test_only_one_legacy_handshake_after_explicit_invalid_params(self):
        self.connect(StrictPeer())
        first, second = self.server.calls("initialize")
        self.assertEqual(second, {"clientInfo": first["clientInfo"], "capabilities": None})
        self.assertEqual([msg["method"] for msg in self.server.sent], ["initialize", "initialize", "initialized"])
        self.assertEqual([msg.get("id") for msg in self.server.sent], [1, 2, None])
        for options, attempts in (({"code": -1}, 1), ({"code": -32601}, 1), ({"code": -32602.0}, 1),
                                  ({"ambiguous": True}, 1), ({"repeat": 3}, 2)):
            with self.subTest(options=options):
                server = StrictPeer(**options)
                with self.assertRaises(RuntimeError) as err:
                    self.connect(server)
                self.assertNotIn("private", str(err.exception))
                self.assertEqual(len(server.calls("initialize")), attempts)
                self.assertFalse(server.calls("initialized"))

    def test_no_retry_of_turn_or_implicit_effort(self):
        client = self.connect(StrictPeer(method="turn/start"))
        thread = client.open(Path.cwd())
        with self.assertRaises(RuntimeError):
            client.start(thread, "review")
        request, = self.server.calls("turn/start")
        self.assertNotIn("effort", request)
        self.assertEqual(len(self.server.calls("initialize")), 1)

    def test_selects_effort_only_on_the_visible_requested_model(self):
        client = self.connect()
        entry = {"hidden": False, "model": "chosen", "isDefault": True}
        other = {"hidden": False, "model": "other", "isDefault": False,
                 "supportedReasoningEfforts": [{"reasoningEffort": "high", "description": "more"}]}
        self.server.replies["model/list"] = {"data": [entry, other]}
        self.assertEqual(client.catalog_model(), "chosen")
        self.assertEqual(client.catalog_model("other", effort="high"), "other")
        other["hidden"] = True
        with self.assertRaises(RuntimeError):
            client.catalog_model("other", effort="high")
        for value in (None, {}, [], ["high"], [{"reasoningEffort": "low"}],
                      [{"reasoningEffort": "high"}, {}]):
            entry["supportedReasoningEfforts"] = value
            with self.subTest(value=value), self.assertRaises(RuntimeError):
                client.catalog_model(effort="high")
        self.assertFalse(self.server.calls("thread/start") or self.server.calls("turn/start"))
        for effort in ("low", "medium", "high"):
            entry["supportedReasoningEfforts"] = [{"reasoningEffort": effort, "description": "allowed"}]
            model = client.catalog_model(effort=effort)
            self.server.settings["model"] = model
            self.server.thread["id"] = "thread-" + effort
            thread = client.open(Path.cwd(), model=model)
            client.start(thread, "review", effort=effort)
            self.assertEqual(self.server.calls("turn/start")[-1]["effort"], effort)
            self.assertNotIn("effort", self.server.calls("thread/start")[-1])
            self.assertNotIn("effort", self.server.calls("model/list")[-1])

    def test_bad_effort_never_consumes_or_starts_a_turn(self):
        client = self.connect()
        thread = client.open(Path.cwd())
        for effort in ("", "LOW", "high ", "xhigh", "minimal", False, 1, [], {}):
            with self.subTest(effort=effort):
                with self.assertRaises(ValueError):
                    client.catalog_model(effort=effort)
                with self.assertRaises(ValueError):
                    client.start(thread, "review", effort=effort, collect_usage=True)
        self.assertFalse(self.server.calls("model/list") or self.server.calls("turn/start"))
        client.start(thread, "review", collect_usage=True)
        self.assertNotIn("effort", self.server.calls("turn/start")[0])

    def simulate(self, *, interrupt=False, unknown=False, timeout=90, finish_at=40):
        client = self.connect()
        thread = client.open(Path.cwd())
        turn = client.start(thread, "review")
        current, polls = [0.0], []
        original_receive = client._receive

        def receive(end, poll=None):
            if poll is None:
                return original_receive(end)
            self.assertGreater(poll, 0)
            current[0] += poll
            self.assertLess(current[0], timeout + 5)
            return None

        def read(*args, **kwargs):
            polls.append(current[0])
            if interrupt and current[0] >= 16:
                state = notice("interrupted")["params"]["turn"]
            elif current[0] >= finish_at:
                state = notice(items=[message("done")])["params"]["turn"]
            elif unknown:
                return {"turns": []}
            else:
                state = {"id": turn, "status": "inProgress"}
            return {"turns": [state]}

        def control():
            if current[0] >= 15:
                return "interrupt"

        with (patch.object(codex_api.time, "monotonic", side_effect=lambda: current[0]),
              patch.object(client, "_receive", side_effect=receive), patch.object(client, "read", side_effect=read)):
            outcome = client.wait(thread, turn, timeout, control=control if interrupt else None)
        return polls, outcome

    def test_active_history_backs_off_but_recovers_missing_terminal_notification(self):
        polls, outcome = self.simulate()
        self.assertEqual(polls, [2, 6, 14, 22, 30, 38, 46])
        self.assertEqual(outcome, {"status": "completed", "text": "done"})
        self.assertFalse(self.server.calls("turn/interrupt"))

    def test_unknown_turn_and_deadline_keep_short_polling_opportunities(self):
        polls, outcome = self.simulate(unknown=True, finish_at=7)
        self.assertEqual(polls, [2, 4, 6, 8])
        self.assertEqual(outcome["text"], "done")
        polls, outcome = self.simulate(timeout=11, finish_at=8)
        self.assertEqual(polls[-1], 8)
        self.assertEqual(outcome["text"], "done")

    def test_interrupt_shortens_an_active_backoff_without_replaying_control(self):
        polls, outcome = self.simulate(interrupt=True)
        self.assertGreaterEqual(polls[-1], 16)
        self.assertLess(polls[-1], 18)
        self.assertEqual(outcome, {"status": "interrupted", "text": ""})
        self.assertEqual(len(self.server.calls("turn/interrupt")), 1)

    def test_completion_during_history_rpc_never_sleeps_or_masks_a_conflict(self):
        for state in ("inProgress", "interrupted"):
            client = self.connect()
            thread = client.open(Path.cwd())
            turn = client.start(thread, "review")
            self.server.before["thread/read"] = [notice(items=[message("confirmed")])]
            self.server.thread["turns"] = [{"id": turn, "status": state}]
            original = client._receive
            now = [0]

            def receive(end, poll=None):
                if poll is None:
                    return original(end)
                self.assertEqual(now[0], 0, "slept despite a terminal notification")
                now[0] += poll

            with (self.subTest(state=state), patch.object(client, "_receive", side_effect=receive),
                  patch.object(codex_api.time, "monotonic", side_effect=lambda: now[0])):
                if state == "inProgress":
                    self.assertEqual(client.wait(thread, turn, 30), {"status": "completed", "text": "confirmed"})
                    self.assertEqual(len(self.server.calls("thread/read")), 2)
                else:
                    with self.assertRaisesRegex(RuntimeError, "disagrees with history"):
                        client.wait(thread, turn, 30)
