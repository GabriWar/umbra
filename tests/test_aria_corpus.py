"""ARIA snapshot against pages that reproduce how real apps build their UI.

Hand-written reductions in tests/aria_corpus, not captures: each keeps the
patterns that make that kind of site hard to read. The expected tree sits next
to each page; after a deliberate change, UMBRA_UPDATE_CORPUS=1 rewrites them.
"""

from __future__ import annotations

import functools
import http.server
import json
import os
import threading
from pathlib import Path

import pytest
import pytest_asyncio
from fastmcp import Client

from umbra import server

pytestmark = pytest.mark.asyncio(loop_scope="module")

# Nothing here needs a GPU, and starting one can freeze Chrome for seconds.
NO_GPU = ["!--use-angle", "--disable-gpu"]

CORPUS = Path(__file__).parent / "aria_corpus"
PAGES = sorted(p.stem for p in CORPUS.glob("*.html") if p.stem != "nested_child")


class _Quiet(http.server.SimpleHTTPRequestHandler):
    extensions_map = {".html": "text/html; charset=utf-8"}

    def log_message(self, *args):
        pass


@pytest.fixture(scope="module")
def site():
    srv = http.server.ThreadingHTTPServer(
        ("127.0.0.1", 0), functools.partial(_Quiet, directory=str(CORPUS)))
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{srv.server_port}"
    srv.shutdown()


@pytest_asyncio.fixture(scope="module", loop_scope="module")
async def page(site):
    """open(name) → a `call(tool, **args)` bound to a tab showing that page."""
    async with Client(server.mcp) as client:
        async def raw(tool, **args):
            return json.loads((await client.call_tool(tool, args)).content[0].text)

        tab = (await raw("spawn", chromium="stock", browser_id="aria-corpus",
                         extra_args=NO_GPU))["tab_id"]

        async def open_page(name):
            await raw("navigate", tab_id=tab, url=f"{site}/{name}.html")
            await raw("evaluate", tab_id=tab, await_promise=True, expression="new Promise(done => "
                      "document.readyState === 'complete' ? done(1) : addEventListener('load', () => done(1)))")
            return functools.partial(raw, tab_id=tab)
        yield open_page
        await raw("close_browser", browser_id="aria-corpus")


async def _click(call, text, **args):
    idx = (await call("find_by_text", text=text, **args))["idx"]
    return await call("aria_click", idx=idx)


@pytest.mark.parametrize("name", PAGES)
async def test_tree(page, name):
    call = await page(name)
    snap = await call("aria_snapshot", max_items=200, force_refresh=True)
    got = "\n".join([snap["tree"], *(f"blind: {b.split(' at ')[0]}" for b in snap.get("blind_spots", []))]) + "\n"
    expected = CORPUS / f"{name}.txt"
    if os.environ.get("UMBRA_UPDATE_CORPUS"):
        expected.write_text(got, encoding="utf-8")
    assert got == expected.read_text(encoding="utf-8")
    # Nothing changed since the snapshot, so no index may be called stale.
    assert [r for i in range(snap["count"])
            if not (r := await call("element_rect", idx=i))["ok"] and "layout box" not in r["why"]] == []


async def test_shadow_and_frames_are_usable(page):
    call = await page("nested")
    assert (await _click(call, "Deep"))["ok"]
    assert (await call("evaluate", expression="window.deepClicked"))["result"] is True
    assert (await _click(call, "Cross origin"))["ok"]
    assert (await call("find_by_text", text="Cross clicked"))["found"]

    for label in ("Inner", "Cross input", "Delegated"):
        idx = (await call("find_by_text", text=label))["idx"]
        assert (await call("aria_type", idx=idx, text="typed", humanize=False))["ok"]
        assert (await call("find_by_text", text="typed"))["idx"] == idx
        assert (await call("set_fields", fields={str(idx): "set"}))["now"] == {str(idx): "set"}


async def test_coordinates_reach_into_a_cross_origin_frame(page):
    call = await page("nested")
    idx = (await call("find_by_text", text="Cross origin"))["idx"]
    rect = await call("element_rect", idx=idx)
    await call("click_at", x=rect["cx"], y=rect["cy"])
    assert (await call("find_by_text", text="Cross clicked"))["found"]


async def test_reused_row_is_followed_or_refused(page):
    call = await page("linear")
    await call("aria_snapshot")
    second = 3  # "Change status" of ENG-101: see linear.txt

    # The same items in other DOM nodes: follow the item, not the node.
    await call("evaluate", expression="rows.reverse(); draw(0)")
    assert (await call("aria_click", idx=second))["ok"]
    assert (await call("evaluate", expression="log.textContent"))["result"] == "status of ENG-101"

    await call("evaluate", expression="log.textContent = ''; draw(40)")
    refused = await call("aria_click", idx=second)
    assert not refused["ok"] and "re-snapshot" in refused["why"]
    assert not (await call("evaluate", expression="log.textContent")).get("result")


@pytest.mark.parametrize(("page_name", "query", "label"), [
    ("gov_form", "إرسال", "إرسال"), ("gov_form", "الاسم الكامل", "الاسم الكامل"),
    ("gmail", "send (ctrl-enter)", "Send (Ctrl-Enter)")])
async def test_direction_marks_do_not_hide_a_label(page, page_name, query, label):
    call = await page(page_name)
    matches = (await call("find_all_by_text", text=query))["matches"]
    assert [m["name"] for m in matches] == [label]
