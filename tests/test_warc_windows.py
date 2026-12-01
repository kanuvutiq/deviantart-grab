#!/usr/bin/env python3
"""Offline test: every raw crop window lands in the WARC, and re-pasting the
window payloads reproduces the archived image exactly.

This is what makes warcextract.py's documented `response`-per-window claim
true, and it audits the stitch geometry without touching the network:
fetch_crop is replaced by a synthetic window generator whose pixels encode
their own (x, y) offset, so a mis-aligned paste cannot pass.

It also pins the HTTP framing contract end to end: window records must carry
the real status line and headers, warcextract must hand back the BODY alone
(sha1(body) == WARC-Payload-Digest, sha1(head+body) == WARC-Block-Digest),
and the assembled image must be a `resource`, never a headerless `response`.
"""
import io
import os
import re
import sys
import tempfile

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
sys.path.insert(0, os.path.dirname(HERE))

import dacore                                       # noqa: E402
import warcextract                                  # noqa: E402
from warcutil import WarcWriter                     # noqa: E402
from PIL import Image                               # noqa: E402
import numpy as np                                  # noqa: E402

NATIVE = (3000, 2600)
CAPS = (1280, 1280)


FAKE_HEAD = (b"HTTP/1.1 200 OK\r\nContent-Type: image/png\r\n"
             b"X-Test: synthetic-window\r\n\r\n")


def sha1(b):
    # base32, not hex: the IIPC spec's own examples, Common Crawl and
    # Heritrix all encode WARC digests this way, and so does warcio.
    import base64
    import hashlib
    return "sha1:" + base64.b32encode(hashlib.sha1(b).digest()).decode("ascii")


def fake_fetch_crop(meta, w, h, x, y, log=print, head_sink=None):
    """Synthetic window: pixel values encode the ABSOLUTE (x, y) canvas position,
    so a tile pasted at the wrong offset cannot match the archive."""
    if head_sink is not None:
        head_sink[:] = [{"__raw_head__": FAKE_HEAD}]
    i = ((np.arange(w) + x) // 8) % 256
    j = ((np.arange(h) + y) // 8) % 256
    R = np.tile(i, (h, 1))
    G = np.tile(j[:, None], (1, w))
    arr = np.dstack([R, G, (R + G) % 256]).astype(np.uint8)
    buf = io.BytesIO()
    Image.fromarray(arr, "RGB").save(buf, format="PNG")
    return buf.getvalue()


def test_windows():
    dacore.fetch_crop = fake_fetch_crop
    tmp = tempfile.mkdtemp(prefix="warcwin-")
    meta = {
        "base_uri": "https://images-wixmp-ed30a86b8c4ca887773594c2.wixmp.com"
                    "/f/00000000-0000-0000-0000-000000000000"
                    "/dtest00-00000000-0000-0000-0000-000000000000.png",
        "path": "/f/00000000-0000-0000-0000-000000000000"
                "/dtest00-00000000-0000-0000-0000-000000000000.png",
        "ext": "png", "dev_prefix": "dtest00",
        "ops_token": "aaa.bbb.ccc", "ops_max_w": CAPS[0], "ops_max_h": CAPS[1],
        "download_token": None, "pretty_name": "test_item_dtest00",
        "width": NATIVE[0], "height": NATIVE[1],
        "page_url": "https://www.deviantart.com/test/art/x-1",
    }
    warc_path = os.path.join(tmp, "t.warc.gz")
    w = WarcWriter(warc_path)
    rep = dacore.download_fullres(meta, tmp, verify=False, warc=w, log=lambda *_: None)
    w.close()

    recs = list(warcextract.iter_records(warc_path))
    # iter_records() yields (idx, headers, payload, http_head) and has ALREADY
    # split the framing, so `payload` is the bare body for every record type.
    wins = [(h, p, hh) for _, h, p, hh in recs if h.get("WARC-Type") == "response"]
    # Windows are HTTP transactions, so they are `response` records carrying the
    # status line and headers (ISO 28500); the assembled image, written by
    # archive_url(), is a derived `resource` record and is not produced here.
    assert wins, "no window records found"
    for h, p, hh in wins:
        assert hh == FAKE_HEAD, "window record lost its HTTP framing: %r" % hh[:60]
        assert not p.startswith(b"HTTP/"), "head not stripped from payload"
        assert p.startswith(b"\x89PNG"), p[:8]
        assert sha1(p) == h["WARC-Payload-Digest"], \
            "WARC-Payload-Digest is not sha1(body)"
        assert sha1(hh + p) == h["WARC-Block-Digest"], \
            "WARC-Block-Digest is not sha1(head+body)"
        assert h["WARC-Payload-Digest"] != h["WARC-Block-Digest"], \
            "digests identical -> HTTP head was counted in the payload digest"
    for _, h, p, hh in recs:
        # warcinfo is descriptive fields, not a "payload" -- warcio (like the
        # IIPC spec's own warcinfo example) gives it a block digest only.
        if h.get("WARC-Type") == "resource":
            assert hh == b"" and sha1(p) == h["WARC-Payload-Digest"] \
                == h["WARC-Block-Digest"], "unframed record digest wrong"
        elif h.get("WARC-Type") == "warcinfo":
            assert hh == b"" and "WARC-Payload-Digest" not in h \
                and sha1(p) == h["WARC-Block-Digest"], \
                "warcinfo digest wrong"

    tw, th = min(CAPS[0], NATIVE[0]), min(CAPS[1], NATIVE[1])
    xs, ys = dacore._offsets(NATIVE[0], tw), dacore._offsets(NATIVE[1], th)
    want = len(xs) * len(ys)
    assert rep["tiles"] == want, (rep["tiles"], want)
    assert len(wins) == want, "window records %d != tiles %d" % (len(wins), want)
    assert rep["crop_plan"] == {"w": tw, "h": th, "xs": xs, "ys": ys}, rep["crop_plan"]

    pat = re.compile(r"/v1/crop/w_(\d+),h_(\d+),x_(\d+),y_(\d+)/")
    seen, canvas = set(), Image.new("RGB", NATIVE)
    for h, payload, _hh in wins:
        m = pat.search(h["WARC-Target-URI"])
        assert m, h["WARC-Target-URI"]
        ww, hh, xx, yy = map(int, m.groups())
        assert (ww, hh) == (tw, th), (ww, hh, tw, th)
        assert xx in xs and yy in ys, (xx, yy)
        assert (xx, yy) not in seen, "duplicate window %d,%d" % (xx, yy)
        seen.add((xx, yy))
        tile = Image.open(io.BytesIO(payload))
        assert tile.size == (tw, th), tile.size
        canvas.paste(tile, (xx, yy))
    assert seen == {(x, y) for x in xs for y in ys}, "window set != plan"

    arch = Image.open(rep["path"]).convert("RGB")
    a = np.asarray(arch, dtype=np.int16)
    b = np.asarray(canvas, dtype=np.int16)
    assert a.shape == b.shape, (a.shape, b.shape)
    d = int(np.abs(a - b).max())
    assert d == 0, "re-pasted windows differ from archive (maxdiff %d)" % d

    print("test_warc_windows: %d window records (plan %dx%d over %dx%d), HTTP "
          "framing intact, payload/block digests split correctly, re-paste "
          "maxdiff 0" % (len(wins), tw, th, NATIVE[0], NATIVE[1]))


def test_revisit_dedup():
    """A base_uri recurring within one run (a deviation reposted, or linked
    from more than one page/sub-item) must not be re-probed or re-fetched
    from the CDN a second time, and the WARC must carry a `revisit` record
    tying the repeat back to the original window instead of either silently
    dropping it (the old `skip_bases` behaviour) or duplicating the bytes."""
    meta_template = {
        "base_uri": "https://images-wixmp-ed30a86b8c4ca887773594c2.wixmp.com"
                    "/f/00000000-0000-0000-0000-000000000000"
                    "/dtest00-00000000-0000-0000-0000-000000000000.png",
        "path": "/f/00000000-0000-0000-0000-000000000000"
                "/dtest00-00000000-0000-0000-0000-000000000000.png",
        "ext": "png", "dev_prefix": "dtest00",
        "ops_token": "a.b.c", "ops_max_w": 100, "ops_max_h": 80,
        "download_token": None, "pretty_name": "dup_item",
        "width": 100, "height": 80,
    }
    calls = []

    def fake_fetch_crop(meta, w, h, x, y, log=print, head_sink=None):
        calls.append((x, y))
        if head_sink is not None:
            head_sink[:] = [{"__raw_head__":
                            b"HTTP/1.1 200 OK\r\nContent-Type: image/png\r\n\r\n"}]
        arr = np.zeros((h, w, 3), np.uint8)
        arr[:, :, 0] = 42
        buf = io.BytesIO()
        Image.fromarray(arr, "RGB").save(buf, format="PNG")
        return buf.getvalue()

    real_fetch_crop, real_meta_from_preview = dacore.fetch_crop, dacore.meta_from_preview_url
    dacore.fetch_crop = fake_fetch_crop
    dacore.meta_from_preview_url = lambda url: [dict(meta_template)]
    tmp = tempfile.mkdtemp(prefix="revisit-")
    warc_path = os.path.join(tmp, "t.warc.gz")
    w = WarcWriter(warc_path)
    seen = {}
    try:
        rec1 = dacore.archive_url("https://images-wixmp-x.wixmp.com/dup1", tmp,
                                  warc=w, seen_images=seen, log=lambda *_: None)
        rec2 = dacore.archive_url("https://images-wixmp-x.wixmp.com/dup2", tmp,
                                  warc=w, seen_images=seen, log=lambda *_: None)
    finally:
        w.close()
        dacore.fetch_crop = real_fetch_crop
        dacore.meta_from_preview_url = real_meta_from_preview

    assert len(calls) == 1, "second occurrence must NOT re-fetch: %r" % (calls,)
    assert rec1["images"][0]["route"] == "crop", rec1["images"]
    assert rec2["images"][0]["route"] == "revisit", rec2["images"]

    recs = list(warcextract.iter_records(warc_path))
    types = [h.get("WARC-Type") for _, h, _, _ in recs]
    assert types.count("revisit") == 1, types
    assert types.count("response") == 1, types   # NOT fetched/stored twice
    revisit_hdr = next(h for _, h, _, _ in recs if h.get("WARC-Type") == "revisit")
    from warcutil import WarcWriter as _WW
    assert revisit_hdr.get("WARC-Profile") == _WW.REVISIT_PROFILE
    assert revisit_hdr.get("WARC-Refers-To-Target-URI")
    assert revisit_hdr.get("WARC-Refers-To-Date")
    orig_hdr = next(h for _, h, _, _ in recs if h.get("WARC-Type") == "response")
    assert revisit_hdr["WARC-Payload-Digest"] == orig_hdr["WARC-Payload-Digest"]
    print("test_revisit_dedup: duplicate base_uri in one run is not "
          "re-fetched; WARC carries one `revisit` record referring to the "
          "original window, matching its payload digest")


def main():
    test_windows()
    test_revisit_dedup()
    print("test_warc_windows: all assertions passed")


if __name__ == "__main__":
    main()
