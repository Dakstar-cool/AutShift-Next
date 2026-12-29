# SPDX-License-Identifier: Apache-2.0
"""Single-caller Codex App Server v2 client for a supervised binary stdio process.

The caller owns the process and closes its pipes after stopping it. A timeout
leaves the outcome uncertain. Reconcile it before issuing another command.
"""

from collections import deque
import hashlib
import json
import os
from pathlib import Path
import queue
import re
import threading
import time


_LIMIT = 8 * 1024 * 1024
_TERMINAL = ("completed", "failed", "interrupted")
# Only use concrete levels advertised by the selected model. Prefer more
# reasoning when two alternatives are equally far from the desired level.
_EFFORT_ORDER = {
    "low": ("low", "medium", "high"),
    "medium": ("medium", "high", "low"),
    "high": ("high", "medium", "low"),
}
# Only omit incremental display payloads. Complete items, approvals, lifecycle
# notifications, usage and the final turn receipt still travel independently.
_ITEM_DELTAS = (
    "item/agentMessage/delta", "item/plan/delta",
    "item/commandExecution/outputDelta", "item/fileChange/outputDelta",
    "item/reasoning/summaryTextDelta", "item/reasoning/textDelta",
)
_COUNTERS = ("totalTokens", "inputTokens", "cachedInputTokens", "cacheWriteInputTokens",
             "outputTokens", "reasoningOutputTokens")
_READ_ONLY = {"type": "readOnly", "networkAccess": False}
_DENY = {
    "item/commandExecution/requestApproval": {"decision": "decline"},
    "item/fileChange/requestApproval": {"decision": "decline"},
    "item/permissions/requestApproval": {"permissions": {}, "scope": "turn"},
    "mcpServer/elicitation/request": {"action": "decline", "content": None, "_meta": None},
    "item/tool/requestUserInput": {"answers": {}},
    "item/tool/call": {"contentItems": [], "success": False},
    "applyPatchApproval": {"decision": "abort"},
    "execCommandApproval": {"decision": "abort"},
}


class _Rejected(RuntimeError):
    """A matching RPC error. Server text may contain secrets."""


class _MethodUnavailable(_Rejected):
    """The peer explicitly rejected an unknown RPC method."""


class _InvalidCapabilities(_Rejected):
    """A matching invalid-params reply to initialize, before any work is requested."""


def _check_effort(value, *, optional=True):
    if optional and value is None:
        return
    if type(value) is not str or value not in _EFFORT_ORDER:
        raise ValueError("use low, medium or high reasoning effort")


def _supported_efforts(entry):
    options = entry.get("supportedReasoningEfforts")
    if not isinstance(options, list) or not all(
            isinstance(item, dict) and isinstance(item.get("reasoningEffort"), str) for item in options):
        return set()
    return {item["reasoningEffort"] for item in options}


def _seconds(value):
    if type(value) not in (int, float) or not 0 < value <= threading.TIMEOUT_MAX:
        raise ValueError("invalid Codex timeout")
    return float(value)


def _left(end):
    seconds = end - time.monotonic()
    if seconds <= 0:
        raise RuntimeError("Codex response timed out")
    return seconds


def _id(value):
    if not isinstance(value, str) or not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9._:+-]{0,127}", value):
        raise ValueError("invalid Codex identifier")
    return value


def _input(text):
    if not isinstance(text, str) or not text.strip():
        raise ValueError("a nonempty worker message is required")
    return [{"type": "text", "text": text, "text_elements": []}]


def _same_dir(expected, actual):
    try:
        return isinstance(actual, str) and Path(actual).is_absolute() and os.path.samefile(expected, actual)
    except (OSError, ValueError):
        return False


def _write_policy(root):
    return {"type": "workspaceWrite", "writableRoots": [str(root)], "networkAccess": False,
            "excludeTmpdirEnvVar": True, "excludeSlashTmp": True}


def _permitted(policy, root, writable):
    if not isinstance(policy, dict) or policy.get("networkAccess") is not False:
        return False
    if not writable:
        return policy.get("type") == "readOnly"
    # App Server reports additional roots. The working directory is implicit.
    roots = policy.get("writableRoots")
    return (policy.keys() == _write_policy(root).keys() and policy["type"] == "workspaceWrite"
            and policy["excludeTmpdirEnvVar"] is True and policy["excludeSlashTmp"] is True
            and isinstance(roots, list) and (not roots or len(roots) == 1 and _same_dir(root, roots[0])))


def _object(pairs):
    obj = dict(pairs)
    if len(obj) != len(pairs):
        raise ValueError("duplicate key")
    return obj


def _invalid_constant(_):
    raise ValueError("invalid JSON number")


def _reader(stream, inbox, overflow):
    # Read on a separate thread even on Windows, where select() cannot poll pipes.
    while True:
        try:
            line = stream.readline(_LIMIT + 1)
            if not line or len(line) > _LIMIT:
                raise ValueError("invalid frame")
            packet = json.loads(line.decode("utf-8"), object_pairs_hook=_object,
                                parse_constant=_invalid_constant)
            if not isinstance(packet, dict):
                raise ValueError("invalid frame")
            # Older servers can ignore the opt-out. Validate the entire frame
            # before dropping it, and never discard a server request with an ID.
            if (packet.get("method") in _ITEM_DELTAS and isinstance(packet.get("params"), dict)
                    and "id" not in packet and "result" not in packet and "error" not in packet):
                continue
        except (OSError, ValueError, RecursionError):
            packet = None
        try:
            inbox.put(packet, timeout=1)
        except queue.Full:
            # The caller may have already stopped the child and abandoned this client.
            # Never keep a blocked daemon (and the queued private messages) alive.
            overflow.set()
            return
        if packet is None:
            return


def _answer(item):
    if (isinstance(item, dict) and item.get("type") == "agentMessage"
            and item.get("phase") in (None, "final_answer") and isinstance(item.get("text"), str)):
        return item["text"]
    return ""


def _token_totals(params):
    """Keep only the cumulative v2 counters. Never sum snapshots or infer a total."""
    usage = params.get("tokenUsage")
    total = usage.get("total") if isinstance(usage, dict) else None
    if not isinstance(total, dict):
        return None
    counts = {}
    for field in _COUNTERS:
        # Older servers omit this field. The protocol defaults it to zero.
        value = total.get(field, 0 if field == "cacheWriteInputTokens" else None)
        if type(value) is not int or not 0 <= value < 2**63:
            return None
        counts[field] = value
    return counts


def _acknowledge(callback, action):
    if callback is not None:
        try:
            callback(action)
        except Exception:
            raise RuntimeError("could not record worker control acknowledgement") from None


def _outcome(turn):
    status = turn.get("status")
    if status not in _TERMINAL or (status == "completed" and turn.get("error") is not None):
        raise RuntimeError("inconsistent Codex terminal status")
    items = turn.get("items", [])
    if not isinstance(items, list):
        raise RuntimeError("invalid Codex turn items")
    text = next((msg for item in reversed(items) if (msg := _answer(item))), "")
    result = {"status": status, "text": text}
    # Preserve only standardized categories. Raw messages may contain customer data.
    error = turn.get("error")
    if status == "failed" and isinstance(error, dict):
        code = error.get("codexErrorInfo")
        if isinstance(code, dict) and len(code) == 1:
            code = next(iter(code))
        if code in ("usageLimitExceeded", "sessionBudgetExceeded", "contextWindowExceeded",
                    "serverOverloaded", "unauthorized", "badRequest", "sandboxError",
                    "internalServerError", "httpConnectionFailed", "responseStreamDisconnected",
                    "responseStreamConnectionFailed", "responseTooManyFailedAttempts", "other"):
            result["error"] = code
    return result


class Client:
    """One foreground operation at a time. Control callbacks must return promptly."""

    def __init__(self, proc, timeout=30):
        self.timeout = _seconds(timeout)
        self._stdin = proc.stdin
        self._inbox = queue.Queue(maxsize=32)
        self._overflow = threading.Event()
        self._serial = 0
        self._chatgpt = False
        self._profile = None
        self._dirs = {}
        self._writers = {}
        self._fresh = set()
        self._review = None
        self._review_directory = None
        self._retired = set()
        self._pending_usage = None
        self._usage = None
        self._notes = deque(maxlen=32)
        threading.Thread(target=_reader, args=(proc.stdout, self._inbox, self._overflow), daemon=True).start()
        end = time.monotonic() + self.timeout
        info = {"name": "autshift", "title": "AutShift", "version": "1"}
        capabilities = {"experimentalApi": False, "requestAttestation": False,
                        "optOutNotificationMethods": list(_ITEM_DELTAS)}
        try:
            self._rpc("initialize", {"clientInfo": info, "capabilities": capabilities}, end)
        except _InvalidCapabilities:
            # A strict older server may only accept the previous handshake.
            # Never retry ambiguous replies, timeouts or a turn/start request.
            self._rpc("initialize", {"clientInfo": info, "capabilities": None}, end)
        self._send({"method": "initialized"}, end)

    def _send(self, packet, end):
        data = json.dumps(packet, separators=(",", ":"), allow_nan=False).encode() + b"\n"
        if len(data) > _LIMIT:
            raise ValueError("Codex request too large")
        sent = threading.Event()
        stream = self._stdin

        def write():
            try:
                if stream.write(data) == len(data):
                    stream.flush()
                    sent.set()
            except (OSError, ValueError):
                pass

        # A child which stopped reading can also block writes indefinitely.
        _left(end)
        writer = threading.Thread(target=write, daemon=True)
        writer.start()
        writer.join(_left(end))
        if not sent.is_set():
            raise RuntimeError("Codex write failed or timed out")

    def _receive(self, end, poll=None):
        if self._overflow.is_set():
            raise RuntimeError("Codex event queue overflow")
        left = _left(end)
        try:
            msg = self._inbox.get(timeout=left if poll is None else min(poll, left))
        except queue.Empty:
            if poll is not None:
                return None
            raise RuntimeError("Codex response timed out") from None
        if msg is None:
            raise RuntimeError("Codex connection closed or sent an invalid frame")
        if "method" not in msg:
            return msg
        method = msg["method"]
        if not isinstance(method, str):
            raise RuntimeError("invalid Codex method")
        if "id" in msg:
            if type(msg["id"]) not in (int, str):
                raise RuntimeError("invalid server request identifier")
            reply = {"id": msg["id"]}
            if method in _DENY:
                reply["result"] = _DENY[method]
            else:
                reply["error"] = {"code": -32601, "message": "Unsupported client request"}
            self._send(reply, end)
            return None

        # Notifications can arrive before the corresponding RPC reply.
        params = msg.get("params")
        if isinstance(params, dict):
            thread = params.get("threadId")
            if isinstance(thread, str) and thread in self._retired:
                # Late payloads must not displace a new turn's bounded event history.
                status = params.get("status")
                if method == "turn/started" or (method == "thread/status/changed"
                        and isinstance(status, dict) and status.get("type") == "active"):
                    raise RuntimeError("retired review became active")
                return None
            if method == "turn/completed" and isinstance(params.get("turn"), dict):
                turn = params["turn"]
                self._notes.append((thread, turn.get("id"), turn, ""))
            elif method == "item/completed" and (text := _answer(params.get("item"))):
                self._notes.append((thread, params.get("turnId"), None, text))
            elif method == "thread/tokenUsage/updated":
                pair = thread, params.get("turnId")
                if self._usage is not None and self._usage[:2] == pair:
                    self._usage = (*pair, _token_totals(params))
                elif self._pending_usage is not None and thread == self._pending_usage[0]:
                    try:
                        key = _id(pair[1])
                    except ValueError:
                        return None
                    self._pending_usage[1].append((key, _token_totals(params)))
        return None

    def _rpc(self, method, params, end=None):
        deadline = time.monotonic() + self.timeout
        if end is not None:
            deadline = min(end, deadline)
        self._serial += 1
        self._send({"id": self._serial, "method": method, "params": params}, deadline)
        while True:
            msg = self._receive(deadline)
            if msg is None:
                continue
            if type(msg.get("id")) is not int or msg["id"] != self._serial:
                raise RuntimeError("unexpected Codex response identifier")
            if "error" in msg:
                code = msg["error"].get("code") if isinstance(msg["error"], dict) else None
                if method == "initialize" and type(code) is int and code == -32602 and "result" not in msg:
                    raise _InvalidCapabilities("Codex initialization parameters rejected")
                if code == -32601:
                    raise _MethodUnavailable("Codex RPC unavailable")
                raise _Rejected(f"Codex rejected {method}")
            if not isinstance(msg.get("result"), dict):
                raise RuntimeError("invalid Codex response")
            return msg["result"]

    def require_chatgpt(self):
        self._chatgpt = False
        account = self._rpc("account/read", {"refreshToken": False}).get("account")
        if not isinstance(account, dict) or account.get("type") != "chatgpt":
            raise RuntimeError("a signed-in ChatGPT account is required")
        # Compare only within this client. Never persist or log account fields.
        email = account.get("email")
        profile = (hashlib.sha256(json.dumps(account, sort_keys=True).encode()).digest()
                   if isinstance(email, str) and email.strip() else None)
        if self._review_directory is not None and (profile is None or profile != self._profile):
            raise RuntimeError("cannot confirm the same Codex profile")
        self._profile = profile
        self._chatgpt = True

    def enabled_servers(self, cwd):
        config = self._rpc("config/read", {"includeLayers": False, "cwd": str(cwd)})
        servers = config["config"].get("mcp_servers", {})
        return [key for key, cfg in servers.items() if cfg.get("enabled") is not False]

    def _catalog_entry(self, requested):
        """Only select visible models reported for this account, never the global profile."""
        cursor = None
        for _ in range(10):
            page = self._rpc("model/list", {"includeHidden": False, "limit": 100, "cursor": cursor})
            for entry in page["data"]:
                if entry.get("hidden") is not False:
                    continue
                if (requested is None and entry.get("isDefault") is True
                        or requested is not None and entry["model"] == requested):
                    return _id(entry["model"]), entry
            cursor = page.get("nextCursor")
            if not cursor:
                break
        raise RuntimeError("no matching visible model in the Codex catalog")

    def catalog_model(self, requested=None, *, effort=None):
        """An explicit effort must be supported exactly."""
        _check_effort(effort)
        model, entry = self._catalog_entry(requested)
        if effort is not None and effort not in _supported_efforts(entry):
            raise RuntimeError("requested reasoning effort unavailable for the selected model")
        return model

    def catalog_effort(self, requested=None, *, preferred):
        """Choose the closest supported level in one lookup, or omit the override."""
        _check_effort(preferred, optional=False)
        model, entry = self._catalog_entry(requested)
        supported = _supported_efforts(entry)
        return model, next((level for level in _EFFORT_ORDER[preferred] if level in supported), None)

    def open(self, cwd, thread=None, *, model=None, writable=False):
        if type(writable) is not bool or (writable and thread is not None):
            raise ValueError("workspace writes require a new worker thread")
        try:
            root = Path(cwd).resolve(strict=True)
            if not root.is_dir():
                raise ValueError("invalid directory")
            identity = root.stat() if writable else None
        except (TypeError, OSError, RuntimeError, ValueError):
            raise ValueError("invalid worker directory") from None
        if not self._chatgpt:
            self.require_chatgpt()
        params = {
            "sandbox": "read-only", "approvalPolicy": "never", "approvalsReviewer": "user",
            "config": {"web_search": "disabled", "mcp_servers": {},
                       "features": {"plugins": False, "apps": False, "multi_agent": False,
                                    "request_permissions_tool": False}},
        }
        if writable:
            params["sandbox"] = "workspace-write"
            params["config"]["sandbox_workspace_write"] = {
                "writable_roots": [], "network_access": False,
                "exclude_tmpdir_env_var": True, "exclude_slash_tmp": True,
            }
        if model is not None:
            params["model"] = _id(model)
        if thread is None:
            params.update(cwd=str(root), ephemeral=False, modelProvider="openai")
            result = self._rpc("thread/start", params)
        else:
            # Do not overwrite a stored cwd to make an unrelated thread appear to match.
            params["threadId"] = _id(thread)
            result = self._rpc("thread/resume", params)
        info = result.get("thread")
        if (not isinstance(info, dict) or (thread is not None and info.get("id") != thread)
                or not _same_dir(root, result.get("cwd")) or not _same_dir(root, info.get("cwd"))):
            raise RuntimeError("Codex thread or directory mismatch")
        policy = result.get("sandbox")
        if model is not None and result.get("model") != model:
            raise RuntimeError("unexpected worker model")
        if result.get("modelProvider") != "openai" or info.get("modelProvider") != "openai":
            raise RuntimeError("unexpected worker model provider")
        if (not _permitted(policy, root, writable) or result.get("approvalPolicy") != "never"
                or result.get("approvalsReviewer", "user") != "user" or info.get("ephemeral")):
            raise RuntimeError("Codex did not confirm the requested worker restrictions")
        key = _id(info.get("id"))
        if writable:
            if (key in self._dirs or info.get("turns") != []
                    or info.get("forkedFromId") or info.get("parentThreadId")):
                raise RuntimeError("Codex did not provide a fresh worker thread")
            self._writers[key] = identity
        else:
            self._writers.pop(key, None)
        if (thread is None and key not in self._dirs and info.get("turns") == []
                and not info.get("forkedFromId") and not info.get("parentThreadId")):
            self._fresh.add(key)
        else:
            self._fresh.discard(key)
        self._dirs[key] = root
        return key

    def require_fresh(self, thread):
        """Check the thread/start receipt before binding any fresh read-only chat."""
        if _id(thread) not in self._fresh or thread in self._writers or self._review is not None:
            raise RuntimeError("expected an unused, independent read-only thread")
        try:
            identity = self._dirs[thread].stat()
        except OSError:
            raise RuntimeError("review directory unavailable") from None
        if self._review_directory is not None and not os.path.samestat(identity, self._review_directory):
            raise RuntimeError("review directory changed")
        self._review_directory = identity
        self._review = thread

    def release_review(self, thread, turn):
        """Require one finished turn. Never archive or resume the worker's chat."""
        if _id(thread) != self._review or thread in self._fresh:
            raise RuntimeError("expected a used read-only thread")
        if self._profile is None:
            raise RuntimeError("cannot identify this Codex profile for reuse")
        end = time.monotonic() + min(self.timeout, 5)
        info = self.read(thread, _end=end)
        turns = info["turns"]
        if (info["status"].get("type") != "idle" or info.get("modelProvider") != "openai"
                or info.get("forkedFromId") or info.get("parentThreadId") or info.get("ephemeral")
                or len(turns) != 1 or not isinstance(turns[0], dict)
                or turns[0].get("id") != _id(turn) or turns[0].get("status") != "completed"
                or turns[0].get("error") is not None):
            raise RuntimeError("unconfirmed Codex review completion")
        items = turns[0].get("items")
        if not isinstance(items, list) or any(
                not isinstance(item, dict) or item.get("status") == "inProgress" for item in items):
            raise RuntimeError("unconfirmed Codex review item")
        try:
            reply = self._rpc("thread/unsubscribe", {"threadId": thread}, end)
        except _MethodUnavailable:
            # A fresh thread ID and the confirmed idle history provide isolation.
            pass
        else:
            if reply.get("status") not in ("unsubscribed", "notSubscribed", "notLoaded"):
                raise RuntimeError("unexpected unsubscribe response")
        # Keep _dirs for duplicate ID detection, discard private event payloads.
        self._retired.add(thread)
        self._review = None
        self._chatgpt = False
        self._notes.clear()
        self._usage = None

    def start(self, thread, prompt, *, collect_usage=False, effort=None):
        """Optionally measure the first turn of a new thread opened by this client."""
        _check_effort(effort)
        if _id(thread) not in self._dirs:
            raise ValueError("open the worker thread before starting a turn")
        if self._review_directory is not None and (thread != self._review or thread not in self._fresh):
            raise RuntimeError("expected an approved fresh review")
        if type(collect_usage) is not bool or (collect_usage and thread not in self._fresh):
            raise ValueError("token collection requires the first turn of a fresh thread")
        root = self._dirs[thread]
        writable = thread in self._writers
        if writable or self._review_directory is not None:
            try:
                # Refuse a new directory installed in place of the approved checkout.
                identity = self._writers[thread] if writable else self._review_directory
                if not os.path.samestat(root.stat(), identity):
                    raise RuntimeError("worker directory changed before launch")
            except OSError:
                raise RuntimeError("worker directory unavailable before launch") from None
        request = {
            "threadId": thread, "input": _input(prompt), "cwd": str(root),
            "sandboxPolicy": _write_policy(root) if writable else _READ_ONLY,
            "approvalPolicy": "never", "approvalsReviewer": "user",
        }
        if effort is not None:
            request["effort"] = effort
        # A lost reply can still mean the server started a turn. Consume
        # freshness before sending and discard any provisional counts on error.
        self._fresh.discard(thread)
        self._usage = None
        if collect_usage:
            early = deque(maxlen=32)
            self._pending_usage = thread, early
        try:
            result = self._rpc("turn/start", request)
        finally:
            self._pending_usage = None
        turn = result.get("turn")
        if not isinstance(turn, dict) or result.get("threadId", thread) != thread:
            raise RuntimeError("invalid Codex turn response")
        key = _id(turn.get("id"))
        if collect_usage:
            latest = next((counts for uid, counts in reversed(early) if uid == key), None)
            self._usage = (thread, key, latest)
        if turn.get("status") in _TERMINAL:
            self._notes.append((thread, key, turn, ""))
        return key

    def usage(self, thread, turn):
        """Copy the latest reported tokenUsage.total for the latest opted-in start.

        Call after wait or read. This performs no RPC. Missing, invalid and
        unrelated observations return None. A later start clears the sample.
        """
        pair = _id(thread), _id(turn)
        if self._usage is not None and self._usage[:2] == pair and self._usage[2] is not None:
            return self._usage[2].copy()
        return None

    def read(self, thread, *, _end=None):
        result = self._rpc("thread/read", {"threadId": _id(thread), "includeTurns": True}, _end)
        info = result.get("thread")
        if (not isinstance(info, dict) or info.get("id") != thread
                or not isinstance(info.get("turns"), list)
                or not isinstance(info.get("status"), dict)
                or info["status"].get("type") not in ("notLoaded", "idle", "active", "systemError")
                or (thread in self._dirs and not _same_dir(self._dirs[thread], info.get("cwd")))):
            raise RuntimeError("Codex history mismatch")
        if info["turns"]:
            self._fresh.discard(thread)
            if self._usage is not None and self._usage[0] == thread and any(
                    not isinstance(item, dict) or item.get("id") != self._usage[1] for item in info["turns"]):
                # Another turn makes the cumulative thread total ambiguous.
                self._usage = None
        return info

    def interrupt(self, thread, turn, *, _end=None):
        self._rpc("turn/interrupt", {"threadId": _id(thread), "turnId": _id(turn)}, _end)

    def _history(self, thread, turn, end):
        """Return the matching verdict and whether a live turn was confirmed."""
        try:
            items = self.read(thread, _end=end)["turns"]
        except _Rejected:
            return None, False
        found = [item for item in items if isinstance(item, dict) and item.get("id") == turn]
        if len(found) > 1:
            raise RuntimeError("ambiguous Codex turn history")
        if found and found[0].get("status") != "inProgress":
            return _outcome(found[0]), False
        return None, bool(found)

    def _control_rpc(self, method, params, thread, turn, end):
        try:
            return self._rpc(method, params, end), None
        except _Rejected:
            # A turn can finish between polling and delivery. A rejected request
            # is never acknowledged, even if the terminal state can be reconciled.
            outcome, _ = self._history(thread, turn, end)
            if outcome:
                return None, outcome
            raise

    def wait(self, thread, turn, timeout, control=None, acknowledged=None):
        """Allow five seconds for a confirmed stop. Mark late completions with timed_out."""
        target = (_id(thread), _id(turn))
        stop_at = time.monotonic() + _seconds(timeout)

        def finish(verdict, observed):
            # Keep the actual outcome, even if it raced the timeout interrupt.
            if verdict["status"] == "completed" and observed >= stop_at:
                verdict["timed_out"] = True
            return verdict

        end = stop_at + 5
        interval = 2
        check_at = time.monotonic() + interval
        control_at = 0
        stopping = False
        text = ""

        def observed():
            nonlocal text
            terminal = None
            for tid, uid, result, message in self._notes:
                if (tid, uid) != target:
                    continue
                if result is not None:
                    verdict = _outcome(result)
                    if terminal and terminal["status"] != verdict["status"]:
                        raise RuntimeError("conflicting Codex terminal notifications")
                    terminal = verdict
                elif message:
                    text = message
            return terminal

        while True:
            _left(end)
            terminal = observed()
            now = time.monotonic()
            # Keep the control channel available near the stop deadline.
            if terminal or (now >= check_at and (stopping or now + self.timeout < stop_at)):
                history, active = self._history(thread, turn, end)
                # The RPC itself can consume a completion before its own reply.
                # A stale in-progress snapshot needs immediate reconciliation.
                latest = observed()
                if latest and not terminal:
                    if not history:
                        continue
                    terminal, now = latest, time.monotonic()
                if latest and latest["status"] != terminal["status"]:
                    raise RuntimeError("conflicting Codex terminal notifications")
                if terminal and history and history["status"] != terminal["status"]:
                    raise RuntimeError("Codex terminal status disagrees with history")
                if history or terminal:
                    verdict = history or terminal
                    verdict["text"] = verdict["text"] or (terminal or {}).get("text") or text
                    # A slow history read must not turn an on-time notification into a timeout.
                    return finish(verdict, now if terminal else time.monotonic())
                # A full thread/read grows with every item. Back off only for
                # confirmed in-progress turns. Keep the last polling opportunity
                # before the control channel must be reserved for interruption.
                interval = min(8, interval * 2) if active and not stopping else 2
                now = time.monotonic()
                check_at = now + min(interval, max(2, stop_at - self.timeout - now - 2))
            if stopping:
                action = None
            elif time.monotonic() >= stop_at:
                action = "timeout"
            elif control is not None and time.monotonic() >= control_at:
                try:
                    action = control()
                except Exception:
                    raise RuntimeError("worker control unavailable") from None
                control_at = time.monotonic() + 0.2
                if action == "timeout":
                    raise ValueError("invalid worker control")
            else:
                action = None
            if action in ("interrupt", "timeout"):
                end = min(end, time.monotonic() + 5)
                _, terminal = self._control_rpc("turn/interrupt", {"threadId": thread, "turnId": turn},
                                                thread, turn, end)
                if terminal:
                    return finish(terminal, time.monotonic())
                if action == "interrupt":
                    _acknowledge(acknowledged, "interrupt")
                stopping = True
                check_at = min(check_at, time.monotonic() + 2)
                continue
            if isinstance(action, dict) and action.keys() == {"steer"}:
                reply, terminal = self._control_rpc(
                    "turn/steer", {"threadId": thread, "expectedTurnId": turn,
                                   "input": _input(action["steer"])}, thread, turn, end)
                if terminal:
                    return finish(terminal, time.monotonic())
                if reply.get("turnId") != turn:
                    raise RuntimeError("Codex steering target mismatch")
                _acknowledge(acknowledged, "steer")
                continue
            if action is not None:
                raise ValueError("invalid worker control")
            if stopping:
                delay = 0.2
            else:
                # The inbox wakes immediately for notifications and approvals.
                # Only a separate control source needs a 200 ms timer.
                wake = check_at if check_at + self.timeout < stop_at else stop_at
                delay = max(0, wake - time.monotonic())
                if control is not None:
                    delay = min(0.2, delay)
            if self._receive(end, poll=delay) is not None:
                raise RuntimeError("unexpected Codex response outside request")
