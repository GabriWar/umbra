"""route_handler and HAR replay against a real browser and a local site."""

from __future__ import annotations

import asyncio
import functools
import gzip
import http.server
import json
import threading

import pytest
import pytest_asyncio
from fastmcp import Client
from fastmcp.exceptions import ToolError

from umbra import server

pytestmark = pytest.mark.asyncio(loop_scope="module")


class _Api(http.server.BaseHTTPRequestHandler):
    """Every reply says what reached the server."""

    def do_GET(self):
        body = self.rfile.read(int(self.headers.get("Content-Length", 0))).decode()
        if self.path != "/favicon.ico":
            self.server.seen.append(self.path)
        if self.path == "/":
            out, kind = "<title>site</title>", "text/html"
        elif self.path == "/bin":
            out, kind = None, "application/octet-stream"
        elif self.path == "/gzip":
            self.send_response(200)
            self.send_header("Content-Type", "text/plain")
            self.send_header("Content-Encoding", "gzip")
            self.end_headers()
            self.wfile.write(gzip.compress(b"squeezed"))
            return
        else:
            out, kind = json.dumps({"path": self.path, "method": self.command, "body": body, "token": "T1",
                                    "auth": self.headers.get("Authorization")}), "application/json"
        self.send_response(200)
        self.send_header("Set-Cookie", "sid=server-secret-1")
        self.send_header("Content-Type", kind)
        self.end_headers()
        self.wfile.write(b"\xff\x00\xfe" if out is None else out.encode())

    do_POST = do_GET

    def log_message(self, *args):
        pass


@pytest.fixture(scope="module")
def site():
    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _Api)
    srv.seen = []
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    yield srv
    srv.shutdown()


@pytest_asyncio.fixture(scope="module", loop_scope="module")
async def browser():
    async with Client(server.mcp) as client:
        async def call(tool, **args):
            return json.loads((await client.call_tool(tool, args)).content[0].text)
        # A first tab that stays open keeps the browser alive between tests.
        await call("spawn", chromium="stock", browser_id="routes",
                   extra_args=["!--use-angle", "--disable-gpu"])
        yield call
        await call("close_browser", browser_id="routes")


@pytest_asyncio.fixture(loop_scope="module")
async def tab(browser, site):
    """`call(tool, **args)` bound to a fresh tab on the site."""
    tab_id = (await browser("spawn", url=f"http://127.0.0.1:{site.server_port}/", browser_id="routes"))["tab_id"]
    site.seen.clear()
    yield functools.partial(browser, tab_id=tab_id)
    await browser("close", tab_id=tab_id)


async def fetch(tab, path, body=None):
    """(status, text) as the page sees it; (0, error) when the request failed."""
    options = json.dumps({"method": "POST", "body": body} if body is not None else {})
    res = await tab("evaluate", await_promise=True, expression=(
        f"fetch({path!r}, {options}).then(async r => JSON.stringify([r.status, await r.text()]),"
        " e => JSON.stringify([0, String(e)]))"))
    return tuple(json.loads(res["result"]))


async def test_handler_decides_by_request_body(tab, site):
    await tab("route_handler", url_pattern="/api", js="""r => r.body.includes('dry')
        ? {action: 'fulfill', status: 201, body: JSON.stringify({fake: r.method})} : null""")
    assert await fetch(tab, "/api", "dry run ü") == (201, '{"fake": "POST"}'.replace(" ", ""))
    assert json.loads((await fetch(tab, "/api", "real"))[1])["body"] == "real"
    assert site.seen == ["/api"]


async def test_handler_uses_an_earlier_response(tab):
    await tab("route_handler", url_pattern="/api", on="both", js="""(req, res, state) => {
        if (res) { state.token = JSON.parse(res.body).token; return null; }
        return state.token ? {action: 'continue', headers: {authorization: 'Bearer ' + state.token}} : null;
    }""")
    assert json.loads((await fetch(tab, "/api/login"))[1])["auth"] is None
    assert json.loads((await fetch(tab, "/api/me"))[1])["auth"] == "Bearer T1"


async def test_handler_rewrites_a_response_and_reads_binary(tab):
    await tab("route_handler", url_pattern="/api", on="response", js="""async (req, res) =>
        ({action: 'modify', body: res.body.replace('T1', res.headers['content-type'])})""")
    await tab("route_handler", url_pattern="/bin", on="response",
              js="(req, res) => ({action: 'fulfill', body: res.body_b64})")
    assert json.loads((await fetch(tab, "/api"))[1])["token"] == "application/json"
    assert await fetch(tab, "/bin") == (200, "/wD+")


@pytest.mark.parametrize(("js", "error"), [
    ("() => { throw new Error('boom') }", "boom"), ("() => { for (;;); }", "no answer within 300 ms"),
    ("() => new Promise(() => {})", "no answer within 300 ms"), ("() => 'text'", "must return an object"),
    ("() => ({action: 'modify'})", "action must be one of"), ("() => ({action: 'block', x: 1})", "unknown keys x")])
async def test_a_broken_handler_lets_requests_through(tab, js, error):
    await tab("route_handler", url_pattern="/api", js=js, timeout_ms=300)
    assert (await fetch(tab, "/api"))[0] == 200
    [route] = (await tab("route_list"))["routes"]
    assert error in route["last_error"]


async def test_handler_source_is_checked_when_installed(tab):
    for js in ("r => {", "42"):
        with pytest.raises(ToolError, match="not installed"):
            await tab("route_handler", url_pattern="/api", js=js)
    assert (await tab("route_list"))["routes"] == []


async def test_handler_has_no_network_and_the_page_cannot_see_it(tab, site):
    await tab("route_handler", url_pattern="/api", js="""async (r, _, state) => ({action: 'fulfill',
        body: await fetch('http://127.0.0.1:%d/leak', {mode: 'no-cors'}).then(() => 'sent', () => 'blocked')})"""
              % site.server_port)
    assert await fetch(tab, "/api") == (200, "blocked")
    await tab("route_remove", all=True)
    await tab("route_handler", url_pattern="/api", js="""async () => {
        const url = '127.0.0.1:%d/leak'; new WebSocket('ws://' + url); open('http://' + url);
        new Image().src = 'http://' + url; navigator.sendBeacon('http://' + url, 'x');
        await new Promise(r => setTimeout(r, 300)); return {action: 'fulfill', body: 'tried'} }""" % site.server_port)
    assert await fetch(tab, "/api") == (200, "tried")
    assert site.seen == []
    await tab("route_remove", all=True)
    await tab("route_handler", url_pattern="/api", js="""r => {
        location.href = 'http://127.0.0.1:%d/leak'; return {action: 'fulfill', body: 'ok'} }""" % site.server_port,
              timeout_ms=300)
    for _ in range(2):  # it only breaks itself: the request still goes through
        assert (await fetch(tab, "/api"))[0] == 200
        await asyncio.sleep(0.1)
    assert "/leak" not in site.seen
    assert (await tab("evaluate", expression="typeof handlers"))["result"] == "undefined"


async def test_handler_answers_a_page_blocked_on_sync_xhr_and_survives_navigation(tab, site):
    await tab("route_handler", url_pattern="/api", js="""(r, _, s) =>
        ({action: 'fulfill', body: String(s.n = (s.n ?? 0) + 1)})""")
    sync = "(() => { const x = new XMLHttpRequest(); x.open('GET', '/api', false); x.send(); return x.responseText; })()"
    assert str((await asyncio.wait_for(tab("evaluate", expression=sync), 10))["result"]) == "1"
    await tab("navigate", url=f"http://127.0.0.1:{site.server_port}/?again")
    assert await fetch(tab, "/api") == (200, "2")


async def test_har_recorded_sanitized_and_replayed_offline(tab, site, tmp_path):
    await tab("har_record_start")
    login = '{"user":"ana","password":"hunter2-old"}'
    original = await fetch(tab, "/api/login?access_token=live-token-1", login)
    await fetch(tab, "/api/login?access_token=live-token-1", '{"user":"bob"}')
    assert await fetch(tab, "/gzip") == (200, "squeezed")
    await tab("har_record_stop")
    path = tmp_path / "session.har"
    dumped = await tab("har_dump", path=str(path), sanitize=True)
    text = path.read_text()
    assert "sanitized" in dumped and not any(s in text for s in ("hunter2", "live-token", "server-secret"))
    assert "hunter2-old" in original[1]

    # The browser may have added a favicon request of its own.
    index = next(i for i, e in enumerate(json.loads(text)["log"]["entries"])
                 if "ana" in ((e["request"]["postData"] or {}).get("text") or ""))

    site.seen.clear()
    await tab("har_replay_load", path=str(path), strict=True, rules=[
        {"entry": index, "set_json": {"method": "REPLAYED"}, "headers": {"x-from": "har"}}])
    # Another session: new token, new password, same recording.
    status, body = await fetch(tab, "/api/login?access_token=live-token-2", login.replace("old", "new"))
    assert (status, json.loads(body)["method"]) == (200, "REPLAYED")
    assert json.loads((await fetch(tab, "/api/login?access_token=x", '{"user":"bob"}'))[1])["method"] == "POST"
    assert await fetch(tab, "/gzip") == (200, "squeezed")

    assert (await fetch(tab, "/api/other"))[0] == 0
    listed = await tab("route_list")
    assert listed["har_strict"] and "/api/other" in str(listed["har_misses"])
    assert site.seen == []

    await tab("har_clear", replay=True)
    assert (await fetch(tab, "/api/other"))[0] == 200


async def test_loose_replay_ignores_the_query(tab, site):
    recording = {"log": {"entries": [{"request": {"method": "GET", "url": f"http://127.0.0.1:{site.server_port}/api?t=1"},
                                      "response": {"status": 200, "content": {"text": "recorded"}}}]}}
    await tab("har_replay_load", har_json=json.dumps(recording), loose=True)
    assert await fetch(tab, "/api?t=2") == (200, "recorded")
    assert (await fetch(tab, "/elsewhere"))[0] == 200  # not strict: the rest goes out
    with pytest.raises(ToolError, match="matches nothing"):
        await tab("har_replay_load", har_json=json.dumps(recording), rules=[{"entry": "/nope"}])
