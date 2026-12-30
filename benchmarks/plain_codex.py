# SPDX-License-Identifier: Apache-2.0
"""One ordinary Codex App Server edit on a caller-supplied isolated checkout.

Share only the stdlib JSON-RPC client so both paths negotiate identical model,
effort, sandbox, approvals and usage. No dispatcher, queue, process reuse,
resource quotas, tests, Git, answer logging or automatic retries of turns.
"""

from contextlib import ExitStack, contextmanager
import importlib.util
import os
from pathlib import Path
import re
import signal
import stat
import subprocess
import time
import tomllib
from types import SimpleNamespace


def _transport():
    # Resolve relative to the benchmark itself, never to the checkout being edited.
    path = Path(__file__).resolve().parents[1] / "skills/autshift/scripts/codex_api.py"
    spec = importlib.util.spec_from_file_location("_plain_codex_protocol", path)
    protocol = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(protocol)
    return protocol.Client


class _Client(_transport()):
    """Bound startup and catalog pagination, then give the turn its own time budget."""

    def __init__(self, process, deadline):
        self.deadline = deadline
        super().__init__(process, timeout=min(30, _left(deadline)))

    def _rpc(self, method, params, end=None):
        return super()._rpc(method, params, self.deadline if end is None else min(end, self.deadline))


def _left(deadline):
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise TimeoutError("Codex benchmark timed out")
    return remaining


def _hints(cwd):
    """Use only names to disable MCP. Always confirm the effective merged config."""
    try:
        home = Path(os.environ["CODEX_HOME"]) if "CODEX_HOME" in os.environ else Path.home() / ".codex"
        if not home.is_absolute() or home.is_symlink() or home.is_junction():
            return set()
        path = home / "config.toml"
        if not stat.S_ISREG(path.lstat().st_mode) or path.resolve(strict=True).is_relative_to(cwd):
            return set()
        with path.open("rb") as stream:
            data = stream.read(2**20 + 1)
        if len(data) > 2**20:
            return set()
        servers = tomllib.loads(data.decode("utf-8-sig")).get("mcp_servers")
        if isinstance(servers, dict) and len(servers) <= 64:
            return {key for key, cfg in servers.items() if isinstance(cfg, dict)
                    and cfg.get("enabled") is not False and re.fullmatch(r"[a-zA-Z0-9_-]{1,128}", key)}
    except (OSError, ValueError, RuntimeError, OverflowError):
        pass
    return set()


def _command(executable, disabled):
    argv = [str(executable), "app-server", "--listen", "stdio://"]
    for feature in ("apps", "plugins", "hooks", "multi_agent", "memories"):
        argv.extend(("--disable", feature))
    for override in ('web_search="disabled"', 'model_provider="openai"', 'mcp_servers={}',
                     'approval_policy="never"', 'sandbox_mode="read-only"'):
        argv.extend(("-c", override))
    for name in sorted(disabled):
        if not re.fullmatch(r"[a-zA-Z0-9_-]{1,128}", name):
            raise RuntimeError("unrecognized MCP name")
        argv.extend(("-c", f"mcp_servers.{name}.enabled=false"))
    return argv


@contextmanager
def _posix(argv, cwd):
    proc = subprocess.Popen(argv, cwd=cwd, start_new_session=True, close_fds=True,
                            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
    try:
        yield proc
    finally:
        # Keep the leader unreaped until its private group has been signalled.
        # A timed-out reader/writer may hold a pipe lock. Stop the tree first.
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        proc.wait(timeout=5)
        proc.stdin.close()
        proc.stdout.close()


@contextmanager
def _windows(argv, cwd):
    """Start suspended and bind a private cleanup-only job before any code runs."""
    import _winapi as win
    import ctypes as c
    from ctypes import wintypes as w
    import msvcrt

    api = c.WinDLL("kernel32.dll", use_last_error=True, winmode=0x800)
    api.CreateJobObjectW.argtypes = [c.c_void_p, w.LPCWSTR]
    api.CreateJobObjectW.restype = w.HANDLE
    api.AssignProcessToJobObject.argtypes = [w.HANDLE, w.HANDLE]
    api.TerminateJobObject.argtypes = [w.HANDLE, w.UINT]
    api.ResumeThread.argtypes = [w.HANDLE]
    api.ResumeThread.restype = w.DWORD
    with ExitStack() as parent:
        job = api.CreateJobObjectW(None, None)
        if not job:
            raise c.WinError(c.get_last_error())
        parent.callback(win.CloseHandle, job)
        with ExitStack() as child:
            read_fd, write_fd = os.pipe()
            reader = child.enter_context(os.fdopen(read_fd, "rb"))
            stdin = parent.enter_context(os.fdopen(write_fd, "wb", buffering=0))
            read_fd, write_fd = os.pipe()
            stdout = parent.enter_context(os.fdopen(read_fd, "rb"))
            writer = child.enter_context(os.fdopen(write_fd, "wb"))
            error = child.enter_context(open(os.devnull, "wb"))
            handles = [msvcrt.get_osfhandle(f.fileno()) for f in (reader, writer, error)]
            for handle in handles:
                os.set_handle_inheritable(handle, True)
            info = subprocess.STARTUPINFO()
            info.dwFlags = subprocess.STARTF_USESTDHANDLES | subprocess.STARTF_USESHOWWINDOW
            info.wShowWindow = subprocess.SW_HIDE
            info.hStdInput, info.hStdOutput, info.hStdError = handles
            info.lpAttributeList = {"handle_list": handles}
            process, thread, _, _ = win.CreateProcess(
                argv[0], subprocess.list2cmdline(argv), None, None, True,
                subprocess.CREATE_NO_WINDOW | 0x4, None, str(cwd), info)  # CREATE_SUSPENDED
            parent.callback(win.CloseHandle, process)
            parent.callback(win.CloseHandle, thread)
        assigned = False
        try:
            if not api.AssignProcessToJobObject(job, process):
                raise c.WinError(c.get_last_error())
            assigned = True
            if api.ResumeThread(thread) != 1:
                raise OSError("could not resume Codex")
            yield SimpleNamespace(stdin=stdin, stdout=stdout)
        finally:
            if assigned:
                if not api.TerminateJobObject(job, 1):
                    raise c.WinError(c.get_last_error())
            else:
                win.TerminateProcess(process, 1)
            if win.WaitForSingleObject(process, 5000) != win.WAIT_OBJECT_0:
                raise TimeoutError("could not confirm Codex shutdown")


def _process(argv, cwd):
    return (_windows if os.name == "nt" else _posix)(argv, cwd)


def run(codex: Path, cwd: Path, prompt: str, model: str, effort: str, timeout: int,
        *, before_turn=None) -> dict:
    """One edit turn, returning only a terminal status and available token totals."""
    if (type(timeout) is not int or not 1 <= timeout <= 86400 or not isinstance(prompt, str)
            or not prompt.strip() or "\0" in prompt or not isinstance(model, str) or not model
            or effort not in ("low", "medium", "high") or not cwd.is_absolute() or not codex.is_absolute()):
        raise ValueError("invalid plain Codex benchmark options")
    root = cwd.resolve(strict=True)
    executable = codex.resolve(strict=True)
    names = ("codex.exe",) if os.name == "nt" else ("codex", "codex.js")
    if (not root.is_dir() or not executable.is_file() or executable.is_relative_to(root)
            or executable.name.lower() not in names or not os.access(executable, os.X_OK)):
        raise ValueError("use an installed Codex executable outside the isolated checkout")
    deadline = time.monotonic() + timeout
    disabled = _hints(root)
    checking = False
    try:
        for retry in (False, True):
            _left(deadline)
            with _process(_command(executable, disabled), root) as proc:
                client = _Client(proc, deadline)
                client.require_chatgpt()
                enabled = client.enabled_servers(root)
                if enabled:
                    if retry:
                        raise RuntimeError("cannot disable all MCP servers")
                    disabled.update(enabled)
                    continue
                chosen = client.catalog_model(model, effort=effort)
                if before_turn is not None:
                    checking = True
                    before_turn(client)
                    checking = False
                thread = client.open(str(root), model=chosen, writable=True)
                turn = client.start(thread, prompt, effort=effort, collect_usage=True)
                # Match dispatcher.execute: the turn gets the configured timeout
                # after submission. Startup still counts toward the arm deadline.
                client.deadline = time.monotonic() + timeout + 5
                result = client.wait(thread, turn, timeout)
                if result.get("timed_out"):
                    raise TimeoutError("late Codex completion")
                return {"status": result["status"], "usage": client.usage(thread, turn)}
    except Exception as exc:
        if checking:
            raise
        # A transport failure can leave a turn's outcome ambiguous. Never replay.
        if isinstance(exc, TimeoutError) or time.monotonic() >= deadline:
            raise TimeoutError("plain Codex benchmark timed out") from None
        raise RuntimeError("plain Codex run unconfirmed") from None
