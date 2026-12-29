"""One userspace tailscaled per browser, sending its traffic out of an exit node.

Needs no root and leaves the machine's own Tailscale alone: each browser joins
the tailnet as a short-lived device of its own and is reached over a local
SOCKS5 port. Chrome sends it hostnames, and the exit node resolves them.

UMBRA_TS_AUTHKEY       auth key (reusable + ephemeral), or file:/path/to/it
UMBRA_TS_LOGIN_SERVER  control server, for headscale
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import os
import re
import shutil
import socket
import sys
import tempfile
from pathlib import Path
from typing import Any

from umbra import orphans


log = logging.getLogger("umbra.tailscale")


class TailscaleError(RuntimeError):
    pass


def _binaries() -> tuple[str, str]:
    daemon = shutil.which("tailscaled")
    if sys.platform == "win32" or daemon is None:
        raise TailscaleError("exit_node needs tailscaled and tailscale installed (Linux or macOS)")
    # The one shipped with the daemon: another `tailscale` in PATH may be a wrapper.
    sibling = Path(daemon).with_name("tailscale")
    cli = str(sibling) if sibling.exists() else shutil.which("tailscale")
    if cli is None:
        raise TailscaleError("tailscaled is installed but the tailscale command is not")
    return daemon, cli


class ExitNode:
    def __init__(self, node: str, browser_id: str) -> None:
        self.node = node
        self.hostname = "umbra-" + (re.sub(r"[^a-z0-9]+", "-", browser_id.lower()).strip("-")[:40] or "browser")
        self._dir: Path | None = None
        self._daemon: asyncio.subprocess.Process | None = None
        self._cli = ""
        self._watcher: asyncio.Task[None] | None = None
        self.proxy = ""  # set by start()

    def is_alive(self) -> bool:
        return self._daemon is not None and self._daemon.returncode is None

    async def start(self) -> None:
        """Join and switch to the exit node. Returns only once it carries the
        traffic: without one, tailscaled uses this machine's own address."""
        key = os.environ.get("UMBRA_TS_AUTHKEY")
        if not key:
            raise TailscaleError(
                "exit_node needs an auth key: the user creates a reusable, ephemeral one in the "
                "Tailscale admin console and sets UMBRA_TS_AUTHKEY (the key, or file:/path) in "
                "the umbra server's environment")
        daemon, self._cli = _binaries()
        self._dir = Path(tempfile.mkdtemp(prefix="umbra-ts-"))
        try:
            await self._connect(daemon, key)
        except BaseException:
            await self.stop()
            raise

    async def _connect(self, daemon: str, key: str) -> None:
        assert self._dir is not None
        if not key.startswith("file:"):
            # Not on the command line, where every local user could read it.
            path = self._dir / "authkey"
            path.touch(0o600)
            path.write_text(key)
            key = f"file:{path}"
        with socket.socket() as s:
            s.bind(("127.0.0.1", 0))
            port = s.getsockname()[1]
        with open(self._dir / "log", "wb") as log:
            self._daemon = await asyncio.create_subprocess_exec(
                daemon, "--tun=userspace-networking", f"--socks5-server=127.0.0.1:{port}",
                "--state=mem:", f"--statedir={self._dir}", f"--socket={self._dir}/sock",
                "--port=0", "--no-logs-no-support", stdout=log, stderr=log,
                stdin=asyncio.subprocess.DEVNULL,
                # Linux: it goes when this server goes, however that ends.
                **({"preexec_fn": orphans._set_pdeathsig} if orphans._prctl else {}))
        for _ in range(100):
            if (self._dir / "sock").exists() or not self.is_alive():
                break
            await asyncio.sleep(0.1)
        if not self.is_alive():
            raise TailscaleError(f"tailscaled did not start: {self._log_tail()}")

        login = os.environ.get("UMBRA_TS_LOGIN_SERVER")
        # Shields up: userspace mode hands incoming connections from the tailnet
        # to this machine's localhost.
        await self._run("up", "--shields-up", f"--auth-key={key}", f"--hostname={self.hostname}", "--timeout=45s",
                        *([f"--login-server={login}"] if login else []))
        (self._dir / "authkey").unlink(missing_ok=True)
        try:
            await self._run("set", f"--exit-node={self.node}")
        except TailscaleError as e:
            raise TailscaleError(f"{e}. Exit nodes here: {await self._available()}") from None
        for _ in range(60):
            if (await self._carrier()).get("Online"):
                self._watcher = asyncio.create_task(self._watch())
                self.proxy = f"socks5://127.0.0.1:{port}"
                return
            await asyncio.sleep(0.5)
        raise TailscaleError(f"exit node {self.node!r} is not online. "
                             f"Exit nodes here: {await self._available()}")

    async def _carrier(self) -> dict[str, Any]:
        """The peer that is our exit node, {} when there is none (any more)."""
        status = await self._status()
        current = (status.get("ExitNodeStatus") or {}).get("ID")
        return next((p for p in (status.get("Peer") or {}).values()
                     if current and p.get("ID") == current and p.get("ExitNodeOption")), {})

    async def _watch(self) -> None:
        """An exit node that is offline just doesn't answer. But once it is
        removed or loses its approval, tailscaled dials out directly: stop it,
        and Chrome is left with a dead proxy instead."""
        while self.is_alive():
            try:
                if not await self._carrier():
                    raise TailscaleError("exit node removed")
            except Exception as e:  # noqa: BLE001
                log.warning("exit node %s lost, cutting its browser off: %s", self.node, e)
                if self.is_alive():
                    self._daemon.kill()
                return
            await asyncio.sleep(2)

    async def _run(self, *args: str) -> str:
        proc = await asyncio.create_subprocess_exec(
            self._cli, f"--socket={self._dir}/sock", *args, stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
        try:
            out, err = await asyncio.wait_for(proc.communicate(), 60)
        except BaseException as e:
            with contextlib.suppress(ProcessLookupError):
                proc.kill()
            if isinstance(e, asyncio.TimeoutError):
                raise TailscaleError(f"tailscale {args[0]} did not answer in 60 s") from None
            raise
        if proc.returncode:
            raise TailscaleError(f"tailscale {args[0]} failed: "
                                 f"{(err or out).decode(errors='replace').strip()[-400:]}")
        return out.decode()

    async def _status(self) -> dict[str, Any]:
        return json.loads(await self._run("status", "--json"))

    async def _available(self) -> str:
        with contextlib.suppress(Exception):
            peers = ((await self._status()).get("Peer") or {}).values()
            names = [p["HostName"] + ("" if p.get("Online") else " (offline)")
                     for p in peers if p.get("ExitNodeOption")]
            return ", ".join(sorted(names)[:20]) or "none (advertised and approved?)"
        return "unknown"

    def _log_tail(self) -> str:
        with contextlib.suppress(OSError):
            return (self._dir / "log").read_text(errors="replace").strip()[-300:]
        return "no output"

    async def stop(self) -> None:
        """Stopping it takes the device out of the tailnet (its state is in memory)."""
        if self._watcher is not None:
            self._watcher.cancel()
            self._watcher = None
        proc, self._daemon = self._daemon, None
        if proc is not None and proc.returncode is None:
            with contextlib.suppress(ProcessLookupError):
                proc.terminate()
            try:
                await asyncio.wait_for(proc.wait(), 5)
            except asyncio.TimeoutError:
                proc.kill()
                await proc.wait()
        if self._dir is not None:
            shutil.rmtree(self._dir, ignore_errors=True)
            self._dir = None
