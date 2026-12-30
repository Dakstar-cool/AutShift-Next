# SPDX-License-Identifier: Apache-2.0
"""Launch one console worker in a new, private Windows 10+ Job Object.

The CPU percentage is relative to any enclosing job. The memory ceiling is
aggregate committed virtual memory. A job limits resources, not permissions.
"""

from contextlib import ExitStack, contextmanager
import ctypes as C
from ctypes import wintypes as W
import math
import os
from pathlib import Path
import subprocess
import threading


if os.name == "nt":
    import msvcrt


PTR = C.c_void_p
SIZE = C.c_size_t
CPU_CLASS = 15  # JobObjectCpuRateControlInformation
LIMIT_CLASS = 9  # JobObjectExtendedLimitInformation
CPU_FLAGS = 0x1 | 0x4  # ENABLE | HARD_CAP
LIMIT_FLAGS = 0x200 | 0x2000  # JOB_MEMORY | KILL_ON_JOB_CLOSE
HANDLE_LIST = 0x20002  # PROC_THREAD_ATTRIBUTE_HANDLE_LIST
JOB_LIST = 0x2000D  # PROC_THREAD_ATTRIBUTE_JOB_LIST
CREATE_SUSPENDED = 0x4
EXTENDED_STARTUPINFO_PRESENT = 0x80000


class _CPU(C.Structure):
    _fields_ = [("flags", W.DWORD), ("rate", W.DWORD)]


class _BasicLimits(C.Structure):
    _fields_ = [
        ("process_time", C.c_int64), ("job_time", C.c_int64), ("flags", W.DWORD),
        ("min_working_set", SIZE), ("max_working_set", SIZE), ("active_processes", W.DWORD),
        ("affinity", SIZE), ("priority", W.DWORD), ("scheduling", W.DWORD),
    ]


class _Limits(C.Structure):
    _fields_ = [
        ("basic", _BasicLimits), ("io_counters", C.c_uint64 * 6),
        ("process_memory", SIZE), ("job_memory", SIZE), ("peak_process", SIZE),
        ("peak_job", SIZE),
    ]


class _Startup(C.Structure):
    # STARTUPINFOEXW ends with a pointer to a variable-length attribute list.
    _fields_ = [
        ("cb", W.DWORD), ("reserved", PTR), ("desktop", PTR), ("title", PTR),
        ("position_size_and_fill", W.DWORD * 7), ("flags", W.DWORD),
        ("show_window", W.WORD), ("reserved_count", W.WORD), ("reserved_bytes", PTR),
        ("stdin", W.HANDLE), ("stdout", W.HANDLE), ("stderr", W.HANDLE),
        ("attributes", PTR),
    ]


class _Info(C.Structure):
    _fields_ = [("process", W.HANDLE), ("thread", W.HANDLE),
                ("pid", W.DWORD), ("tid", W.DWORD)]


def _checked(result, function, args):
    if not result:
        raise C.WinError(C.get_last_error())
    return result


def _kernel():
    dll = C.WinDLL("kernel32", use_last_error=True)

    def bind(name, result, *params):
        fn = getattr(dll, name)
        fn.argtypes, fn.restype = params, result
        if result in (W.BOOL, W.HANDLE):
            fn.errcheck = _checked

    bind("CreateJobObjectW", W.HANDLE, PTR, W.LPCWSTR)
    bind("SetInformationJobObject", W.BOOL, W.HANDLE, C.c_int, PTR, W.DWORD)
    bind("QueryInformationJobObject", W.BOOL, W.HANDLE, C.c_int, PTR, W.DWORD, PTR)
    bind("IsProcessInJob", W.BOOL, W.HANDLE, W.HANDLE, PTR)
    bind("InitializeProcThreadAttributeList", W.BOOL, PTR, W.DWORD, W.DWORD, PTR)
    bind("UpdateProcThreadAttribute", W.BOOL, PTR, W.DWORD, SIZE, PTR, SIZE, PTR, PTR)
    bind("DeleteProcThreadAttributeList", None, PTR)
    bind("CreateProcessW", W.BOOL, W.LPCWSTR, W.LPWSTR, PTR, PTR, W.BOOL, W.DWORD,
         PTR, W.LPCWSTR, PTR, PTR)
    bind("ResumeThread", W.DWORD, W.HANDLE)
    bind("WaitForSingleObject", W.DWORD, W.HANDLE, W.DWORD)
    bind("GetExitCodeProcess", W.BOOL, W.HANDLE, PTR)
    bind("TerminateProcess", W.BOOL, W.HANDLE, W.UINT)
    bind("CloseHandle", W.BOOL, W.HANDLE)
    return dll


def _configure(api, job, cpu_percent, memory_mib):
    limits = _Limits()
    limits.basic.flags = LIMIT_FLAGS
    limits.job_memory = memory_mib << 20
    cpu = _CPU(CPU_FLAGS, cpu_percent * 100)
    for kind, value in ((LIMIT_CLASS, limits), (CPU_CLASS, cpu)):
        api.SetInformationJobObject(job, kind, C.byref(value), C.sizeof(value))


def _verify(api, job, process, cpu_percent, memory_mib):
    member = W.BOOL()
    api.IsProcessInJob(process, job, C.byref(member))
    limits, cpu = _Limits(), _CPU()
    for kind, value in ((LIMIT_CLASS, limits), (CPU_CLASS, cpu)):
        api.QueryInformationJobObject(job, kind, C.byref(value), C.sizeof(value), None)
    if (not member.value or limits.basic.flags != LIMIT_FLAGS
            or limits.job_memory != memory_mib << 20
            or cpu.flags != CPU_FLAGS or cpu.rate != cpu_percent * 100):
        raise OSError("Windows did not confirm the requested job limits")
    return {"cpu_percent": cpu.rate // 100, "memory_mib": limits.job_memory >> 20,
            "cpu_hard_cap": True, "job_memory": True, "kill_on_close": True}


def _create(api, job, info, argv, cwd, streams):
    # JOB_LIST assigns the child during creation. The job handle itself stays
    # private. Only the child's three stdio handles cross the process boundary.
    handles = (W.HANDLE * 3)(*(msvcrt.get_osfhandle(f.fileno()) for f in streams))
    jobs = (W.HANDLE * 1)(job)
    size = SIZE()
    try:
        api.InitializeProcThreadAttributeList(None, 2, 0, C.byref(size))
    except OSError as exc:
        if exc.winerror != 122:  # ERROR_INSUFFICIENT_BUFFER is the sizing protocol.
            raise
    attrs = C.create_string_buffer(size.value)
    api.InitializeProcThreadAttributeList(attrs, 2, 0, C.byref(size))
    try:
        for handle in handles:
            os.set_handle_inheritable(handle, True)
        for name, value in ((HANDLE_LIST, handles), (JOB_LIST, jobs)):
            api.UpdateProcThreadAttribute(attrs, 0, name, value, C.sizeof(value), None, None)
        startup = _Startup()
        startup.cb = C.sizeof(startup)
        startup.flags = subprocess.STARTF_USESTDHANDLES | subprocess.STARTF_USESHOWWINDOW
        startup.show_window = subprocess.SW_HIDE
        startup.stdin, startup.stdout, startup.stderr = handles
        startup.attributes = C.addressof(attrs)
        flags = EXTENDED_STARTUPINFO_PRESENT | CREATE_SUSPENDED | subprocess.CREATE_NO_WINDOW
        command = C.create_unicode_buffer(subprocess.list2cmdline(argv))
        api.CreateProcessW(argv[0], command, None, None, True, flags, None,
                           cwd, C.byref(startup), C.byref(info))
    finally:
        api.DeleteProcThreadAttributeList(attrs)


class _Worker:
    """The subset of Popen needed for a binary stdio worker."""

    def __init__(self, api, info, args, stdin, stdout, limits, job):
        self._api, self._handle = api, info.process
        self._job = job
        self._control_lock = threading.Lock()
        self._cpu_ceiling, self._memory_mib = limits["cpu_percent"], limits["memory_mib"]
        self.pid, self.args, self.limits = info.pid, args, limits
        self.stdin, self.stdout, self.stderr = stdin, stdout, None
        self.returncode = None

    def set_cpu_percent(self, percent):
        """Adjust only CPU. Keep limits as the verified launch budget for reuse."""
        if type(percent) is not int or not 1 <= percent <= self._cpu_ceiling:
            raise ValueError("CPU percentage must be within the initial allocation")
        with self._control_lock:
            if self._job is None or self.poll() is not None:
                return False
            cpu = _CPU(CPU_FLAGS, percent * 100)
            self._api.SetInformationJobObject(self._job, CPU_CLASS, C.byref(cpu), C.sizeof(cpu))
            _verify(self._api, self._job, self._handle, percent, self._memory_mib)
            return True

    def _stop_control(self):
        # Wait for any in-flight call before Windows can recycle either handle.
        with self._control_lock:
            self._job = None

    def wait(self, timeout=None):
        if self.returncode is None:
            ms = 0xFFFFFFFF if timeout is None else min(0xFFFFFFFE, max(0, math.ceil(timeout * 1000)))
            result = self._api.WaitForSingleObject(self._handle, ms)
            if result == 258:  # WAIT_TIMEOUT
                raise subprocess.TimeoutExpired(self.args, timeout)
            if result != 0:
                raise C.WinError(C.get_last_error())
            code = W.DWORD()
            self._api.GetExitCodeProcess(self._handle, C.byref(code))
            self.returncode = code.value
        return self.returncode

    def poll(self):
        try:
            return self.wait(0)
        except subprocess.TimeoutExpired:
            return None


@contextmanager
def limited_process(argv, cwd, cpu_percent, memory_mib, *, merge_stderr=False):
    """Run an absolute .exe under verified caps or fail before worker code runs."""
    if os.name != "nt":
        raise OSError("Windows Job Objects require Windows")
    if (not isinstance(argv, list) or not argv
            or any(not isinstance(arg, str) or "\0" in arg for arg in argv)
            or not Path(argv[0]).is_absolute() or Path(argv[0]).suffix.lower() != ".exe"):
        raise ValueError("expected an absolute .exe path and string arguments")
    if type(cpu_percent) is not int or not 1 <= cpu_percent <= 100:
        raise ValueError("cpu_percent must be an integer from 1 to 100")
    if type(memory_mib) is not int or not 1 <= memory_mib <= SIZE(-1).value >> 20:
        raise ValueError("memory_mib must be a positive representable integer")
    if type(merge_stderr) is not bool:
        raise ValueError("merge_stderr must be boolean")
    directory = str(Path(cwd).resolve(strict=True))
    api, info = _kernel(), _Info()
    with ExitStack() as parent:
        job = api.CreateJobObjectW(None, None)
        proc = None
        try:
            _configure(api, job, cpu_percent, memory_mib)
            with ExitStack() as child:
                read_fd, write_fd = os.pipe()
                worker_in = child.enter_context(os.fdopen(read_fd, "rb"))
                # Do not defer a pending write to close(), after the job is gone.
                stdin = parent.enter_context(os.fdopen(write_fd, "wb", buffering=0))
                read_fd, write_fd = os.pipe()
                stdout = parent.enter_context(os.fdopen(read_fd, "rb"))
                worker_out = child.enter_context(os.fdopen(write_fd, "wb"))
                # The inherited HANDLE_LIST must contain three distinct handles.
                error = child.enter_context(os.fdopen(os.dup(write_fd), "wb") if merge_stderr
                                            else open(os.devnull, "wb"))
                _create(api, job, info, argv, directory, (worker_in, worker_out, error))
            limits = _verify(api, job, info.process, cpu_percent, memory_mib)
            proc = _Worker(api, info, argv, stdin, stdout, limits, job)
            if api.ResumeThread(info.thread) != 1:
                raise OSError("could not resume the verified worker")
            yield proc
        finally:
            # Kill the whole private tree before closing a potentially blocked pipe.
            # If membership was never verified, stop only our suspended new process.
            with ExitStack() as cleanup:
                if info.process:
                    cleanup.callback(api.CloseHandle, info.process)
                if info.thread:
                    cleanup.callback(api.CloseHandle, info.thread)
                if proc is not None:
                    proc._stop_control()
                    cleanup.callback(proc.wait, 10)
                cleanup.callback(api.CloseHandle, job)
                if info.process and proc is None:
                    api.TerminateProcess(info.process, 1)
