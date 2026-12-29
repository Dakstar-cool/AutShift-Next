# SPDX-License-Identifier: Apache-2.0
"""Use paired binary test streams only. No account, CLI or model is needed."""

import json
from pathlib import Path
import queue
import sys
import tempfile
import threading
import time
from types import SimpleNamespace
import unittest
from unittest.mock import MagicMock, patch


sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "skills/autshift/scripts"))
try:
    import codex_api
finally:
    sys.path.pop(0)


def notice(status="completed", *, thread="t", turn="u", items=None, error=None):
    return {"method": "turn/completed",
            "params": {"threadId": thread, "turn": {"id": turn, "status": status,
                                                     "items": items or [], "error": error}}}


def message(text, phase="final_answer"):
    return {"type": "agentMessage", "text": text, "phase": phase}


COUNTS = dict(totalTokens=200, inputTokens=100, cachedInputTokens=25, cacheWriteInputTokens=5,
              outputTokens=50, reasoningOutputTokens=9)


def usage_notice(total=COUNTS, *, thread="t", turn="u"):
    return {"method": "thread/tokenUsage/updated", "params": {
        "threadId": thread, "turnId": turn,
        "tokenUsage": {"total": total, "last": {"totalTokens": 23}, "modelContextWindow": 4096},
    }}


def workspace(roots):
    return {"type": "workspaceWrite", "writableRoots": roots, "networkAccess": False,
            "excludeTmpdirEnvVar": True, "excludeSlashTmp": True}


class Server:
    """Script the server half of a newline-delimited connection."""

    def __init__(self):
        self.stdin = self.stdout = self
        self.incoming = queue.Queue()
        self.sent = []
        self.before = {}
        self.fail = set()
        self.ignore = set()
        self.thread = {"id": "t", "cwd": str(Path.cwd()), "modelProvider": "openai",
                       "status": {"type": "idle"}, "turns": []}
        self.settings = {"thread": self.thread, "cwd": self.thread["cwd"], "modelProvider": "openai",
                         "approvalPolicy": "never", "sandbox": {"type": "readOnly", "networkAccess": False}}
        self.replies = {
            "initialize": {"userAgent": "test"},
            "account/read": {"account": {"type": "chatgpt", "email": "private"}},
            "thread/start": self.settings, "thread/resume": self.settings,
            "thread/read": {"thread": self.thread},
            "turn/start": {"turn": {"id": "u", "status": "inProgress"}},
            "turn/steer": {"turnId": "u"}, "turn/interrupt": {},
        }

    def emit(self, packet):
        data = packet if isinstance(packet, bytes) else json.dumps(packet).encode() + b"\n"
        self.incoming.put(data)

    def readline(self, limit):
        return self.incoming.get()[:limit]

    def write(self, data):
        request = json.loads(data)
        self.sent.append(request)
        method = request.get("method")
        if method in self.replies and method not in self.ignore:
            for packet in self.before.get(method, []):
                self.emit(packet)
            if method in self.fail:
                self.emit({"id": request["id"], "error": {"code": -1, "message": "private"}})
            else:
                self.emit({"id": request["id"], "result": self.replies[method]})
        return len(data)

    def flush(self):
        pass

    def calls(self, method):
        return [r.get("params") for r in self.sent if r.get("method") == method]


class ClientTests(unittest.TestCase):
    def setUp(self):
        self.server = Server()
        self.addCleanup(self.server.emit, b"")
        self.client = codex_api.Client(self.server, timeout=1)

    def start(self):
        self.assertEqual(self.client.open(str(Path.cwd())), "t")
        self.assertEqual(self.client.start("t", "Пример"), "u")

    def test_subscriber_handshake_and_read_only_turn(self):
        self.assertIsNone(self.client.require_chatgpt())
        self.start()
        self.assertEqual([msg["method"] for msg in self.server.sent],
                         ["initialize", "initialized", "account/read", "thread/start", "turn/start"])
        self.assertEqual(self.server.calls("account/read"), [{"refreshToken": False}])
        opened, started = self.server.calls("thread/start")[0], self.server.calls("turn/start")[0]
        self.assertEqual(opened["sandbox"], "read-only")
        self.assertFalse(opened["config"]["features"]["apps"])
        self.assertEqual(opened["config"]["web_search"], "disabled")
        self.assertEqual(started["sandboxPolicy"], {"type": "readOnly", "networkAccess": False})
        self.assertEqual(started["input"][0]["text"], "Пример")
        for request in (opened, started):
            self.assertEqual(request["approvalPolicy"], "never")

    def test_no_fallback_to_keys_or_alternate_providers(self):
        for account in (None, {"type": "apiKey"}, {"type": "amazonBedrock"}):
            self.server.replies["account/read"]["account"] = account
            with self.assertRaises(RuntimeError):
                self.client.open(Path.cwd())
        self.assertFalse(self.server.calls("thread/start"))
        with self.assertRaises(ValueError):
            self.client.start("t", "do nothing")

    def test_workspace_write_is_explicit_and_scoped_to_one_thread_and_directory(self):
        root = str(Path.cwd().resolve())
        self.server.settings.update(model="normal", sandbox=workspace([]))
        writer = self.client.open(root, model="normal", writable=True)
        opened = self.server.calls("thread/start")[0]
        self.assertEqual(opened["sandbox"], "workspace-write")
        self.assertEqual(opened["config"]["sandbox_workspace_write"], {
            "writable_roots": [], "network_access": False,
            "exclude_tmpdir_env_var": True, "exclude_slash_tmp": True,
        })
        self.assertEqual(opened["model"], "normal")
        self.server.thread["id"] = "reader"
        self.server.settings["sandbox"] = {"type": "readOnly", "networkAccess": False}
        reader = self.client.open(root)
        self.client.start(writer, "worker")
        self.client.start(reader, "review")
        first, second = self.server.calls("turn/start")
        self.assertEqual(first["sandboxPolicy"], workspace([root]))
        self.assertEqual(first["cwd"], root)
        self.assertEqual(second["sandboxPolicy"], self.server.settings["sandbox"])
        for request in (opened, first, second):
            self.assertEqual(request["approvalPolicy"], "never")
            self.assertEqual(request["approvalsReviewer"], "user")
        self.assertFalse(any(str(r.get("method")).startswith("config/") for r in self.server.sent))

    def test_explicit_cwd_is_allowed_and_resuming_read_only_drops_write_access(self):
        self.server.settings["sandbox"] = workspace([str(Path.cwd())])
        thread = self.client.open(Path.cwd(), writable=True)
        self.server.settings["sandbox"] = {"type": "readOnly", "networkAccess": False}
        self.client.open(Path.cwd(), thread)
        self.client.start(thread, "review")
        self.assertEqual(self.server.calls("turn/start")[0]["sandboxPolicy"], self.server.settings["sandbox"])

    def test_no_write_resume_or_implicit_truthy_opt_in(self):
        with self.assertRaises(ValueError):
            self.client.open(Path.cwd(), "t", writable=True)
        for bad in (1, "false", "true", None):
            with self.assertRaises(ValueError):
                self.client.open(Path.cwd(), writable=bad)
        self.assertFalse(self.server.calls("thread/start"))
        self.assertFalse(self.server.calls("thread/resume"))

    def test_writer_refuses_directory_replaced_after_open(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp) / "checkout"
            root.mkdir()
            self.server.settings.update(cwd=str(root), sandbox=workspace([]))
            self.server.thread["cwd"] = str(root)
            thread = self.client.open(root, writable=True)
            root.rename(root.with_name("old"))
            root.mkdir()
            with self.assertRaises(RuntimeError):
                self.client.start(thread, "do nothing")
            self.assertFalse(self.server.calls("turn/start"))

    def test_writer_refuses_incomplete_or_excessive_permissions(self):
        cwd = Path.cwd()
        for field in workspace([]):
            policy = workspace([])
            del policy[field]
            self.server.settings["sandbox"] = policy
            with self.subTest(missing=field), self.assertRaises(RuntimeError):
                self.client.open(cwd, writable=True)
        for patch in (
            {"type": "externalSandbox"}, {"type": "dangerFullAccess"}, {"type": "readOnly"},
            {"networkAccess": True}, {"networkAccess": 0}, {"excludeTmpdirEnvVar": False},
            {"excludeSlashTmp": False}, {"excludeSlashTmp": 1}, {"writableRoots": None},
            {"writableRoots": [str(cwd.parent)]}, {"writableRoots": ["."]},
            {"writableRoots": [str(cwd), str(cwd.parent)]}, {"extraAccess": True},
        ):
            self.server.settings["sandbox"] = workspace([]) | patch
            with self.subTest(patch=patch), self.assertRaises(RuntimeError):
                self.client.open(cwd, writable=True)
        with self.assertRaises(ValueError):
            self.client.start("t", "unverified")
        self.assertFalse(self.server.calls("turn/start"))

    def test_writer_refuses_prior_history_fork_and_reused_thread_id(self):
        self.server.settings["sandbox"] = workspace([])
        for name, value in (("turns", [{"id": "old"}]), ("forkedFromId", "old"), ("parentThreadId", "old")):
            self.server.thread[name] = value
            with self.subTest(name=name), self.assertRaises(RuntimeError):
                self.client.open(Path.cwd(), writable=True)
            self.server.thread[name] = [] if name == "turns" else None
        self.client.open(Path.cwd(), writable=True)
        with self.assertRaises(RuntimeError):
            self.client.open(Path.cwd(), writable=True)

    def test_select_only_visible_models_and_confirm_effective_model(self):
        self.server.replies["model/list"] = {"data": [
            {"model": "hidden", "hidden": True, "isDefault": True},
            {"model": "normal", "hidden": False, "isDefault": True},
            {"model": "other", "hidden": False, "isDefault": False}]}
        self.assertEqual(self.client.catalog_model(), "normal")
        self.assertEqual(self.client.catalog_model("other"), "other")
        with self.assertRaises(RuntimeError):
            self.client.catalog_model("hidden")
        self.server.settings["model"] = "normal"
        with self.assertRaises(RuntimeError):
            self.client.open(Path.cwd(), model="other")
        self.client.open(Path.cwd(), model="normal")
        self.assertEqual(self.server.calls("thread/start")[-1]["model"], "normal")

    def test_mcp_names_only_and_no_config_changes(self):
        self.server.replies["config/read"] = {"config": {"mcp_servers": {
            "a": {"enabled": False}, "b": {"enabled": True}, "c": {"env": "private"}}}}
        self.assertEqual(self.client.enabled_servers(Path.cwd()), ["b", "c"])
        self.assertNotIn("private", repr(self.server.sent))

    def test_late_steer_is_unconfirmed_but_completed_work_survives(self):
        self.start()
        self.server.fail.add("turn/steer")
        self.server.thread["turns"] = [notice(items=[message("done")])["params"]["turn"]]
        receipts = []
        result = self.client.wait("t", "u", 1, lambda: {"steer": "late"}, receipts.append)
        self.assertEqual(result, {"status": "completed", "text": "done"})
        self.assertFalse(receipts)

    def test_failure_retains_only_public_error_category(self):
        self.start()
        self.server.emit(notice("failed", error={"codexErrorInfo": "unauthorized",
                                                  "message": "private"}))
        self.assertEqual(self.client.wait("t", "u", 1),
                         {"status": "failed", "error": "unauthorized", "text": ""})

    def test_refuse_effective_policy_directory_provider_and_identity_mismatch(self):
        for obj, key, wrong in [
            (self.server.settings, "modelProvider", "other"), (self.server.thread, "modelProvider", "other"),
            (self.server.settings, "approvalPolicy", "on-request"),
            (self.server.settings, "sandbox", {"type": "workspaceWrite", "networkAccess": False}),
            (self.server.settings, "sandbox", {"type": "readOnly", "networkAccess": True}),
            (self.server.settings, "cwd", str(Path.cwd().parent)),
            (self.server.thread, "cwd", "relative"), (self.server.thread, "id", "other"),
        ]:
            with self.subTest(key=key, wrong=wrong):
                old = obj[key]
                obj[key] = wrong
                with self.assertRaises(RuntimeError):
                    self.client.open(Path.cwd(), "t")
                obj[key] = old
        self.assertEqual(self.client.open(Path.cwd(), "t"), "t")
        self.assertNotIn("cwd", self.server.calls("thread/resume")[-1])
        self.assertEqual(self.client.read("t"), self.server.thread)

    def test_interleaved_terminal_before_reply_and_matching_history_only(self):
        self.server.before["turn/start"] = [notice("failed", thread="other"), notice("failed", turn="old"),
                                             notice()]
        self.server.thread["turns"] = [
            notice(items=[message("answer"), message("comment", "commentary")])["params"]["turn"],
            notice(turn="other", items=[message("wrong")])["params"]["turn"],
        ]
        self.start()
        self.assertEqual(self.client.wait("t", "u", 1, None), {"status": "completed", "text": "answer"})
        self.assertTrue(self.server.calls("thread/read")[0]["includeTurns"])

    def test_usage_is_optional_and_absent_by_default(self):
        self.start()
        self.server.emit(usage_notice())
        self.server.emit(notice())
        self.assertEqual(self.client.wait("t", "u", 1), {"status": "completed", "text": ""})
        self.assertIsNone(self.client.usage("t", "u"))
        with self.assertRaises(ValueError):
            self.client.start("t", "again", collect_usage=True)
        self.assertEqual(len(self.server.calls("turn/start")), 1)

    def test_early_usage_bound_to_confirmed_ids_and_only_numeric_totals(self):
        self.server.settings["sandbox"] = workspace([])
        self.server.before["turn/start"] = [
            usage_notice(dict(COUNTS, account="private", text="private")),
            usage_notice(turn=["private"]), usage_notice(turn="other"), usage_notice(thread="other")]
        thread = self.client.open(Path.cwd(), writable=True)
        turn = self.client.start(thread, "private", collect_usage=True)
        self.assertNotIn("collect_usage", self.server.calls("turn/start")[0])
        self.assertIsNone(self.client.usage("other", turn))
        self.assertIsNone(self.client.usage(thread, "other"))
        self.assertEqual(self.client.usage(thread, turn), COUNTS)
        self.client.usage(thread, turn).clear()
        self.assertEqual(self.client.usage(thread, turn), COUNTS)
        self.server.emit(usage_notice(dict(COUNTS, totalTokens=333)))
        self.server.emit(usage_notice(dict(COUNTS, totalTokens=333)))
        self.server.emit(notice())
        self.server.before["thread/read"] = [usage_notice(turn="other"), usage_notice(thread="other")]
        self.assertEqual(self.client.wait(thread, turn, 1), {"status": "completed", "text": ""})
        self.assertEqual(self.client.usage(thread, turn), dict(COUNTS, totalTokens=333))
        self.assertNotIn("private", repr(self.client._usage))

    def test_account_updates_requests_and_unrelated_token_events_are_ignored(self):
        thread = self.client.open(Path.cwd())
        self.server.before["turn/start"] = [usage_notice(turn="other"), usage_notice(thread="other")]
        self.client.start(thread, "review", collect_usage=True)
        self.server.emit(usage_notice(thread="other"))
        self.server.emit(usage_notice(turn="other"))
        self.server.emit(dict(usage_notice(), method="account/rateLimits/updated"))
        self.server.emit(dict(usage_notice(), id="request"))
        self.server.emit(notice())
        self.client.wait("t", "u", 1)
        self.assertIsNone(self.client.usage("t", "u"))
        self.assertTrue(any(r.get("id") == "request" and "error" in r for r in self.server.sent))

    def test_late_usage_replaces_snapshot_during_history_read_and_new_start_clears_it(self):
        thread = self.client.open(Path.cwd())
        self.client.start(thread, "review", collect_usage=True)
        self.server.emit(notice())
        self.client.wait("t", "u", 1)
        self.assertIsNone(self.client.usage("t", "u"))
        legacy = COUNTS.copy()
        del legacy["cacheWriteInputTokens"]
        self.server.emit(usage_notice(legacy))
        self.client.read("t")
        self.assertEqual(self.client.usage("t", "u"), dict(COUNTS, cacheWriteInputTokens=0))
        self.server.replies["turn/start"]["turn"]["id"] = "next"
        self.client.start(thread, "another turn")
        self.assertIsNone(self.client.usage("t", "u"))
        self.assertIsNone(self.client.usage("t", "next"))

    def test_usage_rejects_bad_counters_without_affecting_turn(self):
        self.client.open(Path.cwd())
        self.client.start("t", "review", collect_usage=True)
        for invalid in [None, [], {}, {"totalTokens": 0}, *(
                dict(COUNTS, inputTokens=value) for value in (True, -1, 0.1, "private", None, 2**63))]:
            with self.subTest(invalid=invalid):
                self.server.emit(usage_notice())
                self.server.emit(usage_notice(invalid))
                self.client.read("t")
                self.assertIsNone(self.client.usage("t", "u"))
        self.server.emit(notice("failed"))
        self.assertEqual(self.client.wait("t", "u", 1)["status"], "failed")

    def test_collection_requires_a_fresh_nonforked_thread_and_explicit_bool(self):
        self.client.open(Path.cwd())
        for option in (1, 0, "yes", None):
            with self.assertRaises(ValueError):
                self.client.start("t", "private", collect_usage=option)
        for key, info in (("t", {}), ("resume", {}), ("fork", {"forkedFromId": "parent"}),
                          ("child", {"parentThreadId": "parent"}), ("used", {"turns": [{"id": "old"}]})):
            self.server.settings["thread"] = dict(self.server.thread, id=key, **info)
            self.client.open(Path.cwd(), key if key == "resume" else None)
            with self.subTest(thread=key), self.assertRaises(ValueError):
                self.client.start(key, "private", collect_usage=True)
        self.assertFalse(self.server.calls("turn/start"))

    def test_usage_is_unavailable_for_ambiguous_starts_or_multiturn_history(self):
        self.client.open(Path.cwd())
        self.server.before["turn/start"] = [usage_notice()]
        self.server.fail.add("turn/start")
        with self.assertRaises(RuntimeError):
            self.client.start("t", "private", collect_usage=True)
        self.assertIsNone(self.client.usage("t", "u"))
        with self.assertRaises(ValueError):
            self.client.start("t", "retry", collect_usage=True)
        self.server.fail.clear()
        self.server.thread["id"] = "fresh"
        self.client.open(Path.cwd())
        self.server.before["turn/start"] = [usage_notice(thread="fresh")]
        self.client.start("fresh", "review", collect_usage=True)
        self.assertEqual(self.client.usage("fresh", "u"), COUNTS)
        self.server.thread["turns"] = [{"id": "old"}, {"id": "u"}]
        self.client.read("fresh")
        self.assertIsNone(self.client.usage("fresh", "u"))

    def test_terminal_failure_and_unavailable_history(self):
        self.start()
        self.server.fail.add("thread/read")
        for uid, text in (("u", "last answer"), ("wrong", "ignore")):
            self.server.emit({"method": "item/completed", "params": {
                "threadId": "t", "turnId": uid, "item": message(text, None)}})
        self.server.emit(notice("failed", error={"message": "private"}))
        self.assertEqual(self.client.wait("t", "u", 1), {"status": "failed", "text": "last answer"})

    def test_inconsistent_outcomes_are_not_accepted(self):
        self.start()
        self.server.emit(notice(error={"message": "private"}))
        with self.assertRaises(RuntimeError) as error:
            self.client.wait("t", "u", 1)
        self.assertNotIn("private", str(error.exception))

    def test_history_conflict_and_foreign_thread(self):
        self.start()
        self.server.thread["turns"] = [notice("interrupted")["params"]["turn"]]
        self.server.emit(notice())
        with self.assertRaises(RuntimeError):
            self.client.wait("t", "u", 1)
        self.server.thread["id"] = "foreign"
        with self.assertRaises(RuntimeError):
            self.client.read("t")

    def test_requests_are_declined_even_when_their_id_matches_client_rpc(self):
        methods = ["item/commandExecution/requestApproval", "item/fileChange/requestApproval",
                   "item/permissions/requestApproval", "mcpServer/elicitation/request",
                   "item/tool/call", "account/chatgptAuthTokens/refresh", "unknown"]
        self.server.before["account/read"] = [
            {"id": i, "method": method, "params": {"detail": "private"}} for i, method in enumerate(methods)]
        self.client.require_chatgpt()
        replies = [p for p in self.server.sent if "method" not in p]
        self.assertEqual([r["id"] for r in replies], list(range(len(methods))))
        self.assertEqual([r["result"]["decision"] for r in replies[:2]], ["decline", "decline"])
        self.assertEqual(replies[2]["result"]["permissions"], {})
        self.assertEqual(replies[3]["result"]["action"], "decline")
        self.assertFalse(replies[4]["result"]["success"])
        self.assertTrue(all("error" in r for r in replies[5:]))
        self.assertNotIn("private", repr(replies))

    def test_steer_then_interrupt_waits_for_terminal_result(self):
        self.start()
        self.server.before["turn/interrupt"] = [notice("interrupted")]
        actions = iter([{"steer": "new context"}, "interrupt"])
        receipts = []
        self.assertEqual(self.client.wait("t", "u", 2, lambda: next(actions), receipts.append),
                         {"status": "interrupted", "text": ""})
        self.assertEqual(receipts, ["steer", "interrupt"])
        steer = self.server.calls("turn/steer")[0]
        self.assertEqual((steer["threadId"], steer["expectedTurnId"]), ("t", "u"))
        self.assertEqual(self.server.calls("turn/interrupt"), [{"threadId": "t", "turnId": "u"}])

    def test_timeout_interrupts_once_and_observes_actual_outcome(self):
        self.start()
        self.server.before["turn/interrupt"] = [notice(items=[message("just finished")])]
        receipts = []
        result = self.client.wait("t", "u", 0.02, acknowledged=receipts.append)
        self.assertEqual(result, {"status": "completed", "text": "just finished", "timed_out": True})
        self.assertEqual(receipts, [])
        self.assertEqual(len(self.server.calls("turn/interrupt")), 1)

    def test_timeout_interrupt_rejected_after_completion_preserves_timeout(self):
        self.start()
        self.server.fail.add("turn/interrupt")
        self.server.thread["turns"] = [notice(items=[message("late")])["params"]["turn"]]
        self.assertEqual(self.client.wait("t", "u", 0.02),
                         {"status": "completed", "text": "late", "timed_out": True})
        self.assertEqual(len(self.server.calls("turn/interrupt")), 1)

    def test_timeout_interruption_keeps_the_normal_terminal_shape(self):
        self.start()
        self.server.before["turn/interrupt"] = [notice("interrupted")]
        self.assertEqual(self.client.wait("t", "u", 0.02), {"status": "interrupted", "text": ""})

    def test_on_time_completion_with_slow_confirmation_is_not_late(self):
        self.start()
        self.server.emit(notice())
        offset = 0
        read = self.client.read

        def slow(*args, **kwargs):
            nonlocal offset
            offset += 3
            return read(*args, **kwargs)

        clock = SimpleNamespace(monotonic=lambda: time.monotonic() + offset)
        with patch.object(codex_api, "time", clock), patch.object(self.client, "read", slow):
            self.assertEqual(self.client.wait("t", "u", 1), {"status": "completed", "text": ""})

    def test_control_requires_matching_successful_acknowledgement(self):
        self.start()
        self.server.replies["turn/steer"] = {"turnId": "foreign"}
        self.server.fail.add("turn/interrupt")
        receipts = []
        for action in ({"steer": "hello"}, "interrupt"):
            with self.assertRaises(RuntimeError):
                self.client.wait("t", "u", 1, lambda: action, receipts.append)
        self.assertEqual(receipts, [])

    def test_missing_notification_can_be_reconciled_from_history(self):
        self.start()
        self.server.thread["turns"] = [notice(items=[message("from history")])["params"]["turn"]]
        clock = SimpleNamespace(monotonic=lambda: time.monotonic() + offset)
        offset = 0

        def advance():
            nonlocal offset
            offset += 3

        with patch.object(codex_api, "time", clock):
            outcome = self.client.wait("t", "u", 10, advance)
        self.assertEqual(outcome, {"status": "completed", "text": "from history"})
        self.assertFalse(self.server.calls("turn/interrupt"))

    def test_interrupt_without_confirmation_does_not_invent_an_outcome(self):
        self.start()
        self.server.ignore.add("turn/interrupt")
        self.client.timeout = 0.1
        with self.assertRaises(RuntimeError):
            self.client.wait("t", "u", 0.02)
        self.assertEqual(len(self.server.calls("turn/interrupt")), 1)

    def test_abandoned_full_inbox_cannot_keep_reader_alive(self):
        server = Server()
        inbox, overflow = queue.Queue(maxsize=1), threading.Event()
        server.emit(notice())
        server.emit(b"")
        reader = threading.Thread(target=codex_api._reader, args=(server, inbox, overflow), daemon=True)
        reader.start()
        reader.join(timeout=3)
        self.assertFalse(reader.is_alive())
        self.assertTrue(overflow.is_set())

    def test_redacted_rpc_error_and_bounded_timeout(self):
        self.server.fail.add("account/read")
        with self.assertRaises(RuntimeError) as err:
            self.client.require_chatgpt()
        self.assertNotIn("private", str(err.exception))
        stalled = Server()
        stalled.ignore.add("initialize")
        self.addCleanup(stalled.emit, b"")
        start = time.monotonic()
        with self.assertRaises(RuntimeError):
            codex_api.Client(stalled, timeout=0.05)
        self.assertLess(time.monotonic() - start, 1)

    def test_broken_frame_stops_client(self):
        self.server.before["thread/read"] = [b'{"id":2,"id":2,"result":{}}\n']
        with self.assertRaises(RuntimeError):
            self.client.read("t")


class RepairTimeoutTests(unittest.TestCase):
    def test_only_a_late_repairable_turn_revokes_authorization_before_checks(self):
        scripts = Path(__file__).resolve().parents[1] / "skills/autshift/scripts"
        with patch.object(sys, "path", [str(scripts), *sys.path]):
            import dispatcher
            import repair

        args = SimpleNamespace(db=None, timeout=1)
        work = dict(attempt="a", prompt="edit", model=None, thread=None, edit={"revision": "base"})
        for diagnose, late in ((True, True), (True, False), (False, True)):
            with (self.subTest(diagnose=diagnose, late=late),
                  patch.object(dispatcher, "worker") as worker,
                  patch.object(dispatcher, "queue"),
                  patch.object(dispatcher.ledger, "session") as session,
                  patch.object(dispatcher.edit_jobs, "prepare", return_value=(Path.cwd(), "edit")),
                  patch.object(dispatcher.edit_jobs, "check") as check,
                  patch.object(repair, "close") as close):
                client = MagicMock()
                worker.return_value.__enter__.return_value = (MagicMock(), client)
                store = session.return_value.__enter__.return_value
                store.db.execute.return_value.fetchone.return_value = {"receipt": "{}"}
                result = {"status": "completed", "text": "finished"}
                if late:
                    result["timed_out"] = True
                client.wait.return_value = result

                def verify_boundary(*_):
                    if diagnose and late:
                        close.assert_called_once_with(store, "a", "turn_timeout")
                    else:
                        close.assert_not_called()
                    return {"stage": "waiting"}

                check.side_effect = verify_boundary
                dispatcher.execute(args, work | {"diagnose": diagnose})
                check.assert_called_once()
