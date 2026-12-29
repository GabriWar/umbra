"""Exit nodes per browser, with stand-ins for tailscaled and tailscale.

The fake daemon is a real SOCKS5 proxy that records what goes through it; the
fake CLI answers from a state file. Nothing here touches a tailnet."""

from __future__ import annotations

import asyncio
import json
import os
import sys
from pathlib import Path

import pytest

import umbra.server as srv
from umbra.browser import StealthBrowser, StealthOptions
from umbra.tailscale import ExitNode, TailscaleError

DAEMON = '''#!%s
import asyncio, json, os, sys
from pathlib import Path
here = Path(__file__).parent
args = dict(a.partition("=")[::2] for a in sys.argv[1:])
(here / "daemon.json").write_text(json.dumps({"args": sys.argv[1:], "pid": os.getpid()}))
if (here / "broken").exists():
    sys.exit("no permission")

async def serve(r, w):
    head = await r.readexactly(2); await r.readexactly(head[1])
    w.write(b"\\5\\0")
    _, _, _, kind = await r.readexactly(4)
    host = (await r.readexactly((await r.readexactly(1))[0])).decode() if kind == 3 else str(await r.readexactly(4))
    await r.readexactly(2)
    with open(here / "seen", "a") as f:
        f.write(host + "\\n")
    w.write(b"\\5\\0\\0\\1" + bytes(6))
    await r.readuntil(b"\\r\\n\\r\\n")
    w.write(b"HTTP/1.1 200 OK\\r\\nContent-Type: text/html\\r\\nConnection: close\\r\\n\\r\\n<h1>via exit node</h1>")
    await w.drain(); w.close()

async def main():
    host, port = args["--socks5-server"].split(":")
    server = await asyncio.start_server(serve, host, int(port))
    Path(args["--socket"]).touch()
    await server.serve_forever()
asyncio.run(main())
'''

CLI = '''#!%s
import json, sys
from pathlib import Path
here = Path(__file__).parent
with open(here / "calls", "a") as f:
    f.write(json.dumps(sys.argv[2:]) + "\\n")
state = json.loads((here / "state.json").read_text())
cmd, rest = sys.argv[2], dict(a.partition("=")[::2] for a in sys.argv[3:])
if cmd == "up":
    key = Path(rest["--auth-key"].removeprefix("file:"))
    (here / "key").write_text(key.read_text() + oct(key.stat().st_mode)[-3:])
elif cmd == "set":
    if rest["--exit-node"] not in state:
        sys.exit("no such node")
    (here / "node").write_text(rest["--exit-node"])
elif cmd == "status":
    node = (here / "node").read_text() if (here / "node").exists() else ""
    peers = {n: {"ID": n, "HostName": n, "ExitNodeOption": True, **p} for n, p in state.items()}
    print(json.dumps({"Peer": peers, "ExitNodeStatus": {"ID": node} if node in peers else None}))
'''


@pytest.fixture
def tailnet(tmp_path, monkeypatch):
    for name, code in (("tailscaled", DAEMON), ("tailscale", CLI)):
        (tmp_path / name).write_text(code % sys.executable)
        (tmp_path / name).chmod(0o755)
    (tmp_path / "state.json").write_text(json.dumps({"lisbon": {"Online": True}, "tokyo": {"Online": False}}))
    monkeypatch.setenv("PATH", f"{tmp_path}{os.pathsep}{os.environ['PATH']}")
    monkeypatch.setenv("UMBRA_TS_AUTHKEY", "tskey-auth-secret")
    monkeypatch.delenv("UMBRA_TS_LOGIN_SERVER", raising=False)
    return tmp_path


def daemon(tailnet: Path) -> dict:
    return json.loads((tailnet / "daemon.json").read_text())


def running(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    return True


async def gone(pid: int) -> bool:
    for _ in range(60):
        if not running(pid):
            return True
        await asyncio.sleep(0.1)
    return False


async def test_joins_privately_and_leaves_nothing_behind(tailnet):
    node = ExitNode("lisbon", "Shop A")
    await node.start()
    calls = (tailnet / "calls").read_text()
    assert node.proxy.startswith("socks5://127.0.0.1:") and node.is_alive()
    assert "--shields-up" in calls and "--hostname=umbra-shop-a" in calls
    assert "--tun=userspace-networking" in daemon(tailnet)["args"]
    # The key travels in a private file that is gone once used.
    assert (tailnet / "key").read_text() == "tskey-auth-secret600"
    assert "secret" not in calls + str(daemon(tailnet)["args"])
    folder = node._dir
    assert folder is not None and not (folder / "authkey").exists()
    await node.stop()
    assert not running(daemon(tailnet)["pid"]) and not folder.exists()


async def test_unknown_node_and_dead_daemon_are_explained(tailnet, monkeypatch):
    with pytest.raises(TailscaleError, match=r"no such node.*lisbon, tokyo \(offline\)"):
        await ExitNode("paris", "a").start()
    assert not running(daemon(tailnet)["pid"])
    (tailnet / "broken").touch()
    with pytest.raises(TailscaleError, match="did not start: no permission"):
        await ExitNode("lisbon", "a").start()
    monkeypatch.delenv("UMBRA_TS_AUTHKEY")
    with pytest.raises(TailscaleError, match="UMBRA_TS_AUTHKEY"):
        await ExitNode("lisbon", "a").start()


@pytest.mark.parametrize("state", [{}, {"lisbon": {"Online": True, "ExitNodeOption": False}}],
                         ids=["removed", "unapproved"])
async def test_losing_the_exit_node_cuts_the_connection(tailnet, state):
    node = ExitNode("lisbon", "a")
    await node.start()
    (tailnet / "new").write_text(json.dumps(state))
    (tailnet / "new").rename(tailnet / "state.json")
    assert await gone(daemon(tailnet)["pid"]) and not node.is_alive()
    await node.stop()


async def test_the_browser_goes_through_it(tailnet, monkeypatch):
    monkeypatch.setenv("UMBRA_NO_CLOAK", "1")
    browser = StealthBrowser(StealthOptions(headless=True, exit_node="lisbon", chromium="stock",
                                            extra_args=["!--use-angle", "--disable-gpu"]))
    try:
        await browser.start()
        tab = await browser.new_tab("http://shop.invalid/")
        for _ in range(50):
            if "via exit node" in str(await tab.evaluate("document.body?.innerText")):
                break
            await asyncio.sleep(0.1)
        # The name itself went to the proxy: nothing was looked up here.
        assert "shop.invalid" in (tailnet / "seen").read_text().split()
        assert "via exit node" in str(await tab.evaluate("document.body.innerText"))
    finally:
        await browser.stop()
    assert await gone(daemon(tailnet)["pid"])


async def test_never_mixed_with_another_address(tailnet, monkeypatch):
    with pytest.raises(ValueError, match="can't be combined"):
        await StealthBrowser(StealthOptions(exit_node="lisbon", proxy="http://p:1")).start()

    started = []

    class Fake(StealthBrowser):
        alive = True

        async def start(self):
            started.append(self.options.exit_node)

        def is_alive(self):
            return self.alive

    monkeypatch.setattr(srv, "StealthBrowser", Fake)
    monkeypatch.setitem(srv._state, "browsers", {})
    _, first = await srv._get_or_create_browser("a", StealthOptions(exit_node="lisbon"))
    first.alive = False
    _, second = await srv._get_or_create_browser("a")
    srv._state["browsers"].pop("a")  # dropped by the idle collector
    await srv._get_or_create_browser("a")
    await srv.close_browser("a")
    await srv._get_or_create_browser("a")
    assert started == ["lisbon", "lisbon", "lisbon", None]
