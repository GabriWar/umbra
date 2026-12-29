"""HAR matching, editing and sanitizing without a browser."""

from __future__ import annotations

import base64
import html
import itertools
import json
import re
import time
from urllib.parse import quote, unquote

import pytest
from hypothesis import given
from hypothesis import strategies as st

from umbra.driver import har


def entry(url, method="GET", post=None, body="{}", req_headers=(), resp_headers=(), **content):
    return {"request": {"method": method, "url": url, "headers": [{"name": k, "value": v} for k, v in req_headers],
                        "queryString": [], "cookies": [], "postData": {"text": post} if post else None},
            "response": {"status": 200, "headers": [{"name": k, "value": v} for k, v in resp_headers],
                         "cookies": [], "redirectURL": "", "content": {"text": body, **content}}}


def log(*entries):
    return {"log": {"version": "1.2", "entries": list(entries)}}


def ask(entries, url, method="GET", body=None, headers=None, strict=False):
    found = har.find(entries, method, url, body, headers or {}, strict=strict)
    return found and found["response"]["content"]["text"]


def test_matching_prefers_the_closest_entry():
    data = log(entry("http://a/g", "POST", '{"q":1}', "one"), entry("http://a/g", "POST", '{"q":2}', "two"),
               entry("http://a/x?t=1", body="x"))
    exact, loose = har.load(data), har.load(data, loose=True)
    assert ask(exact, "http://a/g", "POST", '{"q":1}') == "one"
    assert ask(exact, "http://a/g", "POST", '{"q":9}') == "two"
    assert ask(exact, "http://a/g", "POST", '{"q":9}', strict=True) is None
    assert ask(exact, "http://a/g") is None
    assert ask(exact, "http://a/x?t=2") is None
    assert ask(loose, "http://a/x?t=2") == ask(loose, "http://a/x", "HEAD") == "x"


def test_rules_match_by_pattern_body_and_header():
    data = log(entry("http://a/s/abc/items", body="items"), entry("http://a/g", "POST", '{"op":"Cart","v":{"ids":[7]}}', "cart"),
               entry("http://a/g", "POST", '{"op":"User"}', "user"), entry("http://a/me", body="ana"))
    entries = har.load(data, rules=[
        {"entry": 0, "url_regex": r"http://a/s/\w+/items"}, {"entry": 1, "post_json": {"op": "Cart", "$.v.ids[0]": 7}},
        {"entry": "/me", "header_match": {"X-User": "^ana$"}}])
    assert ask(entries, "http://a/s/zzz/items", strict=True) == "items"
    assert ask(entries, "http://a/g", "POST", '{"op":"Cart","v":{"ids":[7]},"now":123}', strict=True) == "cart"
    assert ask(entries, "http://a/g", "POST", '{"op":"Cart","v":{"ids":[8]}}', strict=True) is None
    assert ask(entries, "http://a/me", headers={"x-user": "ana"}) == "ana"
    assert ask(entries, "http://a/me", headers={"x-user": "bob"}) is None


def test_rules_edit_the_answer_and_leave_the_file_alone():
    data = log(entry("http://a/1", body='{"cart":{"items":[{"n":"é"}],"total":5}}', resp_headers=[
        ("Content-Length", "40"), ("X-A", "1"), ("Set-Cookie", "a=1"), ("Set-Cookie", "b=2")]))
    before = json.dumps(data)
    [e] = har.load(data, rules=[{"entry": 0, "status": 503, "headers": {"x-a": "2"},
                                 "body_replace": [["é", "è"]], "set_json": {"cart.items[0].id": 1, "cart.total": 0}}])
    response = e.data["response"]
    assert response["status"] == 503
    assert json.loads(response["content"]["text"]) == {"cart": {"items": [{"n": "è", "id": 1}], "total": 0}}
    assert [(h["name"], h["value"]) for h in response["headers"]] == [
        ("Set-Cookie", "a=1"), ("Set-Cookie", "b=2"), ("x-a", "2")]
    assert json.dumps(data) == before


@pytest.mark.parametrize(("rule", "error"), [
    ({"entry": "nope"}, "matches nothing"), ({"entry": 9}, "matches nothing"), ({}, "matches nothing"),
    ({"entry": 0, "url_regexp": "x"}, "unknown rule keys"), ({"entry": 0, "set_json": {"a.b": 1}}, "no 'a.b'"),
    ({"entry": 1, "body_replace": [["a", "b"]]}, "binary")])
def test_bad_rules_are_reported(rule, error):
    binary = base64.b64encode(b"\xff\xfe").decode()
    with pytest.raises(ValueError, match=error):
        har.load(log(entry("http://a/1"), entry("http://a/2", body=binary, encoding="base64")), rules=[rule])


secret = st.text("abcdefghjkmnpqrstuvwxyzABCDEFGH23456789", min_size=12, max_size=30).map(lambda s: "Zq" + s)
# Every way a secret shows up in one recorded exchange, always named as one.
PLACES = {
    "authorization": lambda s: entry("http://a/1", req_headers=[("Authorization", f"Bearer {s}")]),
    "cookie": lambda s: entry("http://a/1", req_headers=[("cookie", f"theme=dark; sid={s}")]),
    "set-cookie": lambda s: entry("http://a/1", resp_headers=[("Set-Cookie", f"sid={s}; Path=/; HttpOnly")]),
    "header": lambda s: entry("http://a/1", req_headers=[("X-Api-Key", s)]),
    "query": lambda s: entry(f"http://a/1?page=2&access_token={s}"),
    "fragment": lambda s: entry(f"http://a/cb#id_token={s}&state=1"),
    "userinfo": lambda s: entry(f"http://bob:{s}@a/1"),
    "location": lambda s: entry("http://a/1", resp_headers=[("Location", f"http://b/?code=1&token={s}")]),
    "json body": lambda s: entry("http://a/1", "POST", json.dumps({"user": {"newPassword": s}})),
    "json list": lambda s: entry("http://a/1", body=json.dumps([{"tokens": ["x", {"v": s}]}])),
    "form": lambda s: entry("http://a/1", "POST", f"user=bob%26co&password={quote(s)}"),
    "multipart": lambda s: entry("http://a/1", "POST", f'--b\r\nContent-Disposition: form-data; name="password"\r\n\r\n{s}\r\n--b--'),
    "hidden input": lambda s: entry("http://a/1", body=f'<form><input type="hidden" name="csrf_token" value="{s}"></form>'),
    "hidden input, value first": lambda s: entry("http://a/1", body=f'<input value="{s}" name="csrf_token">'),
    "meta": lambda s: entry("http://a/1", body=f'<meta name="csrf-token" content="{s}">'),
    "script": lambda s: entry("http://a/1", body=f"<script>window.cfg = {{apiKey: '{s}', debug: true}}</script>"),
    "script json": lambda s: entry("http://a/1", body=f'<script>x({{"sessionToken":"{s}"}})</script>'),
    "relative location": lambda s: entry("http://a/1", resp_headers=[("Location", f"/cb?state=1&token={s}")]),
    "link header": lambda s: entry("http://a/1", resp_headers=[("Link", f'<https://b/x?token={s}>; rel="next"')]),
    "link in page": lambda s: entry("http://a/1", body=f'<a href="/reset?u=1&amp;reset_token={s}">reset</a>'),
    "name/value pair": lambda s: entry("http://a/1", "POST", json.dumps({"fields": [{"name": "password", "value": s}]})),
    "json in json": lambda s: entry("http://a/1", "POST", json.dumps({"body": json.dumps({"password": s})})),
    "json in form": lambda s: entry("http://a/1", "POST", "v=1&data=" + quote(json.dumps({"password": s}))),
    "url in query": lambda s: entry("http://a/1?next=" + quote(f"https://b/?token={s}", safe="")),
    "escaped json in script": lambda s: entry("http://a/1", body=f'<script>x("{{\\"apiKey\\":\\"{s}\\"}}")</script>'),
    "html attribute": lambda s: entry("http://a/1", body=f'<div data-user="{{&quot;token&quot;:&quot;{s}&quot;}}">x</div>'),
    "event handler": lambda s: entry("http://a/1", body=f"""<a onclick="login({{token: '{s}'}})">x</a>"""),
    "xml": lambda s: entry("http://a/1", "POST", f"<Envelope><wsse:Password>{s}</wsse:Password></Envelope>"),
    "base64 body": lambda s: entry("http://a/1", body=base64.b64encode(json.dumps({"token": s}).encode()).decode(), encoding="base64"),
}


@given(place=st.sampled_from(sorted(PLACES)), value=secret)
def test_a_secret_is_gone_from_everywhere(place, value):
    # It also comes back under a harmless name, in a path and in a script.
    note = json.dumps({"note": f"hi {value}"})
    echo = entry(f"http://a/u/{value}/x", body=note)
    encoded = entry("http://a/2", body=base64.b64encode(note.encode()).decode(), encoding="base64")
    clean, _ = har.sanitize(log(PLACES[place](value), echo, encoded))
    text = json.dumps(clean)
    decoded = "".join(har._body_text(e["response"]["content"]) for e in clean["log"]["entries"])
    assert value not in text and value not in decoded


@pytest.mark.parametrize("value", [
    "ana.souza+x@mail.example.org", "4111 1111 1111 1111", "+55 11 91234-5678",
    "eyJhbGciOi.eyJzdWIiOiIx.c2lnbmF0dXJl", "ghp_" + "a1" * 18, "sk-proj-" + "b2" * 12, "AKIA" + "Q" * 16])
def test_personal_data_and_keys_are_found_by_shape(value):
    clean, _ = har.sanitize(log(entry("http://a/1", body=f"<p>contact {value} now</p>")))
    body = clean["log"]["entries"][0]["response"]["content"]["text"]
    assert value not in body and body.startswith("<p>contact ") and body.endswith(" now</p>")


def test_ordinary_data_survives():
    body = ('{"token_type":"bearer","expires_in":3600,"author":"Machado","sessionCount":3,"side":"left",'
            '"orderId":"1234567890123","passed":true,"created":"2026-12-28T10:00:00Z","keyboard":"us"}')
    data = log(entry("http://a/list?page=2&sort=a%2Cb", body=body, req_headers=[("Accept", "text/html, */*")]))
    clean, report = har.sanitize(data)
    assert clean["log"].pop("_sanitized")
    assert clean == data and report == {"values_removed": 0, "binary_bodies_unchecked": 0}


def test_redact_and_binary_report():
    data = log(entry("http://a/1", body=base64.b64encode(b"for Ana Souza").decode(), encoding="base64",
                     resp_headers=[("Content-Length", "13")]), entry("http://a/2", body="//4A", encoding="base64"))
    clean, report = har.sanitize(data, redact=["Ana S\\w+"])
    assert clean["log"]["entries"][0]["response"]["content"]["text"] == "for REDACTED"
    assert clean["log"]["entries"][0]["response"]["headers"] == []
    assert clean["log"]["entries"][1]["response"]["content"]["text"] == "//4A"
    assert report["binary_bodies_unchecked"] == 1


@given(old=secret, new=secret)
def test_a_sanitized_har_still_answers_a_new_session(old, new):
    url, post = "http://a/1?q=x&access_token={}", '{{"op":"Me","password":"{}"}}'
    clean, _ = har.sanitize(log(entry(url.format(old), "POST", post.format(old), "me"), entry("http://a/1?q=y", "POST", "{}", "other")))
    entries = har.load(clean)
    assert ask(entries, url.format(new), "POST", post.format(new), strict=True) == "me"


@pytest.mark.parametrize("body", [
    "a=" * 100_000, "[" * 200_000, "?a=" * 100_000, "://a:" * 80_000, "://" + "a@" * 100_000, "<a>" * 100_000, 'a\\"' * 100_000,
    "a" * 400_000, "a='" * 130_000, "<input " * 60_000, "1 " * 200_000, "a.b@" * 100_000,
    'name="x"\r\n' * 40_000, "var a={b:'c'};" * 30_000], ids=lambda b: b[:8].strip())
def test_large_bodies_are_cleaned_in_reasonable_time(body):
    start = time.perf_counter()
    har.scrub_body(body)
    assert time.perf_counter() - start < 5


@pytest.mark.parametrize("page", [
    """<script>f('{"token":"SECRET","bio":"\\u003c/script\\u003e\\u003cimg onerror=x\\u003e \\u0027+x+\\u0027 \\u0026"}')</script>""",
    """<div data-u='{"token":"SECRET","bio":"\\u0027 onclick=x \\u003cb\\u003e"}'></div>""",
    """<div data-u="{&quot;token&quot;:&quot;SECRET&quot;,&quot;bio&quot;:&quot;&lt;b&gt; &#39; \\u0022&quot;}"></div>"""],
    ids=["script", "attribute", "entities"])
def test_cleaning_never_unescapes_markup(page):
    clean = har.scrub_body(page)
    assert "SECRET" not in clean and "bio" in clean
    for char in "<>'":
        assert clean.count(char) <= page.count(char)
    assert clean.count('"') == page.count('"')


def test_mixed_and_slash_escapes_stay_safe():
    clean = har.scrub_body(r"""{"token":"SECRET","a":"<b>","b":"\u003c/script\u003e","c":"<\/script>"}""")
    assert "<" not in clean
    assert json.loads(clean) == {"token": "REDACTED", "a": "<b>", "b": "</script>", "c": "</script>"}


ODD = "&<é \"'/\\+%\U0001f600"


@given(value=st.text(ODD + "ab1", min_size=8, max_size=20).map(lambda s: "Zq7" + s + "7qZ"))
def test_a_secret_with_odd_characters_leaves_no_copy(value):
    forms = [json.dumps(value)[1:-1], json.dumps(value, ensure_ascii=False)[1:-1], quote(value, safe=""),
             quote(value, safe="").lower().replace("zq7", "Zq7").replace("7qz", "7qZ"), html.escape(value), value]
    forms.append(forms[0].replace("&", r"\u0026").replace("<", r"\u003C"))
    clean, _ = har.sanitize(log(
        entry("http://a/1", "POST", json.dumps({"password": value})),
        entry("http://a/2", body=json.dumps({"note": value, "email": "a@b.co"})),
        *(entry("http://a/3", body=f"<p>{form}</p>") for form in forms)))
    assert "Zq7" not in json.dumps(clean)


def test_redact_sees_the_body_as_recorded():
    clean, _ = har.sanitize(log(entry("http://a/1", body='{"token":"SECRET","firm":"Silva & Co"}')), redact=["Silva & Co"])
    assert "Silva" not in json.dumps(clean)


def test_redact_reaches_every_value_and_cannot_break_the_json():
    # This pattern eats a quote: on the raw body it would leave invalid JSON.
    e = entry("http://a/1?who=Silva+%26+Co", "POST", '{"n":1,"cpfx":"Silva & Co","pin":12345678}',
              req_headers=[("X-Firm", "Silva & Co")], body='{"back":"12345678"}')
    e["request"]["queryString"] = [{"name": "who", "value": "Silva & Co"}]
    clean, _ = har.sanitize(log(e), redact=['"?Silva & Co"?'])
    text = json.dumps(clean)
    assert "Silva" not in text and "12345678" not in text
    assert json.loads(clean["log"]["entries"][0]["request"]["postData"]["text"])["n"] == 1


@pytest.mark.parametrize("value", ["\\" * 30 + "x", '\\"' * 15, "\\ " * 15, "\\/&" * 10, "&" * 30])
def test_a_secret_full_of_backslashes_is_searched_quickly(value):
    pattern = har._any_encoding(value)
    start = time.perf_counter()
    for body in ("\\" * 50_000, value * 2000 + "?", (value[:-1] + "!") * 2000, "&amp;" * 20_000):
        pattern.sub("", body)
    assert time.perf_counter() - start < 5
    assert pattern.sub("", json.dumps(json.dumps(value))).strip('\\"') == ""


@pytest.mark.parametrize("body", ['{"token":"SECRET","firm":"Silva & Co","n":[1,2]}', '{"token": "SECRET", "firm": "Silva & Co"}'])
def test_redact_may_span_names_and_values(body):
    clean, report = har.sanitize(log(entry("http://a/1", body=body)), redact=[r'"firm":\s*"[^"]*"'])
    text = clean["log"]["entries"][0]["response"]["content"]["text"]
    assert "Silva" not in text and "SECRET" not in text and "withheld" not in report


@pytest.mark.parametrize(("body", "redact"), [
    ('{"password":1234,"n":1}', "pass"), ("a=1&pin=1234&b=2", "a=1&"), ('{"tokenCount":5,"token":77}', "Count|to(?=ken\":77)"),
    (json.dumps({"in": '{"pin":1234,"firm":"Silva"}'}), r'Silva\\"')])
def test_a_secret_that_lost_its_name_is_withheld(body, redact):
    clean, report = har.sanitize(log(entry("http://a/1", "POST", body, body)), redact=[redact])
    e = clean["log"]["entries"][0]
    assert e["request"]["postData"]["text"] == e["response"]["content"]["text"] == "REDACTED"
    assert report["withheld"] == 2


@pytest.mark.parametrize(("body", "redact", "want"), [
    (r'{"pin":1,"a":"Silva \u0026 Co"}', r"Silva \\u0026 Co", {"pin": 0, "a": "REDACTED"}),
    ('{"pin":1,"no":42,"x":[42,7]}', r"\b42\b", {"pin": 0, "no": "REDACTED", "x": ["REDACTED", 7]}),
    ('{"pin":1,"no":"Al","x":2}', '"no":"Al"', {"pin": 0, "REDACTED": 0, "x": 2}),
    (r'{"pin":1,"p":"C:\\new"}', r"C:\\\\new", {"pin": 0, "p": "REDACTED"})])
def test_redact_cuts_the_recording_and_keeps_it_json(body, redact, want):
    clean, report = har.sanitize(log(entry("http://a/1", body=body)), redact=[redact])
    assert json.loads(clean["log"]["entries"][0]["response"]["content"]["text"]) == want
    assert "withheld" not in report


def test_redact_matches_urls_and_headers_as_recorded():
    e = entry("http://a/1?who=Silva%20Co&token=abcdefgh", resp_headers=[("Location", "/x?who=Silva%20Co&token=abcdefgh")])
    clean, _ = har.sanitize(log(e), redact=["Silva%20Co"])
    assert "Silva" not in json.dumps(clean)


def test_one_pattern_does_not_hide_a_match_from_another():
    clean, _ = har.sanitize(log(entry("http://a/1", body='{"pin":1,"a":"Silva","b":"Lima"}')),
                            redact=["Silva", '"a":"Silva","b":"Lima"'])
    assert "Lima" not in json.dumps(clean)


@pytest.mark.parametrize("filler", ["\\" * 200_000, "a" * 200_000, "x-" * 100_000])
def test_redact_is_quick_on_long_runs(filler):
    start = time.perf_counter()
    har.sanitize(log(entry("http://a/1", body=json.dumps({"pin": 1, "firm": "Silva", "x": filler}))), redact=["Silva"])
    assert time.perf_counter() - start < 5


def test_redact_inside_a_secret_withholds_nothing():
    clean, report = har.sanitize(log(entry("http://a/1", body='{"password":"ana-1990","n":1}')), redact=["ana"])
    assert clean["log"]["entries"][0]["response"]["content"]["text"] == '{"password":"REDACTED","n":1}'
    assert "withheld" not in report


@pytest.mark.parametrize(("body", "redact", "gone"), [
    # One match is removed twice over, the other not at all: the totals agree.
    (r'{"token":"SECRET","a":"Silva","b":{"c":"Silva"},"d":"x\u0041lma"}', [r"Silva|x\\u0041lma"], "xAlma"),
    # The email rule changes half of a literal match and leaves the name.
    ('{"token":"SECRET","firm":"Silva","mail":"ana@silva.example"}', ['"firm":"Silva","mail":"ana@silva.example"'], "Silva"),
    ('{"token":"SECRET","n":{"age":42},"x":"a@b.co"}', ['"age":42'], '"age":42')])
def test_every_single_match_is_accounted_for(body, redact, gone):
    clean, _ = har.sanitize(log(entry("http://a/1", body=body)), redact=redact)
    text = clean["log"]["entries"][0]["response"]["content"]["text"]
    assert gone not in text and "SECRET" not in text


def test_an_ordinary_pattern_keeps_the_rest_of_the_body():
    body = '{"token":"SECRET","firm":"Silva & Co","other":{"firm":"Lima"},"note":"for Silva & Co"}'
    for pattern in ("Silva & Co", r'"firm":"Silva[^"]*"'):
        clean, report = har.sanitize(log(entry("http://a/1", body=body)), redact=[pattern, "Silva & Co"])
        text = clean["log"]["entries"][0]["response"]["content"]["text"]
        assert "Lima" in text and "Silva" not in text and "withheld" not in report


@given(name=st.text(ODD + "ab1", min_size=4, max_size=12).map(lambda s: "Qx7" + s + "7xQ"),
       ascii_only=st.booleans(), spaced=st.booleans(), depth=st.integers(0, 2))
def test_what_redact_matched_is_never_left_readable(name, ascii_only, spaced, depth):
    def dump(value):
        return json.dumps(value, ensure_ascii=ascii_only, separators=(", ", ": ") if spaced else (",", ":"))
    value = name
    for _ in range(depth):
        value = dump({"in": value})
    body = dump({"token": "SECRET-1", "who": value, "mail": "a@b.co"})
    recorded = name
    for _ in range(depth + 1):  # the pattern as someone would copy it from the file
        recorded = dump(recorded)[1:-1]
    clean, _ = har.sanitize(log(entry("http://a/1", body=body)), redact=[re.escape(recorded)])
    assert "Qx7" not in json.dumps(clean)


def test_a_cut_that_breaks_the_json_around_a_secret_takes_it_along():
    body = json.dumps({"password": json.dumps({"firm": "Silva", "k": "TAIL-7"}), "n": 1})
    clean, _ = har.sanitize(log(entry("http://a/1", body=body)), redact=[r'Silva[^"]*'])
    assert "TAIL-7" not in json.dumps(clean)


@pytest.mark.parametrize(("url", "redact"), [
    ("http://bob:pw-77@shop.example/x", "@shop"), ("http://bob:pw-77@shop.example/x", "http://bob"),
    ("http://tok-77@shop.example/x", "@")])
def test_a_cut_next_to_url_credentials(url, redact):
    clean, _ = har.sanitize(log(entry(url, body=f"<a>{url}</a>")), redact=[redact])
    assert "-77" not in json.dumps(clean)


@pytest.mark.parametrize("wrap", [
    lambda v: f"<p>{v}</p>", lambda v: json.dumps({"pin": 1, "x": f"hi {v}"}), lambda v: "a=1&x=" + quote(v),
    lambda v: json.dumps({"x": v}).replace("@", "\\u0040"), lambda v: v.replace("@", "&#64;")])
@pytest.mark.parametrize(("value", "redact"), [
    ("ana.souza@mail.example", r"mail\.example"), ("ana.souza@mail.example", "ana"), ("ana.souza+x@mail.example", "mail"),
    ("ghp_" + "a1" * 18, "ghp_"), ("AKIA" + "Q" * 16, "AKIA"), ("4111 1111 1111 1111", "4111"), ("+55 11 91234-1111", "91234")])
def test_a_cut_inside_personal_data_takes_all_of_it(value, redact, wrap):
    e = entry("http://a/1", "POST", wrap(value), wrap(value), req_headers=[("X-A", value)])
    clean, _ = har.sanitize(log(e), redact=[redact])
    text = json.dumps(clean)
    for rest in ("souza", "a1a1", "QQQ", "1111"):
        assert rest not in text


@given(place=st.sampled_from(sorted(PLACES)), value=secret, data=st.data())
def test_no_cut_ever_leaves_part_of_a_secret(place, value, data):
    e = PLACES[place](value)
    recorded = json.dumps(e, ensure_ascii=False)
    texts = [e["request"]["url"], (e["request"]["postData"] or {}).get("text") or "",
             har._body_text(e["response"]["content"]) or "",
             *(h["value"] for h in e["request"]["headers"] + e["response"]["headers"])]
    text = data.draw(st.sampled_from([t for t in texts if t]))
    start = data.draw(st.integers(0, len(text) - 1))
    cut = text[start:data.draw(st.integers(start + 1, len(text)))]
    clean, _ = har.sanitize(log(e), redact=[re.escape(cut)])
    left = "".join([json.dumps(clean), *(har._body_text(x["response"]["content"]) for x in clean["log"]["entries"])])
    # Four characters in a row could be chance in "REDACTED" or the markup; six can't.
    assert recorded and not any(value[i:i + 6] in left for i in range(len(value) - 5))


SHAPED = ["ana.souza@mail.example", "4539 1488 0343 6467", "4539148803436467", "+55 11 91234-5678", "ghp_" + "a1b2c3" * 6,
          "AKIA" + "QWERTYUIOPASDFGH", "sk-proj-" + "q9w8e7" * 4, "eyJhbGciOi.eyJzdWIiOiIx.c2lnbmF0dXJl"]
AROUND = ["", " ", "\n", "=", ":", "(", "/", "é"]
WRAPS = [lambda v: f"<p>{v}</p>", lambda v: json.dumps({"n": [1], "x": v}), lambda v: json.dumps({"i": json.dumps({"x": v})}),
         lambda v: "a=1&x=" + quote(v, safe="") + "&b=2", lambda v: f"<script>f({json.dumps(v)})</script>"]


def readable(clean):
    """Everything someone could read out of it, escapes undone."""
    parts = [json.dumps(clean)]
    parts += [t for e in clean["log"]["entries"] for t in (e["request"]["url"], (e["request"]["postData"] or {}).get("text") or "",
                                                           har._body_text(e["response"]["content"]) or "")]
    return "\n".join(parts + [unquote(p) for p in parts])


@given(value=st.sampled_from(SHAPED), before=st.sampled_from(AROUND), after=st.sampled_from([*AROUND, ". "]),
       wrap=st.sampled_from(WRAPS), data=st.data())
def test_no_cut_ever_leaves_part_of_personal_data(value, before, after, wrap, data):
    text = wrap(f"hi{before or ' '}{value}{after or ' '}x")
    start = data.draw(st.integers(0, len(text) - 1))
    cut = text[start:data.draw(st.integers(start + 1, len(text)))]
    clean, _ = har.sanitize(log(entry("http://a/1", "POST", text, text)), redact=[re.escape(cut)])
    left = readable(clean)
    assert not any(value[i:i + 6] in left for i in range(len(value) - 5))


@given(value=st.text(ODD + "ab1", min_size=4, max_size=10).map(lambda s: "Zq7x" + s + "7xqZ"),
       wrap=st.sampled_from([lambda v: f"<script>login({{token: {json.dumps(v)}}})</script>", lambda v: json.dumps({"password": v}),
                             lambda v: json.dumps({"i": json.dumps({"password": v, "n": 1})}), lambda v: "a=1&password=" + quote(v, safe="")]),
       data=st.data())
def test_no_cut_ever_leaves_part_of_an_odd_secret(value, wrap, data):
    text = wrap(value)
    start = data.draw(st.integers(0, len(text) - 1))
    cut = text[start:data.draw(st.integers(start + 1, len(text)))]
    clean, _ = har.sanitize(log(entry("http://a/1", "POST", text, text)), redact=[re.escape(cut)])
    left = readable(clean)
    assert "Zq7x" not in left and "7xqZ" not in left


def test_url_credentials_leave_with_the_user_name():
    clean, _ = har.sanitize(log(entry("http://tokuser-77:pw-secret@shop/x", body="see http://tokuser-77:pw-secret@shop/ by tokuser-77")),
                            redact=["@"])
    assert "-77" not in json.dumps(clean) and "pw-secret" not in json.dumps(clean)


@pytest.mark.parametrize("redact", [None, ["site"], ["pw"], ["ana"]])
def test_url_logins_are_removed_whole(redact):
    # Every order of the characters that could be taken for the end of a login.
    for user in ("ana", "ana@corp", "ana@corp.example", "a" * 100 + "@corp.example", ""):
        for odd in itertools.product(["", "@", ":", "?", "#", "&x="], repeat=2):
            login = f"{user}:pw{odd[0]}x{odd[1]}TAIL-77"
            for text in (f"<p>http://{login}@site/x</p>", f"<p>http://{login.replace(':', '', 1)}@site/x</p>"):
                clean, _ = har.sanitize(log(entry("http://a/1", body=text)), redact=redact)
                assert "TAIL-77" not in json.dumps(clean), login


@given(place=st.sampled_from(sorted(PLACES)), value=secret, named_first=st.booleans(), data=st.data())
def test_no_cut_leaves_part_of_a_copy_named_elsewhere(place, value, named_first, data):
    text = json.dumps({"note": f"hi {value} x"})
    start = data.draw(st.integers(0, len(text) - 1))
    cut = text[start:data.draw(st.integers(start + 1, len(text)))]
    entries = [PLACES[place](value), entry(f"http://a/u/{value}/x", "POST", text, text)]
    clean, _ = har.sanitize(log(*entries[::1 if named_first else -1]), redact=[re.escape(cut)])
    left = readable(clean)
    assert not any(value[i:i + 6] in left for i in range(len(value) - 5))
