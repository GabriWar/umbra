"""Accessibility-tree-first driver — zero mouse telemetry.

Uses the CDP `Accessibility` domain (`getFullAXTree`) to enumerate interactive
elements, then activates them via `element.focus() + keyboard.press(Enter|Space)`
or DOM `el.click()`. No mouse coords are ever emitted by this driver.

Why this defeats behavioral fingerprinting: detection scripts that hash mouse
movement patterns, click position relative to button center, scroll velocity,
or hover heatmaps see literally nothing — there is no pointer interaction.
The accessibility API channel is what screen readers use; sites are legally
obligated to support it under WCAG / ADA / EU Accessibility Act, so blocking
it == blocking disabled users == legal exposure.

Pattern ported from Huzy85/fantoma (MIT). Uses nodriver/CDP instead of
Camoufox/Playwright as the underlying transport.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import re
import unicodedata
from collections import Counter
from dataclasses import dataclass
from typing import Any, Iterator

import nodriver as uc

log = logging.getLogger("umbra.driver.aria")


# AX roles we treat as interactive — match fantoma's set.
_INTERACTIVE_ROLES = frozenset({
    "button", "link", "textbox", "combobox", "searchbox", "checkbox",
    "radio", "switch", "menuitem", "menuitemcheckbox", "menuitemradio",
    "tab", "option", "slider", "spinbutton", "treeitem",
    # Date pickers and calendar widgets expose their days as gridcells. Left
    # out, the whole calendar was invisible and the only way to pick a date
    # was guessing library-specific CSS classes.
    "gridcell",
    "date", "time", "datetime", "color",
})

# Chrome reports these native controls under internal names, not ARIA roles.
_NATIVE_ROLES = {"Date": "date", "InputTime": "time", "DateTime": "datetime",
                 "ColorWell": "color", "DisclosureTriangle": "button"}

# Their own sub-fields and picker button say nothing the control itself doesn't.
_ATOMIC_ROLES = frozenset({"date", "time", "datetime"})

# What a list row can be. Virtual lists reuse one row's DOM for another item.
_ROW_ROLES = frozenset({"row", "listitem", "treeitem", "option", "article"})

# Direction marks and other invisible controls that sites put in labels. ZWJ and
# ZWNJ stay: emoji and Persian words need them.
_INVISIBLE = re.compile("[\u200b\u200e\u200f\u202a-\u202e\u2060\u2066-\u2069\ufeff\u00ad]")


def fold(text: str) -> str:
    """Form in which two labels that look the same compare equal, whatever
    their case, width, direction marks or spacing."""
    text = "".join(c for c in unicodedata.normalize("NFKC", text)
                   if unicodedata.category(c) != "Cf")
    # casefold() turns the Turkish İ into i + a combining dot.
    return " ".join(text.casefold().replace("\u0307", "").split())


# Roles that group structure — useful as landmarks in the rendered tree.
_LANDMARK_ROLES = frozenset({
    "main", "navigation", "banner", "complementary", "contentinfo",
    "form", "search", "region", "article",
})

# Roles whose whole point is an on/off position.
_TOGGLE_ROLES = frozenset({"checkbox", "radio", "switch", "menuitemcheckbox",
                            "menuitemradio"})

# Roles that hold a *value* a caller may want to fill — the `only='form'` alias.
_FIELD_ROLES = frozenset({
    "textbox", "searchbox", "combobox", "listbox", "checkbox", "radio",
    "switch", "slider", "spinbutton", "date", "time", "datetime", "color",
})

# Builds a unique CSS selector for `this`. Shared by selector_for/describe_field
# so an idx always resolves to the same element both report.
_SELECTOR_JS = """
    const esc = s => (window.CSS && CSS.escape) ? CSS.escape(s) : s;
    const unique = sel => {
        try { return document.querySelectorAll(sel).length === 1; }
        catch (e) { return false; }
    };
    const selectorFor = (node) => {
        // Selectors are run against the top document, which cannot see into
        // shadow roots or frames: there it would match nothing, or worse,
        // some other element.
        if (window !== window.top || node.getRootNode() !== document) return null;
        if (node.id) return '#' + esc(node.id);
        // A name is only a selector if it identifies ONE element. Radio groups
        // and checkbox groups share theirs, so `input[name="size"]` would point
        // at whichever came first — pick the value out of the group instead.
        if (node.name && node.form) {
            const tag = node.tagName.toLowerCase();
            const byName = tag + '[name="' + node.name + '"]';
            if (unique(byName)) return byName;
            if (node.value) {
                const byValue = byName + '[value="' + node.value + '"]';
                if (unique(byValue)) return byValue;
            }
        }
        const path = [];
        let el = node;
        while (el && el.nodeType === 1 && path.length < 6) {
            let part = el.tagName.toLowerCase();
            if (el.id) { path.unshift('#' + esc(el.id)); break; }
            const parent = el.parentElement;
            if (parent) {
                const sibs = Array.from(parent.children)
                    .filter(c => c.tagName === el.tagName);
                if (sibs.length > 1)
                    part += ':nth-of-type(' + (sibs.indexOf(el) + 1) + ')';
            }
            path.unshift(part);
            el = el.parentElement;
        }
        return path.join(' > ');
    };
"""


# Flip a toggle the way `set_field` does: through the prototype's own setter,
# then the events a framework-controlled component listens for.
_FORCE_TOGGLE_JS = """function() {
    const d = Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, 'checked');
    const want = !this.checked;
    if (d && d.set) d.set.call(this, want); else this.checked = want;
    for (const t of ['click', 'input', 'change'])
        this.dispatchEvent(new Event(t, {bubbles: true}));
    return this.checked;
}"""


@dataclass
class AxNode:
    """One element from the accessibility tree."""
    idx: int
    node_id: str
    role: str
    name: str
    value: str | None
    description: str | None
    properties: dict[str, Any]
    backend_node_id: int | None = None
    conn: Any = None  # CDP session of the element's frame
    document: str = ""  # which load of which frame it belongs to
    foreign: str | None = None  # origin of its frame, when not the page's own
    row: tuple[int, str] | None = None  # its list row's first text: backend id, text

    def render(self) -> str:
        """One-line representation for an LLM prompt."""
        bits = [f"[{self.idx}]", self.role]
        if self.name:
            bits.append(f'"{self.name}"')
        if self.value:
            bits.append(f'(value: "{self.value}")')
        flags = []
        if self.properties.get("required"):
            flags.append("required")
        if self.properties.get("invalid") and self.properties["invalid"] != "false":
            flags.append(f"invalid: \"{self.properties.get('errormessage', '')}\"")
        if self.properties.get("disabled"):
            flags.append("disabled")
        # Always state a toggle's position. Showing the flag only when checked
        # made "unchecked" and "not a toggle at all" render identically, so a
        # caller could not verify a selection from the tree alone.
        if self.role in _TOGGLE_ROLES:
            state = self.properties.get("checked")
            flags.append(f"checked={'true' if state in (True, 'true') else state or 'false'}")
        elif self.properties.get("checked") in (True, "true", "mixed"):
            flags.append(f"checked={self.properties['checked']}")
        if self.properties.get("expanded") is not None and self.role in ("button", "treeitem"):
            flags.append("expanded" if self.properties["expanded"] else "collapsed")
        if flags:
            bits.append("[" + ", ".join(flags) + "]")
        if self.foreign:
            bits.append(f"(frame of {self.foreign})")
        return " ".join(bits)


class AriaDriver:
    """Drive a tab via its accessibility tree."""

    def __init__(self, tab: Any):
        self.tab = tab
        self._index: dict[int, AxNode] = {}
        self._parent_of: dict[str, str] = {}
        self._node_of_backend: dict[int, str] = {}
        self._frames: dict[str, Any] = {}  # target id → session of a cross-origin iframe
        self._frame_of: dict[str, tuple[str, str]] = {}
        self._owner: dict[int, tuple[Any, int]] = {}  # id(session) → its <iframe> element
        # What the last snapshot could not read, for the caller to be told.
        self.blind_spots: list[str] = []
        self._cdp = uc.cdp

    async def snapshot(self) -> list[AxNode]:
        """Build a fresh interactive-element index from the AX tree.

        Always fresh — no caching. Pages change too unpredictably (XHR loads,
        modal opens, navigation) and stale snapshots cause silent wrong-element
        clicks. Covers shadow roots and iframes, in reading order.
        """
        nodes = await self._scan()
        self._index = {n.idx: n for n in nodes}
        return nodes

    async def _frame_trees(self) -> tuple[dict[str, Any], dict[str, list[str]], list[str]]:
        """Every AX node of every frame, keyed "<frame>/<ax id>", plus each
        <iframe> node's key → the keys of the document inside it."""
        raws: dict[str, Any] = {}
        inside: dict[str, list[str]] = {}
        backend_key: dict[tuple[int, int], str] = {}  # (session, backend id) → key
        roots: list[str] = []
        self._owner = {}
        self._frame_of = {}  # key prefix → (loader id: one per document, origin)

        async def read(conn: Any, frame_id: Any, prefix: str) -> str | None:
            nodes = await conn.send(self._cdp.accessibility.get_full_ax_tree(frame_id=frame_id))
            for raw in nodes:
                key = f"{prefix}/{raw.node_id}"
                raws[key] = (conn, prefix, raw)
                if raw.backend_dom_node_id and not raw.ignored:  # a hidden iframe is ignored
                    backend_key.setdefault((id(conn), int(raw.backend_dom_node_id)), key)
            return f"{prefix}/{nodes[0].node_id}" if nodes else None

        async def origin_of(conn: Any, frame: Any, owner: int, parent_origin: str) -> str:
            # Chrome reports a sandboxed frame under its URL's origin, and srcdoc
            # or about:blank under none, so ask what the embedder can reach.
            obj = await conn.send(self._cdp.dom.resolve_node(
                backend_node_id=self._cdp.dom.BackendNodeId(owner)))
            shared = await self._call_on(
                (conn, obj.object_id), "function() { return !!this.contentDocument; }")
            return parent_origin if shared else foreign(frame)

        def foreign(frame: Any) -> str:
            known = frame.security_origin not in ("://", self._frame_of["0"][1])
            return frame.security_origin if known else "an isolated document"

        async def walk(conn: Any, tree: Any, parent: str | None, origin: str) -> None:
            """One session: its root frame, then the frames living in it."""
            prefix = str(len(self._frame_of))
            self._frame_of[prefix] = (str(tree.frame.loader_id), origin)
            root = await read(conn, tree.frame.id_, prefix)
            if root is None:
                return
            (inside.setdefault(parent, []) if parent else roots).append(root)
            for child in tree.child_frames or []:
                # A frame can go away while the page is being read.
                with contextlib.suppress(Exception):
                    owner, _ = await conn.send(self._cdp.dom.get_frame_owner(child.frame.id_))
                    key = backend_key.get((id(conn), int(owner)))
                    if key:  # else the iframe itself is hidden
                        await walk(conn, child, key,
                                   await origin_of(conn, child.frame, int(owner), origin))

        await self._session_ready(self.tab)
        top = await self.tab.send(self._cdp.page.get_frame_tree())
        await walk(self.tab, top, None, top.frame.security_origin)

        # Cross-origin iframes are separate targets, whose id is the frame's.
        # One can sit inside another, so keep going while owners turn up.
        pending = await self._iframe_targets()
        sessions = [self.tab]
        for conn in sessions:
            for target in list(pending):
                try:
                    owner, _ = await conn.send(self._cdp.dom.get_frame_owner(
                        self._cdp.page.FrameId(target.target_id)))
                except Exception:  # noqa: BLE001
                    continue  # belongs to another session, or another tab
                pending.remove(target)
                key = backend_key.get((id(conn), int(owner)))
                if not key:
                    continue
                with contextlib.suppress(Exception):
                    child = self._frames.get(target.target_id)
                    if child is None:
                        child = uc.core.connection.Connection(target=target, parent=self.tab)
                        self._frames[target.target_id] = child
                    await self._session_ready(child)
                    self._owner[id(child)] = (conn, int(owner))
                    tree = await child.send(self._cdp.page.get_frame_tree())
                    await walk(child, tree, key, foreign(tree.frame))
                    sessions.append(child)
        return raws, inside, roots

    async def _session_ready(self, conn: Any) -> None:
        with contextlib.suppress(Exception):
            await conn.send(self._cdp.accessibility.enable())
        with contextlib.suppress(Exception):
            await conn.send(self._cdp.dom.enable())

    async def _iframe_targets(self) -> list[Any]:
        targets: list[Any] = []
        with contextlib.suppress(Exception):
            targets = [t for t in await self.tab.send(self._cdp.target.get_targets())
                       if t.type_ == "iframe"]
        live = {t.target_id for t in targets}
        for gone in [t for t in self._frames if t not in live]:
            with contextlib.suppress(Exception):
                await self._frames.pop(gone).aclose()
        return targets

    async def close_frames(self) -> None:
        for conn in self._frames.values():
            with contextlib.suppress(Exception):
                await conn.aclose()
        self._frames.clear()

    async def _scan(self) -> list[AxNode]:
        raws, inside, roots = await self._frame_trees()

        def _val(thing: Any, default: Any = None) -> Any:
            return default if thing is None or thing.value is None else thing.value

        # Ancestry for EVERY node, interactive or not: `within=` scopes a
        # snapshot to one container, and containers are usually generic divs
        # that never make the interactive list themselves.
        self._parent_of, self._node_of_backend = {}, {}
        interactive: list[AxNode] = []
        canvases: list[tuple[Any, int]] = []
        unread: list[int] = []
        row_text: dict[str, tuple[int, str] | None] = {}

        def children(key: str) -> list[str]:
            _, prefix, raw = raws[key]
            kids = [f"{prefix}/{c}" for c in raw.child_ids or []]
            return [k for k in kids if k in raws] + inside.get(key, [])

        def texts(key: str) -> Iterator[tuple[int | None, str]]:
            """(backend id, text) of each piece of static text below a node."""
            todo, seen = [key], set()
            while todo:
                cur = todo.pop()
                if cur in seen:
                    continue
                seen.add(cur)
                raw = raws[cur][2]
                if _val(raw.role) != "StaticText":
                    todo.extend(reversed(children(cur)))
                elif piece := str(_val(raw.name, "")).strip():
                    yield raw.backend_dom_node_id and int(raw.backend_dom_node_id), piece

        def row_of(key: str) -> tuple[int, str] | None:
            if key not in row_text:
                row_text[key] = next(((b, t) for b, t in texts(key) if b), None)
            return row_text[key]

        # Depth first: Chrome lists the tree level by level, which tears rows
        # and forms apart. (node, enclosing row, inside an atomic control)
        stack: list[tuple[str, str | None, bool]] = [(r, None, False) for r in reversed(roots)]
        visited: set[str] = set()
        while stack:
            key, row, atomic = stack.pop()
            if key in visited:
                continue
            visited.add(key)
            conn, prefix, raw = raws[key]
            kids = children(key)
            for kid in kids:
                self._parent_of[kid] = key
            backend = int(raw.backend_dom_node_id) if raw.backend_dom_node_id else None
            if backend and conn is self.tab:
                self._node_of_backend[backend] = key
            role = str(_val(raw.role, ""))
            role = _NATIVE_ROLES.get(role, role)
            if role in _ROW_ROLES and not raw.ignored:
                row = key

            # AXPropertyName enum → plain lower-case name.
            props = {str(p.name).rsplit(".", 1)[-1].lower(): _val(p.value)
                     for p in raw.properties or []}
            name = _INVISIBLE.sub("", str(_val(raw.name, "") or "")).strip()
            value = _val(raw.value)
            if props.get("editable") and props.get("focusable") and role not in _INTERACTIVE_ROLES:
                # A rich-text editor (contenteditable) with no role of its own.
                role = "textbox"
                value = value or " ".join(t for _, t in texts(key))[:80] or None

            if role == "Canvas" and not kids and backend:
                canvases.append((conn, backend))
            elif role == "Iframe" and not kids and backend and conn is self.tab:
                unread.append(backend)
            if role in _INTERACTIVE_ROLES and not raw.ignored and not atomic:
                document, origin = self._frame_of[prefix]
                interactive.append(AxNode(
                    idx=len(interactive), node_id=key, role=role, name=name, value=value,
                    description=_val(raw.description), properties=props,
                    backend_node_id=backend, conn=conn, document=document,
                    foreign=origin if origin != self._frame_of["0"][1] else None,
                    row=row_of(row) if row else None,
                ))
            atomic = atomic or role in _ATOMIC_ROLES
            stack.extend((k, row, atomic) for k in reversed(kids))

        # Rows built from plain divs have no role. When several elements share a
        # label, each one's row is its largest ancestor holding no other of them.
        alike: dict[tuple[str, str], list[AxNode]] = {}
        for n in interactive:
            if n.row is None:
                alike.setdefault((n.role, n.name), []).append(n)
        for group in alike.values():
            if len(group) < 2:
                continue
            chains = []
            for n in group:
                chain, cur = [], self._parent_of.get(n.node_id)
                while cur:
                    chain.append(cur)
                    cur = self._parent_of.get(cur)
                chains.append(chain)
            holds = Counter(key for chain in chains for key in chain)
            for n, chain in zip(group, chains):
                own = [k for k in chain if holds[k] == 1 and raws[k][0] is n.conn]
                if own:
                    n.row = row_of(own[-1])

        self.blind_spots = await self._describe_blind(canvases, unread)
        return interactive

    async def _describe_blind(self, canvases: list[tuple[Any, int]],
                              unread: list[int]) -> list[str]:
        """Areas a caller would otherwise believe to be empty."""
        out: list[str] = []
        for conn, backend in canvases[:5]:
            box = await self._box(conn, backend)
            if box and box["w"] >= 100 and box["h"] >= 50:  # smaller ones are decoration
                out.append(f"canvas {box['w']:.0f}x{box['h']:.0f} at {box['x']:.0f},{box['y']:.0f}: "
                           "drawn pixels, nothing in it is listed; use screenshot + click_at")
        for backend in unread[:5]:
            box = await self._box(self.tab, backend)
            if box and box["w"] >= 20 and box["h"] >= 20:
                out.append(f"iframe {box['w']:.0f}x{box['h']:.0f} at {box['x']:.0f},{box['y']:.0f}: "
                           "empty, still loading or unreadable; use screenshot + click_at")
        return out

    async def _box(self, conn: Any, backend: int) -> dict[str, float] | None:
        """Border box in the tab's viewport, through any cross-origin frames."""
        try:
            model = await conn.send(self._cdp.dom.get_box_model(
                backend_node_id=self._cdp.dom.BackendNodeId(backend)))
            x, y = min(model.border[0::2]), min(model.border[1::2])
            w, h = max(model.border[0::2]) - x, max(model.border[1::2]) - y
            while id(conn) in self._owner:
                conn, owner = self._owner[id(conn)]
                frame = await conn.send(self._cdp.dom.get_box_model(
                    backend_node_id=self._cdp.dom.BackendNodeId(owner)))
                x, y = x + frame.content[0], y + frame.content[1]
            return {"x": x, "y": y, "w": w, "h": h}
        except Exception:  # noqa: BLE001
            return None

    async def _still_there(self, node: AxNode) -> bool:
        """Is this element still the one the snapshot listed? Virtual lists
        scroll by writing the next item into the same DOM row."""
        async def reads(backend: int, text: str) -> bool:
            for raw in await node.conn.send(self._cdp.accessibility.get_partial_ax_tree(
                    backend_node_id=self._cdp.dom.BackendNodeId(backend), fetch_relatives=False)):
                if raw.name:
                    return _INVISIBLE.sub("", str(raw.name.value)).strip() == text
            return not text

        try:
            object_id = await self._object_of(node)
            if not object_id or not await self._call_on(
                    object_id, "function() { return this.isConnected; }"):
                return False
            if node.row is not None:
                return await reads(node.row[0], _INVISIBLE.sub("", node.row[1]).strip())
            if node.role in ("link", "menuitem", "tab", "gridcell"):
                return await reads(node.backend_node_id, node.name)
        except Exception as e:  # noqa: BLE001
            log.debug("recheck failed at idx=%d: %s", node.idx, e)
            return False
        return True

    async def recheck(self, idx: int) -> str | None:
        """Make sure `idx` still points at what the snapshot showed. If the page
        moved the element to another DOM node, follow it there; returns why the
        index can't be used, or None when it can."""
        node = self._index.get(idx)
        if node is None or not node.backend_node_id:
            return f"idx {idx} not in the current snapshot — re-snapshot"
        if await self._still_there(node):
            return None
        label = f'{node.role} "{node.name}"'
        found = [n for n in await self._scan()
                 if (n.document, n.role, n.name, n.row and n.row[1])
                 == (node.document, node.role, node.name, node.row and node.row[1])]
        if len(found) == 1 and (node.name or node.row):
            found[0].idx = idx
            self._index[idx] = found[0]
            return None
        return (f"idx {idx} was {label}, but the page changed since the snapshot and "
                "that element is gone or now shows something else — re-snapshot "
                "(in a virtual list, scroll it back into view first)")

    def _is_descendant(self, node: AxNode, root_node_id: str) -> bool:
        """Walk an AX node's ancestry looking for `root_node_id`."""
        seen, cur = set(), node.node_id
        while cur and cur not in seen:
            if cur == root_node_id:
                return True
            seen.add(cur)
            cur = self._parent_of.get(cur, "")
        return False

    async def scope_to(self, target: str) -> tuple[str | None, str | None]:
        """Resolve a container to the AX node id that roots its subtree.

        `target` is a CSS selector, or an existing snapshot idx. Returns
        (node_id, error) — the caller reports the error rather than silently
        snapshotting the whole page, which is what makes a scoped snapshot
        trustworthy.
        """
        if target.strip().lstrip("-").isdigit():
            node = self._index.get(int(target))
            if not node:
                return None, f"idx {target} is not in the current snapshot"
            return node.node_id, None
        try:
            doc = await self.tab.send(self._cdp.dom.get_document())
            dom_id = await self.tab.send(self._cdp.dom.query_selector(
                node_id=doc.node_id, selector=target))
            if not dom_id:
                return None, f"no element matches {target!r}"
            described = await self.tab.send(self._cdp.dom.describe_node(node_id=dom_id))
            desc = described[0] if isinstance(described, tuple) else described
            backend = getattr(desc, "backend_node_id", None)
        except Exception as e:  # noqa: BLE001
            return None, f"could not resolve {target!r}: {str(e)[:120]}"
        root = self._node_of_backend.get(int(backend)) if backend else None
        if not root:
            return None, (f"{target!r} exists in the DOM but has no accessibility "
                          f"node — scope to a parent, or drop `within`")
        return root, None

    def render_tree(self, max_items: int = 60,
                    only: frozenset[str] | set[str] | None = None,
                    extra: dict[int, dict[str, Any]] | None = None,
                    keep: set[int] | None = None) -> str:
        """Pretty-print the snapshot for an LLM, with run-length grouping.

        Detects repeating cycles of (role, name) signatures across consecutive
        elements and collapses them. Lossless: indexes preserve their meaning,
        and any idx in the range can still be used by `aria_click` / `aria_type`.

        `only` keeps just those roles (indexes are untouched, so a filtered
        tree still drives every idx-based tool); `keep` narrows to a set of
        indexes, which is how a caller scopes to one container's subtree;
        `extra` appends per-idx field detail from `describe_fields`. All
        default off — the unfiltered tree is what a caller gets unless they
        ask for less.

        Output examples:
          [12-77] cycle×13: link("Comments"), link("Permalink"), link("Save"),
                            link("Reply"), link("Report")
            ↳ 66 elements at indexes 12..77 are 13 reps of the cycle of 5

          [3-9] repeat×7: button("delete")
            ↳ 7 identical "delete" buttons at indexes 3..9
        """
        if not self._index:
            return "(no interactive elements — page may still be loading)"

        nodes = [n for n in self._index.values()
                 if (only is None or n.role in only)
                 and (keep is None or n.idx in keep)]
        nodes = nodes[:max_items]

        def sig(n: "AxNode") -> tuple[str, str]:
            return (n.role, n.name or "")

        def render_one(n: "AxNode") -> str:
            line = n.render()
            info = (extra or {}).get(n.idx)
            if info:
                bits = ([f"sel={info['selector']}"] if info.get("selector")
                        else [f"in={info['inside']}, use idx"] if info.get("inside") else [])
                # Only worth printing when the AX tree left the node nameless —
                # that is exactly the case a caller cannot otherwise resolve.
                if not n.name and info.get("label"):
                    bits.insert(0, f"label={info['label']}")
                for key in ("type", "placeholder", "pattern", "maxlength"):
                    if info.get(key):
                        bits.append(f"{key}={info[key]}")
                for flag in ("required", "disabled", "readonly"):
                    if info.get(flag):
                        bits.append(flag)
                if info.get("options"):
                    shown = info["options"][:12]
                    total = info.get("options_total", len(info["options"]))
                    more = total - len(shown)
                    bits.append("options=" + ",".join(shown)
                                + (f" (+{more} more)" if more > 0 else ""))
                if bits:
                    line += " {" + " ".join(bits) + "}"
            return line

        def fmt_cycle_item(s: tuple[str, str]) -> str:
            role, name = s
            return f'{role}({name!r})' if name else role

        # Walk and detect runs. Strategy:
        #   for each position i, find the longest cycle of period p where
        #   sig[i:i+p] == sig[i+p:i+2p] == ... for k>=2 reps. Greedy: try
        #   p=1..6 (most real-world repeats are short cycles), pick longest
        #   total run.
        out: list[str] = []
        i = 0
        n = len(nodes)
        while i < n:
            best_p, best_reps = 0, 0
            sigs = [sig(nodes[j]) for j in range(i, min(i + 12, n))]  # sample window
            for p in range(1, min(7, len(sigs))):
                # How many full reps starting at i with period p?
                if i + 2 * p > n:
                    break
                cycle = [sig(nodes[i + k]) for k in range(p)]
                reps = 1
                while i + (reps + 1) * p <= n:
                    nxt = [sig(nodes[i + reps * p + k]) for k in range(p)]
                    if nxt != cycle:
                        break
                    reps += 1
                # Need at least 2 full reps to be worth grouping
                if reps >= 2 and reps * p > best_reps * best_p:
                    best_p, best_reps = p, reps
            # Grouping claims "these are the same thing repeated", and the
            # only evidence for that is a shared NAME. Nameless nodes have
            # none: three unlabelled comboboxes are Subjects, State and City,
            # and collapsing them into `[18-20] repeat×3: combobox` invites
            # the caller to act on the wrong one.
            if best_p and best_reps >= 2 and any(
                    not nodes[i + k].name or nodes[i + k].foreign for k in range(best_p)):
                best_p, best_reps = 0, 0
            # Never collapse a run we have field detail for — the whole point
            # of `extra` is a per-element selector, which a group line drops.
            if best_p and best_reps >= 2 and extra:
                span = range(i, i + best_p * best_reps)
                if any(nodes[j].idx in extra for j in span):
                    best_p, best_reps = 0, 0
            if best_p and best_reps >= 2:
                cycle = [sig(nodes[i + k]) for k in range(best_p)]
                start_idx = nodes[i].idx
                end_idx = nodes[i + best_p * best_reps - 1].idx
                if best_p == 1:
                    out.append(f"[{start_idx}-{end_idx}] repeat×{best_reps}: {fmt_cycle_item(cycle[0])}")
                else:
                    items = ", ".join(fmt_cycle_item(s) for s in cycle)
                    out.append(f"[{start_idx}-{end_idx}] cycle×{best_reps} (period {best_p}): {items}")
                i += best_p * best_reps
            else:
                out.append(render_one(nodes[i]))
                i += 1
        return "\n".join(out)

    async def _object_id(self, idx: int) -> tuple[Any, str] | None:
        """Handle for `_call_on` on the DOM node behind an AX index, or None."""
        node = self._index.get(idx)
        return await self._object_of(node) if node else None

    async def _object_of(self, node: AxNode) -> tuple[Any, str] | None:
        """(session, RemoteObjectId): object ids only mean something in the
        session that made them."""
        if not node.backend_node_id:
            return None
        try:
            obj = await node.conn.send(self._cdp.dom.resolve_node(
                backend_node_id=self._cdp.dom.BackendNodeId(node.backend_node_id),
            ))
        except Exception as e:  # noqa: BLE001
            log.debug("resolve_node failed at idx=%d: %s", node.idx, e)
            return None
        return (node.conn, obj.object_id) if obj.object_id else None

    async def _call_on(self, handle: tuple[Any, str], fn: str, *args: Any) -> Any:
        """Runtime.callFunctionOn(fn, handle, args) → plain Python value."""
        conn, object_id = handle
        res = await conn.send(self._cdp.runtime.call_function_on(
            function_declaration=fn, object_id=object_id, return_by_value=True,
            arguments=[self._cdp.runtime.CallArgument(value=a) for a in args],
        ))
        obj = res[0] if isinstance(res, tuple) else res
        return getattr(obj, "value", None)

    async def _focus(self, node: AxNode) -> None:
        await node.conn.send(self._cdp.dom.focus(
            backend_node_id=self._cdp.dom.BackendNodeId(node.backend_node_id)))

    @staticmethod
    def _context_gone(exc: Exception) -> bool:
        """True when a CDP call failed because the page navigated away.

        Chrome tears down the execution context the moment a navigation
        commits, so any Runtime call still in flight fails with one of these.
        On a submit button that is not an error — it is proof the click
        worked — so the caller must be able to tell the two apart.
        """
        msg = str(exc).lower()
        return any(s in msg for s in (
            "cannot find context",
            "execution context was destroyed",
            "inspected target navigated",
            "context with specified id",
        ))

    async def click(self, idx: int) -> dict[str, Any]:
        """Activate element, verifying the activation actually landed.

        Zero mouse telemetry either way — the fallback is `el.click()`, which
        dispatches a trusted-shaped click event without emitting any pointer
        coordinates, so behavioral fingerprinting still sees nothing.

        Why the verification exists: `DOM.focus` + Enter/Space activates native
        controls, but a large class of real-world widgets (React/Vue components
        that bind onClick to a div, custom comboboxes, label-wrapped visually
        hidden radios) ignore synthetic key events entirely. The old
        implementation returned True in exactly that case — reporting success
        while the page never changed, which is worse than failing loudly.

        Strategy: arm a one-shot click listener on the element, try the
        keyboard path, then check whether a click event actually fired. If it
        did not, call `el.click()` directly and re-check.

        Returns {ok, navigated, url?, why?}. A click that navigates (submit
        buttons, links) destroys the execution context the probe lives in —
        that used to surface as a raw `Cannot find context` CDP error even
        though the click had plainly worked, so the caller had to burn a
        `current_state` call to find out whether anything happened.
        """
        node = self._index.get(idx)
        if not node or not node.backend_node_id:
            return {"ok": False, "navigated": False,
                    "why": f"idx {idx} not in the current snapshot — re-snapshot"}
        if why := await self.recheck(idx):
            return {"ok": False, "navigated": False, "why": why}
        node = self._index[idx]
        url_before = None
        with contextlib.suppress(Exception):
            url_before = await self.tab.evaluate("location.href")
        before_checked: bool | None = None
        is_toggle = node.role in {"checkbox", "radio", "switch"}
        key = "Space" if is_toggle else "Enter"

        object_id = await self._object_id(idx)

        if node.role in _TOGGLE_ROLES and object_id:
            before_checked = await self._read_checked(object_id)

        # Does this element plausibly navigate? Asked BEFORE the click, while
        # the context is guaranteed alive, so an ordinary in-page button never
        # pays for the post-click settle below.
        may_navigate = False
        if object_id:
            with contextlib.suppress(Exception):
                may_navigate = bool(await self._call_on(object_id, """function() {
                    const tag = this.tagName;
                    if (tag === 'A') return !!this.href;
                    const t = (this.type || '').toLowerCase();
                    // A <button> in a form defaults to type=submit.
                    if (tag === 'BUTTON') return !!this.form && t !== 'button';
                    if (tag === 'INPUT') return t === 'submit' || t === 'image';
                    return false;
                }"""))

        # Arm the probe. If we can't resolve the node, fall through to the
        # legacy keyboard-only path rather than failing the call outright.
        if object_id:
            with contextlib.suppress(Exception):
                await self._call_on(object_id, """function() {
                    this.__umbraClicked = false;
                    this.__umbraProbe = () => { this.__umbraClicked = true; };
                    this.addEventListener('click', this.__umbraProbe, {capture: true});
                    return true;
                }""")

        try:
            await self._focus(node)
            await self.tab.send(self._cdp.input_.dispatch_key_event(
                type_="keyDown", key=key, code=key,
            ))
            await self.tab.send(self._cdp.input_.dispatch_key_event(
                type_="keyUp", key=key, code=key,
            ))
            keyboard_ok = True
        except Exception as e:  # noqa: BLE001
            log.debug("aria keyboard activation failed at idx=%d: %s", idx, e)
            keyboard_ok = False

        if not object_id:
            # No probe available — preserve old behavior.
            return {"ok": keyboard_ok, "navigated": False}

        async def probe() -> tuple[bool, bool]:
            """(clicked, navigated) — a dead context means we navigated."""
            try:
                got = await self._call_on(
                    object_id, "function() { return !!this.__umbraClicked; }")
            except Exception as e:  # noqa: BLE001
                if self._context_gone(e):
                    return True, True
                log.debug("aria click probe failed at idx=%d: %s", idx, e)
                return False, False
            return bool(got), False

        fired, navigated = await probe()

        if not fired and not navigated:
            # Keyboard did nothing. Escalate to a direct DOM activation, which
            # is what custom widget handlers actually listen for.
            try:
                await self._call_on(object_id, "function() { this.click(); return true; }")
            except Exception as e:  # noqa: BLE001
                if self._context_gone(e):
                    fired, navigated = True, True
            if not navigated:
                fired, navigated = await probe()
                if fired:
                    log.debug("aria click idx=%d needed el.click() fallback", idx)

        if not navigated:
            with contextlib.suppress(Exception):
                await self._call_on(object_id, """function() {
                    if (this.__umbraProbe)
                        this.removeEventListener('click', this.__umbraProbe, {capture: true});
                    delete this.__umbraProbe; delete this.__umbraClicked;
                    return true;
                }""")

        # The probe can also answer BEFORE the navigation commits, in which
        # case nothing threw and the click still took us elsewhere. Compare
        # the location to catch that half of the race — giving the elements
        # that can navigate a brief settle, since the request is often still
        # in flight the instant the click returns. Everything else (toggles,
        # in-page buttons) skips the wait entirely.
        url_after = None
        with contextlib.suppress(Exception):
            url_after = await self.tab.evaluate("location.href")
        if not navigated and url_after == url_before and may_navigate:
            for _ in range(4):
                await asyncio.sleep(0.1)
                try:
                    url_after = await self.tab.evaluate("location.href")
                except Exception as e:  # noqa: BLE001
                    if self._context_gone(e):
                        navigated, fired = True, True
                    break
                if url_after != url_before:
                    break
        if not navigated and url_after and url_before and url_after != url_before:
            navigated, fired = True, True

        # A toggle that reports a click but never changed state is the most
        # expensive lie this tool can tell. Material-style components own
        # their state and ignore a synthetic click on the native input: the
        # click event fires, so `fired` is true, while the box stays as it
        # was. Verify; if it really did not move, write the value the way
        # set_field does — native setter plus input/change, which is what
        # framework-controlled inputs actually listen for.
        toggled: bool | None = None
        if node.role in _TOGGLE_ROLES and object_id and not navigated:
            after = await self._read_checked(object_id)
            if before_checked is not None and after == before_checked:
                with contextlib.suppress(Exception):
                    await self._call_on(object_id, _FORCE_TOGGLE_JS)
                after = await self._read_checked(object_id)
                if after != before_checked:
                    log.debug("aria click idx=%d needed the native-setter path", idx)
            toggled = after
            # For a toggle, "ok" can only mean the toggle moved. A click event
            # that the component swallowed is not a success by any definition
            # the caller cares about.
            fired = after != before_checked

        out: dict[str, Any] = {"ok": bool(fired), "navigated": navigated}
        if toggled is not None:
            out["checked"] = toggled
            if not fired:
                out["why"] = (f"the click fired but {node.role!r} stayed "
                              f"checked={toggled} — the component rejects "
                              f"programmatic input; try set_field with its "
                              f"selector, or click_at on its label")
        if navigated:
            if url_after:
                out["url"] = url_after
            else:
                with contextlib.suppress(Exception):
                    out["url"] = await self.tab.evaluate("location.href")
        elif not fired:
            log.warning(
                "aria click at idx=%d did not activate the element "
                "(neither key press nor el.click() produced a click event)", idx)
            out["why"] = ("element did not activate — neither the key press nor "
                          "el.click() produced a click event; re-snapshot and "
                          "check the idx")
        return out

    async def _read_checked(self, object_id: str) -> bool | None:
        """Current on/off state, however the widget chooses to express it."""
        with contextlib.suppress(Exception):
            return await self._call_on(object_id, """function() {
                if (typeof this.checked === 'boolean') return this.checked;
                const a = this.getAttribute('aria-checked');
                return a === null ? null : a === 'true';
            }""")
        return None

    async def rect(self, idx: int, *, scroll_into_view: bool = True) -> dict[str, Any] | None:
        """Viewport rect + center point for an ARIA index.

        Scrolls the element into view first so the coordinates are actually
        clickable — an off-screen element has a rect, but clicking it lands on
        whatever happens to occupy that spot. Returns None if the element is
        not resolvable or has no box (display:none, detached).
        """
        node = self._index.get(idx)
        object_id = await self._object_id(idx)
        if not object_id:
            return None
        if scroll_into_view:
            with contextlib.suppress(Exception):
                await self._call_on(object_id, "function() { this.scrollIntoView("
                                    "{block: 'center', inline: 'center', behavior: 'instant'}); }")
        box = await self._box(node.conn, node.backend_node_id)
        if not box or not (box["w"] or box["h"]):
            return None
        return {**box, "cx": round(box["x"] + box["w"] / 2), "cy": round(box["y"] + box["h"] / 2)}

    async def selector_for(self, idx: int) -> str | None:
        """Build a unique CSS selector for the element behind an ARIA index.

        Lets index-based discovery feed selector-based tools (`set_field`)
        without the caller hand-writing a selector and hoping it matches the
        same element the snapshot showed them. None for an element inside a
        shadow root or an iframe, which no selector reaches: see `set_value`.
        """
        object_id = await self._object_id(idx)
        if not object_id:
            return None
        fn = "function() {" + _SELECTOR_JS + " return selectorFor(this); }"
        try:
            return await self._call_on(object_id, fn)
        except Exception as e:  # noqa: BLE001
            log.debug("selector_for failed at idx=%d: %s", idx, e)
            return None

    async def set_value(self, idx: int, value: Any, *, submit: bool = False) -> dict[str, Any]:
        """`set_field` on the element itself, wherever it lives."""
        from umbra.driver.utils import _SET_FIELD_JS, _json_result
        object_id = await self._object_id(idx)
        if not object_id:
            return {"ok": False, "why": f"idx {idx} not in the current snapshot — re-snapshot"}
        return _json_result(await self._call_on(object_id, "function(value, submit) {"
            f"const res = ({_SET_FIELD_JS})(this, value);"
            """const form = submit && res.ok && (this.form || this.closest('form'));
            if (form) { form.requestSubmit(); res.submitted = true; }
            return JSON.stringify(res);
        }""", value, submit))

    async def describe_field(self, idx: int) -> dict[str, Any] | None:
        """Everything needed to FILL the element behind an ARIA index.

        The AX tree names a control but never says what it accepts: `textbox
        "name@example.com"` hides whether that is type=email, type=tel or a
        date picker, and a combobox hides its option list. Callers that guess
        wrong burn a round-trip on a rejected value, so ship the input type,
        the required flag, the current value and (for selects) the options
        alongside the selector.
        """
        object_id = await self._object_id(idx)
        if not object_id:
            return None
        fn = "function() {" + _SELECTOR_JS + """
            const tag = this.tagName.toLowerCase();
            const out = {selector: selectorFor(this), tag: tag};
            if (!out.selector) out.inside = window !== window.top ? 'iframe' : 'shadow';
            // A react-select renders as a nameless <input> inside a wrapper
            // that carries the identity (<div id="state">), so the AX tree
            // shows bare `combobox` and three of them on a page are
            // indistinguishable. Recover a human label from wherever the
            // markup happens to keep it.
            const clean = s => (s || '').replace(/\\s+/g, ' ').trim().slice(0, 40);
            let label = '';
            if (this.labels && this.labels[0]) label = clean(this.labels[0].textContent);
            if (!label) label = clean(this.getAttribute('aria-label'));
            if (!label) {
                const by = this.getAttribute('aria-labelledby');
                const ref = by && document.getElementById(by);
                if (ref) label = clean(ref.textContent);
            }
            if (!label) label = clean(this.placeholder);
            if (!label && this.parentElement) {
                // From the PARENT up: the input carries its own generated id
                // (react-select-3-input), the wrapper carries the meaning
                // (<div id="state">).
                const box = this.parentElement.closest('[id]');
                if (box) label = clean(box.id);
            }
            if (label) out.label = label;
            const type = tag === 'select'
                ? (this.multiple ? 'select-multiple' : 'select')
                : (this.type || '').toLowerCase();
            if (type) out.type = type;
            if (this.required) out.required = true;
            if (this.disabled) out.disabled = true;
            if (this.readOnly) out.readonly = true;
            if (this.maxLength > 0) out.maxlength = this.maxLength;
            if (this.pattern) out.pattern = this.pattern;
            if (this.placeholder) out.placeholder = this.placeholder;
            if (type === 'checkbox' || type === 'radio') out.checked = !!this.checked;
            else if (this.value) out.value = String(this.value).slice(0, 120);
            if (tag === 'select') {
                out.options = Array.from(this.options)
                    .slice(0, 50).map(o => o.text.trim());
                // A select holding ONE dead placeholder and one holding 200
                // countries rendered identically once the list was clipped.
                out.options_total = this.options.length;
            }
            return out;
        }"""
        try:
            res = await self._call_on(object_id, fn)
        except Exception as e:  # noqa: BLE001
            log.debug("describe_field failed at idx=%d: %s", idx, e)
            return None
        return res if isinstance(res, dict) else None

    async def describe_fields(self, idxs: list[int]) -> dict[int, dict[str, Any]]:
        """`describe_field` for many indexes — CDP calls, no MCP round-trips."""
        out: dict[int, dict[str, Any]] = {}
        for i in idxs:
            info = await self.describe_field(i)
            if info:
                out[i] = info
        return out

    async def find_all_by_text(self, text: str, *, role_hint: str | None = None,
                               limit: int = 20) -> list[dict[str, Any]]:
        """Every element matching `text`, best first — not just the top hit.

        `find_by_text` collapses to a single index, which silently picks for you
        when a page has several plausible matches (three "+ Add" buttons, say).
        This returns the candidates so the caller can disambiguate by role or
        surrounding name instead of guessing.
        """
        await self.snapshot()
        target = fold(text)
        scored: list[tuple[int, dict[str, Any]]] = []
        for n in self._index.values():
            if role_hint and n.role != role_hint:
                continue
            for hay in (n.name, n.value or ""):
                if not hay:
                    continue
                hl = fold(str(hay))
                if target == hl:
                    score = 1000
                elif target in hl:
                    score = 100 - abs(len(hl) - len(target))
                else:
                    continue
                scored.append((score, {"idx": n.idx, "role": n.role,
                                       "name": n.name[:80], "score": score,
                                       **({"frame": n.foreign} if n.foreign else {})}))
                break
        scored.sort(key=lambda t: -t[0])
        picked = [d for _, d in scored[:limit]]
        # Same-label duplicates are the whole reason to call this instead of
        # find_by_text, and the only question that matters about them is which
        # one is reachable. Answering it here saves an element_rect per
        # candidate just to find that out.
        if len(picked) > 1:
            best = await self._most_reachable([d["idx"] for d in picked])
            for d in picked:
                d["on_screen"] = await self._is_on_screen(d["idx"])
            picked.sort(key=lambda d: (not d.get("on_screen"), -d["score"]))
            for d in picked:
                if d["idx"] == best:
                    d["best"] = True
        return picked

    async def _is_on_screen(self, idx: int) -> bool:
        object_id = await self._object_id(idx)
        if not object_id:
            return False
        with contextlib.suppress(Exception):
            return bool(await self._call_on(object_id, """function() {
                const r = this.getBoundingClientRect();
                return !!(r.width || r.height) && r.bottom > 0 && r.right > 0
                    && r.top < innerHeight && r.left < innerWidth
                    && getComputedStyle(this).visibility !== 'hidden';
            }"""))
        return False

    async def type(self, idx: int, text: str, *, clear: bool = True, jitter: bool = True) -> bool:
        """Focus, optionally clear, then type with humanized log-normal delays."""
        from umbra.stealth.humanizer import keystroke_delay, FAST_TYPIST

        node = self._index.get(idx)
        if not node or not node.backend_node_id:
            return False
        try:
            await self._focus(node)
            if clear:
                # Clearing an ALREADY-empty field is not a no-op on widgets
                # that treat deletion as "remove the previous thing": a
                # react-select multi-input eats the last committed tag, so
                # typing a second value silently destroys the first. Nothing
                # reports it — the tag is just gone a few calls later.
                with contextlib.suppress(Exception):
                    object_id = await self._object_id(idx)
                    if object_id and not await self._call_on(object_id, """function() {
                        return (this.value || this.textContent || '').length > 0;
                    }"""):
                        clear = False
            if clear:
                # Ctrl+A then Delete via CDP — no mouse, no JS eval.
                await self.tab.send(self._cdp.input_.dispatch_key_event(
                    type_="keyDown", key="a", code="KeyA", modifiers=2,
                ))
                await self.tab.send(self._cdp.input_.dispatch_key_event(
                    type_="keyUp", key="a", code="KeyA", modifiers=2,
                ))
                await self.tab.send(self._cdp.input_.dispatch_key_event(
                    type_="keyDown", key="Delete", code="Delete",
                ))
                await self.tab.send(self._cdp.input_.dispatch_key_event(
                    type_="keyUp", key="Delete", code="Delete",
                ))
            prev = ""
            for ch in text:
                if jitter:
                    await asyncio.sleep(keystroke_delay(prev, ch, FAST_TYPIST))
                await self.tab.send(self._cdp.input_.dispatch_key_event(
                    type_="keyDown", text=ch, key=ch, unmodified_text=ch,
                ))
                await self.tab.send(self._cdp.input_.dispatch_key_event(
                    type_="keyUp", key=ch,
                ))
                prev = ch
            return True
        except Exception as e:  # noqa: BLE001
            log.warning("aria type failed at idx=%d: %s", idx, e)
            return False

    # Finds the items of whatever menu is currently open. Roles first, because
    # that is what a well-behaved widget exposes — but real ones disagree:
    # react-select uses role=option, this vintage of select2 uses treeitem,
    # and jQuery UI's multiselect uses a bare <ul> with no roles at all. So
    # fall back to list items inside a visible menu-ish container.
    _MENU_ITEMS_JS = """
        const vis = el => el.offsetParent !== null || el.getClientRects().length;
        const byRole = [...document.querySelectorAll(
            '[role="option"],[role="treeitem"],[role="menuitem"],'
            + '[role="menuitemradio"],[role="menuitemcheckbox"]')].filter(vis);
        const menuish = '[class*="dropdown"],[class*="results"],[class*="menu"],'
            + '[class*="autocomplete"],[class*="options"],[role="listbox"]';
        // Only OVERLAY containers: a dropdown is positioned out of flow, while
        // a site's static nav list also matches "menu" in its class name and
        // would otherwise be read as the open menu's options.
        const overlay = el => getComputedStyle(el).position !== 'static';
        const byList = byRole.length ? [] : [...document.querySelectorAll(menuish)]
            .filter(vis).filter(overlay)
            .flatMap(c => [...c.querySelectorAll('li,[class*="option"],[class*="item"]')])
            .filter(vis)
            .filter(el => !el.querySelector('li'));
        const fold = s => s.normalize('NFKC').replace(/\\p{Cf}/gu, '')
            .replace(/\\s+/g, ' ').trim().toLowerCase();
        // "No results found" is the widget's empty state, not a choice.
        const EMPTY = /^(no |nenhum|sem )(results?|options?|matches|data)/i;
        const items = (byRole.length ? byRole : byList)
            .filter(el => (el.textContent || '').trim())
            .filter(el => !EMPTY.test((el.textContent || '').trim()));
    """

    # JSON.stringify because a bare array comes back as nodriver's CDP-wrapped
    # [{'type':'string','value':'NCR'}, …] rather than plain strings.
    _OPTIONS_JS = """JSON.stringify((() => {
        %s
        return items.slice(0, 60).map(o => (o.textContent || '').trim());
    })())""" % _MENU_ITEMS_JS

    _ORPHAN_WIDGETS_JS = """JSON.stringify((() => {
        const HINT = /(multiselect|autocomplete|combobox|dropdown|tagsinput|picker|typeahead|chosen|select2|tokenfield)/i;
        const vis = el => (el.offsetParent !== null || el.getClientRects().length)
                       && el.getBoundingClientRect().width > 20;
        const kept = [], out = [];
        for (const el of document.querySelectorAll('div,span,ul')) {
            if (out.length >= 6) break;
            if (el.getAttribute('role')) continue;          // ARIA already has it
            if (el.querySelector('input,select,textarea,button,a[href]')) continue;
            const cls = el.className && el.className.baseVal !== undefined
                ? el.className.baseVal : String(el.className || '');
            if (!HINT.test(cls) && !HINT.test(el.id || '')) continue;
            if (!vis(el)) continue;
            if (kept.some(k => k.contains(el))) continue;   // keep the outermost
            kept.push(el);
            const first = cls.trim().split(/\\s+/)[0];
            const clean = s => (s || '').replace(/\\s+/g, ' ').trim().slice(0, 40);
            // These widgets are usually empty until opened, so their own text
            // says nothing — the surrounding form group's <label> is what
            // tells a caller which field this is.
            let text = clean(el.textContent);
            if (!text) {
                // Climb: in a grid layout the <label> sits in a SIBLING column,
                // so the widget's own container never holds it. Stop at the
                // first ancestor that contains one.
                let up = el.parentElement, lab = null;
                for (let i = 0; i < 4 && up && !lab; i++, up = up.parentElement)
                    lab = up.querySelector('label');
                text = clean(lab && lab.textContent) || clean(el.getAttribute('title'));
            }
            out.push({
                sel: el.id ? '#' + el.id
                    : el.tagName.toLowerCase() + (first ? '.' + first : ''),
                text: text,
            });
        }
        return out;
    })())"""

    async def orphan_widgets(self) -> list[dict[str, str]]:
        """Interactive-looking containers the accessibility tree never exposes.

        jQuery-era widgets are often a bare `<div class="…multiselect">` with
        no role and no native control inside, so they are absent from every
        ARIA snapshot — a caller reading the tree concludes the field does not
        exist and goes hunting through raw DOM. Naming them costs one JS pass.
        """
        with contextlib.suppress(Exception):
            raw = await self.tab.evaluate(self._ORPHAN_WIDGETS_JS)
            res = json.loads(raw) if isinstance(raw, str) else raw
            if isinstance(res, list):
                return [r for r in res if isinstance(r, dict)]
        return []

    async def combo_options(self, idx: int, filter_text: str = "",
                            *, timeout_s: float = 3.0) -> dict[str, Any]:
        """Open a custom combobox and list the options it is showing.

        Custom comboboxes (react-select and friends) render their menu only
        while open, so unlike a native `<select>` the choices cannot be read
        from the closed control — they have to be opened first. Typing
        `filter_text` narrows the menu the same way a person would.
        """
        node = self._index.get(idx)
        if not node:
            return {"ok": False, "why": f"idx {idx} not in the current snapshot"}
        # ArrowDown is the ARIA-standard "open the listbox" gesture and the one
        # combobox libraries all bind. A plain click lands on the inner input
        # and often leaves the menu shut, which is why listing came back empty.
        with contextlib.suppress(Exception):
            await self._focus(node)
            for kind in ("keyDown", "keyUp"):
                await self.tab.send(self._cdp.input_.dispatch_key_event(
                    type_=kind, key="ArrowDown", code="ArrowDown",
                    windows_virtual_key_code=40,
                ))
        if filter_text:
            await self.type(idx, filter_text, clear=False, jitter=False)
        options = await self._poll_options(timeout_s)
        if not options:
            # jQuery-era widgets (select2 and friends) open on a real pointer
            # event and ignore both the keyboard gesture and el.click() — they
            # report success while the menu never renders. Fall back to an
            # actual mouse press at the control's own rect before giving up.
            box = await self.rect(idx)
            if box:
                with contextlib.suppress(Exception):
                    btn = self._cdp.input_.MouseButton("left")
                    for kind in ("mouseMoved", "mousePressed", "mouseReleased"):
                        await self.tab.send(self._cdp.input_.dispatch_mouse_event(
                            type_=kind, x=box["cx"], y=box["cy"],
                            button=btn, click_count=1,
                        ))
                if filter_text:
                    await self.type(idx, filter_text, clear=False, jitter=False)
                options = await self._poll_options(timeout_s)
        return {"ok": bool(options), "options": options}

    async def _poll_options(self, timeout_s: float) -> list[str]:
        """Wait for a menu to render, then read its visible option labels."""
        deadline = asyncio.get_event_loop().time() + timeout_s
        while asyncio.get_event_loop().time() < deadline:
            with contextlib.suppress(Exception):
                raw = await self.tab.evaluate(self._OPTIONS_JS)
                res = json.loads(raw) if isinstance(raw, str) else raw
                if isinstance(res, list) and res:
                    return [str(o) for o in res]
            await asyncio.sleep(0.1)
        return []

    async def combo_select(self, idx: int, value: str,
                           *, timeout_s: float = 3.0) -> dict[str, Any]:
        """Pick `value` from a custom combobox: open, filter, click the option.

        The manual version of this is a five-call dance (click, type, snapshot
        to see the menu, click the option, verify) with two races in it: the
        menu needs a moment to render, and the option unmounts the instant it
        is chosen — reading it back in a separate call hits a null element.
        Doing the whole thing in one place removes both races.
        """
        # Name the element we actually touched: the usual cause of an empty
        # menu is a stale idx pointing at a different control, and the error
        # is where that becomes obvious without another snapshot.
        target = await self.selector_for(idx)
        listing = await self.combo_options(idx, value, timeout_s=timeout_s)
        if not listing["ok"]:
            # Nothing showing: either the filter matched nothing (the common
            # case — say so, and show what DOES exist) or this is not a
            # combobox at all.
            # The failed filter is still sitting in the input and would keep
            # the menu empty — wipe it before asking what the menu holds.
            # Escape first: on widgets whose search box is a DIFFERENT element
            # from the one we hold (select2 puts it inside the dropdown),
            # closing and reopening is the only way to reset the filter.
            with contextlib.suppress(Exception):
                for kind in ("keyDown", "keyUp"):
                    await self.tab.send(self._cdp.input_.dispatch_key_event(
                        type_=kind, key="Escape", code="Escape",
                        windows_virtual_key_code=27,
                    ))
            # Written through the native setter so React sees the reset.
            object_id = await self._object_id(idx)
            if object_id:
                with contextlib.suppress(Exception):
                    await self._call_on(object_id, """function() {
                        const d = Object.getOwnPropertyDescriptor(
                            HTMLInputElement.prototype, 'value');
                        if (d && d.set) d.set.call(this, ''); else this.value = '';
                        this.dispatchEvent(new Event('input', {bubbles: true}));
                        return true;
                    }""")
            unfiltered = await self.combo_options(idx, timeout_s=1.0)
            if unfiltered["ok"]:
                return {"ok": False, "target": target,
                        "why": f"no option matches {value!r}",
                        "options": unfiltered["options"]}
            # Autocomplete-style controls show nothing until the typed text
            # matches, so an empty menu here means the text matched nothing —
            # not that the control is the wrong kind.
            # Never blame the idx here: the menu also stays empty when the
            # widget only opens on a real pointer event, or when it filters to
            # nothing. Saying "wrong idx" sent a caller off re-verifying a
            # target that was correct all along.
            return {"ok": False, "target": target,
                    "why": f"the menu on {target or 'this element'} rendered no "
                           f"options for {value!r} — either nothing matches, or "
                           f"this widget is not menu-driven (try aria_click + "
                           f"aria_snapshot, or set_fields if it wraps a <select>)",
                    "options": []}
        want = json.dumps(value)
        picked = await self.tab.evaluate("""(() => {
            %s
            const want = fold(%s);
            const txt = o => (o.textContent || '').trim();
            const hit = items.find(o => fold(txt(o)) === want)
                     || items.find(o => fold(txt(o)).startsWith(want))
                     || items.find(o => fold(txt(o)).includes(want));
            if (!hit) return null;
            const label = txt(hit);
            // Widgets bind to different events: a plain .click() misses the
            // ones listening for mousedown/mouseup on the item.
            for (const t of ['mousedown', 'mouseup', 'click'])
                hit.dispatchEvent(new MouseEvent(t, {bubbles: true, cancelable: true}));
            return label;
        })()""" % (self._MENU_ITEMS_JS, want))
        if not picked:
            return {"ok": False, "why": f"no option matches {value!r}",
                    "options": listing["options"]}
        return {"ok": True, "picked": str(picked)}

    async def navigate(self, url: str) -> None:
        """Navigate the underlying tab — preserves the stealth payload."""
        await self.tab.get(url)

    # ──────────────────── LLM-friendly convenience methods ────────────────────

    async def find_by_text(self, text: str, *, role_hint: str | None = None,
                           fuzzy: bool = True) -> int | None:
        """Resolve "the button that says X" → ARIA index in one call.

        Refreshes snapshot, scores by name/value match. Returns the best idx
        or None if nothing matches well. fuzzy=True does substring + lowercase
        match; fuzzy=False requires exact name match. An element in a frame of
        another origin is returned only when the page itself has no match.
        """
        await self.snapshot()
        own = await self._best_match(text, role_hint, fuzzy, foreign=False)
        return own if own is not None else await self._best_match(
            text, role_hint, fuzzy, foreign=True)

    async def _best_match(self, text: str, role_hint: str | None, fuzzy: bool,
                          foreign: bool) -> int | None:
        target = fold(text)
        exact: list[int] = []
        best_idx, best_score = None, 0
        for n in self._index.values():
            if role_hint and n.role != role_hint or bool(n.foreign) != foreign:
                continue
            for hay in (n.name, n.value or ""):
                if not hay:
                    continue
                hl = fold(str(hay))
                if (target == hl) if fuzzy else (hay == text):
                    exact.append(n.idx)
                    break
                if fuzzy and target in hl:
                    score = 100 - abs(len(hl) - len(target))
                    if score > best_score:
                        best_idx, best_score = n.idx, score
        if len(exact) == 1:
            return exact[0]
        if exact:
            # Real pages carry duplicates of the same label — a dialog's button
            # and the one still mounted behind it, or a row that scrolled out
            # of view. Returning whichever came first in the tree hands back an
            # element that cannot be clicked, and the click then "succeeds"
            # while nothing happens. Prefer one the user could actually reach.
            return await self._most_reachable(exact)
        return best_idx

    async def _most_reachable(self, idxs: list[int]) -> int:
        """Of several same-named elements, the one actually on screen."""
        ranked: list[tuple[int, int, int]] = []   # (on_screen, rendered, idx)
        for i in idxs:
            object_id = await self._object_id(i)
            if not object_id:
                ranked.append((0, 0, i))
                continue
            try:
                info = await self._call_on(object_id, """function() {
                    const r = this.getBoundingClientRect();
                    const rendered = !!(r.width || r.height)
                        && getComputedStyle(this).visibility !== 'hidden';
                    const onScreen = rendered
                        && r.bottom > 0 && r.right > 0
                        && r.top < innerHeight && r.left < innerWidth;
                    return {rendered: rendered, onScreen: onScreen};
                }""")
            except Exception:  # noqa: BLE001
                info = None
            ranked.append((int(bool(info and info.get("onScreen"))),
                           int(bool(info and info.get("rendered"))), i))
        ranked.sort(key=lambda t: (-t[0], -t[1], t[2]))
        return ranked[0][2]

    async def fill_form(self, fields: dict[str, str], *,
                        clear_first: bool = True) -> dict[str, list[str]]:
        """Fill multiple fields from a {label: value} dict in one call.

        Resolves each label via fuzzy ARIA-name match. Returns lists of
        filled vs skipped field names — letting the caller see which the
        page didn't have or couldn't be typed into.
        """
        filled: list[str] = []
        skipped: list[str] = []
        await self.snapshot()
        for label, value in fields.items():
            idx = await self.find_by_text(
                label,
                role_hint=None,  # accept textbox/searchbox/combobox/etc.
                fuzzy=True,
            )
            if idx is None:
                skipped.append(label)
                continue
            if origin := self._index[idx].foreign:
                # A label alone must not hand a value to an embedded third party.
                skipped.append(f"{label} (only in a frame of {origin}; use aria_type to insist)")
                continue
            ok = await self.type(idx, value, clear=clear_first)
            (filled if ok else skipped).append(label)
            # Snapshot can shift after typing (validation messages appear).
            await self.snapshot()
        return {"filled": filled, "skipped": skipped}

    async def current_state(self) -> dict[str, Any]:
        """One-call orientation: URL + title + interactive count + headings + forms.

        All assembled in a SINGLE tab.evaluate() round-trip — was 4 sequential
        calls (~140ms), now ~30ms. Snapshot uses cache if fresh."""
        await self.snapshot()
        raw = await self.tab.evaluate("""JSON.stringify({
            url: location.href,
            title: document.title,
            h1_h2: Array.from(document.querySelectorAll('h1, h2'))
                .filter(h => h.offsetParent !== null)
                .slice(0, 8)
                .map(h => h.textContent.trim().substring(0, 120)),
            forms: Array.from(document.forms).slice(0, 5).map(f => ({
                action: f.action || '',
                fields: Array.from(f.elements).slice(0, 10).map(e => ({
                    name: e.name || e.id || '',
                    type: e.type || e.tagName.toLowerCase(),
                    placeholder: e.placeholder || '',
                })),
            })),
        })""")
        import json as _j
        state = _j.loads(raw) if isinstance(raw, str) else {}
        state["interactive_count"] = len(self._index)
        return state
