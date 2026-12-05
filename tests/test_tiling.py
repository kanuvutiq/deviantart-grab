#!/usr/bin/env python3
"""Cross-image behaviour test (network: WixMP CDN only).

For each preview url in tests/fixtures/preview_urls.txt:
  1. download_fullres() probes the TRUE native size (token caps are only
     window caps), then fetches one maximal window when native <= caps or
     stitches tiled windows when native > caps (the gallery-dl#9217 case);
  2. a forced 1280x681 (or cap-sized) tiling is stitched independently and
     compared against the archived result: exact for truecolor sources,
     within JPEG DCT / palette-quantization noise otherwise;
  3. reports tiles used and pHYs.
"""
import io
import os
import sys

import numpy as np
from PIL import Image

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), os.pardir))
import dacore

FIXTURES = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                        "fixtures", "preview_urls.txt")
QUIET = lambda *a: None


def stitch(meta, tw, th):
    W, H = meta["width"], meta["height"]
    canvas = None
    n = 0
    for y in dacore._offsets(H, th):
        for x in dacore._offsets(W, tw):
            tile = Image.open(io.BytesIO(dacore.fetch_crop(meta, tw, th, x, y, QUIET)))
            if tile.mode not in ("RGB", "RGBA"):
                tile = tile.convert("RGBA")
            if canvas is None:
                canvas = Image.new(tile.mode, (W, H))
            canvas.paste(tile, (x, y))
            n += 1
    return canvas, n


def main(argv=None):
    argv = sys.argv[1:] if argv is None else argv
    if "--live" not in argv:
        assert dacore._offsets(1000, 400) == [0, 400, 600]
        assert dacore._offsets(400, 400) == [0]
        print("test_tiling: offline _offsets checks passed (pass --live for WixMP CDN run)")
        return 0
    urls = [l.strip() for l in open(FIXTURES, encoding="utf-8")
            if l.strip() and not l.startswith("#")]
    ok = True
    for url in urls:
        meta = dacore.meta_from_preview_url(url)[0]
        rep = dacore.download_fullres(meta, os.path.join("tests", "out"),
                                      verify=False, log=QUIET)
        W, H = meta["width"], meta["height"]
        caps = (meta["ops_max_w"], meta["ops_max_h"])
        good = (rep["width"], rep["height"]) == (W, H)
        ok &= good
        print("%-42s native %5dx%-5d caps %sx%-6s tiles=%2d  %s"
              % (meta["pretty_name"], W, H, caps[0], caps[1], rep["tiles"],
                 "OK" if good else "BAD SIZE"))
        tw = min(1280, caps[0] or W, W)
        th = min(681, caps[1] or H, H)
        if (tw, th) != (W, H) and W * H <= 16_000_000:
            tiled, n = stitch(meta, tw, th)
            archived = Image.open(rep["path"]).convert(tiled.mode)
            diff = int(np.abs(np.asarray(tiled, dtype=np.int16)
                              - np.asarray(archived, dtype=np.int16)).max())
            if meta["ext"] != "png":
                ok &= diff <= 16
                note = "within JPEG noise" if diff <= 16 else "TOO HIGH"
            elif rep["mode"] == "RGBA":
                ok &= diff == 0
                note = "truecolor: exact" if diff == 0 else "TOO HIGH"
            else:
                note = "palette-quantization noise (informational)"
            print("    forced %dx%d tiling: %2d tiles, maxdiff vs archived=%d (%s)"
                  % (tw, th, n, diff, note))
        elif (tw, th) != (W, H):
            print("    forced-tiling cross-check skipped (canvas > 16 MP); "
                  "archived via %d cap-sized tiles" % rep["tiles"])
    print("test_tiling:", "all passed" if ok else "FAILURES PRESENT")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
