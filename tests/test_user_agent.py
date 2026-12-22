"""The UA string and UA-CH metadata must name the OS Chrome really runs on.

No real Chrome.
"""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from umbra import browser


def test_windows(monkeypatch):
    monkeypatch.setattr(browser.sys, "platform", "win32")
    monkeypatch.setattr(browser.sys, "getwindowsversion",
                        lambda: SimpleNamespace(build=26100), raising=False)
    assert "(Windows NT 10.0; Win64; x64)" in browser._build_ua("150.0.1.2")
    meta = browser._ua_metadata("150.0.1.2")
    assert (meta["platform"], meta["platformVersion"]) == ("Windows", "19.0.0")


def test_linux_is_unchanged(monkeypatch):
    monkeypatch.setattr(browser.sys, "platform", "linux")
    assert "(X11; Linux x86_64)" in browser._build_ua("150.0.1.2")
    meta = browser._ua_metadata("150.0.1.2")
    assert (meta["platform"], meta["platformVersion"]) == ("Linux", "6.8.0")


@pytest.mark.parametrize("build,want", [
    (19045, "10.0.0"),   # Windows 10 22H2
    (22000, "14.0.0"),   # Windows 11 21H2
    (22631, "15.0.0"),   # Windows 11 23H2
    (26100, "19.0.0"),   # Windows 11 24H2
])
def test_windows_platform_version(build, want):
    assert browser._windows_platform_version(build) == want


def test_stock_chrome_version_is_read_on_windows(monkeypatch):
    # chrome_path is None for the stock browser: look up the exe nodriver will launch.
    monkeypatch.setattr(browser.os, "name", "nt")
    monkeypatch.setattr(browser.uc.core.config, "find_chrome_executable",
                        lambda: r"C:\chrome\chrome.exe")
    monkeypatch.setattr(browser, "_windows_exe_version",
                        lambda path: "150.0.1.2" if path == r"C:\chrome\chrome.exe" else None)
    assert browser._detect_chrome_version(None) == "150.0.1.2"
