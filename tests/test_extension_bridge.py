"""spawn(chromium='extension') / attach_tab against a real Chromium with the extension loaded."""

from __future__ import annotations

import asyncio
import http.server
import json
import os
import shutil
import signal
import subprocess
import sys
import threading

import pytest
import websockets
from fastmcp import Client
from fastmcp.exceptions import ToolError

from umbra import server
from umbra.bridge.install import EXTENSION_DIR, extension_id, install

# Branded Chrome ignores --load-extension, so this needs Chromium.
CHROMIUM = shutil.which("chromium") or shutil.which("chromium-browser")

pytestmark = pytest.mark.skipif(
    CHROMIUM is None or sys.platform == "win32", reason="needs Chromium on Linux/macOS")

PAGE = b"""<title>form</title><input id=name aria-label=Name><input id=f type=file>
<button onclick="document.title='clicked '+document.querySelector('#name').value">Go</button>
<button onclick="alert('hi')">Ask</button><a href=/file download=report.txt id=dl>get</a>
<script>console.log('page-log'); fetch('/api')</script>"""


class _Site(http.server.BaseHTTPRequestHandler):
    def do_GET(self):
        self.send_response(200)
        self.send_header("Content-Type", "text/html" if self.path == "/" else "text/plain")
        self.send_header("Set-Cookie", "sid=1")
        self.end_headers()
        self.wfile.write(PAGE if self.path == "/" else b"payload")

    def log_message(self, *args):
        pass


@pytest.fixture
def site():
    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _Site)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{srv.server_port}/"
    srv.shutdown()


@pytest.fixture
async def chrome(tmp_path, monkeypatch, site):
    """A running Chromium with one tab the 'user' opened."""
    monkeypatch.setenv("HOME", str(tmp_path))
    profile = tmp_path / "profile"
    profile.mkdir()
    install([profile])
    proc = subprocess.Popen(
        [CHROMIUM, "--headless=new", "--no-sandbox", f"--user-data-dir={profile}", "--no-first-run",
         "--password-store=basic", f"--load-extension={EXTENSION_DIR}", site],
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True)
    records = tmp_path / ".umbra" / "bridge"
    try:
        for _ in range(100):
            if list(records.glob("*.json")):
                break
            await asyncio.sleep(0.1)
        else:
            pytest.fail("the extension never started the native host")
        async with Client(server.mcp) as client:
            async def call(tool, **args):
                res = await client.call_tool(tool, args)
                return json.loads(res.content[0].text)
            yield call
            await call("kill_all")
    finally:
        os.killpg(proc.pid, signal.SIGTERM)
        proc.wait(10)


def test_manifest_key_gives_the_registered_id():
    assert extension_id() == "mhonnlpacgkckpcmilpmpidomifdbjmm"


async def test_spawned_tab_runs_the_tools(chrome, site, tmp_path):
    t = (await chrome("spawn", url=site, chromium="extension", browser_id="job"))["tab_id"]
    await chrome("wait_for_text", tab_id=t, text="Go")

    await chrome("set_fields", tab_id=t, fields={"#name": "bob"})
    found = await chrome("find_by_text", tab_id=t, text="Go")
    await chrome("aria_click", tab_id=t, idx=found["idx"])
    assert "clicked bob" in str(await chrome("evaluate", tab_id=t, expression="document.title"))

    assert "page-log" in str(await chrome("get_console_logs", tab_id=t))
    assert "/api" in str(await chrome("get_network_requests", tab_id=t))
    assert "error" not in await chrome("screenshot", tab_id=t)

    ask = await chrome("find_by_text", tab_id=t, text="Ask")
    assert "hi" in str(await chrome("aria_click", tab_id=t, idx=ask["idx"]))
    await chrome("handle_dialog", tab_id=t, accept=True)

    await chrome("route_add", tab_id=t, url_pattern="/api", action="fulfill", body="B" * 1_500_000)
    size = await chrome("evaluate", tab_id=t, await_promise=True,
                        expression="fetch('/api').then(r => r.text()).then(x => x.length)")
    assert "1500000" in str(size)

    await chrome("route_handler", tab_id=t, url_pattern="/dyn", js="r => ({action: 'fulfill', body: r.method})")
    assert "GET" in str(await chrome("evaluate", tab_id=t, await_promise=True,
                                     expression="fetch('/dyn').then(r => r.text())"))
    await chrome("route_remove", tab_id=t, all=True)
    assert not [x for x in (await chrome("user_tabs"))["tabs"] if x["url"].startswith("data:")]

    (tmp_path / "up.txt").write_text("x")
    assert (await chrome("upload_file", tab_id=t, selector="#f",
                         paths=[str(tmp_path / "up.txt")]))["ok"]

    downloads = tmp_path / "dl"
    await chrome("setup_downloads", tab_id=t, download_dir=str(downloads))
    await chrome("evaluate", tab_id=t, expression="document.querySelector('#dl').click()")
    got = await chrome("wait_for_download", tab_id=t, download_dir=str(downloads), timeout_s=10)
    assert got["name"] == "report.txt"


async def test_user_tab_is_driven_then_given_back(chrome, site):
    [mine] = [x for x in (await chrome("user_tabs"))["tabs"] if x["url"] == site]
    t = (await chrome("attach_tab", target_id=mine["target_id"]))["tab_id"]
    await chrome("evaluate", tab_id=t, expression="document.title = 'driven'")
    assert "error" not in await chrome("screenshot", tab_id=t)
    with pytest.raises(ToolError, match="already driven"):
        await chrome("attach_tab", target_id=mine["target_id"])

    opened = (await chrome("spawn", url=site + "file", chromium="extension"))["tab_id"]
    await chrome("close", tab_id=t)
    await chrome("close", tab_id=opened)
    left = {x["url"]: x for x in (await chrome("user_tabs"))["tabs"]}
    assert left[site]["title"] == "driven" and not left[site]["driven"]
    assert site + "file" not in left


async def test_clear_cookies_spares_other_sites(chrome, site):
    other = site.replace("127.0.0.1", "localhost")
    a = (await chrome("spawn", url=site, chromium="extension"))["tab_id"]
    b = (await chrome("spawn", url=other, chromium="extension"))["tab_id"]
    for t in (a, b):
        await chrome("wait_for_text", tab_id=t, text="Go")
    await chrome("clear_cookies", tab_id=a)
    assert "sid" not in str(await chrome("get_cookies", tab_id=a))
    assert "sid" in str(await chrome("get_cookies", tab_id=b))


async def test_options_a_running_chrome_cannot_apply_are_refused(chrome):
    with pytest.raises(ToolError, match="proxy"):
        await chrome("spawn", chromium="extension", proxy="http://1.2.3.4:8080")


async def test_secrets_are_never_filled(chrome, site, monkeypatch):
    def resolve(name):
        pytest.fail("the secret was read")
    monkeypatch.setattr(server.vault_store, "resolve", resolve)
    [mine] = [x for x in (await chrome("user_tabs"))["tabs"] if x["url"] == site]
    adopted = (await chrome("attach_tab", target_id=mine["target_id"]))["tab_id"]
    spawned = (await chrome("spawn", url=site, chromium="extension"))["tab_id"]
    for t in (adopted, spawned):
        res = await chrome("fill_secret", tab_id=t, name="x")
        assert not res["ok"] and "own Chrome" in res["why"]


async def test_host_refuses_strangers(chrome, tmp_path):
    [record] = (tmp_path / ".umbra" / "bridge").glob("*.json")
    assert record.stat().st_mode & 0o077 == 0
    url = json.loads(record.read_text())["url"]
    with pytest.raises(websockets.InvalidStatus):
        await websockets.connect(url + "?client=x&title=x", origin="https://evil.example")
    async with websockets.connect(url[:-1] + "?client=x&title=x") as ws:
        with pytest.raises(websockets.ConnectionClosed) as closed:
            await ws.recv()
    assert closed.value.rcvd.code == 1008
