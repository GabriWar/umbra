"""HAR replay matching, editing and sanitizing. Pure data in, data out."""

from __future__ import annotations

import base64
import contextlib
import copy
import html
import json
import re
from bisect import bisect_left
from collections import Counter
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from functools import lru_cache, partial
from typing import Any
from urllib.parse import parse_qsl, quote, unquote, urlencode, urlsplit, urlunsplit

# ───────────────────────────── JSON paths ─────────────────────────────

_MISSING = object()


def _steps(path: str) -> list[str]:
    """'$.items[0].id' and 'items.0.id' → ['items', '0', 'id']"""
    return [p for p in re.split(r"[.\[\]]+", path.removeprefix("$")) if p]


def json_get(data: Any, path: str) -> Any:
    for step in _steps(path):
        if isinstance(data, dict) and step in data:
            data = data[step]
        elif isinstance(data, list) and step.isdigit() and int(step) < len(data):
            data = data[int(step)]
        else:
            return _MISSING
    return data


def json_set(data: Any, path: str, value: Any) -> None:
    *parents, last = _steps(path)
    for step in parents:
        data = data[int(step)] if isinstance(data, list) else data[step]
    if isinstance(data, list):
        data[int(last)] = value
    else:
        data[last] = value


# ─────────────────────────────── replay ───────────────────────────────

_RULE_KEYS = {"entry", "url_regex", "post_json", "header_match",
              "status", "headers", "body_replace", "set_json"}


@dataclass
class Entry:
    data: dict[str, Any]
    sanitized: bool
    loose: bool
    url_regex: re.Pattern[str] | None = None
    post_json: dict[str, Any] | None = None
    header_match: dict[str, re.Pattern[str]] = field(default_factory=dict)

    @property
    def request(self) -> dict[str, Any]:
        return self.data["request"]


def load(data: dict[str, Any], *, loose: bool = False,
         rules: list[dict[str, Any]] | None = None) -> list[Entry]:
    log = data.get("log", {})
    entries = [Entry(copy.deepcopy(e), bool(log.get("_sanitized")), loose)
               for e in log.get("entries", []) if e.get("request", {}).get("url")]
    for rule in rules or []:
        if unknown := rule.keys() - _RULE_KEYS:
            raise ValueError(f"unknown rule keys {sorted(unknown)}; use {sorted(_RULE_KEYS)}")
        which = rule.get("entry")
        if isinstance(which, int):
            picked = entries[which:which + 1] if which >= 0 else []
        else:
            picked = [e for e in entries if which and which in e.request["url"]]
        if not picked:
            raise ValueError(f"rule entry {which!r} matches nothing: pass an index "
                             f"(0..{len(entries) - 1}) or part of a recorded URL")
        for entry in picked:
            if rule.get("url_regex"):
                entry.url_regex = re.compile(rule["url_regex"])
            if "post_json" in rule:
                entry.post_json = rule["post_json"]
            entry.header_match = {k.lower(): re.compile(v)
                                  for k, v in (rule.get("header_match") or {}).items()}
            _edit(entry.data["response"], rule)
    return entries


def _edit(response: dict[str, Any], rule: dict[str, Any]) -> None:
    if rule.get("status") is not None:
        response["status"] = rule["status"]
    headers = response.get("headers") or []
    if rule.get("headers"):
        new = {k.lower() for k in rule["headers"]}
        headers = [h for h in headers if h["name"].lower() not in new]
        headers += [{"name": k, "value": v} for k, v in rule["headers"].items()]
    if rule.get("body_replace") or rule.get("set_json"):
        text = _body_text(response.get("content") or {})
        if text is None:
            raise ValueError("can't edit a binary response body")
        for pattern, repl in rule.get("body_replace") or []:
            text = re.sub(pattern, repl, text)
        if rule.get("set_json"):
            doc = json.loads(text)
            for path, value in rule["set_json"].items():
                try:
                    json_set(doc, path, value)
                except (KeyError, IndexError, TypeError, ValueError) as e:
                    raise ValueError(f"set_json: no {path!r} in the recorded body") from e
            text = json.dumps(doc, ensure_ascii=False)
        _put_text(response["content"], text)
        headers = [h for h in headers if h["name"].lower() not in ("content-length", "content-encoding")]
    response["headers"] = headers


def _body_text(content: dict[str, Any]) -> str | None:
    """The body as text; None when it is binary."""
    text = content.get("text") or ""
    if content.get("encoding") != "base64":
        return text
    try:
        return base64.b64decode(text).decode()
    except ValueError:
        return None


def _put_text(content: dict[str, Any], text: str) -> None:
    content.pop("encoding", None)
    content.update(text=text, size=len(text.encode()))


def find(entries: list[Entry], method: str, url: str, body: str | None,
         headers: dict[str, str], *, strict: bool) -> dict[str, Any] | None:
    """The recorded entry that answers this request.

    Best first: same method, URL and body; then the same URL with another body
    (not when strict); then, for loose entries, the URL without its query and
    whatever the method. The latest recording wins a tie."""
    headers = {k.lower(): v for k, v in headers.items()}
    best, best_score = None, 0
    clean = (scrub_url(url), scrub_body(body or ""))
    for entry in entries:
        req = entry.request
        want_url, want_body = clean if entry.sanitized else (url, body or "")
        same_method = (req.get("method") or "GET").upper() == method.upper()
        if not all(k in headers and p.search(headers[k]) for k, p in entry.header_match.items()):
            continue
        if entry.post_json is not None:
            try:
                doc = json.loads(body or "")
            except ValueError:
                continue
            if any(json_get(doc, path) != value for path, value in entry.post_json.items()):
                continue
            same_body = True
        else:
            same_body = ((req.get("postData") or {}).get("text") or "") == want_body
        if entry.url_regex is not None:
            same_url = bool(entry.url_regex.fullmatch(url))
        else:
            same_url = req["url"] == want_url
        if same_url and same_method and (same_body or not strict):
            score = 4 if same_body else 3
        elif (entry.loose and entry.url_regex is None and (same_body or not strict)
              and req["url"].partition("?")[0] == want_url.partition("?")[0]):
            score = 2 if same_method else 1
        else:
            continue
        if score >= best_score:
            best, best_score = entry.data, score
    return best


# ────────────────────────────── sanitize ──────────────────────────────

MARK = "REDACTED"
_JSON = "(json)"  # counted along with the secrets by name

_DROP_HEADERS = {"authorization", "proxy-authorization", "cookie", "set-cookie", "set-cookie2"}
# Anywhere in a name …
_SECRET_PART = re.compile(
    r"passw|passphrase|passcode|secret|token|api_?key|access_?key|private_?key|credential|"
    r"csrf|xsrf|signature|session_?id|card_?num|authorization", re.I)
# … or as a whole word of it: "sid", but not "side".
_SECRET_WORD = {"pwd", "pass", "auth", "sid", "sig", "jwt", "otp", "totp", "pin", "cvv", "cvc", "ssn",
                "cpf", "cookie", "session", "sessid", "nonce", "email", "phone"}
# Names that look secret and only describe one.
_NOT_SECRET = re.compile(r"token_?type|(token|session|password)s?_?(count|length|limit|expiry|expires)"
                         r"|expires_?in|max_tokens", re.I)
# Where a word can start, also right after an escape: %20ghp_…, \\nghp_…
_START = r"(?:(?<![a-zA-Z0-9_%])|(?<=%[0-9a-fA-F]{2})|(?<=\\[nrt])|(?<=\\u[0-9a-fA-F]{4}))"
_PATTERNS = [re.compile(p) for p in (
    r"eyJ[\w-]{5,}\.[\w-]{5,}\.[\w-]*",                                # JWT
    _START + r"(?i:(?:bearer|basic)\s+)[\w.~+/=-]{8,}",
    _START + r"(?:sk|pk|rk)[-_](?:live|test|proj|ant)?[-_]?[\w-]{16,}",        # API keys by prefix
    _START + r"(?:gh[pousr]_\w{20,}|github_pat_\w{20,}|glpat-[\w-]{16,}|xox[a-z]-[\w-]{10,})",
    _START + r"(?:AKIA[A-Z0-9]{16}(?![a-zA-Z0-9_])|AIza[\w-]{30,})",
    r"(?<=://)(?:[^/\s:@\"'<>?#]{0,64}:[^/\s@\"'<>]{1,256}|[^/\s@\"'<>?#]{1,320})(?=@)",  # user:password@
    r"(?:\+|%2[Bb])\d{1,3}(?:[ +.-]|%20)?\(?\d{1,4}\)?(?:(?:[ +.-]|%20)?\d{2,4}){2,4}(?![a-zA-Z0-9_])",             # +55 11 91234-5678
)]
_EMAIL = re.compile(r"(?<![\w.+-])(?:[\w.+-]|%2[Bb]){1,64}(?:@|%40|\\{1,16}u0040|&#0{0,5}64;)[\w-]{1,63}(?:\.[\w-]{1,63})+")
_CARD = re.compile(_START + r"\d(?:(?:[ +-]|%20)?\d){12,18}(?![a-zA-Z0-9_])")


def _is_secret_name(name: str) -> bool:
    if _NOT_SECRET.search(name):
        return False
    words = re.sub(r"([a-z0-9])([A-Z])", r"\1_\2", name).lower()
    return bool(_SECRET_PART.search(re.sub(r"[^a-z0-9]+", "_", words))
                or _SECRET_WORD & set(re.split(r"[^a-z0-9]+", words)))


def _luhn(digits: str) -> bool:
    total = 0
    for i, d in enumerate(reversed(digits)):
        n = int(d) * (2 if i % 2 else 1)
        total += n - 9 if n > 9 else n
    return total % 10 == 0


def _scrub_text(text: str) -> str:
    """Values that give themselves away by their shape."""
    text = _EMAIL.sub("redacted@example.com", text)
    for pattern in _PATTERNS:
        text = pattern.sub(MARK, text)
    return _CARD.sub(lambda m: MARK if _luhn(re.sub(r"%20|\D", "", m[0])) else m[0], text)


def _shapes(text: str) -> list[tuple[int, int]]:
    """Where _scrub_text finds something."""
    return ([m.span() for p in (_EMAIL, *_PATTERNS) for m in p.finditer(text)]
            + [m.span() for m in _CARD.finditer(text) if _luhn(re.sub(r"%20|\D", "", m[0]))])


def _is_json(text: str) -> bool:
    try:
        json.loads(text)
    except (ValueError, RecursionError):
        return False
    return True


def _merge(spans: Iterable[tuple[int, int]]) -> list[tuple[int, int]]:
    """Sorted, overlaps joined, empty ones dropped."""
    out: list[tuple[int, int]] = []
    for start, stop in sorted(spans):
        if out and start < out[-1][1]:
            out[-1] = (out[-1][0], max(stop, out[-1][1]))
        elif stop > start:
            out.append((start, stop))
    return out


class _Scrubber:
    """`seen` collects what stood under a secret name, so that the same value
    can be removed wherever else it turns up."""

    def __init__(self, extra: Iterable[re.Pattern[str]] = (), known: Iterable[str] = ()) -> None:
        self.seen: set[str] = set()
        self._known = frozenset(known)  # secrets from anywhere in the HAR
        self._extra = tuple(extra)
        self.names: Counter[str] = Counter()  # secrets found, by name
        self.withheld = 0
        self._depth = 0

    def text(self, text: str) -> str:
        """A decoded value, with no structure left that a match could break."""
        out, end = [], 0
        for start, stop in self._cuts(text):
            out += [text[end:start], MARK]
            end = stop
        return _scrub_text("".join([*out, text[end:]]))

    def _cuts(self, text: str, secrets: Iterable[str] = ()) -> list[tuple[int, int]]:
        """Where `redact` matches, plus everything that looks like a secret and
        any of `secrets` a match touches: none of them has to be recognised
        again in what is left."""
        cuts = _merge(m.span() for p in self._extra for m in p.finditer(text))
        if not cuts:
            return []
        starts = [start for start, _ in cuts]
        touched = []
        for value in secrets:
            for m in _any_encoding(value).finditer(text):
                i = bisect_left(starts, m.end()) - 1  # the last cut starting before its end
                if i >= 0 and cuts[i][1] > m.start():
                    touched.append(m.span())
        return _merge([*cuts, *_shapes(text), *touched])

    def _secret(self, name: str, value: str) -> str:
        self.names[name] += 1
        self.seen.update((value, unquote(value)))
        return MARK

    def recorded(self, clean: Callable[[str], str], text: str) -> str:
        """clean(text) without anything `redact` matches in it as recorded.

        The matches are cut out first: cleaning may write the text differently.
        A cut can also take the name off a secret, or break the JSON that says
        where it ends. When less is found than before, nothing of it is kept."""
        if not self._extra:
            return clean(text)
        self.names.clear()
        extra, self._extra = self._extra, ()  # what is there without any cut
        seen, self.seen = self.seen, set()
        clean(text)
        found, self.seen = self.seen, seen | self.seen
        self._extra = extra
        before = self.names.copy()
        self.names.clear()
        out = clean(self._cut(text, (found | self._known) - {"", MARK}))
        if before.keys() - {_JSON} and before - self.names:
            self.withheld += 1
            return MARK
        return out

    def _cut(self, text: str, secrets: Iterable[str]) -> str:
        """All patterns look at the original, so none hides a match from another."""
        is_json = text.lstrip()[:1] in ("{", "[") and _is_json(text)
        out, end = [], 0
        for start, stop in self._cuts(text, secrets):
            cut, mark = text[start:stop], MARK
            if is_json and cut[0] == '"':  # took quotes along: put some back
                if re.search(r'"\s{0,9}:', cut):
                    mark = f'"{MARK}":0'
                elif cut[-1] == '"' and len(cut) > 1:
                    mark = f'"{MARK}"'
            out += [text[end:start], mark]
            end = stop
        result = "".join([*out, text[end:]])
        if is_json and not _is_json(result):  # a number: 42 → REDACTED
            quoted = re.sub(rf"([:\[,]\s{{0,9}}){MARK}(?=\s{{0,9}}[,\]}}])", rf'\1"{MARK}"', result)
            return quoted if _is_json(quoted) else result
        return result

    def value(self, name: str, value: str) -> str:
        if not _is_secret_name(name) or not value:
            return self.body(value)
        return self._secret(name, value)

    def pairs(self, query: str) -> str:
        """a=b&c=d. Untouched when there is nothing to hide, encoding included."""
        pairs = parse_qsl(query, keep_blank_values=True)
        clean = [(k, self.value(k, v)) for k, v in pairs]
        return query if clean == pairs else urlencode(clean)

    def url(self, url: str) -> str:
        try:
            parts = urlsplit(url)
        except ValueError:
            return self.text(url)
        fragment = self.pairs(parts.fragment) if "=" in parts.fragment else parts.fragment
        if "@" in parts.netloc:
            self._secret("userinfo", parts.password or "")
            self.seen.update((parts.username or "", unquote(parts.username or "")))
        return urlunsplit((parts.scheme, parts.netloc.rpartition("@")[2], self.text(parts.path),
                           self.pairs(parts.query), fragment))

    def tree(self, node: Any, secret: str = "") -> Any:
        if isinstance(node, dict):
            # {"name": "password", "value": "…"}
            named = next((node[k] for k in ("name", "key", "id", "field")
                          if isinstance(node.get(k), str) and _is_secret_name(node[k])), "")
            return {self.text(k): self.tree(v, secret or (k if _is_secret_name(k) else "")
                                            or (named if k in ("value", "values", "content") else ""))
                    for k, v in node.items()}
        if isinstance(node, list):
            return [self.tree(v, secret) for v in node]
        if isinstance(node, str):
            if secret and node:
                return self._secret(secret, node)
            return self.body(node)
        if secret and isinstance(node, (int, float)) and not isinstance(node, bool):
            self._secret(secret, str(node))
            return 0
        return node

    def body(self, text: str) -> str:
        """Any text, however nested: JSON in a form field in a JSON string …"""
        if self._depth > 8:
            return self.text(text)
        self._depth += 1
        try:
            if text.lstrip()[:1] in ("{", "["):
                with contextlib.suppress(ValueError, RecursionError):
                    doc = json.loads(text)
                    self.names[_JSON] += 1
                    clean = self.tree(doc)
                    if clean == doc:
                        return text
                    spaced = re.search(r'"\s*:\s', text)
                    out = json.dumps(clean, ensure_ascii=False,
                                     separators=(", ", ": ") if spaced else (",", ":"))
                    # The same JSON, and safe in whatever markup or script holds it.
                    for char in "<>&'\u2028\u2029":
                        out = out.replace(char, f"\\u{ord(char):04x}")
                    return out
            if re.fullmatch(r"[\w.\[\]%+-]+=[^\s<>]*", text):
                return self.pairs(text)
            return self._names(text)
        finally:
            self._depth -= 1

    def _names(self, text: str) -> str:
        """Secrets inside scripts, markup, links and multipart forms."""
        def named(m: re.Match[str]) -> str:
            if m["value"] in ("", MARK):
                self.names[m["name"]] += m["value"] == MARK and _is_secret_name(m["name"])
                return m[0]
            if not _is_secret_name(m["name"]):  # data-user="{&quot;token&quot;: …"
                plain = html.unescape(m["value"])
                clean = self.body(plain)
                if clean == plain:
                    return m[0]
                return m["head"] + (html.escape(clean) if plain != m["value"] else clean) + m["tail"]
            return m["head"] + self._secret(m["name"], m["value"]) + m["tail"]

        if re.search("[=:>]", text):
            for pattern in _NAMED:
                text = pattern.sub(named, text)
        return self.text(text)


# Every repeat is bounded: bodies can hold megabytes without a single space.
_NAMED = [re.compile(p, re.S) for p in (
    # key: 'value', "key":"value", key="value"
    r"""(?P<head>(?<![\w-])(?P<name>[\w-]{1,64})["']?\s{0,9}[:=]\s{0,9}(?P<q>["']))(?P<value>(?:(?!(?P=q))[^\\\n]|\\.){0,4096})(?P<tail>(?P=q))""",
    # the same inside a string: {\"key\":\"value\"}
    r"""(?P<head>(?<![\w-])(?P<name>[\w-]{1,64})\\{1,7}["']\s{0,9}:\s{0,9}\\{1,7}["'])(?P<value>[^\\"'\n]{1,4096})(?P<tail>)""",
    # ?key=value&key=value
    r"""(?P<head>(?:[?&;\#]|\\u0026)\s?(?P<name>[\w.\[\]%-]{1,64})=)(?P<value>[^&;\s"'<>\#\\]{1,4096})(?P<tail>)""",
    # <key>value</key>
    r"""(?P<head><(?P<name>[\w:.-]{1,64})>)(?P<value>[^<]{1,4096})(?P<tail></)""",
    # <input name=key value="…">, <meta name=key content="…">, either order
    r"""(?P<head><(?:input|meta)\b[^>]{0,500}?\bname=["']?(?P<name>[\w.\[\]-]+)["']?[^>]{0,500}?\b(?:value|content)=(?P<q>["']))(?P<value>.{0,4096}?)(?P<tail>(?P=q))""",
    r"""(?P<head><(?:input|meta)\b[^>]{0,500}?\b(?:value|content)=(?P<q>["']))(?P<value>[^"'>]{0,4096})(?P<tail>(?P=q)[^>]{0,500}?\bname=["']?(?P<name>[\w.\[\]-]+))""",
    # multipart
    r"""(?P<head>name="(?P<name>[^"]{1,200})"\r?\n(?:[^\r\n]{1,500}\r?\n){0,8}\r?\n)(?P<value>.{0,4096}?)(?P<tail>\r?\n--)""",
)]


def scrub_url(url: str) -> str:
    return _Scrubber().url(url)


def scrub_body(text: str) -> str:
    return _Scrubber().body(text)


@lru_cache(4096)
def _any_encoding(secret: str) -> re.Pattern[str]:
    """Matches it raw or with any of its characters in JSON, URL or HTML escapes."""
    out = []
    for char in re.findall(r"\\+|[^\\]", secret):
        if char[0] == "\\":
            # One group per run: neighbouring repeats would backtrack forever.
            out.append(r"(?i:\\|u005c|%5c|&#0{0,5}92;|&#x0{0,5}5c;){1,64}")
            continue
        if char.isascii() and (char.isalnum() or char in "-_"):
            out.append(char)
            continue
        units = char.encode("utf-16-be").hex()
        forms = [re.escape(char), re.escape(quote(char, safe="")), f"%{ord(char):02x}", re.escape(html.escape(char)),
                 f"&#0{{0,5}}{ord(char)};", f"&#x0{{0,5}}{ord(char):x};",
                 "".join(rf"\\{{1,16}}u{units[i:i + 4]}" for i in range(0, len(units), 4))]
        if char in "\"'/":
            forms.append(r"\\{1,16}" + re.escape(char))
        elif char in "\n\r\t":
            forms.append(r"\\{1,16}" + {"\n": "n", "\r": "r", "\t": "t"}[char])
        elif char == " ":
            forms.append(r"\+")
        # Longest first: "&" must not win over "&amp;".
        out.append("(?i:" + "|".join(sorted(set(forms), key=len, reverse=True)) + ")")
    return re.compile("".join(out))


def sanitize(har: dict[str, Any], redact: list[str] | None = None) -> tuple[dict[str, Any], dict[str, int]]:
    """A copy that is safer to commit, plus what could not be checked.

    Removed: cookies, Authorization, values under secret-looking names (headers,
    query, JSON, forms, inline scripts) and every other copy of them, tokens and
    API keys by shape, emails, card numbers, +country phone numbers, `redact`."""
    extra = [re.compile(p) for p in redact or []]
    # A cut may go through a copy of a secret that only another entry names.
    known = _sanitize(har, [], ())[2] if extra else ()
    return _sanitize(har, extra, known)[:2]


def _sanitize(har: dict[str, Any], extra: list[re.Pattern[str]], known: Iterable[str],
              ) -> tuple[dict[str, Any], dict[str, int], set[str]]:
    out = copy.deepcopy(har)
    scrub = _Scrubber(extra, known)
    binary = 0

    def headers(items: list[dict[str, str]]) -> list[dict[str, str]]:
        kept = []
        for h in items or []:
            name, value = h["name"].lower(), h["value"]
            if name in _DROP_HEADERS:
                if "cookie" in name:
                    parts = value.split(";") if name == "cookie" else re.split(r"[;\n]", value)[:1]
                    scrub.seen.update(p.partition("=")[2].strip() for p in parts)
                else:
                    scrub.seen.add(value.partition(" ")[2] or value)
                continue
            is_url = "://" in value[:12] and " " not in value
            value = scrub.recorded(scrub.url if is_url else partial(scrub.value, h["name"]), value)
            kept.append({**h, "value": value})
        return kept

    for entry in out.get("log", {}).get("entries", []):
        req, resp = entry.get("request") or {}, entry.get("response") or {}
        for part in (req, resp):
            scrub.seen.update(str(c.get("value", "")) for c in part.get("cookies") or [])
            part["cookies"] = []
            part["headers"] = headers(part.get("headers") or [])
        if req.get("url"):
            req["url"] = scrub.recorded(scrub.url, req["url"])
        for q in req.get("queryString") or []:
            q["value"] = scrub.recorded(partial(scrub.value, q["name"]), q["value"])
        if resp.get("redirectURL"):
            resp["redirectURL"] = scrub.recorded(scrub.url, resp["redirectURL"])
        post = req.get("postData") or {}
        if post.get("text"):
            post["text"] = scrub.recorded(scrub.body, post["text"])
            req["bodySize"] = len(post["text"].encode())
        for p in post.get("params") or []:
            p["value"] = scrub.recorded(partial(scrub.value, p["name"]), p.get("value") or "")
        content = resp.get("content") or {}
        if content.get("text"):
            text = _body_text(content)
            if text is None:
                binary += 1
            elif (clean := scrub.recorded(scrub.body, text)) != text or content.get("encoding"):
                _put_text(content, clean)  # as plain text, so that the sweep below sees it too

    # Longest first, or a short secret inside a long one would split it.
    # Under 6 characters it would hit ordinary text ("1", "true").
    secrets = {v for v in scrub.seen | set(known) if len(v) >= 6 and v != MARK}
    copies = [_any_encoding(v) for v in sorted(secrets, key=len, reverse=True)]

    def sweep(node: Any) -> Any:
        if isinstance(node, dict):
            return {k: sweep(v) for k, v in node.items() if k != "encoding"} | (
                {"text": node["text"], "encoding": "base64"} if node.get("encoding") == "base64" else {})
        if isinstance(node, list):
            return [sweep(v) for v in node]
        if isinstance(node, str):
            for pattern in (*copies, *extra):
                node = pattern.sub(MARK, node)
        return node

    out = sweep(out)
    for old, new in zip(har.get("log", {}).get("entries", []), out.get("log", {}).get("entries", [])):
        before, resp = (old.get("response") or {}).get("content") or {}, new.get("response") or {}
        content = resp.get("content") or {}
        if content.get("text") and not content.get("encoding") and content["text"] != _body_text(before):
            _put_text(content, content["text"])
            resp["headers"] = [h for h in resp["headers"] if h["name"].lower() != "content-length"]
    out.setdefault("log", {})["_sanitized"] = True
    return out, {"values_removed": len(scrub.seen), "binary_bodies_unchecked": binary,
                 **({"withheld": scrub.withheld} if scrub.withheld else {})}, secrets
