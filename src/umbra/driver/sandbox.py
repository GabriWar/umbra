"""Runs `route_handler` functions away from the page they intercept.

The handlers live in a hidden page of their own: the site can't see or tamper
with them, they survive its navigations, and a site blocked on a synchronous
request can still be answered. Nothing it requests is ever sent, so what a
handler sees only leaves through its return value.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
from typing import Any
from urllib.parse import quote

import nodriver as uc

_PAGE = "data:text/html," + quote(
    """<meta http-equiv="Content-Security-Policy" content="default-src 'none'; webrtc 'block'">"""
    "<title>umbra route handler</title>")


class HandlerError(Exception):
    pass


class HandlerSandbox:
    def __init__(self, tab: Any) -> None:
        self.tab = tab
        self._page: Any = None
        self._lock = asyncio.Lock()

    async def _open(self) -> Any:
        async with self._lock:
            if self._page is None:
                # _attach=True: a browser-level call. A hidden page lives as long
                # as the socket that asked for it, so it goes away with the tab.
                self._target = await self.tab.send(
                    uc.cdp.target.create_target(_PAGE, hidden=True), _attach=True)
                page = uc.core.connection.Connection(target=self._target, parent=self.tab)
                # Handlers defined before it has loaded would vanish when it does.
                for _ in range(200):
                    ready, _ = await page.send(uc.cdp.runtime.evaluate(
                        "location.protocol === 'data:' && document.readyState === 'complete'"))
                    if ready.value:
                        break
                    await asyncio.sleep(0.02)
                else:
                    raise HandlerError("the handler page did not load")
                # Pauses every request, and nobody resumes them. The CSP alone
                # would still let the page navigate itself somewhere.
                await page.send(uc.cdp.fetch.enable())
                self._page = page
            return self._page

    async def close(self) -> None:
        page, self._page = self._page, None
        if page is not None:
            with contextlib.suppress(Exception):
                await self.tab.send(uc.cdp.target.close_target(self._target), _attach=True)
            with contextlib.suppress(Exception):
                await page.aclose()

    async def _eval(self, expression: str, timeout_ms: int) -> Any:
        page = await self._open()
        try:
            result, error = await asyncio.wait_for(page.send(uc.cdp.runtime.evaluate(
                expression, return_by_value=True, await_promise=True,
                # Ends a loop that never yields; the outer wait covers the rest.
                timeout=uc.cdp.runtime.TimeDelta(timeout_ms))), timeout_ms / 1000 + 1)
        except (asyncio.TimeoutError, uc.core.connection.ProtocolException) as e:
            raise HandlerError(f"no answer within {timeout_ms} ms") from e
        if error is not None:
            thrown = error.exception and error.exception.description
            raise HandlerError((thrown or error.text).splitlines()[0])
        return result.value

    async def define(self, handler_id: str, source: str) -> None:
        """Compile `source`. Raises HandlerError when it is not a function."""
        kind = await self._eval(
            f"(() => {{ const fn = ({source}\n); (globalThis.handlers ??= {{}})[{json.dumps(handler_id)}]"
            " = {fn, state: {}}; return typeof fn; })()", 5000)
        if kind != "function":
            raise HandlerError(f"js must be a function, got {kind}")

    async def call(self, handler_id: str, request: dict[str, Any],
                   response: dict[str, Any] | None, timeout_ms: int) -> dict[str, Any] | None:
        """The handler's decision, or None to leave the request alone."""
        raw = await self._eval(
            f"(async () => {{ const h = handlers[{json.dumps(handler_id)}]; return JSON.stringify("
            f"await h.fn({json.dumps(request)}, {json.dumps(response)}, h.state) ?? null); }})()",
            timeout_ms)
        decision = json.loads(raw)
        if decision is not None and not isinstance(decision, dict):
            raise HandlerError(f"must return an object or null, got {raw[:80]}")
        return decision
