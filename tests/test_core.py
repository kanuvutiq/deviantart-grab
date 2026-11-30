#!/usr/bin/env python3
"""Unit tests for dacore parsing/planning helpers (no network needed)."""
import base64
import io
import json
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), os.pardir))
import dacore

T2 = ("eyJ0eXAiOiJKV1QiLCJhbGciOiJIUzI1NiJ9.eyJzdWIiOiJ1cm46YXBwOjdlMGQxODg5ODIyNjQzNzNhNWYw"
      "ZDQxNWVhMGQyNmUwIiwiaXNzIjoidXJuOmFwcDo3ZTBkMTg4OTgyMjY0MzczYTVmMGQ0MTVlYTBkMjZlMCIs"
      "Im9iaiI6W1t7ImhlaWdodCI6Ijw9MjAwMCIsInBhdGgiOiIvZi8xZjhhMjY2NC0zZGNkLTQ3ZjMtYWJiYy1h"
      "YTMwN2FlN2U5ZDkvZDlwY2ZvOS05YTlmNjViOS00ODlmLTRiZGMtYTZiMS0yNjg4NGRmM2JmMmUucG5nIiwi"
      "d2lkdGgiOiI8PTEwMDAifV1dLCJhdWQiOlsidXJuOnNlcnZpY2U6aW1hZ2Uub3BlcmF0aW9ucyJdfQ."
      "t52LEG0UtZ4z9QShoo2Nd4ciEXm3T5cgWGuqnlPl2Ng")
T1 = ("eyJ0eXAiOiJKV1QiLCJhbGciOiJIUzI1NiJ9.eyJzdWIiOiJ1cm46YXBwOjdlMGQxODg5ODIyNjQzNzNhNWYw"
      "ZDQxNWVhMGQyNmUwIiwiaXNzIjoidXJuOmFwcDo3ZTBkMTg4OTgyMjY0MzczYTVmMGQ0MTVlYTBkMjZlMCIs"
      "Im9iaiI6W1t7InBhdGgiOiIvZi8xZjhhMjY2NC0zZGNkLTQ3ZjMtYWJiYy1hYTMwN2FlN2U5ZDkvZDlwY2Zv"
      "OS05YTlmNjViOS00ODlmLTRiZGMtYTZiMS0yNjg4NGRmM2JmMmUucG5nIn1dXSwiYXVkIjpbInVybjpzZXJ2"
      "aWNlOmZpbGUuZG93bmxvYWQiXX0.n5d9MFzt1H48Y6qOt49vNs5SReaqvIAVjKtMz5J8x5s")
BASE = ("https://images-wixmp-ed30a86b8c4ca887773594c2.wixmp.com/f/1f8a2664-3dcd-47f3-abbc-"
        "aa307ae7e9d9/d9pcfo9-9a9f65b9-489f-4bdc-a6b1-26884df3bf2e.png")

# page-like HTML: embedded state carries the NATIVE size (1000x2000), the
# preview url carries an image.operations token whose caps happen to equal
# it here - but caps and native are distinct concepts (see probe_native).
FAKE_HTML = """<html><head>
<script>window.__INITIAL_STATE__ = {"deviation":{"baseUri":"%s",
 "width":1000,"height":2000,"prettyName":"_rinny__by_ariasushiro_d9pcfo9",
 "downloadToken":"%s"}};</script></head>
 <body><img src="%s/v1/fill/w_375,h_750,q_70,strp/_rinny__by_ariasushiro_d9pcfo9-375w.jpg?token=%s"/>
 <a href="%s?token=%s">download</a></body></html>""" % (BASE, T1, BASE, T2, BASE, T1)


def main():
    # base36 ids
    assert dacore.b36(586766169) == "9pcfo9", dacore.b36(586766169)
    # tile planning: exact cover, last tile shifted back, deduped
    assert dacore._offsets(2000, 681) == [0, 681, 1319]
    assert dacore._offsets(2000, 2000) == [0]
    assert dacore._offsets(5100, 1280) == [0, 1280, 2560, 3820]
    assert dacore._offsets(6000, 1600) == [0, 1600, 3200, 4400]
    # metadata extraction from page-like HTML (native from state JSON)
    metas = dacore.extract_metadata(FAKE_HTML)
    assert len(metas) == 1, metas
    m = metas[0]
    assert m["base_uri"] == BASE
    assert m["width"] == 1000 and m["height"] == 2000, (m["width"], m["height"])
    assert m["ops_max_w"] == 1000 and m["ops_max_h"] == 2000
    assert m["ops_token"] == T2 and m["download_token"] == T1
    assert m["pretty_name"] == "_rinny__by_ariasushiro_d9pcfo9", m["pretty_name"]
    assert m["ext"] == "png"
    # crop url shape
    url = dacore.crop_url(m, 1000, 681, 0, 1319)
    assert "/v1/crop/w_1000,h_681,x_0,y_1319/" in url
    assert url.endswith("?token=" + T2)
    # preview-url ingestion: caps recorded, native left unknown (probe later)
    pm = dacore.meta_from_preview_url(
        BASE + "/v1/fill/w_375,h_750,q_70,strp/"
               "_rinny__by_ariasushiro_d9pcfo9-375w.jpg?token=" + T2)[0]
    assert pm["ops_max_w"] == 1000 and pm["ops_max_h"] == 2000
    assert pm["width"] is None and pm["height"] is None
    assert pm["pretty_name"] == "_rinny__by_ariasushiro_d9pcfo9"
    # compact token material: DA's JWT header+payload are deterministic, so a
    # 43-char signature + (path, caps) reproduces a live token byte for byte.
    live_path = ("/f/c78d7236-026a-414a-8b58-4f223817ea70/"
                 "dgdebv7-9393aecc-9843-4637-a3f9-ef449fafa48a.jpg")
    live_prefix = ("eyJ0eXAiOiJKV1QiLCJhbGciOiJIUzI1NiJ9.eyJzdWIiOiJ1cm46YXBwOjdlMGQx"
                   "ODg5ODIyNjQzNzNhNWYwZDQxNWVhMGQyNmUwIiwiaXNzIjoidXJuOmFwcDo3ZTBkMTg4OTgy"
                   "MjY0MzczYTVmMGQ0MTVlYTBkMjZlMCIsIm9iaiI6W1t7ImhlaWdodCI6Ijw9MjQwMCIsInBh"
                   "dGgiOiIvZi9jNzhkNzIzNi0wMjZhLTQxNGEtOGI1OC00ZjIyMzgxN2VhNzAvZGdkZWJ2Ny05"
                   "MzkzYWVjYy05ODQzLTQ2MzctYTNmOS1lZjQ0OWZhZmE0OGEuanBnIiwid2lkdGgiOiI8PTEy"
                   "ODAifV1dLCJhdWQiOlsidXJuOnNlcnZpY2U6aW1hZ2Uub3BlcmF0aW9ucyJdfQ")
    assert dacore.ops_token_prefix(live_path, 1280, 2400) == live_prefix, "prefix mismatch"
    sig = "8ULA_CJFDEvLaGoj1381LN7mYs_sDVNviJDoet91qm8"
    tok = dacore.ops_token(live_path, 1280, 2400, sig)
    assert tok == live_prefix + "." + sig
    assert dacore.token_signature(tok) == sig
    assert dacore.ops_token_prefix(live_path, 1281, 2400) != live_prefix  # caps matter
    tm = dacore.meta_from_token_parts(live_path, 1280, 2400, sig,
                                      pretty_name="989962387_dgdebv7")
    assert tm["ops_token"] == tok and tm["ext"] == "jpg"
    assert tm["ops_max_w"] == 1280 and tm["ops_max_h"] == 2400
    assert tm["width"] is None and tm["height"] is None   # probe, never assume caps
    assert tm["base_uri"].startswith(dacore.WIXMP_HOST + "/f/")
    print("test_core: compact token rebuild is byte-exact vs a live DA token")

    # DA has issued two payload serializations; the older one escapes every
    # slash in the path (3 extra bytes -> a different signature for the same
    # caps+path). Both must be reconstructible, and they must differ.
    import base64 as _b64
    import gzip as _gz
    pth = "/f/1f8a2664-3dcd-47f3-abbc-aa307ae7e9d9/d9pcfo9-x.png"
    cur = dacore.ops_token_prefix(pth, 1000, 2000)
    old_era = dacore.ops_token_prefix(pth, 1000, 2000, escape_slashes=True)
    assert cur != old_era
    pad = lambda b: b + "=" * (-len(b) % 4)
    raw_cur = _b64.urlsafe_b64decode(pad(cur.split(".")[1]))
    raw_old = _b64.urlsafe_b64decode(pad(old_era.split(".")[1]))
    assert len(raw_old) - len(raw_cur) == pth.count("/"), "one backslash per slash"
    assert raw_old.count(b"\\/") == pth.count("/") and raw_cur.count(b"\\/") == 0
    assert raw_old.replace(b"\\/", b"/") == raw_cur          # same claims, one escaping
    vs = dacore.ops_token_variants(pth, 1000, 2000, "SIG")
    assert vs == [cur + ".SIG", old_era + ".SIG"] and vs[0] != vs[1]
    print("test_core: both DA token serializations rebuild (current + escaped-slash era)")

    # Wayback fallback: CDX text is whitespace-separated; snapshot payloads may
    # be gzipped; recovered metadata must carry provenance and native dims.
    calls = {"n": 0}
    cdx = ("20220426191300 https://www.deviantart.com/x/art/Y-1 200\n"
           "20251217144027 https://www.deviantart.com/x/art/Y-1 200\n")
    real_http_get = dacore.http_get

    def fake_http_get(url, headers=None, retries=4, timeout=90, backoff=3.0):
        calls["n"] += 1
        if "cdx/search" in url:
            return cdx.encode(), {}
        assert url.startswith("http://web.archive.org/web/20251217144027id_/"), url
        return _gz.compress(FAKE_HTML.encode()), {}

    dacore.http_get = fake_http_get
    try:
        snaps = dacore.wayback_snapshots("https://www.deviantart.com/x/art/Y-1")
        assert [t for t, _ in snaps] == ["20251217144027", "20220426191300"], snaps
        metas, ts, snap = dacore.meta_from_wayback("https://www.deviantart.com/x/art/Y-1",
                                                   log=lambda *_: None)
        assert ts == "20251217144027" and snap.endswith("id_/https://www.deviantart.com/x/art/Y-1")
        rinny = [x for x in metas if x["ops_token"] == T2]
        assert rinny, "the archived page's image token was not recovered"
        assert all(x["wayback"]["timestamp"] == ts for x in metas)
        assert all(x["page_url"] == "https://www.deviantart.com/x/art/Y-1" for x in metas)
        assert rinny[0]["width"] == 1000 and rinny[0]["height"] == 2000  # native from state
        assert rinny[0]["ops_max_w"] == 1000 and rinny[0]["ops_max_h"] == 2000
    finally:
        dacore.http_get = real_http_get
    print("test_core: Wayback recovery parses CDX, gunzips, and yields a working token + native dims")

    # dev-id guard: DA serves fallback content (another deviation) at the URL
    # of a deleted one, and Wayback archives that. A snapshot that never
    # mentions the requested deviation id must be skipped; if none mentions
    # it, recovery must fail rather than return someone else's artwork.
    def fake_http_get_fallback(url, headers=None, retries=4, timeout=90, backoff=3.0):
        if "cdx/search" in url:
            return ("20251023145005 https://www.deviantart.com/x/art/Y-636265640 200\n").encode(), {}
        return _gz.compress(FAKE_HTML.encode()), {}   # page about a DIFFERENT deviation

    dacore.http_get = fake_http_get_fallback
    try:
        raised = False
        try:
            dacore.meta_from_wayback("https://www.deviantart.com/x/art/Y-636265640",
                                     log=lambda *_: None)
        except dacore.DAError as exc:
            raised = "no image metadata" in str(exc) or "carried no" in str(exc)
        assert raised, "fallback snapshot was trusted"
    finally:
        dacore.http_get = real_http_get
    print("test_core: Wayback guard rejects snapshots that never mention the requested deviation id")

    # --- mature/gated tokens: DA enforces a blurred crop cryptographically,
    # not just an access refusal, and this changed between two real snapshots
    # of a known mature deviation (630617625) measured live: a 2026-03
    # snapshot's token carried a `blur` constraint, 2025-05/2025-12 snapshots
    # of the identical page did not. The walk-back must prefer a clean
    # snapshot over a newer blurred one, not just take the newest that parses.
    def _fake_jwt(path, w, h, blur=None):
        import base64 as _b64

        def b64u(d):
            return _b64.urlsafe_b64encode(
                json.dumps(d, separators=(",", ":")).encode()).decode().rstrip("=")
        obj = {"path": path, "width": "<=%d" % w, "height": "<=%d" % h}
        if blur:
            obj["blur"] = str(blur)
        hdr = b64u({"typ": "JWT", "alg": "HS256"})
        pay = b64u({"obj": [[obj]], "aud": ["urn:service:image.operations"]})
        return hdr + "." + pay + ".sigsigsigsig"

    gated_path = ("/f/aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"
                 "/dgated01-11111111-2222-3333-4444-555555555555.jpg")
    gated_base = "https://images-wixmp-ed30a86b8c4ca887773594c2.wixmp.com" + gated_path
    blurred_token = _fake_jwt(gated_path, 1600, 978, blur=30)
    clean_token = _fake_jwt(gated_path, 1600, 978)

    def gated_page(token):
        return ('<html><body><!-- 630617625 --><img src="%s/v1/fill/w_300,strp/'
               'x-300w.jpg?token=%s"/></body></html>' % (gated_base, token))

    cdx_gated = ("20250519233003 https://www.deviantart.com/x/art/Gated-630617625 200\n"
                "20260303142849 https://www.deviantart.com/x/art/Gated-630617625 200\n")

    def fake_http_get_gated(url, headers=None, retries=4, timeout=90, backoff=3.0):
        if "cdx/search" in url:
            return cdx_gated.encode(), {}
        if "20260303142849" in url:
            return gated_page(blurred_token).encode(), {}
        if "20250519233003" in url:
            return gated_page(clean_token).encode(), {}
        raise AssertionError("unexpected wayback url: %s" % url)

    dacore.http_get = fake_http_get_gated
    try:
        metas, ts, snap = dacore.meta_from_wayback(
            "https://www.deviantart.com/x/art/Gated-630617625", log=lambda *_: None)
        assert ts == "20250519233003", (
            "preferred the newer BLURRED snapshot over the older clean one", ts)
        assert all(not m.get("ops_blur") for m in metas), metas
    finally:
        dacore.http_get = real_http_get
    print("test_core: Wayback walk-back prefers an unconstrained token over a "
          "newer blur-constrained one")

    # when NO snapshot is clean, the blurred one is still returned (degraded
    # metadata beats none), not treated as a failure
    cdx_only_blurred = "20260303142849 https://www.deviantart.com/x/art/Gated-630617625 200\n"

    def fake_http_get_only_blurred(url, headers=None, retries=4, timeout=90, backoff=3.0):
        if "cdx/search" in url:
            return cdx_only_blurred.encode(), {}
        return gated_page(blurred_token).encode(), {}

    dacore.http_get = fake_http_get_only_blurred
    try:
        metas, ts, snap = dacore.meta_from_wayback(
            "https://www.deviantart.com/x/art/Gated-630617625", log=lambda *_: None)
        assert metas and metas[0].get("ops_blur") == 30, metas
    finally:
        dacore.http_get = real_http_get
    print("test_core: a blur-constrained token is still returned as a "
          "fallback when nothing better exists")

    # --- initial_state must decode DA's JSON.parse("...") serialization ----
    # DeviantArt embeds the state blob double-escaped inside a JS string
    # literal, not as a literal object:
    #     window.__INITIAL_STATE__ = JSON.parse("{\"@@HEAD\":{...}}");
    # Brace-matching from the first '{' therefore lands inside a string and
    # json.loads fails.  The old code returned None, which made
    # extract_comments()/extract_journal()/extract_profile() all silently
    # return empty on every archived capture.  Assert both forms parse.
    inner = json.dumps({
        "@@HEAD": {"headState": {"meta": [{"charSet": "utf-8"}]}},
        "browser": {"deviationExtended": {"753186018": {
            "originalFile": {"type": "original", "width": 3500, "height": 2750,
                             "filesize": 1987848},
            "license": "none",
            "tags": [{"name": "balletmusic"}],
        }}},
    })
    page_escaped = ('<html><script>window.__INITIAL_STATE__ = JSON.parse('
                    + json.dumps(inner) + ');</script></html>')
    state = dacore.initial_state(page_escaped)
    assert isinstance(state, dict), "escaped JSON.parse() state was not decoded"
    ext = state["browser"]["deviationExtended"]["753186018"]
    assert ext["originalFile"]["width"] == 3500
    assert ext["originalFile"]["filesize"] == 1987848
    assert ext["license"] == "none"

    page_plain = '<html><script>window.__INITIAL_STATE__ = ' + inner + ';</script></html>'
    state2 = dacore.initial_state(page_plain)
    assert isinstance(state2, dict), "literal-object state stopped parsing"
    assert state2["browser"]["deviationExtended"]["753186018"]["license"] == "none"
    print("test_core: initial_state decodes both JSON.parse(\"...\") and literal-object states")

    # --- a stale file.download token must fall back to the crop route -------
    # file.download tokens rotate; Wayback-recovered ones 401.  The
    # image.operations token on the same page is usually still valid, so a
    # failed download must degrade to crop windows, not fail the deviation.
    # Two bugs lived here: the fallback re-raised because `method` had already
    # been upgraded to "download", and the final verify step re-fetched with
    # the same dead token and crashed a *successful* archive.
    real_http = dacore.http_get
    PNG_1PX = base64.b64decode(
        "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mP8z8AA"
        "AwAB/AF+p7RLAAAAAElFTkSuQmCC")

    def fake_http(url, headers=None, **kw):
        if "token=" in url and url.split("token=")[1].endswith("STALE"):
            raise dacore.DAError("HTTP 401 for %s" % url)
        return PNG_1PX, {"Content-Type": "image/png"}

    meta = {"base_uri": "https://images-wixmp-x.wixmp.com/f/u/a.png",
            "path": "/f/u/a.png", "ext": "png", "pretty_name": "p",
            "width": 1, "height": 1, "ops_max_w": 1, "ops_max_h": 1,
            "ops_token": "OPS", "download_token": "STALE"}
    dacore.http_get = fake_http
    try:
        import tempfile
        with tempfile.TemporaryDirectory() as td:
            rep = dacore.download_fullres(meta, td, log=lambda *_: None)
        assert rep["route"] == "crop", rep["route"]
        assert rep["exact_bytes"] is False
        assert rep["download_failed"] and "401" in rep["download_failed"]
        # an explicitly requested download route must still report the failure
        try:
            with tempfile.TemporaryDirectory() as td:
                dacore.download_fullres(dict(meta), td, method="download",
                                        log=lambda *_: None)
            raise AssertionError("method='download' swallowed a 401")
        except dacore.DAError:
            pass
    finally:
        dacore.http_get = real_http
    print("test_core: stale file.download token degrades to the crop route")

    # --- archive_url must not gate on ops_token ----------------------------
    # `download_fullres` supports three starting conditions: ops-only (crop),
    # both (download, crop fallback), and download-only (whole file -- the only
    # route for animated assets with no operations token). archive_url used to
    # `continue` on anything without an ops_token, which made the third route
    # unreachable: measured on a real journal page, 18 of 19 assets archived and
    # a 14-frame GIF silently dropped. Only an asset with NEITHER token is
    # genuinely unarchivable, and that must be reported, not swallowed.
    import tempfile as _tf
    real_fetch_page = dacore.fetch_page_html
    real_extract = dacore.extract_metadata
    real_dl = dacore.download_fullres
    synthetic = [
        {"base_uri": "https://w/f/u/both.png", "ops_token": "OPS",
         "download_token": "DL", "pretty_name": "both", "ext": "png"},
        {"base_uri": "https://w/f/u/opsonly.png", "ops_token": "OPS",
         "download_token": None, "pretty_name": "opsonly", "ext": "png"},
        {"base_uri": "https://w/f/u/dlonly.gif", "ops_token": None,
         "download_token": "DL", "pretty_name": "dlonly", "ext": "gif"},
        {"base_uri": "https://w/f/u/neither.png", "ops_token": None,
         "download_token": None, "pretty_name": "neither", "ext": "png"},
    ]
    called = []
    dacore.fetch_page_html = lambda url, cookies=None, raw_sink=None: "<html></html>"
    dacore.extract_metadata = lambda html: synthetic
    dacore.download_fullres = lambda meta, out, **kw: (
        called.append(meta["base_uri"]),
        {"base_uri": meta["base_uri"], "pretty_name": meta["pretty_name"],
         "path": out + "/x.png", "width": 1, "height": 1, "mode": "RGB",
         "tiles": 1, "crop_plan": None, "exact_bytes": True,
         "animation_preserved": False, "animation_frames": None,
         "animation_lost": None, "route": "download", "download_failed": None,
         "source_phys": None, "bytes": 1})[-1]
    try:
        with _tf.TemporaryDirectory() as td:
            rec = dacore.archive_url("https://www.deviantart.com/d/x", td,
                                     log=lambda *_: None)
    finally:
        dacore.fetch_page_html = real_fetch_page
        dacore.extract_metadata = real_extract
        dacore.download_fullres = real_dl
    assert called == ["https://w/f/u/both.png", "https://w/f/u/opsonly.png",
                      "https://w/f/u/dlonly.gif"], called
    assert len(rec["images"]) == 3, len(rec["images"])
    assert rec["skipped_assets"] == ["https://w/f/u/neither.png"], rec["skipped_assets"]
    print("test_core: archive_url takes all three token routes; only a "
          "token-less asset is skipped, and it is reported")

    # --- animated source via the single-maximal-crop-window route -----------
    # An asset with no file.download token (ops-only) that happens to be
    # animated must still go through download_fullres: the maximal-window
    # crop branch detects n_frames > 1 and sets animation_preserved=True so
    # the verbatim window bytes get written out instead of a re-encoded,
    # single-frame PNG. A prior bug unconditionally cleared the local `data`
    # variable at the end of the crop branch, so this path crashed with
    # `TypeError: write() argument must be str, not None` the moment it ran.
    from PIL import Image as _Image
    gif_buf = io.BytesIO()
    frame0 = _Image.new("RGB", (4, 4), (255, 0, 0))
    frame1 = _Image.new("RGB", (4, 4), (0, 255, 0))
    frame0.save(gif_buf, format="GIF", save_all=True, append_images=[frame1])
    anim_bytes = gif_buf.getvalue()

    def fake_http_anim(url, headers=None, **kw):
        return anim_bytes, {"Content-Type": "image/gif"}

    anim_meta = {"base_uri": "https://images-wixmp-x.wixmp.com/f/u/anim.gif",
                "path": "/f/u/anim.gif", "ext": "gif", "pretty_name": "anim",
                "width": 4, "height": 4, "ops_max_w": 4, "ops_max_h": 4,
                "ops_token": "OPS", "download_token": None}
    dacore.http_get = fake_http_anim
    try:
        with _tf.TemporaryDirectory() as td:
            rep = dacore.download_fullres(anim_meta, td, log=lambda *_: None)
            with open(rep["path"], "rb") as fh:
                written = fh.read()
    finally:
        dacore.http_get = real_http
    assert rep["animation_preserved"] is True, rep
    assert rep["animation_frames"] == 2, rep
    assert rep["route"] == "crop", rep
    assert written == anim_bytes, "verbatim animated bytes were not preserved"
    print("test_core: animated source via single-maximal-crop-window route "
          "writes verbatim bytes instead of crashing on data=None")

    print("test_core: all assertions passed")


if __name__ == "__main__":
    main()
