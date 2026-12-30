# SPDX-License-Identifier: Apache-2.0
"""Coarse session activity for shift budgets. No input hooks or event history."""

import ctypes
from functools import cache
import os
import subprocess
import sys
import time


_ACTIVE_SECONDS = 60
_IDLE_SECONDS = 300


class _LastInput(ctypes.Structure):
    _fields_ = [("size", ctypes.c_uint32), ("tick", ctypes.c_uint32)]


@cache
def _windows_counters():
    # LOAD_LIBRARY_SEARCH_SYSTEM32 keeps the worker directory out of DLL lookup.
    read = ctypes.WinDLL("user32.dll", winmode=0x800).GetLastInputInfo
    read.argtypes = [ctypes.POINTER(_LastInput)]
    read.restype = ctypes.c_int
    ticks = ctypes.WinDLL("kernel32.dll", winmode=0x800).GetTickCount
    ticks.argtypes = []
    ticks.restype = ctypes.c_uint32
    return read, ticks


def _windows():
    read, ticks = _windows_counters()
    info = _LastInput(ctypes.sizeof(_LastInput), 0)
    if not read(ctypes.byref(info)) or not info.tick:
        return None
    # Both clocks wrap every 2**32 ms. An apparent future input tick must
    # never turn into permission for a larger budget.
    elapsed = (ticks() - info.tick) & 0xFFFFFFFF
    return elapsed / 1000 if elapsed < 0x80000000 else None


@cache
def _macos_counter():
    framework = "/System/Library/Frameworks/CoreGraphics.framework/CoreGraphics"
    read = ctypes.CDLL(framework).CGEventSourceSecondsSinceLastEventType
    read.argtypes = [ctypes.c_int32, ctypes.c_uint32]
    read.restype = ctypes.c_double
    return read


def _macos():
    # kCGEventSourceStateCombinedSessionState, kCGAnyInputEventType
    return _macos_counter()(0, 0xFFFFFFFF)


def _linux():
    """Only logind's foreground graphical session. IdleHint can lag actual input."""
    if not (os.environ.get("WAYLAND_DISPLAY") or os.environ.get("DISPLAY")):
        return None
    result = subprocess.run(
        ["/usr/bin/loginctl", "show-session", "self", "--no-pager",
         "-p", "Type", "-p", "Active", "-p", "Remote", "-p", "IdleHint", "-p", "IdleSinceHintMonotonic"],
        stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
        check=True, timeout=0.5, encoding="ascii", env={"LC_ALL": "C"},
    )
    fields = dict(line.split("=", 1) for line in result.stdout.splitlines())
    if (fields.get("Type") not in ("wayland", "x11") or fields.get("Active") != "yes"
            or fields.get("Remote") != "no" or fields.get("IdleHint") not in ("yes", "no")):
        return None
    # Zero means the desktop has yet to supply an idle hint. Its timestamp
    # records the start of the current state, not the last input event.
    since = int(fields.get("IdleSinceHintMonotonic", "0"))
    now = time.monotonic_ns() // 1000
    if not 0 < since <= now:
        return None
    return (now - since) / 1_000_000 if fields["IdleHint"] == "yes" else 0


def _idle_seconds():
    if os.environ.get("SSH_CONNECTION") or os.environ.get("SSH_TTY"):
        return None
    if sys.platform == "win32":
        return _windows()
    if sys.platform == "darwin":
        return _macos()
    if sys.platform == "linux":
        return _linux()
    return None


class Activity:
    """One instance per dispatcher. Only retain the last established state."""

    def __init__(self):
        self._state = "unknown"

    def update(self, mode="auto"):
        if mode in ("active", "idle"):
            self._state = mode
        elif mode == "auto":
            try:
                seconds = _idle_seconds()
            except (OSError, ValueError, AttributeError, ctypes.ArgumentError, subprocess.SubprocessError):
                seconds = None
            # Discard sentinels, NaN and implausible durations. A lost
            # reading does not lift a previously established reduction.
            if type(seconds) not in (int, float) or not 0 <= seconds < 365 * 86400:
                return dict(mode=mode, state="unknown", reduced=self._state == "active")
            if seconds <= _ACTIVE_SECONDS:
                self._state = "active"
            elif seconds >= _IDLE_SECONDS:
                self._state = "idle"
        else:
            raise ValueError("activity mode must be auto, active or idle")
        return dict(mode=mode, state=self._state, reduced=self._state == "active")
