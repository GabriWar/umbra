"""Chrome never outlives the umbra server that started it.

* install_pdeathsig(): Chrome is started with PR_SET_PDEATHSIG = SIGKILL (Linux), so the
  kernel kills it the moment its server process dies, however it ends (SIGKILL, OOM, a
  closed SSH session's SIGHUP). Its renderers and helpers go with it.
  On Windows the same guarantee comes from a job object: Chrome is put in a job that
  kills its processes when the last handle to it closes, i.e. when the server dies.
* abandoned(): the Chrome trees whose server is already gone (from before this fix, or
  another OS): every process from one up to init (or the user's systemd, a subreaper) is a
  Chrome of the same profile. A browser with a live server, busy or idle, always has that
  server (a Python process) in its ancestry, so it never counts.
"""

from __future__ import annotations

import asyncio
import ctypes
import logging
import os
import sys
from pathlib import Path
from typing import Any

log = logging.getLogger("umbra.orphans")

_PR_SET_PDEATHSIG = 1
_SIGKILL = 9
_installed = False


_prctl: Any = None


def _set_pdeathsig() -> None:
    # In the child between fork and exec: one libc call (looked up in the parent).
    _prctl(_PR_SET_PDEATHSIG, _SIGKILL, 0, 0, 0)


def _is_chrome(program: Any, args: tuple[Any, ...] = ()) -> bool:
    # The profile flag catches Chromium browsers with another name (Brave, Edge).
    name = Path(str(program)).name.lower()
    return "chrom" in name or any(str(a).startswith("--user-data-dir=") for a in args)


_JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE = 0x2000
_JOB_OBJECT_EXTENDED_LIMIT_INFORMATION = 9
_PROCESS_TERMINATE = 0x0001
_PROCESS_SET_QUOTA = 0x0100

_kernel32: Any = None
_job: Any = None  # held for the life of the process, never closed


def _create_kill_on_close_job() -> tuple[Any, Any]:
    """(kernel32, job handle). The handle is not inheritable, so this process holds the
    only one and Windows closes it however the process ends."""
    from ctypes import wintypes

    class BasicLimits(ctypes.Structure):
        _fields_ = [("PerProcessUserTimeLimit", ctypes.c_int64),
                    ("PerJobUserTimeLimit", ctypes.c_int64),
                    ("LimitFlags", wintypes.DWORD),
                    ("MinimumWorkingSetSize", ctypes.c_size_t),
                    ("MaximumWorkingSetSize", ctypes.c_size_t),
                    ("ActiveProcessLimit", wintypes.DWORD),
                    ("Affinity", ctypes.c_size_t),
                    ("PriorityClass", wintypes.DWORD),
                    ("SchedulingClass", wintypes.DWORD)]

    class ExtendedLimits(ctypes.Structure):
        _fields_ = [("BasicLimitInformation", BasicLimits),
                    ("IoInfo", ctypes.c_uint64 * 6),
                    ("ProcessMemoryLimit", ctypes.c_size_t),
                    ("JobMemoryLimit", ctypes.c_size_t),
                    ("PeakProcessMemoryUsed", ctypes.c_size_t),
                    ("PeakJobMemoryUsed", ctypes.c_size_t)]

    k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    k32.CreateJobObjectW.restype = wintypes.HANDLE
    k32.CreateJobObjectW.argtypes = [wintypes.LPVOID, wintypes.LPCWSTR]
    k32.SetInformationJobObject.argtypes = [
        wintypes.HANDLE, ctypes.c_int, wintypes.LPVOID, wintypes.DWORD]
    k32.OpenProcess.restype = wintypes.HANDLE
    k32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    k32.AssignProcessToJobObject.argtypes = [wintypes.HANDLE, wintypes.HANDLE]
    k32.CloseHandle.argtypes = [wintypes.HANDLE]

    job = k32.CreateJobObjectW(None, None)
    if not job:
        raise ctypes.WinError(ctypes.get_last_error())
    limits = ExtendedLimits()
    limits.BasicLimitInformation.LimitFlags = _JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
    if not k32.SetInformationJobObject(job, _JOB_OBJECT_EXTENDED_LIMIT_INFORMATION,
                                       ctypes.byref(limits), ctypes.sizeof(limits)):
        err = ctypes.WinError(ctypes.get_last_error())
        k32.CloseHandle(job)
        raise err
    return k32, job


def _add_to_job(pid: int) -> None:
    """Tie `pid`, and whatever it starts from now on, to this process's life."""
    global _kernel32, _job
    if _job is None:
        _kernel32, _job = _create_kill_on_close_job()
    handle = _kernel32.OpenProcess(_PROCESS_SET_QUOTA | _PROCESS_TERMINATE, False, pid)
    if not handle:
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        if not _kernel32.AssignProcessToJobObject(_job, handle):
            raise ctypes.WinError(ctypes.get_last_error())
    finally:
        _kernel32.CloseHandle(handle)


def _install_job() -> None:
    inner = asyncio.create_subprocess_exec

    async def _exec(program: Any, *args: Any, **kwargs: Any) -> Any:
        proc = await inner(program, *args, **kwargs)
        if _is_chrome(program, args):
            try:
                _add_to_job(proc.pid)
            except OSError as e:
                log.warning("chrome %s may outlive this server: %s", proc.pid, e)
        return proc

    asyncio.create_subprocess_exec = _exec  # type: ignore[assignment]


def profile_in_use(udir: str) -> bool:
    """Windows: does a running Chrome own this profile dir?

    Chrome keeps `lockfile` open with delete-on-close, so it is gone as soon as the
    browser is, even after a crash."""
    return os.path.exists(os.path.join(udir, "lockfile"))


def install_pdeathsig() -> None:
    """Wrap asyncio.create_subprocess_exec once: Chrome launches get the death signal.

    Linux; on Windows a job object does the same. Wrapping (not replacing) keeps any other wrapper (the LD_PRELOAD shim's)
    working, and a caller's own preexec_fn is never overridden.
    """
    global _installed, _prctl
    if _installed:
        return
    if sys.platform == "win32":
        _installed = True
        _install_job()
        return
    if not sys.platform.startswith("linux"):
        return
    _installed = True
    _prctl = ctypes.CDLL(None, use_errno=True).prctl
    inner = asyncio.create_subprocess_exec

    async def _exec(program: Any, *args: Any, **kwargs: Any) -> Any:
        if _is_chrome(program, args) and "preexec_fn" not in kwargs:
            kwargs["preexec_fn"] = _set_pdeathsig
        return await inner(program, *args, **kwargs)

    asyncio.create_subprocess_exec = _exec  # type: ignore[assignment]


def abandoned(parent: dict[int, int], data_dir: dict[int, str], comm: dict[int, str]) -> list[int]:
    """The pids of Chrome trees whose server is gone.

    parent: pid -> ppid; data_dir: Chrome pid -> its --user-data-dir; comm: pid -> process
    name (for the subreaper check). A Chrome is abandoned when, walking up, every process
    is a Chrome of the same profile until init (pid 1) or a `systemd` subreaper.
    """
    out = []
    for pid, udir in data_dir.items():
        cur, ok, seen = parent.get(pid, 0), False, set()
        while cur not in seen:
            seen.add(cur)
            if cur <= 1 or comm.get(cur) == "systemd":
                ok = True
                break
            if data_dir.get(cur) != udir:
                break
            cur = parent.get(cur, 0)
        if ok:
            out.append(pid)
    return out
