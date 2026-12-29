"""ARIA snapshot against random pages: whatever the nesting, the tree lists what
a user can reach, in reading order, and every index acts on its own element."""

from __future__ import annotations

import json
import re

import pytest
import pytest_asyncio
from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st

from umbra.browser import StealthBrowser, StealthOptions
from umbra.driver.aria import AriaDriver, AxNode, fold

LEAVES = {"button": "button", "text": "textbox", "checkbox": "checkbox", "date": "date",
          "color": "color"}
HIDDEN = ("display:none", "aria-hidden")

specs = st.recursive(
    st.sampled_from([*LEAVES]).map(lambda kind: [kind]),
    lambda inner: st.tuples(
        st.sampled_from(["div", "open", "closed", "iframe", "owns", *HIDDEN]),
        st.lists(inner, max_size=4)).map(lambda t: [t[0], *t[1]]),
    max_leaves=12)

BUILD = """(spec => {
  const all = window.all = {};
  let n = 0;
  const build = ([kind, ...kids], doc) => {
    const id = 'e' + n++;
    if (['button', 'text', 'checkbox', 'date', 'color'].includes(kind)) {
      const el = doc.createElement(kind === 'button' ? 'button' : 'input');
      if (kind !== 'button') el.type = kind;
      el.setAttribute('aria-label', id);
      return all[id] = el;
    }
    const box = doc.createElement(kind === 'iframe' ? 'iframe' : 'div');
    if (kind === 'iframe') {
      // Its document only exists once it is in the page.
      later.push(() => box.contentDocument.body.append(...kids.map(k => build(k, box.contentDocument))));
    } else if (kind === 'owns') {
      // In the page backwards; aria-owns puts them back in order.
      const parts = kids.map(k => { const d = doc.createElement('div'); d.append(build(k, doc)); d.id = 'o' + n++; return d; });
      const owner = doc.createElement('div');
      owner.setAttribute('role', 'group');
      owner.setAttribute('aria-owns', parts.map(p => p.id).join(' '));
      box.append(owner, ...parts.reverse());
    } else {
      const root = ['open', 'closed'].includes(kind) ? box.attachShadow({mode: kind}) : box;
      root.append(...kids.map(k => build(k, doc)));
      if (kind === 'display:none') box.style.display = 'none';
      if (kind === 'aria-hidden') box.setAttribute('aria-hidden', 'true');
    }
    return box;
  };
  const later = [];
  document.body.replaceChildren(build(spec, document));
  while (later.length) later.shift()();
  return Object.keys(all).length;
})(%s)"""


def expected(spec):
    kind, *kids = spec
    if kind in LEAVES:
        return [LEAVES[kind]]
    return [] if kind in HIDDEN else [role for kid in kids for role in expected(kid)]


@pytest_asyncio.fixture(scope="module", loop_scope="module")
async def tab():
    options = StealthOptions(
        headless=True, chromium="stock",
        extra_args=["!--use-angle", "--disable-gpu"])  # starting a GPU can freeze Chrome for seconds
    async with StealthBrowser(options) as browser:
        yield await browser.new_tab("about:blank")


@pytest.mark.asyncio(loop_scope="module")
@settings(max_examples=60, deadline=None, suppress_health_check=[HealthCheck.function_scoped_fixture])
@given(spec=specs)
async def test_any_nesting_is_listed_in_order_and_usable(tab, spec):
    await tab.evaluate(BUILD % json.dumps(spec))
    drv = AriaDriver(tab)
    nodes = await drv.snapshot()
    assert [n.role for n in nodes] == expected(spec)
    assert len({n.name for n in nodes}) == len(nodes)
    for node in nodes:
        assert await drv.recheck(node.idx) is None
        if node.role == "textbox":
            assert (await drv.set_value(node.idx, "v-" + node.name))["ok"]
            assert await tab.evaluate(f"all[{node.name!r}].value") == "v-" + node.name


names = st.sampled_from(["", "Save", "Delete", "[3] x", "a×2: b"])


@given(st.lists(st.tuples(st.sampled_from(["button", "link", "textbox"]), names), min_size=1, max_size=60))
def test_grouping_keeps_every_index(items):
    drv = AriaDriver(None)
    drv._index = {i: AxNode(i, f"0/{i}", role, name, None, None, {}) for i, (role, name) in enumerate(items)}
    shown = []
    for line in drv.render_tree(max_items=100).splitlines():
        first, last = re.match(r"\[(\d+)(?:-(\d+))?\]", line).groups()
        shown += range(int(first), int(last or first) + 1)
    assert shown == list(range(len(items)))


@given(st.text(), st.sampled_from("\u200e\u200f\u202a\u202c\u2067\u2069\u200b\u00ad"), st.integers(0, 50))
def test_labels_that_look_the_same_compare_equal(text, mark, at):
    assert fold(fold(text)) == fold(text)
    assert fold(text[:at] + mark + text[at:]) == fold(text)
