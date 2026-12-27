"""A Chrome slower than nodriver's ~3s port wait still connects; a failed one leaves nothing behind."""

from __future__ import annotations

import os
import shutil
import sys
import time

import pytest

from umbra import browser as browser_mod
from umbra.browser import StealthBrowser, StealthOptions

CHROME = shutil.which("google-chrome-stable") or shutil.which("chromium")

pytestmark = pytest.mark.skipif(sys.platform == "win32", reason="the fake Chrome is a #! script")


@pytest.fixture(autouse=True)
def _use_the_fake_chrome(monkeypatch):
    # CI sets UMBRA_NO_CLOAK, which wins over chromium=<path>.
    monkeypatch.delenv("UMBRA_NO_CLOAK", raising=False)


def _fake_chrome(tmp_path, body: str) -> str:
    fake = tmp_path / "chrome"
    fake.write_text(
        '#!/bin/sh\n[ "$1" = --version ] && echo "Google Chrome 146.0.7680.177" && exit 0\n'
        f"echo $$ > {tmp_path}/pid\n{body}\n"
    )
    fake.chmod(0o755)
    return str(fake)


@pytest.mark.skipif(CHROME is None, reason="needs an installed Chrome")
async def test_slow_chrome_still_connects(tmp_path):
    b = StealthBrowser(StealthOptions(
        headless=True, chromium=_fake_chrome(tmp_path, f'sleep 5\nexec "{CHROME}" "$@"')))
    try:
        await b.start()
        tab = await b.new_tab()
        assert await tab.evaluate("1 + 1") == 2
        assert b.is_alive()
        assert b._browser._process_pid == int((tmp_path / "pid").read_text())
    finally:
        await b.stop()


@pytest.mark.parametrize("body, message", [
    ("exit 7", "exited with code 7"),
    ("exec sleep 60", "did not open its debug port"),
])
async def test_failed_launch_says_why_and_cleans_up(tmp_path, monkeypatch, body, message):
    monkeypatch.setattr(browser_mod, "_LAUNCH_TIMEOUT", 1.0)
    b = StealthBrowser(StealthOptions(headless=True, chromium=_fake_chrome(tmp_path, body)))
    profiles = []
    real = browser_mod._start_chrome

    async def spy(browser):
        profiles.append(browser.config.user_data_dir)
        await real(browser)

    monkeypatch.setattr(browser_mod, "_start_chrome", spy)
    t = time.monotonic()
    with pytest.raises(RuntimeError, match=message):
        await b.start()
    assert time.monotonic() - t < 15
    assert not os.path.exists(profiles[0])
    with pytest.raises(ProcessLookupError):
        os.kill(int((tmp_path / "pid").read_text()), 0)
