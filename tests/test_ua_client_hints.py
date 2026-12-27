"""UA client hints: the CDP override is really sent, and names Chrome's own brands.

No real Chrome.
"""

from __future__ import annotations

import logging

import pytest

from umbra import browser


def test_brands_match_chrome_159():
    # As reported by an unmodified Chrome 159.0.8154.112.
    brands, full = browser._ua_brands("159.0.8154.112")
    assert [(b["brand"], b["version"]) for b in brands] == [
        ("Google Chrome", "159"), ("Not/A)Brand", "8"), ("Chromium", "159")]
    assert [(b["brand"], b["version"]) for b in full] == [
        ("Google Chrome", "159.0.8154.112"), ("Not/A)Brand", "8.0.0.0"),
        ("Chromium", "159.0.8154.112")]


@pytest.mark.parametrize("major", range(140, 152))  # every order and placeholder
def test_each_brand_appears_once(major):
    brands, _ = browser._ua_brands(f"{major}.0.1.2")
    names = [b["brand"] for b in brands]
    assert len(names) == 3 and {"Google Chrome", "Chromium"} < set(names)


class FakeTab:
    def __init__(self, fail: bool = False):
        self.sent: list[dict] = []
        self.fail = fail

    async def send(self, command):
        request = next(command)
        if self.fail and request["method"] == "Network.setUserAgentOverride":
            raise RuntimeError("boom")
        self.sent.append(request)

    def add_handler(self, *_args, **_kwargs):
        pass

    def overrides(self):
        return [r["params"] for r in self.sent if r["method"] == "Network.setUserAgentOverride"]


def make_browser(monkeypatch, **options):
    async def no_payload(*_args, **_kwargs):
        return ""

    monkeypatch.setattr(browser, "install_stealth", no_payload)
    b = browser.StealthBrowser(browser.StealthOptions(**options))
    b._chrome_version = "159.0.8154.112"
    b._ua = options.get("user_agent") or browser._build_ua(b._chrome_version)
    b._ua_meta = browser._ua_metadata(b._chrome_version)
    return b


async def test_override_carries_the_full_metadata(monkeypatch):
    b, tab = make_browser(monkeypatch), FakeTab()
    await b._configure_tab(tab)
    (params,) = tab.overrides()
    sent = params["userAgentMetadata"]
    assert {k: sent[k] for k in b._ua_meta} == b._ua_meta
    assert params["acceptLanguage"] == "en-US,en"  # Chrome appends the q-values


async def test_custom_user_agent_gets_no_local_metadata(monkeypatch):
    b, tab = make_browser(monkeypatch, user_agent="Custom/1.0"), FakeTab()
    await b._configure_tab(tab)
    assert tab.overrides() == []


async def test_failure_is_logged(monkeypatch, caplog):
    b, tab = make_browser(monkeypatch), FakeTab(fail=True)
    with caplog.at_level(logging.WARNING, logger="umbra.browser"):
        await b._configure_tab(tab)
    assert "UA client hints" in caplog.text
