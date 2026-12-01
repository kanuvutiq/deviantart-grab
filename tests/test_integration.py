#!/usr/bin/env python3
"""End-to-end integration test: the WHOLE pipeline at once, real network.

Everything else in tests/ exercises one layer with the others stubbed. This one
runs the actual warrior task chain against the real WixMP CDN:

    ResolveItem  (multi-item, NUL-separated, as deviantart-grab hands out)
      -> PrepareDirectories   (sha1 item dir, warc_file_base, .warc.zst/.gz)
      -> ArchiveItem          (dacore.archive_url -> probe -> tiled crop
                               windows -> stitch -> per-item WARC + _data.txt)
      -> MoveFiles            (promotion with %(dict_project)s.%(dict_id)s)
      -> warcutil.read_records / warcextract  (read the artefact back)

and then audits the artefact the way an ArchiveTeam reviewer would:

  * every `response` record carries a real HTTP status line and headers, and
    WARC-Payload-Digest == sha1(body) while WARC-Block-Digest ==
    sha1(head+body)  (ISO 28500 -- these were simply equal before)
  * crop windows are `response` records; no stitched/assembled copy is written
    at all -- it would only ever duplicate or re-derive bytes already in the
    WARC, so archive_url() does not write one
  * re-pasting the window bodies out of the WARC reproduces the archived image
    pixel-for-pixel, so the stitch geometry is provable from the WARC alone
  * `_data.txt` counts agree with what was actually written

The page HTML is served from a saved capture because deviantart.com's WAF 403s
this network for every HTML route; the CDN (images-wixmp) is reachable, which is
what actually exercises the crop technique.

Run: python3 tests/test_integration.py [path/to/page.html]
"""
import gzip
import hashlib
import io
import json
import os
import re
import shutil
import sys
import tempfile

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, ROOT)
sys.path.insert(0, HERE)

import test_pipeline as T          # noqa: E402  (installs the seesaw stub)
P = T.P
import dacore                      # noqa: E402
import warcutil                    # noqa: E402
from PIL import Image              # noqa: E402
import numpy as np                 # noqa: E402

DEFAULT_PAGE = "/tmp/dal1oc9.html"


def sha1(b):
    return "sha1:" + hashlib.sha1(b).hexdigest()


def split_http(block):
    """(head, body) of an HTTP-framed WARC block."""
    i = block.find(b"\r\n\r\n")
    assert block.startswith(b"HTTP/"), block[:40]
    assert i > 0, "no header terminator"
    return block[:i + 4], block[i + 4:]


def main(page_path=None):
    page_path = page_path or DEFAULT_PAGE
    if not os.path.exists(page_path):
        print("test_integration: SKIP (no page capture at %s)" % page_path)
        return 0
    page_html = open(page_path, encoding="utf-8", errors="replace").read()

    # --- feed the pipeline a multi-item, as the tracker would ---------------
    names = ["deviation:640011897", "url:https://www.deviantart.com/x/art/Y-1"]
    item_name = "\0".join(names)
    data_dir = tempfile.mkdtemp(prefix="da-int-")
    item = T._Item(item_name=item_name, data_dir=data_dir)
    P.ResolveItem().process(item)
    assert item["item_count"] == 2, item["item_count"]
    P.PrepareDirectories(warc_prefix="deviantart").process(item)
    base = item["warc_file_base"]
    assert re.fullmatch(r"deviantart-[0-9a-f]{40}-\d{8}-\d{6}", base), base

    # --- the page fetch: serve the saved capture, keep the real CDN ---------
    real_fetch = dacore.fetch_page_html
    head = (b"HTTP/1.1 200 OK\r\nContent-Type: text/html; charset=utf-8\r\n"
            b"\r\n")

    def fake_fetch_page_html(url, cookies=None, raw_sink=None):
        if raw_sink is not None:
            raw_sink[:] = [{"__raw_head__": head}]
        return page_html

    dacore.fetch_page_html = fake_fetch_page_html
    P.DELAY = 0.0
    ok = False
    try:
        P.ArchiveItem().process(item)
        ok = True
    finally:
        dacore.fetch_page_html = real_fetch
    assert ok

    warc_path = os.path.join(item["item_dir"], base + ".warc." + P.WARC_EXT)
    data_path = os.path.join(item["item_dir"], base + "_data.txt")
    assert os.path.getsize(warc_path) > 0
    manifest = json.loads(open(data_path).read())
    print("  item: %d sub-items, %d archived, %d failed, %.1fs, WARC %s (%d B)"
          % (manifest["item_count"], manifest["archived"], manifest["failed"],
             manifest["seconds"], P.WARC_EXT, os.path.getsize(warc_path)))
    assert manifest["archived"] >= 1, manifest

    # --- read the artefact back and audit every record ---------------------
    records = list(warcutil.read_records(warc_path, zstd_dict=P.ZSTD_DICT))
    types = {}
    for hdr, payload in records:
        t = re.search(r"WARC-Type: (\S+)", hdr).group(1)
        types[t] = types.get(t, 0) + 1
    print("  records: %d total %s" % (len(records), types))
    assert types.get("warcinfo") == 1
    assert types.get("response", 0) >= 2, "page HTML + crop windows expected"

    framed = 0
    windows = {}          # (x, y) -> [body, ...] (one entry per sub-item)
    for hdr, payload in records:
        block = payload
        # read_records yields (header, block); digests are over the block
        rtype = re.search(r"WARC-Type: (\S+)", hdr).group(1)
        target = re.search(r"WARC-Target-URI: (\S+)", hdr)
        target = target.group(1) if target else None
        pdig = re.search(r"WARC-Payload-Digest: (\S+)", hdr).group(1)
        bdig = re.search(r"WARC-Block-Digest: (\S+)", hdr).group(1)
        if rtype == "response":
            h, body = split_http(block)
            framed += 1
            # ISO 28500: payload digest covers the BODY, block digest the whole
            assert sha1(body) == pdig, "payload digest is not sha1(body)"
            assert sha1(block) == bdig, "block digest is not sha1(head+body)"
            assert pdig != bdig, "digests identical -> HTTP head not excluded"
            assert re.match(rb"HTTP/1\.[01] 200", h), h[:40]
            m = re.search(r"/v1/crop/w_(\d+),h_(\d+),x_(\d+),y_(\d+)/",
                          target or "")
            if m:
                windows.setdefault((int(m.group(3)), int(m.group(4))),
                                   []).append(body)
        else:
            assert sha1(block) == pdig == bdig, "resource digests must match"

    print("  %d response records HTTP-framed; payload/block digests distinct "
          "and correct" % framed)
    assert windows, "no crop-window records"
    # Both sub-items were served the SAME captured page, so every window offset
    # legitimately appears once per archived image. Dedupe by content: an
    # offset fetched twice must yield identical bytes.
    arch_paths = [r["record"]["images"][0]["path"]
                  for r in manifest["results"] if r["record"].get("images")]
    assert arch_paths, manifest
    n_imgs = len(arch_paths)
    for off, bodies in windows.items():
        assert len(bodies) == n_imgs, (off, len(bodies), n_imgs)
        assert len({sha1(b) for b in bodies}) == 1, \
            "same crop offset returned different bytes across sub-items"
    print("  %d distinct window offsets x %d archived image(s), byte-identical "
          "on every repeat" % (len(windows), n_imgs))

    # --- re-derive the image from the WARC alone ---------------------------
    arch = Image.open(arch_paths[0]).convert("RGB")
    W, H = arch.size
    plan = manifest["results"][0]["record"]["images"][0]["crop_plan"]
    tw, th = plan["w"], plan["h"]
    canvas = Image.new("RGB", (W, H))
    for (xx, yy), bodies in windows.items():
        tile = Image.open(io.BytesIO(bodies[0]))
        assert tile.size == (tw, th), (tile.size, (tw, th))
        canvas.paste(tile.convert("RGB"), (xx, yy))
    assert set(windows) == {(x, y) for x in plan["xs"] for y in plan["ys"]}, \
        "window set in WARC != crop plan"
    a = np.asarray(arch, dtype=np.int16)
    b = np.asarray(canvas, dtype=np.int16)
    assert a.shape == b.shape, (a.shape, b.shape)
    d = int(np.abs(a - b).max())
    print("  re-pasted %d windows from the WARC over %dx%d (plan %dx%d): "
          "maxdiff %d" % (len(windows), W, H, tw, th, d))
    assert d == 0, "WARC-derived image differs from the archive"

    # --- SetBadUrls: nothing failed here, so item_name must be unchanged ----
    before = item["item_name"]
    P.SetBadUrls().process(item)
    assert item["item_name"] == before, item["item_name"]
    assert item["item_name_original"] == before
    assert item["item_name"].split("\0") == names
    print("  SetBadUrls kept all %d ids (no failures)" % len(names))

    # --- MoveFiles promotes with the tracker's dictionary naming -----------
    # PrepareDirectories already set dict_project/dict_id from
    # TRACKER_ID/ZSTD_DICT_ID; override with fixed values so the filename
    # assertion below doesn't depend on whichever dictionary is live now.
    item["dict_project"] = "deviantart"
    item["dict_id"] = "1714742119"
    P.MoveFiles().process(item)
    promoted = [f for f in os.listdir(data_dir)
                if f.endswith(".warc." + P.WARC_EXT)]
    assert len(promoted) == 1, os.listdir(data_dir)
    assert "deviantart.1714742119.warc." + P.WARC_EXT in promoted[0], promoted
    assert os.path.exists(os.path.join(data_dir, base + "_data.txt"))
    assert not os.path.exists(item["item_dir"])
    print("  MoveFiles promoted: %s" % promoted[0])

    shutil.rmtree(data_dir, ignore_errors=True)
    print("test_integration: full chain OK (multi-item -> real CDN -> framed "
          "WARC -> re-derivation -> SetBadUrls -> promotion)")
    return 0


def main_zstd(page_path=None):
    """Same chain, but forcing the `.warc.zst` + shared-dictionary path that a
    real warrior upload uses (the default run takes the gzip fallback whenever
    `zstandard` or the dictionary is unavailable)."""
    d = warcutil.fetch_zstd_dict(P.TRACKER_ID,
                                 cache_dir=os.path.join(tempfile.gettempdir(),
                                                        "da-zstdict"),
                                 log=lambda *_: None)
    if not d:
        print("test_integration: SKIP zstd pass (dictionary unavailable)")
        return 0
    saved = (P.ZSTD_DICT, P.WARC_EXT)
    P.ZSTD_DICT, P.WARC_EXT = d, "zst"
    try:
        main(page_path)
    finally:
        P.ZSTD_DICT, P.WARC_EXT = saved
    print("test_integration: zstd + shared dictionary path OK")
    return 0


if __name__ == "__main__":
    page = sys.argv[1] if len(sys.argv) > 1 else None
    rc = main(page)
    rc = main_zstd(page) or rc
    sys.exit(rc)
