"""The server must start, and headed Chrome must launch, without os.getuid.

Windows has neither os.getuid nor asyncio unix sockets. The vault unlock
channel is optional there, and there is no X/Wayland display to look for.
No real Chrome.
"""

from __future__ import annotations

import os

import pytest

from umbra import browser, server
from umbra.vault import unlock


@pytest.fixture
def no_getuid(monkeypatch):
    monkeypatch.delattr(os, "getuid", raising=False)


def test_socket_dir_raises_oserror_without_getuid(no_getuid):
    with pytest.raises(OSError, match="unix sockets"):
        unlock.socket_dir()


async def test_server_lifespan_starts_without_unlock_channel(no_getuid):
    entered = False
    async with server._lifespan(None):
        entered = True
    assert entered


def test_ensure_display_is_a_noop_on_windows(no_getuid, monkeypatch):
    for var in ("DISPLAY", "WAYLAND_DISPLAY", "XDG_RUNTIME_DIR"):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setattr(browser.os, "name", "nt")
    browser._ensure_display()
    assert "DISPLAY" not in os.environ
    assert "WAYLAND_DISPLAY" not in os.environ
