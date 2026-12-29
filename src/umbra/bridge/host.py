"""Native messaging host: Chrome launches it, umbra servers connect to it.

    umbra server(s) ──CDP over ws──▶ this process ──stdin/stdout──▶ extension

chrome.debugger exposes one tab at a time and has no browser-level target, so
this process plays that part: it answers the `Target.*` calls nodriver makes
and passes every page-level command through untouched.

Access control: Chrome only starts the host for our extension id, and the
websocket needs the token from a 0600 file in ~/.umbra/bridge. Connections
that carry an Origin header (any web page) are refused.

Run as a plain script (see umbra.bridge.install): stdlib + websockets only,
and nothing may print to stdout, which belongs to Chrome.
"""

from __future__ import annotations

import asyncio
import contextlib
import hmac
import itertools
import json
import os
import secrets
import shutil
import struct
import sys
import threading
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlsplit

from websockets.asyncio.server import serve
from websockets.exceptions import ConnectionClosed

# Chrome drops a host → extension message over 1 MiB. Escaping can double a
# chunk's length, hence the margin.
CHUNK = 500_000
MAX_WS = 2**28
# What Page.captureScreenshot says about a page that has no layout yet.
LOADING_ERRORS = ("Not attached to an active page", "Cannot take screenshot with 0 ")


class BridgeError(Exception):
    pass


class Extension:
    """Request/response + events over Chrome's native messaging framing."""

    def __init__(self) -> None:
        self._ids = itertools.count(1)
        self._pending: dict[int, asyncio.Future] = {}
        self._partial = ""
        self.on_event: Any = None
        self.closed = asyncio.Event()

    def start(self) -> None:
        loop = asyncio.get_running_loop()

        def read() -> None:
            stdin = sys.stdin.buffer
            while len(head := stdin.read(4)) == 4:
                frame = json.loads(stdin.read(struct.unpack("=I", head)[0]))
                loop.call_soon_threadsafe(self._on_frame, frame)
            loop.call_soon_threadsafe(self.closed.set)

        threading.Thread(target=read, daemon=True).start()

    def _on_frame(self, frame: dict[str, Any]) -> None:
        self._partial += frame["part"]
        if not frame["last"]:
            return
        text, self._partial = self._partial, ""
        msg = json.loads(text)
        if "event" in msg:
            self.on_event(msg)
            return
        future = self._pending.pop(msg["id"], None)
        if future is None or future.done():
            return
        if "error" in msg:
            future.set_exception(BridgeError(msg["error"]))
        else:
            future.set_result(msg["result"])

    async def call(self, op: str, **args: Any) -> Any:
        msg_id = next(self._ids)
        future = self._pending[msg_id] = asyncio.get_running_loop().create_future()
        text = json.dumps({"id": msg_id, "op": op, "args": args})
        out = sys.stdout.buffer
        for i in range(0, len(text), CHUNK):
            frame = json.dumps({"part": text[i:i + CHUNK], "last": i + CHUNK >= len(text)}).encode()
            out.write(struct.pack("=I", len(frame)) + frame)
        out.flush()
        return await future


class Client:
    """One umbra browser. nodriver opens a socket per tab; they share this."""

    def __init__(self, title: str) -> None:
        self.title = title
        self.queues: set[asyncio.Queue] = set()
        self.tabs: dict[int, bool] = {}  # tab id → True when umbra opened it
        self.sessions: dict[str, tuple[asyncio.Queue, int | None]] = {}
        self.download_dir: str | None = None
        self.downloads: set[str] = set()  # urls this client's tabs started


class Relay:
    def __init__(self, ext: Extension) -> None:
        self.ext = ext
        ext.on_event = self.on_event
        self.clients: dict[str, Client] = {}

    # ── extension → umbra ────────────────────────────────────────────

    def _emit(self, client: Client, tab_id: int, method: str, params: Any) -> None:
        for sid, (queue, tid) in client.sessions.items():
            if tid == tab_id:
                queue.put_nowait({"method": method, "params": params or {}, "sessionId": sid})

    def on_event(self, msg: dict[str, Any]) -> None:
        if msg["event"] == "download":
            for client in self.clients.values():
                started = client.downloads & set(msg["urls"])
                if started and client.download_dir:
                    client.downloads -= started
                    self._move_download(Path(msg["path"]), Path(client.download_dir))
            return
        tab_id = msg["tabId"]
        client = next((c for c in self.clients.values() if tab_id in c.tabs), None)
        if client is None:
            return
        if msg["event"] == "cdp":
            if msg["method"] == "Page.downloadWillBegin":
                client.downloads.add(msg["params"]["url"])
            self._emit(client, tab_id, msg["method"], msg.get("params"))
        elif msg["event"] == "detached":
            self._forget(client, tab_id)

    @staticmethod
    def _move_download(src: Path, folder: Path) -> None:
        dest = folder / src.name
        for n in itertools.count(1):
            if not dest.exists():
                break
            dest = folder / f"{src.stem} ({n}){src.suffix}"
        shutil.move(src, dest)

    @staticmethod
    def _forget(client: Client, tab_id: int) -> None:
        client.tabs.pop(tab_id, None)
        for sid in [s for s, (_, t) in client.sessions.items() if t == tab_id]:
            del client.sessions[sid]

    # ── umbra → extension ────────────────────────────────────────────

    async def _infos(self, client: Client | None = None) -> list[dict[str, Any]]:
        return [
            {"targetId": str(t["tabId"]), "type": "page", "title": t["title"], "url": t["url"],
             "attached": any(t["tabId"] in c.tabs for c in self.clients.values()),
             "canAccessOpener": False}
            for t in await self.ext.call("tabs")
            if client is None or t["tabId"] in client.tabs
        ]

    async def _release(self, client: Client, tab_id: int) -> None:
        """Close a tab umbra opened; only let go of one the user opened."""
        ours = client.tabs.get(tab_id)
        if ours is None:
            return
        self._forget(client, tab_id)
        await self.ext.call("close" if ours else "detach", tabId=tab_id)

    def _owned(self, client: Client, target_id: str) -> int:
        tab_id = int(target_id)
        if tab_id not in client.tabs:
            raise BridgeError(f"tab {target_id} is closed or was released (the user can end "
                              "debugging from Chrome's bar)")
        return tab_id

    async def _attach(self, client: Client, tab_id: int, *, ours: bool) -> None:
        if any(tab_id in c.tabs for c in self.clients.values()):
            raise BridgeError(f"tab {tab_id} is already driven by umbra")
        client.tabs[tab_id] = ours
        try:
            await self.ext.call("attach", tabId=tab_id)
        except BridgeError:
            self._forget(client, tab_id)
            raise

    async def handle(self, client: Client, queue: asyncio.Queue, method: str,
                     params: dict[str, Any], sid: str | None) -> Any:
        if method == "Target.attachToBrowserTarget":
            sid = secrets.token_hex(16)
            client.sessions[sid] = (queue, None)
            queue.put_nowait({"method": "Target.attachedToTarget", "params": {
                "sessionId": sid, "waitingForDebugger": False,
                "targetInfo": {"targetId": "browser", "type": "browser", "title": "", "url": "",
                               "attached": True, "canAccessOpener": False}}})
            return {"sessionId": sid}
        if method == "Target.attachToTarget":
            tab_id = self._owned(client, params["targetId"])
            sid = secrets.token_hex(16)
            client.sessions[sid] = (queue, tab_id)
            return {"sessionId": sid}
        if method == "Target.detachFromTarget":
            client.sessions.pop(params.get("sessionId", ""), None)
            return {}
        if method == "Target.getTargets":
            return {"targetInfos": await self._infos(client)}
        if method == "Target.getTargetInfo":
            for info in await self._infos(client):
                if info["targetId"] == params.get("targetId"):
                    return {"targetInfo": info}
            raise BridgeError(f"no tab {params.get('targetId')}")
        if method == "Target.createTarget":
            tab_id = (await self.ext.call("open", title=client.title))["tabId"]
            try:
                await self._attach(client, tab_id, ours=True)
            except BridgeError:
                await self.ext.call("close", tabId=tab_id)
                raise
            if params.get("url", "about:blank") != "about:blank":
                await self.ext.call("cdp", tabId=tab_id, method="Page.navigate",
                                    params={"url": params["url"]})
            return {"targetId": str(tab_id)}
        if method == "Target.closeTarget":
            await self._release(client, int(params["targetId"]))
            return {"success": True}
        if method == "Target.activateTarget":
            await self.ext.call("activate", tabId=self._owned(client, params["targetId"]))
            return {}
        if method == "Browser.setDownloadBehavior":
            # chrome.debugger has no Browser domain, so finished downloads are
            # moved out of the user's download folder instead.
            client.download_dir = params.get("downloadPath")
            return {}
        # Not CDP: umbra's own calls for tabs the user already has open.
        if method == "Umbra.listTabs":
            return {"targetInfos": await self._infos()}
        if method == "Umbra.adoptTab":
            await self._attach(client, int(params["targetId"]), ours=False)
            return {}
        if method.startswith(("Target.", "Browser.")):
            raise BridgeError(f"{method} is not available through the extension")

        tab_id = client.sessions.get(sid or "", (None, None))[1]
        if tab_id is None:
            raise BridgeError("this tab is closed or was released (the user can end "
                              "debugging from Chrome's bar)")
        if method == "Network.clearBrowserCookies":
            return await self._clear_site_cookies(tab_id)
        if method == "Page.captureScreenshot":
            return await self._capture(tab_id, params)
        return await self.ext.call("cdp", tabId=tab_id, method=method, params=params)

    async def _capture(self, tab_id: int, params: dict[str, Any]) -> Any:
        """In a background tab Chrome leaves every other capture waiting for a
        frame that never comes, until another capture asks for one. So ask
        again when there is no answer, or when the page is still loading."""
        shots: set[asyncio.Task] = set()
        try:
            for wait_s in (0.5, 0.5, 1, 2, 4, None):
                shots.add(asyncio.create_task(self.ext.call(
                    "cdp", tabId=tab_id, method="Page.captureScreenshot", params=params)))
                done, shots = await asyncio.wait(
                    shots, timeout=wait_s, return_when=asyncio.FIRST_COMPLETED)
                for shot in done:
                    error = shot.exception()
                    if error is None:
                        return shot.result()
                    if wait_s is None or not any(t in str(error) for t in LOADING_ERRORS):
                        raise error
                    await asyncio.sleep(0.2)
        finally:
            for shot in shots:
                shot.cancel()

    async def _clear_site_cookies(self, tab_id: int) -> dict[str, Any]:
        """Only the current page's cookies: the real call would log the user
        out of every site in their own Chrome."""
        found = await self.ext.call("cdp", tabId=tab_id, method="Network.getCookies", params={})
        for c in found["cookies"]:
            keys = [k for k in ("name", "domain", "path", "partitionKey") if k in c]
            await self.ext.call("cdp", tabId=tab_id, method="Network.deleteCookies",
                                params={k: c[k] for k in keys})
        return {}

    async def _answer(self, client: Client, queue: asyncio.Queue, msg: dict[str, Any]) -> None:
        reply: dict[str, Any] = {"id": msg["id"]}
        if "sessionId" in msg:
            reply["sessionId"] = msg["sessionId"]
        try:
            reply["result"] = await self.handle(client, queue, msg["method"],
                                                msg.get("params") or {}, msg.get("sessionId"))
        except Exception as e:  # noqa: BLE001 — every request needs an answer
            reply["error"] = {"code": -32000, "message": str(e) or repr(e)}
        queue.put_nowait(reply)

    async def serve_client(self, ws: Any, client_id: str, title: str) -> None:
        client = self.clients.setdefault(client_id, Client(title))
        queue: asyncio.Queue = asyncio.Queue()
        client.queues.add(queue)

        async def pump() -> None:
            with contextlib.suppress(ConnectionClosed):
                while True:
                    await ws.send(json.dumps(await queue.get()))

        pump_task = asyncio.create_task(pump())
        tasks: set[asyncio.Task] = set()
        try:
            async for raw in ws:
                # One task per command: an evaluate blocked on a dialog must
                # not hold up the command that answers the dialog.
                task = asyncio.create_task(self._answer(client, queue, json.loads(raw)))
                tasks.add(task)
                task.add_done_callback(tasks.discard)
        except ConnectionClosed:
            pass
        finally:
            pump_task.cancel()
            client.queues.discard(queue)
            for sid in [s for s, (q, _) in client.sessions.items() if q is queue]:
                del client.sessions[sid]
            if not client.queues:
                self.clients.pop(client_id, None)
                for tab_id in list(client.tabs):
                    with contextlib.suppress(BridgeError):
                        await self._release(client, tab_id)


async def main() -> None:
    ext = Extension()
    relay = Relay(ext)
    token = secrets.token_urlsafe(32)

    async def on_ws(ws: Any) -> None:
        url = urlsplit(ws.request.path)
        query = parse_qs(url.query)
        if not hmac.compare_digest(url.path.encode(), f"/{token}".encode()):
            await ws.close(1008, "bad token")
            return
        await relay.serve_client(ws, query["client"][0], query["title"][0])

    ext.start()
    folder = Path.home() / ".umbra" / "bridge"
    folder.mkdir(parents=True, exist_ok=True)
    record = folder / f"{os.getpid()}.json"
    async with serve(on_ws, "127.0.0.1", 0, origins=[None], max_size=MAX_WS,
                     ping_timeout=None) as server:
        port = server.sockets[0].getsockname()[1]
        fd = os.open(record, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w") as f:
            json.dump({"url": f"ws://127.0.0.1:{port}/{token}"}, f)
        try:
            await ext.closed.wait()
        finally:
            record.unlink(missing_ok=True)


if __name__ == "__main__":
    asyncio.run(main())
