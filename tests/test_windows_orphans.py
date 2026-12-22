"""Windows: Chrome dies with its server, and only unused profile dirs are removed.

No real Chrome.
"""

from __future__ import annotations

import os
import subprocess
import sys
import textwrap
import time

import pytest

from umbra import server
from umbra.orphans import _is_chrome

windows_only = pytest.mark.skipif(sys.platform != "win32", reason="job objects are Windows")


@pytest.mark.parametrize("program,args,want", [
    (r"/opt/chrome", (), True),
    ("/usr/bin/chromium", (), True),
    ("/usr/bin/brave", ("--user-data-dir=/tmp/uc_x",), True),
    ("msedge.exe", ("--no-first-run", "--user-data-dir=x"), True),
    ("cloudflared", ("tunnel",), False),
])
def test_is_chrome_knows_renamed_chromium_browsers(program, args, want):
    assert _is_chrome(program, args) is want


@windows_only
def test_browser_dies_when_its_server_is_killed(tmp_path):
    import ctypes
    from ctypes import wintypes

    k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    k32.OpenProcess.restype = wintypes.HANDLE
    k32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    k32.WaitForSingleObject.argtypes = [wintypes.HANDLE, wintypes.DWORD]
    k32.TerminateProcess.argtypes = [wintypes.HANDLE, wintypes.UINT]
    k32.CloseHandle.argtypes = [wintypes.HANDLE]
    synchronize, terminate, timed_out = 0x00100000, 0x0001, 0x102

    pidfile = tmp_path / "pid"
    # The "server" starts a stand-in browser (recognized by its profile flag), reports
    # its pid and waits.
    srv = subprocess.Popen([sys.executable, "-c", textwrap.dedent(f"""
        import asyncio, sys
        from umbra.orphans import install_pdeathsig
        install_pdeathsig()
        async def main():
            p = await asyncio.create_subprocess_exec(
                sys.executable, "-c", "import time; time.sleep(60)", "--user-data-dir=x")
            open({str(pidfile)!r}, "w").write(str(p.pid))
            await asyncio.sleep(60)
        asyncio.run(main())
    """)])
    child = None
    try:
        for _ in range(400):
            if pidfile.exists() and pidfile.read_text():
                break
            time.sleep(0.05)
        child = k32.OpenProcess(synchronize | terminate, False, int(pidfile.read_text()))
        assert child
        assert k32.WaitForSingleObject(child, 200) == timed_out  # running
        srv.kill()  # TerminateProcess: no cleanup code runs
        assert k32.WaitForSingleObject(child, 5000) == 0, "the browser outlived its server"
    finally:
        srv.kill()
        if child:
            k32.TerminateProcess(child, 1)
            k32.CloseHandle(child)


def test_only_old_unlocked_profiles_are_removed(tmp_path, monkeypatch):
    prefix = str(tmp_path / "uc_")
    old = time.time() - 3600
    for name, locked, mtime in (("live", True, old), ("stale", False, old),
                                ("starting", False, time.time())):
        os.mkdir(prefix + name)
        if locked:
            open(os.path.join(prefix + name, "lockfile"), "w").close()
        os.utime(prefix + name, (mtime, mtime))
    monkeypatch.setattr(server, "_UC_PREFIX", prefix)
    monkeypatch.setattr(server.sys, "platform", "win32")
    assert server._kill_orphan_chromes() == {"killed_pids": [], "removed_dirs": [prefix + "stale"]}
    assert sorted(os.listdir(tmp_path)) == ["uc_live", "uc_starting"]
