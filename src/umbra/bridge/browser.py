"""StealthBrowser that drives the user's own running Chrome."""

from __future__ import annotations

import asyncio
import contextlib
import json
import secrets
from collections import deque
from pathlib import Path
from typing import Any
from urllib.parse import urlencode, urlsplit

import nodriver as uc

from umbra.browser import StealthBrowser


async def _find_host() -> str:
    """URL of the newest live native host. Drops records of dead ones."""
    folder = Path.home() / ".umbra" / "bridge"
    for record in sorted(folder.glob("*.json"), key=lambda p: p.stat().st_mtime, reverse=True):
        url = json.loads(record.read_text())["url"]
        parts = urlsplit(url)
        try:
            _, writer = await asyncio.open_connection(parts.hostname, parts.port)
        except OSError:
            record.unlink(missing_ok=True)
            continue
        writer.close()
        return url
    raise RuntimeError(
        "no Chrome with the umbra extension is running. Run `python -m umbra extension install` "
        "once, load the folder it prints in chrome://extensions, then retry")


def _call(method: str, **params: Any) -> Any:
    """A bridge-only command, in the generator shape nodriver's send() takes."""
    return (yield {"method": method, "params": params})


class ExtensionBrowser(StealthBrowser):
    async def start(self) -> uc.Browser:
        url = await _find_host()
        parts = urlsplit(url)
        # Placeholders: nodriver would otherwise look for a Chrome binary and
        # create a temp profile, and nothing is launched here.
        browser = uc.Browser(uc.Config(
            browser_executable_path="extension", user_data_dir="extension",
            host=parts.hostname, port=parts.port))
        browser.websocket_url = f"{url}?" + urlencode({
            "client": secrets.token_hex(8), "title": self.options.tab_group or "umbra"})
        await browser.attach()
        self._browser = browser
        return browser

    def is_alive(self) -> bool:
        b = self._browser
        return b is not None and b.socket is not None and b.socket.close_code is None

    async def user_tabs(self) -> list[dict[str, Any]]:
        return (await self.browser.send(_call("Umbra.listTabs")))["targetInfos"]

    async def adopt(self, target_id: str) -> Any:
        """Drive a tab the user already has open, without reloading it."""
        await self.browser.send(_call("Umbra.adoptTab", targetId=target_id))
        await self.browser.update_targets()
        tab = next(t for t in self.browser.tabs if t.target.target_id == target_id)
        await tab.attach()
        await self._configure_tab(tab)
        self._tabs.append(tab)
        return tab

    async def _configure_tab(self, tab: Any) -> None:
        # No stealth payload and no UA/locale overrides: this is a real Chrome
        # with a real identity, and faking either would only add tells.
        # Focus emulation: tabs open in the background so the user keeps their
        # focus, and Chrome freezes rendering (screenshots, rAF) in those.
        await tab.send(uc.cdp.emulation.set_focus_emulation_enabled(enabled=True))
        if self.options.timezone:
            await tab.send(uc.cdp.emulation.set_timezone_override(timezone_id=self.options.timezone))
        if self.options.block_trackers or self.options.block_resources:
            await self._wire_blocking(tab)
        tab._umbra_logs = deque(maxlen=200)
        tab._umbra_requests = deque(maxlen=200)
        await self._wire_observers(tab)

    async def stop(self) -> None:
        """Disconnect. The host then closes the tabs umbra opened and lets go of
        the user's own; Chrome itself keeps running."""
        browser, self._browser = self._browser, None
        if browser is None:
            return
        for conn in {id(c): c for c in [*self._tabs, *browser.targets, browser]}.values():
            with contextlib.suppress(Exception):
                await conn.aclose()
        self._tabs.clear()
