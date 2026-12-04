#!/usr/bin/env python3
"""Extraction / sitemap / WARC / dedupe tests.

Offline: synthetic page state (nested comments, journal, profile), gzipped
sitemap fixtures, WARC round-trip. Network (WixMP CDN only): dedupe smoke.
"""
import gzip
import hashlib
import json
import os
import sys
import tempfile

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), os.pardir))
import dacore
import warcutil
from warcutil import WarcWriter

STATE = {
    "deviation": {"title": "Test Journal", "journalText": "J" * 80,
                  "author": {"username": "authora"}},
    "comments": {"items": [
        {"id": 1, "body": "B" * 60, "author": {"username": "u1"},
         "replies": {"items": [
             {"id": 2, "body": "B" * 60, "author": {"username": "u2"},
              "parentId": 1,
              "replies": {"items": [
                  {"id": 3, "body": "B" * 60, "author": {"username": "u3"},
                   "parentId": 2}]}}]}},
        {"id": 4, "body": "B" * 60, "user": {"username": "u4"}}]},
    "profile": {"username": "authora", "profileText": "P" * 90},
}
HTML = ('<html><head><script>window.__INITIAL_STATE__ = '
        + json.dumps(STATE) + ';</script></head><body>'
          '<img src="https://a.deviantart.net/avatars-big/a/u/authora.png?1"/>'
          '</body></html>')


def test_extraction():
    comments = dacore.extract_comments(HTML)
    ids = [c["id"] for c in comments]
    assert ids == [1, 2, 3, 4], ids
    by_id = {c["id"]: c for c in comments}
    assert [by_id[i]["depth"] for i in (1, 2, 3, 4)] == [0, 1, 2, 0]
    assert by_id[2]["parent"] == 1 and by_id[3]["parent"] == 2
    assert by_id[1]["author"] == "u1" and by_id[4]["author"] == "u4"
    journal = dacore.extract_journal(HTML)
    assert journal and journal["text"] == "J" * 80 and journal["author"] == "authora"
    profile = dacore.extract_profile(HTML)
    assert profile["username"] == "authora" and profile["bio"] == "P" * 90
    assert profile["avatar"].startswith("https://a.deviantart.net/avatars")
    print("test_extraction: comments/journal/profile OK")


def test_outlinks():
    """External links in journal/comment/profile text are collected as
    outlink candidates; DeviantArt's own domains (including its sta.sh and
    fav.me shortlinks) are filtered out, since this archiver already covers
    them directly; duplicates across sources are deduped; trailing sentence
    punctuation is stripped off a bare URL."""
    state = {
        "deviation": {"title": "T", "author": {"username": "artist"},
                     "journalText": ("Shop: https://example-shop.com/mystuff "
                                     "and also https://www.deviantart.com/me "
                                     "(internal). See https://example-shop.com/promo.")},
        "comments": {"items": [
            {"id": 1, "author": {"username": "u1"},
             "body": ("Same shop again: https://example-shop.com/mystuff "
                      "but not https://sta.sh/abc123 (internal).")},
        ]},
        "profile": {"username": "artist",
                   "profileText": ("Follow me: https://twitter.com/artist "
                                   "not https://fav.me/d123 (internal).")},
    }
    html = ("<html><script>window.__INITIAL_STATE__ = " + json.dumps(state)
           + ";</script></html>")
    rec = {"journal": dacore.extract_journal(html),
          "comments": dacore.extract_comments(html),
          "profile": dacore.extract_profile(html)}
    outlinks = dacore.extract_outlinks(rec)
    assert outlinks == ["https://example-shop.com/mystuff",
                        "https://example-shop.com/promo",
                        "https://twitter.com/artist"], outlinks
    for internal in ("deviantart.com", "sta.sh", "fav.me"):
        assert not any(internal in u for u in outlinks), outlinks
    print("test_outlinks: external links collected, DA domains filtered, "
          "duplicates deduped, trailing punctuation stripped")


def test_outlinks_survives_an_unparseable_url_shaped_string():
    """A real, confirmed live crash found on this warrior family's
    newsmth-grab sibling: some real free text produces a URL-shaped
    substring urlsplit() raises ValueError on ('Invalid IPv6 URL')
    instead of just finding no hostname -- this must never abort
    extraction of the other, real outlinks in the same text."""
    rec = {"journal": {"text": ("bad http://example.com·[FROM: 1.2.3.4] "
                                "but good https://real.example/x")},
          "comments": [], "profile": None}
    outlinks = dacore.extract_outlinks(rec)
    assert outlinks == ["https://real.example/x"]
    print("test_outlinks: extract_outlinks skips a URL-shaped string "
          "urlsplit can't parse, instead of crashing the whole extraction")


def test_profile_module_based_page():
    """extract_profile() on DA's CURRENT page structure.

    The legacy `profileText`/`aboutText`/`bioText` fields this function
    originally checked for don't exist anywhere in a real profile page
    (measured: a 2022-12-28 capture of a real account's `/about` page, and
    every other real profile page checked while investigating this, across
    several different accounts). The actual bio lives in a modular layout:
    `layout.<page>.zones.*.installedModulesIds` -> `modules[id]` where
    `modules[id].type == "about"` -> `moduleData`, which carries structured
    fields (country, tagline, website, ...) and the bio at
    `textContent.excerpt`. Without the fix this covers, `extract_profile()`
    silently returned None for every modern page -- the exact class of bug
    `extract_journal()` had before its own fix (assumed-wrong field shape).
    This fixture is the real shape measured, with the username/text changed.
    """
    state = {
        "layout": {"about": {"zones": {"topRight": {
            "installedModulesIds": [111, 222]}}}},
        "modules": {
            111: {"type": "userstats", "moduleData": {"irrelevant": True}},
            222: {"type": "about", "moduleData": {
                "username": "ExampleArtist",
                "tagline": "Comm Closed",
                "website": "example-portfolio.com",
                "textContent": {
                    "excerpt": "I like drawing ponies and other cute things.",
                    "html": {"type": "draft",
                            "markup": '{"blocks":[],"entityMap":{}}'},
                },
            }},
        },
    }
    html = ('<html><script>window.__INITIAL_STATE__ = ' + json.dumps(state)
           + ';</script><body>"username":"ExampleArtist"</body></html>')
    prof = dacore.extract_profile(html)
    assert prof["username"] == "ExampleArtist", prof
    assert prof["bio"] == "I like drawing ponies and other cute things.", prof
    assert prof["tagline"] == "Comm Closed", prof
    assert prof["website"] == "example-portfolio.com", prof

    outlinks = dacore.extract_outlinks({"profile": prof, "comments": [], "journal": None})
    assert outlinks == ["https://example-portfolio.com"], outlinks
    print("test_profile_module_based_page: bio recovered from the real "
          "modular 'about' module structure; profile website surfaced as "
          "an outlink")


def test_sitemaps():
    tmp = tempfile.mkdtemp()
    child_a = os.path.join(tmp, "a.xml.gz")
    child_b = os.path.join(tmp, "b.xml")
    with gzip.open(child_a, "wb") as fh:
        fh.write(b"<urlset><loc>https://www.deviantart.com/u1/art/A-1</loc>"
                 b"<loc>https://www.deviantart.com/u1/art/B-2</loc></urlset>")
    with open(child_b, "w") as fh:
        fh.write("<urlset><loc>https://www.deviantart.com/u2/journal/X-3</loc></urlset>")
    index = os.path.join(tmp, "index.xml.gz")
    with gzip.open(index, "wb") as fh:
        fh.write(("<sitemapindex><sitemap><loc>%s</loc></sitemap>"
                  "<sitemap><loc>%s</loc></sitemap></sitemapindex>"
                  % (child_a, child_b)).encode())
    children = dacore.sitemap_children(index)
    assert children == [child_a, child_b], children
    urls = dacore.sitemap_urls(child_a) + dacore.sitemap_urls(child_b)
    assert urls == ["https://www.deviantart.com/u1/art/A-1",
                    "https://www.deviantart.com/u1/art/B-2",
                    "https://www.deviantart.com/u2/journal/X-3"], urls
    # plain (non-gz, non-index) sitemap falls through as its own child
    assert dacore.sitemap_children(child_b) == [child_b]
    print("test_sitemaps: gz index + children + plain fallback OK")


def test_warc():
    # `resource`, not `response`: these bytes carry no HTTP status line, and
    # a `response` record's Content-Type is `application/http` -- labelling
    # unframed bytes that way would be a lie about what was actually
    # captured, exactly the kind of mislabeling this writer refuses to do.
    tmp = tempfile.mkdtemp()
    path = os.path.join(tmp, "t.warc.gz")
    w = WarcWriter(path)
    w.write_record("resource", "https://example.org/page", b"<html>hi</html>",
                   "text/html")
    w.write_record("resource", "https://example.org/img.png", b"\x89PNG" + b"0" * 40,
                   "image/png")
    w.close()
    with gzip.open(path, "rb") as fh:
        data = fh.read()
    assert data.count(b"WARC/1.0") == 3  # warcinfo + 2 records
    assert b"<html>hi</html>" in data and b"\x89PNG" + b"0" * 40 in data
    digest = warcutil.sha1_digest(b"<html>hi</html>")
    assert digest.encode() in data
    assert b"WARC-Target-URI: https://example.org/img.png" in data
    print("test_warc: 3 records, payloads + digests + target URIs OK")


def test_dedupe():
    fixtures = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                            "fixtures", "preview_urls.txt")
    url = [l.strip() for l in open(fixtures, encoding="utf-8")
           if l.strip() and not l.startswith("#")][1]
    tmp = tempfile.mkdtemp()
    rec1 = dacore.archive_url(url, tmp, log=lambda *a: None)
    assert len(rec1["images"]) == 1
    bases = {r["base_uri"] for r in rec1["images"]}
    rec2 = dacore.archive_url(url, tmp, skip_bases=bases, log=lambda *a: None)
    assert len(rec2["images"]) == 0, "dedupe failed"
    assert rec1["images"][0].get("crop_plan"), "report must carry crop_plan"
    print("test_dedupe: second pass skipped known base_uri; crop_plan present OK")


def test_tiptap_and_state_escaping():
    """Journal/comment text lives in TipTap markup inside a JS string literal.

    Two independent traps, both of which used to make extraction return empty
    without any error:

    1. DA embeds the state as `window.__INITIAL_STATE__ = JSON.parse("...")`,
       and that literal contains `\'` escapes (apostrophes in prose, and
       inline `performance.mark(\'x\')` calls).  `\'` is legal in JavaScript
       and ILLEGAL in JSON, so decoding the literal with json.loads aborts on
       essentially every real page.
    2. Prose is not a `journalText` string.  It is a ProseMirror/TipTap
       document at `@@entities/deviation/<typeId>-<id>/textContent/html/markup`,
       and comments are at `@@streams/comments:<typeId>-<id>/items[]` with the
       same markup shape.
    """
    markup = json.dumps({
        "version": "1",
        "document": {"type": "doc", "content": [
            {"type": "heading", "attrs": {"level": 2},
             "content": [{"type": "text", "text": "Step 1"}]},
            {"type": "paragraph", "content": [
                {"type": "text", "text": "Draw ",
                 "marks": []},
                {"type": "text", "text": "an oval",
                 "marks": [{"type": "bold"}]},
                {"type": "text", "text": " for the head."},
            ]},
            {"type": "paragraph", "content": [
                {"type": "da-deviation", "attrs": {"deviation": {
                    "deviationId": 1376044964, "title": "Hamster@1x",
                    "url": "https://www.deviantart.com/stash/01y24o9k4tjy",
                    "isGif": True, "isDownloadable": True,
                    "media": {"baseUri": "https://images-wixmp-x.wixmp.com/f/u/h.gif",
                              "token": ["t"]}}}},
            ]},
            {"type": "paragraph", "content": [
                {"type": "text", "text": "It's a hamster's world."},
            ]},
        ]},
    })
    comment_markup = {
        "version": "1",
        "document": {"type": "doc", "content": [
            {"type": "paragraph",
             "content": [{"type": "text", "text": "Nice work!"}]}]},
    }
    state = {
        "@@entities": {
            "user": {"47880507": {"userId": 47880507, "username": "Team"}},
            "deviation": {
                "5-1348373109": {
                    "deviationId": 1348373109,
                    "entityId": "5-1348373109",
                    "typeId": 5,
                    "isJournal": True,
                    "title": "Hamster tutorial",
                    "author": 47880507,
                    "publishedTime": "2026-09-02T09:00:04-0700",
                    "license": "none",
                    "filetype": "journal",
                    "textContent": {
                        "excerpt": "Tiny and round",
                        "html": {"type": "tiptap", "markup": markup},
                    },
                },
            },
        },
        "@@streams": {
            "comments:1-1348373109": {
                "items": [
                    {
                        "commentId": 5309058438,
                        "typeId": 1,
                        "itemId": 1348373109,
                        "parentId": None,
                        "posted": "2026-09-06T19:53:49-0700",
                        "authorInfo": {"username": "Mr-Pink-Rose"},
                        "textContent": {
                            "excerpt": "nice",
                            "html": {"type": "tiptap",
                                     "markup": json.dumps(comment_markup)},
                        },
                    },
                ],
            },
        },
    }

    # DeviantArt escapes apostrophes for the JavaScript literal, so on the
    # page an apostrophe appears as backslash-backslash-apostrophe and a
    # JSON decoder aborts on the raw literal ('\\'' is not a JSON escape).
    BS, AP = chr(92), chr(39)
    inner = json.dumps(state)
    assert AP in inner, "fixture must contain an apostrophe to be meaningful"
    literal = json.dumps(inner).replace(AP, BS + BS + AP)
    assert BS + BS + AP in literal
    page = ("<html><script>window.__INITIAL_STATE__ = JSON.parse("
            + literal + ");</script></html>")

    st = dacore.initial_state(page)
    assert isinstance(st, dict), "JS string literal with backslash-apostrophe escapes did not decode"
    assert "@@entities" in st

    j = dacore.extract_journal(page)
    assert j, "journal not extracted from TipTap markup"
    assert j["isJournal"] is True and j["typeId"] == 5
    assert j["deviationId"] == 1348373109
    assert j["author"] == "Team", "userId was not resolved via @@entities/user"
    assert j.get("authorId") == 47880507
    assert "## Step 1" in j["text"], j["text"][:120]
    assert "**an oval**" in j["text"], "bold mark lost"
    assert "It's a hamster's world." in j["text"], "apostrophes lost"
    assert "[embedded deviation Hamster@1x:" in j["text"]
    assert len(j["embedded"]) == 1
    emb = j["embedded"][0]
    assert emb["isGif"] is True and emb["has_ops_token"] is True
    assert emb["baseUri"].endswith("h.gif")
    assert j["markup"] == markup, "verbatim markup not preserved"

    c = dacore.extract_comments(page)
    assert len(c) == 1, "expected 1 comment, got %d (deviation entity leaking in?)" % len(c)
    assert c[0]["id"] == 5309058438
    assert c[0]["author"] == "Mr-Pink-Rose", "authorInfo not used for the name"
    assert c[0]["body"] == "Nice work!"
    assert c[0]["ts"] == "2026-09-06T19:53:49-0700"

    # decode_markup must tolerate plain text and None.
    assert dacore.decode_markup(None) == ""
    assert dacore.decode_markup("just prose") == "just prose"
    print("test_extract: JS-escaped state + TipTap journal/comment extraction")


def test_warcextract():
    """warcextract.py: HTTP head stripped from `response` payloads, digests
    verified, `.warc.zst` readable, and `--rebuild` re-pastes the canvas from
    window records alone."""
    import io
    import warcextract
    from PIL import Image
    import numpy as np

    tmp = tempfile.mkdtemp(prefix="wex-")
    base = ("https://images-wixmp-ed30a86b8c4ca887773594c2.wixmp.com"
            "/f/aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee/dtest-1.png")
    TW, TH, NATIVE = 100, 80, (240, 200)

    def tile(x, y):
        arr = np.zeros((TH, TW, 3), np.uint8)
        arr[:, :, 0] = (x // 8) % 256
        arr[:, :, 1] = (y // 8) % 256
        buf = io.BytesIO()
        Image.fromarray(arr, "RGB").save(buf, format="PNG")
        return buf.getvalue()

    def crop_url(w, h, x, y):
        return "%s/v1/crop/w_%d,h_%d,x_%d,y_%d/%s?token=abc" % (
            base.rsplit("/", 3)[0], w, h, x, y, base.rsplit("/", 1)[-1])

    # offsets tile the canvas exactly: the last one is clamped so x+w == NATIVE
    plan = {"w": TW, "h": TH, "xs": [0, 100, 140], "ys": [0, 80, 120]}
    heads = {}
    for ext in ("gz", "zst"):
        path = os.path.join(tmp, "t.warc." + ext)
        w = WarcWriter(path, compress="zstd" if ext == "zst" else "gzip")
        for y in plan["ys"]:
            for x in plan["xs"]:
                body = tile(x, y)
                head = (b"HTTP/1.1 200 OK\r\nContent-Type: image/png\r\n"
                        b"Content-Length: %d\r\n\r\n" % len(body))
                # ip=/request_line= -- a REAL capture (dacore.http_get())
                # always supplies these, which emits a paired `request`
                # record sharing the SAME WARC-Target-URI as this response
                # (WARC-Concurrent-To). Omitting them here would hide the
                # exact bug a live end-to-end run against the real WixMP CDN
                # found: warcextract's crop-window matching didn't filter by
                # WARC-Type, so that paired request's raw-header-text payload
                # got treated as a second, differing copy of this window's
                # image bytes. Keep this realistic so that regression can't
                # silently come back.
                w.write_record("response", crop_url(TW, TH, x, y), body,
                               "image/png", http_head=head, ip="127.0.0.1",
                               request_line="GET /crop HTTP/1.1",
                               request_headers=[("Host", "images-wixmp.wixmp.com")])
                heads[(x, y)] = head
        # Exercise generic `resource`-record extraction (still used for sidecars
        # like comments.json/journal.json/profile.json) with a derived image as
        # the stand-in payload. archive_url() itself no longer writes a resource
        # record for the stitched image -- see warcextract.py's module docstring.
        canvas = Image.new("RGB", NATIVE)
        for y in plan["ys"]:
            for x in plan["xs"]:
                canvas.paste(Image.open(io.BytesIO(tile(x, y))), (x, y))
        buf = io.BytesIO()
        canvas.save(buf, format="PNG")
        w.write_record("resource", base + "#assembled", buf.getvalue(),
                       "image/png")
        w.close()

        recs = list(warcextract.iter_records(path))
        # warcinfo + 9 (response, request) window pairs + 1 resource
        assert len(recs) == 1 + 9 * 2 + 1, (ext, len(recs))
        for idx, h, payload, hhead in recs:
            if h["WARC-Type"] == "response":
                assert not payload.startswith(b"HTTP/"), (ext, "head not stripped")
                assert payload.startswith(b"\x89PNG"), (ext, payload[:8])
                assert hhead and hhead.startswith(b"HTTP/1.1 200 OK\r\n")
                assert (warcutil.sha1_digest(payload)
                        == h["WARC-Payload-Digest"]), ext
                assert (warcutil.sha1_digest(hhead + payload)
                        == h["WARC-Block-Digest"]), ext
            else:
                assert hhead == b"", ext

        # extraction writes bodies only, and every digest check passes --
        # including the paired `request` records, which must be reported as
        # "no digest to check" rather than a false MISMATCH (they carry no
        # WARC-Payload-Digest by design, same as a real wget-at WARC).
        out = os.path.join(tmp, "out-" + ext)
        import contextlib
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            rc = warcextract.main([path, "--all", "--out-dir", out])
        assert rc == 0, rc
        assert "MISMATCH" not in buf.getvalue(), buf.getvalue()
        assert "no digest to check (request record)" in buf.getvalue()
        files = sorted(os.listdir(out))
        assert len(files) == 1 + 9 * 2 + 1, files
        for f in files:
            assert not open(os.path.join(out, f), "rb").read().startswith(b"HTTP/")
        assert any(f.endswith("_assembled.png") for f in files), files
        assert any(f.startswith("001-crop_") for f in files), files
        assert not any(f.endswith(".json.json") for f in files), files

        # rebuild from the WARC alone must reproduce the archived canvas --
        # and must not be corrupted by the paired `request` records sharing
        # each window's WARC-Target-URI.
        rb = os.path.join(tmp, "rb-" + ext + ".png")
        assert warcextract.main([path, "--rebuild", rb]) == 0
        got = np.asarray(Image.open(rb).convert("RGB"), dtype=np.int16)
        want = np.asarray(canvas.convert("RGB"), dtype=np.int16)
        assert got.shape == want.shape == (NATIVE[1], NATIVE[0], 3), got.shape
        assert int(np.abs(got - want).max()) == 0, ext

        warcextract.main([path, "--list"])   # exercises the listing path
    print("test_warcextract: .warc.gz + .warc.zst both read; response payloads "
          "are bodies only; digests split; --rebuild pixel-exact")


def test_submit_backfeed_success():
    """Protocol match against the real official *-grab projects' lua hooks
    (see warcutil.submit_backfeed's docstring): NUL-joined body with a
    trailing NUL, POSTed to BACKFEED_HOST + key, success means HTTP 200 with
    a JSON {"status_code": 200} body."""
    sent = {}

    class FakeResponse:
        def __init__(self, body):
            self._body = body
        def getcode(self):
            return 200
        def read(self):
            return self._body
        def __enter__(self):
            return self
        def __exit__(self, *a):
            return False

    def fake_urlopen(req, timeout=60):
        sent["url"] = req.full_url
        sent["body"] = req.data
        return FakeResponse(b'{"status_code": 200}')

    import urllib.request
    real = urllib.request.urlopen
    urllib.request.urlopen = fake_urlopen
    try:
        warcutil.submit_backfeed(["https://a.example/1", "https://b.example/2"],
                                 "urls-testkey123", log=lambda *_: None)
    finally:
        urllib.request.urlopen = real
    assert sent["url"] == warcutil.BACKFEED_HOST + "urls-testkey123"
    assert sent["body"] == b"https://a.example/1\x00https://b.example/2\x00"
    print("test_extract: submit_backfeed POSTs a NUL-joined, NUL-terminated "
          "body to BACKFEED_HOST + key, matching the real *-grab projects")


def test_submit_backfeed_retries_then_raises():
    """A permanently-failing backfeed must retry with backoff, then raise --
    never silently drop a discovered outlink."""
    attempts = []

    class FakeResponse:
        def getcode(self):
            return 500
        def read(self):
            return b"error"
        def __enter__(self):
            return self
        def __exit__(self, *a):
            return False

    def fake_urlopen(req, timeout=60):
        attempts.append(1)
        return FakeResponse()

    import urllib.request
    import time as time_module
    real_urlopen = urllib.request.urlopen
    real_sleep = time_module.sleep
    urllib.request.urlopen = fake_urlopen
    time_module.sleep = lambda *_: None
    try:
        raised = False
        try:
            warcutil.submit_backfeed(["https://a.example/1"], "urls-testkey123",
                                     log=lambda *_: None, max_tries=3)
        except Exception:
            raised = True
    finally:
        urllib.request.urlopen = real_urlopen
        time_module.sleep = real_sleep
    assert raised
    assert len(attempts) == 3
    print("test_extract: submit_backfeed retries a failing submission with "
          "backoff, then raises rather than silently dropping it")


def main():
    test_extraction()
    test_outlinks()
    test_outlinks_survives_an_unparseable_url_shaped_string()
    test_profile_module_based_page()
    test_tiptap_and_state_escaping()
    test_sitemaps()
    test_warc()
    test_warcextract()
    test_dedupe()
    test_submit_backfeed_success()
    test_submit_backfeed_retries_then_raises()
    print("test_extract: all passed")


if __name__ == "__main__":
    main()
