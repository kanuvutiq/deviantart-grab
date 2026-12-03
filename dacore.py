"""dacore.py - DeviantArt full-resolution retrieval via WixMP /v1/crop/ windows.

Implements the technique described in
https://github.com/mikf/gallery-dl/issues/9217#issuecomment-6396571273 :

DeviantArt pages embed per-image JWTs. The ``image.operations`` token
authorizes arbitrary crop windows on the WixMP CDN::

    {baseUri}/v1/crop/w_{W},h_{H},x_{X},y_{Y}/{name}-crop-{X}-{Y}.{ext}?token={jwt}

up to the native dimensions encoded in the token's constraints. Requesting
window(s) that cover the whole canvas therefore yields the full-resolution
original without touching the quota-gated ``file.download`` service.

The library works from any text that contains the page's embedded JSON
(raw HTML, or even markdown that still carries the preview URLs + tokens).
"""
from __future__ import annotations

import base64
import hashlib
import io
import json
import os
import random
import re
import struct
import time
import urllib.error
import urllib.parse
import urllib.request

UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36")

JWT_RE = re.compile(r"eyJ[A-Za-z0-9_-]{8,}\.eyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}")
BASEURI_RE = re.compile(
    r"https://images-wixmp-[a-f0-9]+\.wixmp\.com/f/[0-9a-f-]+"
    r"/d[A-Za-z0-9]+-[0-9a-f-]+\.(?:png|jpe?g|gif)")
PRETTY_RE = re.compile(
    r"/([A-Za-z0-9_]+)-(?:crop-\d+-\d+|fullview|prez|\d+[a-z]+)\.(?:png|jpe?g)")


class DAError(Exception):
    """Raised for any unrecoverable fetch/parse problem."""


def _sha1_warc_digest(data):
    """A later `revisit` record's `payload_digest` (tracked in `warc_targets`,
    independent of the WARC itself) must be computed exactly the way
    warcutil.WarcWriter (via warcio) encodes WARC-Payload-Digest, or it will
    never match the original record's -- see warcutil.sha1_digest."""
    import warcutil
    return warcutil.sha1_digest(data)


# --------------------------------------------------------------------------
# low level helpers
# --------------------------------------------------------------------------
def http_get(url, headers=None, retries=4, timeout=90, backoff=3.0):
    """GET with retry/backoff on transient errors. Returns (bytes, headers).

    `headers` also carries three private, underscore-fenced keys a WARC writer
    needs and nothing else should read: `__raw_head__` (verbatim status line +
    response headers, for the HTTP-framed `response` record body),
    `__request_line__` / `__request_headers__` (what was actually sent, for
    the paired `request` record every other ArchiveTeam/IIPC WARC carries --
    a lone `response` record documents what came back but not what was asked
    for), and `__ip__` (the server's resolved address, for `WARC-IP-Address`
    -- best-effort via the live socket; `None` if introspection ever fails,
    rather than fabricating one).
    """
    hdrs = {"User-Agent": UA, "Accept": "*/*", "Accept-Language": "en-US,en;q=0.9"}
    if headers:
        hdrs.update(headers)
    parsed = urllib.parse.urlsplit(url)
    path = parsed.path or "/"
    if parsed.query:
        path += "?" + parsed.query
    request_line = "GET %s HTTP/1.1" % path
    # urllib/http.client silently add these two to every request this makes
    # (confirmed by spying on the real socket write, not assumed): since
    # `hdrs` never sets either itself, they are unconditionally present on
    # the wire, and a `request` record that omits them would under-claim
    # what was actually sent.
    request_headers = ([("Host", parsed.netloc)] + list(hdrs.items())
                       + [("Accept-Encoding", "identity"), ("Connection", "close")])
    last = None
    for attempt in range(retries):
        try:
            req = urllib.request.Request(url, headers=hdrs)
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                body = resp.read()
                hd = dict(resp.headers)
                # WARC `response` records must contain the HTTP transaction,
                # not the bare body: status line, headers, blank line, body.
                # urllib hands us the pieces; rebuild them verbatim.
                try:
                    ver = {9: "HTTP/1.0", 10: "HTTP/1.1", 11: "HTTP/1.1",
                           20: "HTTP/2"}.get(getattr(resp, "version", 11),
                                             "HTTP/1.1")
                except Exception:
                    ver = "HTTP/1.1"
                lines = ["%s %s %s" % (ver, resp.status, resp.reason or "")]
                try:
                    raw_items = resp.headers.items()
                except Exception:
                    raw_items = list(hd.items())
                for k, v in raw_items:
                    lines.append("%s: %s" % (k, v))
                hd["__raw_head__"] = ("\r\n".join(lines) + "\r\n\r\n").encode(
                    "utf-8", "replace")
                hd["__request_line__"] = request_line
                hd["__request_headers__"] = request_headers
                try:
                    hd["__ip__"] = resp.fp.raw._sock.getpeername()[0]
                except Exception:
                    hd["__ip__"] = None
                return body, hd
        except urllib.error.HTTPError as exc:
            last = exc
            if exc.code in (429, 500, 502, 503, 504) and attempt < retries - 1:
                time.sleep(backoff * (attempt + 1) + random.random())
                continue
            raise DAError("HTTP %s for %s" % (exc.code, url)) from exc
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            last = exc
            if attempt < retries - 1:
                time.sleep(backoff * (attempt + 1))
                continue
            raise DAError("network error for %s: %s" % (url, exc)) from exc
    raise DAError("gave up on %s: %s" % (url, last))


def fetch_page_html(url, cookies=None, raw_sink=None):
    """Fetch a deviantart.com page. Raises DAError with a WAF hint on 403.

    `raw_sink` is a one-element list that receives the full `http_get()`
    headers dict (raw HTTP head, request line/headers, resolved IP) so a WARC
    `response`+`request` record pair can carry the full transaction.
    """
    headers = {
        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
        "Referer": "https://www.deviantart.com/",
    }
    if cookies:
        headers["Cookie"] = cookies
    try:
        data, hdrs = http_get(url, headers=headers, retries=2)
        if raw_sink is not None:
            raw_sink[:] = [hdrs]
    except DAError as exc:
        if "403" in str(exc):
            raise DAError(
                "%s -- DeviantArt WAF refused this network. Run from a "
                "residential IP, pass browser cookies (--cookies), or feed "
                "saved page HTML / metadata instead." % exc) from exc
        raise
    return data.decode("utf-8", "replace")


def jwt_payload(token):
    part = token.split(".")[1]
    part += "=" * (-len(part) % 4)
    return json.loads(base64.urlsafe_b64decode(part))


def _constraint(value):
    """'<=1000' -> 1000"""
    if not value:
        return None
    m = re.search(r"(\d+)", str(value))
    return int(m.group(1)) if m else None


def b36(n):
    """DeviantArt deviation ids are base36-encoded in short urls / file names."""
    digits = "0123456789abcdefghijklmnopqrstuvwxyz"
    if n == 0:
        return "0"
    out = []
    while n:
        n, r = divmod(n, 36)
        out.append(digits[r])
    return "".join(reversed(out))


def png_phys(data):
    """Return (ppu_x, ppu_y) from a PNG's pHYs chunk, or None."""
    if data[:8] != b"\x89PNG\r\n\x1a\n":
        return None
    off = 8
    while off + 8 < len(data):
        (length,) = struct.unpack(">I", data[off:off + 4])
        ctype = data[off + 4:off + 8]
        if ctype == b"pHYs":
            x, y, _unit = struct.unpack(">IIB", data[off + 8:off + 17])
            return x, y
        off += 12 + length
    return None


# --------------------------------------------------------------------------
# metadata extraction
# --------------------------------------------------------------------------
def _new_meta(base):
    path = base[base.index("/f/"):]
    ext = os.path.splitext(base)[1].lstrip(".").replace("jpeg", "jpg")
    return {
        "base_uri": base,
        "path": path,
        "ext": ext,
        "dev_prefix": path.rsplit("/", 1)[1].split("-")[0],
        "ops_token": None,
        "ops_max_w": None,
        "ops_max_h": None,
        "ops_blur": None,
        "download_token": None,
        "pretty_name": None,
    }


def extract_metadata(text):
    """Parse every deviation image (baseUri + tokens + size) out of page text."""
    metas = {}
    for m in BASEURI_RE.finditer(text):
        metas.setdefault(m.group(0), _new_meta(m.group(0)))

    for token in set(JWT_RE.findall(text)):
        try:
            payload = jwt_payload(token)
        except Exception:
            continue
        aud = payload.get("aud") or []
        objs = payload.get("obj") or []
        if not objs:
            continue
        first = objs[0]
        o = first[0] if isinstance(first, list) else first
        base = next((b for b in metas if metas[b]["path"] == o.get("path")), None)
        if base is None:
            continue
        meta = metas[base]
        if any("image.operations" in a for a in aud):
            meta["ops_token"] = token
            meta["ops_max_w"] = _constraint(o.get("width"))
            meta["ops_max_h"] = _constraint(o.get("height"))
            # DA cryptographically enforces a blurred crop for an
            # unprivileged viewer of mature/gated content: this constraint is
            # signed into the token itself, not a client-side flag, so there
            # is no way to request the clean image with this same token (see
            # meta_from_wayback, which measured this changing between two
            # real snapshots of one known mature deviation).
            meta["ops_blur"] = _constraint(o.get("blur"))
        elif any("file.download" in a for a in aud):
            meta["download_token"] = token

    for m in PRETTY_RE.finditer(text):
        pn = m.group(1)
        for meta in metas.values():
            if meta["pretty_name"] is None and meta["dev_prefix"] in pn:
                meta["pretty_name"] = pn

    out = []
    for meta in metas.values():
        if meta["ops_token"] is None and meta["download_token"] is None:
            continue
        meta["pretty_name"] = meta["pretty_name"] or ("deviantart-" + meta["dev_prefix"])
        meta["width"] = None
        meta["height"] = None
        out.append(meta)
    state = initial_state(text)
    if state:
        for meta in out:
            got = native_size_from_state(state, meta["path"])
            if got:
                meta["width"], meta["height"] = got
    return out


def meta_from_preview_url(url):
    """Build a metadata dict straight from a WixMP preview URL (?token=...)."""
    m = BASEURI_RE.search(url)
    if not m:
        raise DAError("not a WixMP image url: %s" % url)
    tm = re.search(r"[?&]token=([^&\s)]+)", url)
    if not tm:
        raise DAError("preview url carries no token")
    meta = _new_meta(m.group(0))
    payload = jwt_payload(tm.group(1))
    o = (payload.get("obj") or [[{}]])[0][0]
    meta["ops_token"] = tm.group(1)
    meta["ops_max_w"] = _constraint(o.get("width"))
    meta["ops_max_h"] = _constraint(o.get("height"))
    meta["ops_blur"] = _constraint(o.get("blur"))
    pm = PRETTY_RE.search(url)
    meta["pretty_name"] = pm.group(1) if pm else ("deviantart-" + meta["dev_prefix"])
    # token caps are WINDOW caps, not native size: leave unknown, probe later
    meta["width"], meta["height"] = None, None
    return [meta]


# DeviantArt's web client id, embedded in every image.operations JWT it issues.
JWT_APP = "urn:app:7e0d188982264373a5f0d415ea0d26e0"
WIXMP_HOST = "https://images-wixmp-ed30a86b8c4ca887773594c2.wixmp.com"


def _b64u(raw):
    import base64
    return base64.urlsafe_b64encode(raw).decode().rstrip("=")


def ops_token_prefix(path, cap_w, cap_h, app=JWT_APP, escape_slashes=False):
    """Rebuild the `header.payload` part of a WixMP image.operations JWT.

    DA's preview tokens are deterministic: given the object path and the window
    caps, the header and payload can be recreated byte for byte (verified
    against live tokens), so an index only has to keep the 43-char HMAC
    signature instead of the whole ~500-char JWT. Wrong caps or a wrong path
    produce a token the CDN rejects with 401/403, so mistakes are detectable.
    """
    hdr = _b64u(json.dumps({"typ": "JWT", "alg": "HS256"},
                           separators=(",", ":")).encode())
    # DA has used two payload serializations: current tokens carry the path
    # verbatim, older ones (seen in 2022-era pages, and in Wayback snapshots)
    # escape every slash as "\\/" -- three extra bytes, hence a different
    # signature for the very same caps+path. Try both when a token is rejected.
    txt = json.dumps({"sub": app, "iss": app,
                      "obj": [[{"height": "<=%d" % cap_h, "path": path,
                                "width": "<=%d" % cap_w}]],
                      "aud": ["urn:service:image.operations"]},
                     separators=(",", ":"))
    if escape_slashes:
        # json.dumps never escapes "/", so do it on the serialized text
        txt = txt.replace(path, path.replace("/", "\\/"))
    pay = _b64u(txt.encode())
    return "%s.%s" % (hdr, pay)


def ops_token(path, cap_w, cap_h, sig, app=JWT_APP, escape_slashes=False):
    """Full image.operations JWT from compact token material."""
    return ops_token_prefix(path, cap_w, cap_h, app, escape_slashes) + "." + sig


def ops_token_variants(path, cap_w, cap_h, sig, app=JWT_APP):
    """Both serializations DA has issued, current one first."""
    return [ops_token(path, cap_w, cap_h, sig, app, False),
            ops_token(path, cap_w, cap_h, sig, app, True)]


WAYBACK_CDX = ("http://web.archive.org/cdx/search/cdx?url=%s&output=text"
               "&fl=timestamp,original,statuscode&filter=statuscode:200"
               "&collapse=digest&limit=%d")


def wayback_snapshots(url, limit=8, log=print):
    """200-status Wayback captures of `url`, newest first: [(ts, raw_url)]."""
    import gzip
    from urllib.parse import quote
    key = re.sub(r"^https?://", "", url)
    q = WAYBACK_CDX % (quote(key, safe=""), limit)
    try:
        body, _ = http_get(q, retries=2)
    except DAError as exc:
        log("  wayback cdx failed: %s" % exc)
        return []
    text = body.decode("utf-8", "replace") if isinstance(body, bytes) else body
    out = []
    for line in text.splitlines():
        f = line.split()          # CDX text output is whitespace-separated
        if len(f) >= 2 and f[0].isdigit():
            orig = f[1]
            if not orig.startswith("http"):
                orig = "https://" + orig
            out.append((f[0], "http://web.archive.org/web/%sid_/%s" % (f[0], orig)))
    out.sort(reverse=True)
    return out


def meta_from_wayback(url, limit=8, log=print):
    """Recover image metadata - including a *working* token - from a Wayback
    capture of a DeviantArt page.

    DA's image.operations JWTs carry no expiry, so a token taken off an
    archived page still authorizes native-resolution crops today. That makes
    the Wayback Machine a real fallback when deviantart.com refuses the request
    (WAF 403 from a datacenter IP) or the deviation has been deleted.

    Not every recovered token is equal, though (measured on a known mature
    deviation, three real snapshots of the same page): a 2026-03 snapshot's
    token carried an `obj[].blur` constraint -- DA cryptographically enforces
    a blurred crop for an unprivileged viewer, not merely an access refusal --
    while 2025-05 and 2025-12 snapshots of the identical page did not, meaning
    DA's mature-gating at the CDN-token level evidently changed sometime in
    that window and the newest snapshot is not necessarily the best one to use
    for a gated deviation. So this walks snapshots newest-first as before, but
    keeps the first one that parses as a *fallback* while continuing to look
    for one whose own-image token carries no `blur` constraint, and prefers
    that if one turns up. A `blur`-constrained token is still real metadata
    (it is not nothing), so this never refuses to return it -- it only
    refuses to settle for it while a better snapshot might exist.

    Returns (metas, timestamp, snapshot_url); raises DAError if no capture
    yields image metadata.
    """
    snaps = wayback_snapshots(url, limit=limit, log=log)
    if not snaps:
        raise DAError("no 200-status Wayback capture for %s" % url)
    fallback = None
    for ts, raw in snaps:
        try:
            body, _ = http_get(raw, retries=2, timeout=180)
        except DAError as exc:
            log("  wayback %s: %s" % (ts, exc))
            continue
        if body[:2] == b"\x1f\x8b":
            import gzip
            body = gzip.decompress(body)
        text = body.decode("utf-8", "replace")
        # Guard: DA serves fallback content (another deviation by the same
        # artist) at the URL of a deleted deviation, and Wayback faithfully
        # archives that. Require the requested deviation id to actually
        # appear in the snapshot before trusting any of its images.
        mdev = re.search(r"-(\d{6,})(?:[/?#]|$)", url)
        if mdev and not re.search(r"\b%s\b" % mdev.group(1), text):
            log("  wayback %s: snapshot never references deviation %s "
                "(fallback/redirect content?) - skipping" % (ts, mdev.group(1)))
            continue
        try:
            metas = extract_metadata(text)
        except DAError:
            metas = []
        if not metas:
            log("  wayback %s: no image metadata in %d bytes" % (ts, len(body)))
            continue
        state = initial_state(text)
        if state:
            for m in metas:
                if not m.get("width"):
                    dims = native_size_from_state(state, m["path"])
                    if dims:
                        m["width"], m["height"] = dims
                m.setdefault("page_url", url)
                m["wayback"] = {"timestamp": ts, "snapshot": raw}
        blurred = [m["base_uri"] for m in metas if m.get("ops_blur")]
        log("  wayback %s: %d image(s) recovered%s" % (
            ts, len(metas),
            " (%d blur-constrained)" % len(blurred) if blurred else ""))
        if not blurred:
            return metas, ts, raw
        if fallback is None:
            fallback = (metas, ts, raw)
    if fallback:
        log("  no snapshot of %s had an unconstrained token; using the "
            "blur-constrained fallback from %s" % (url, fallback[1]))
        return fallback
    raise DAError("Wayback captures of %s carried no image metadata" % url)


def token_signature(token):
    """The only part of a JWT that has to be stored to reconstruct it."""
    return token.rsplit(".", 1)[-1]


def meta_from_token_parts(path, cap_w, cap_h, sig, pretty_name=None,
                          page_url=None, base_uri=None, app=JWT_APP):
    """Build a metadata dict from (path, caps, signature) - no page fetch.

    Native size stays unknown and is recovered by probe_native(), exactly as
    for a token taken off a page.
    """
    base = base_uri or (WIXMP_HOST + path)
    meta = _new_meta(base)
    meta["ops_token"] = ops_token(path, cap_w, cap_h, sig, app)
    meta["ops_max_w"], meta["ops_max_h"] = cap_w, cap_h
    if pretty_name:
        meta["pretty_name"] = pretty_name
    if page_url:
        meta["page_url"] = page_url
    meta["width"], meta["height"] = None, None
    return meta


def probe_native(meta, max_probe=65536, log=print, delay=0.0):
    """Discover the true native size by boundary-probing 1x1 crop windows.

    The image.operations token only caps the *window* size; the canvas can be
    much larger (e.g. caps 1600x1600 on a 6000x6000 original). A 1x1 window at
    offset >= native returns HTTP 400, so exponential + binary search on each
    axis recovers the exact dimensions with ~20 tiny requests.

    `delay` paces those requests: this alone can be ~20-40 requests for one
    image, about half of them *deliberately* eliciting a 400 to find the edge,
    fired with zero spacing otherwise -- a burst pattern worth pacing even
    though each request is tiny.
    """
    def pace():
        if delay:
            time.sleep(delay)

    def bound(axis):
        ok, x = 0, 1024
        while x <= max_probe:
            try:
                http_get(crop_url(meta, 1, 1, x, 0) if axis == "x"
                         else crop_url(meta, 1, 1, 0, x))
            except DAError:
                pace()
                break
            ok = x
            x *= 2
            pace()
        lo, hi = ok, x
        while hi - lo > 1:
            mid = (lo + hi) // 2
            try:
                http_get(crop_url(meta, 1, 1, mid, 0) if axis == "x"
                         else crop_url(meta, 1, 1, 0, mid))
                lo = mid
            except DAError:
                hi = mid
            pace()
        return lo + 1

    w, h = bound("x"), bound("y")
    log("  probed native size: %dx%d (token caps %sx%s)"
        % (w, h, meta.get("ops_max_w"), meta.get("ops_max_h")))
    return w, h


def native_size_from_state(state, path):
    """Native width/height from the page's __INITIAL_STATE__ deviation object."""
    found = [None]

    def walk(n):
        if found[0]:
            return
        if isinstance(n, dict):
            if (str(n.get("baseUri", "")).endswith(path)
                    or n.get("path") == path):
                w, h = n.get("width"), n.get("height")
                if isinstance(w, int) and isinstance(h, int) and w and h:
                    found[0] = (w, h)
                    return
            for v in n.values():
                walk(v)
        elif isinstance(n, list):
            for v in n:
                walk(v)

    walk(state)
    return found[0]


# --------------------------------------------------------------------------
# crop-window download
# --------------------------------------------------------------------------
def crop_url(meta, w, h, x, y):
    name = "%s-crop-%d-%d.%s" % (meta["pretty_name"], x, y, meta["ext"])
    return "%s/v1/crop/w_%d,h_%d,x_%d,y_%d/%s?token=%s" % (
        meta["base_uri"], w, h, x, y, name, meta["ops_token"])


def _offsets(total, tile):
    offs, y = [], 0
    while y + tile < total:
        offs.append(y)
        y += tile
    offs.append(total - tile)
    seen = set()
    return [o for o in offs if not (o in seen or seen.add(o))]


def fetch_crop(meta, w, h, x, y, log=print, head_sink=None):
    """Fetch one /v1/crop/ window. `head_sink` receives the full `http_get()`
    headers dict (see `fetch_page_html`)."""
    url = crop_url(meta, w, h, x, y)
    data, hdrs = http_get(url)
    if head_sink is not None:
        head_sink[:] = [hdrs]
    log("  crop w=%d h=%d x=%d y=%d -> %d bytes (%s)"
        % (w, h, x, y, len(data), hdrs.get("Content-Type", "?")))
    return data


def download_fullres(meta, out_dir, tile_w=None, tile_h=None, verify=True,
                     method=None, log=print, warc=None, delay=0.0):
    """Fetch the native-resolution image. Returns a report dict.

    `delay` paces every request this makes against the CDN (boundary probing
    and each tile fetch) -- deriving one native image can be dozens of
    requests on its own, and without this they all fire back to back.

    `method` selects the route:

    * ``"download"`` -- fetch the whole file with the page's `file.download`
      token.  **The only route that preserves animation and the only one that
      returns original bytes.**
    * ``"crop"`` -- stitch `/v1/crop/` windows with the `image.operations`
      token.  Works for every image asset, but the endpoint is a *still-image*
      operation: an animated GIF comes back as a single frame (~1/7th of the
      bytes, `n_frames` 1), so cropping silently destroys animation.
    * ``None`` (default) / ``"auto"`` -- download when a `file.download` token
      is present, otherwise crop.

    The default used to be ``"crop"``, which meant any asset that happened to
    carry both tokens was cropped and lost its animation.

    When `warc` is given, every raw crop window is also written to it as a
    `resource` record targeted at the exact /v1/crop/ URL used, so the stitched
    image can be re-derived (and the stitch geometry audited) from the WARC
    alone.
    """
    from PIL import Image
    import numpy as np

    # Every (target URI, WARC-Date, payload digest) actually written for this
    # image, in write order -- exactly what a later `archive_url()` call needs
    # to emit `revisit` records for the same base_uri without re-fetching it,
    # instead of silently dropping the duplicate with no WARC record at all.
    warc_targets = []

    def record_window(w, h, x, y, data, hdrs=None):
        if warc is None:
            return
        ctype = "image/png" if meta["ext"] == "png" else (
            "image/gif" if meta["ext"] == "gif" else "image/jpeg")
        url = crop_url(meta, w, h, x, y)
        if hdrs and hdrs.get("__raw_head__"):
            # A crop window is a real HTTP transaction, so it belongs in a
            # `response`+`request` record pair with the status line, headers
            # and the server's IP intact -- not just the bytes that came back.
            date, _ = warc.write_record(
                "response", url, data, ctype, http_head=hdrs["__raw_head__"],
                ip=hdrs.get("__ip__"), request_line=hdrs.get("__request_line__"),
                request_headers=hdrs.get("__request_headers__"))
        else:
            date, _ = warc.write_record("resource", url, data, ctype)
        warc_targets.append({"url": url, "date": date,
                            "digest": _sha1_warc_digest(data)})

    requested = method                 # what the caller asked for, before routing
    if method is None:
        method = "auto"

    W, H = meta.get("width"), meta.get("height")
    if (not W or not H) and meta.get("ops_token"):
        W, H = probe_native(meta, log=log, delay=delay)
        meta["width"], meta["height"] = W, H
    if not W or not H:
        # The download route serves the original file whole, so it does not
        # need native dimensions up front. Assets that carry only a
        # file.download token (no image.operations token to probe with) are
        # otherwise unarchivable -- and they are exactly the animated ones.
        if meta.get("download_token"):
            W = H = None      # the download route measures the file itself
            if method == "crop":
                method = "auto"
        else:
            raise DAError("native dimensions unknown for %s" % meta["base_uri"])
    exact = False
    anim_preserved = False
    anim_frames = None
    animation_lost = None
    download_failed = None
    use_download = (method == "download"
                    or (method == "auto" and meta.get("download_token")))
    if use_download and not meta.get("download_token"):
        raise DAError("no file.download token for %s" % meta["base_uri"])
    if use_download:
        try:
            data, dl_hdrs = http_get(
                meta["base_uri"] + "?token=" + meta["download_token"])
            dl_head = dl_hdrs.get("__raw_head__") or b""
            if warc is not None:
                dl_url = meta["base_uri"] + "?token=" + meta["download_token"]
                dl_date, _ = warc.write_record(
                    "response", dl_url, data,
                    dl_hdrs.get("Content-Type") or "application/octet-stream",
                    http_head=dl_head or None, ip=dl_hdrs.get("__ip__"),
                    request_line=dl_hdrs.get("__request_line__"),
                    request_headers=dl_hdrs.get("__request_headers__"))
                warc_targets.append({"url": dl_url, "date": dl_date,
                                    "digest": _sha1_warc_digest(data)})
            img = Image.open(io.BytesIO(data))
            W, H = img.size
            meta["width"], meta["height"] = W, H
            try:
                anim_frames = getattr(img, "n_frames", 1)
            except Exception:
                anim_frames = 1
            if anim_frames > 1:
                anim_preserved = True
            tiles_used = 0
            exact = True
            src_phys = png_phys(data)
            plan = None
        except Exception as exc:
            # A file.download token can be stale (Wayback-recovered tokens 401
            # once the CDN rotates them) even when the image.operations token on
            # the same page is still perfectly good.  Falling through to the
            # crop route keeps the deviation archivable instead of failing it.
            download_failed = "%s: %s" % (type(exc).__name__, exc)
            if requested == "download":
                raise          # caller insisted on this route: report the failure
            if not meta.get("ops_token"):
                raise
            log("  file.download route failed (%s); falling back to crop windows"
                % download_failed.split(":")[0])
            use_download = False
    if not use_download:
        if not meta["ops_token"]:
            raise DAError("no image.operations token for %s" % meta["base_uri"])
        maxw, maxh = meta["ops_max_w"] or W, meta["ops_max_h"] or H
        img = None
        tiles_used = 0
        src_phys = None
        if tile_w is None and tile_h is None and maxw >= W and maxh >= H:
            # One maximal window = one canonical server-side encode: no tile
            # seams, and pixel-exact for truecolor sources.
            try:
                head = []
                data = fetch_crop(meta, W, H, 0, 0, log, head_sink=head)
                record_window(W, H, 0, 0, data, head[0] if head else None)
                cand = Image.open(io.BytesIO(data))
                if cand.size == (W, H):
                    # Animated sources must never be re-saved as a single-frame
                    # PNG: that silently destroys every frame but the first.
                    # One maximal window returns the whole file, so keep the
                    # CDN's bytes verbatim and preserve the animation.
                    try:
                        nframes = getattr(cand, "n_frames", 1)
                    except Exception:
                        nframes = 1
                    if nframes > 1:
                        anim_preserved = True
                        anim_frames = nframes
                    img = cand if cand.mode in ("RGB", "RGBA") else cand.convert("RGBA")
                    tiles_used = 1
                    src_phys = png_phys(data)
                    plan = {"w": W, "h": H, "xs": [0], "ys": [0]}
            except DAError as exc:
                log("  maximal window refused (%s); falling back to tiles" % exc)
        if img is None:
            # Tiled windows. JPEG crops of one source are byte-consistent on
            # overlaps; forced tiling of palette PNGs can show faint seams.
            tw = min(tile_w or maxw, maxw, W)
            th = min(tile_h or maxh, maxh, H)
            xs, ys = _offsets(W, tw), _offsets(H, th)
            tiles_used = len(xs) * len(ys)
            plan = {"w": tw, "h": th, "xs": xs, "ys": ys}
            first = True
            for y in ys:
                for x in xs:
                    if delay and not first:
                        time.sleep(delay)
                    first = False
                    head = []
                    data = fetch_crop(meta, tw, th, x, y, log, head_sink=head)
                    record_window(tw, th, x, y, data, head[0] if head else None)
                    tile = Image.open(io.BytesIO(data))
                    try:
                        if getattr(tile, "n_frames", 1) > 1 and not animation_lost:
                            animation_lost = (
                                "source is animated but needed %d tiled windows; "
                                "only frame 0 of each can be stitched" % tiles_used)
                    except Exception:
                        pass
                    if tile.mode not in ("RGB", "RGBA"):
                        tile = tile.convert("RGBA")
                    if img is None:
                        img = Image.new(tile.mode, (W, H))
                    img.paste(tile, (x, y))
        if not anim_preserved:
            # Only the maximal-single-window branch above can set
            # anim_preserved=True, and it needs its verbatim `data` bytes
            # kept intact for the fh.write(data) below -- every other path
            # here (tiled windows, or a static maximal window) re-derives
            # the output from `img` instead, so `data` is safe to drop.
            data = None

    os.makedirs(out_dir, exist_ok=True)
    if exact or anim_preserved:
        # original bytes, untouched (also the animated-GIF single-window case,
        # where re-encoding would drop every frame but the first)
        out_path = os.path.join(out_dir, meta["pretty_name"] + "." + meta["ext"])
        with open(out_path, "wb") as fh:
            fh.write(data)
    else:
        # PNG is lossless: archive the decoded pixels in PNG.
        out_path = os.path.join(out_dir, meta["pretty_name"] + ".png")
        img.save(out_path, format="PNG")

    report = {
        "base_uri": meta["base_uri"],
        "pretty_name": meta["pretty_name"],
        "path": out_path,
        "width": img.size[0],
        "height": img.size[1],
        "mode": img.mode,
        "tiles": tiles_used,
        "crop_plan": plan,
        "exact_bytes": exact,
        "animation_preserved": anim_preserved,
        "animation_frames": anim_frames if anim_preserved else None,
        "animation_lost": animation_lost,
        "route": "download" if exact else "crop",
        "download_failed": download_failed,
        "source_phys": src_phys,
        "bytes": os.path.getsize(out_path),
        "warc_targets": warc_targets,
        # Set when the token itself carries DA's `blur` constraint for an
        # unprivileged viewer (mature/gated content): the bytes just archived
        # are a deliberately degraded crop, not the genuine artwork, and no
        # client-side fix exists -- this is cryptographically enforced in the
        # signed token. Surfaced so a reviewer isn't misled by "archived OK".
        "ops_blur": meta.get("ops_blur"),
        # Always present, even when no cross-check ran (verify=False, the
        # exact-bytes download route needing none, or a dead download token):
        # `report["verify"]` used to only exist when the block below actually
        # ran, which made any caller formatting `%(verify)s` -- da_fullres.py
        # did exactly this -- raise KeyError on the common `--no-verify` path.
        "verify": None,
    }

    if verify and meta.get("download_token") and not exact and not download_failed:
        # Only the crop route needs cross-checking (exact bytes need none), and
        # a token that already failed the download route must not be retried
        # here -- that used to turn a successful fallback archive into a crash.
        try:
            orig, _ = http_get(
                meta["base_uri"] + "?token=" + meta["download_token"])
        except Exception as exc:
            report["verify"] = None
            report["verify_note"] = ("download token unavailable for "
                                     "cross-check: %s" % type(exc).__name__)
            orig = None
        if orig is not None:
            oimg = Image.open(io.BytesIO(orig))
            a = np.asarray(img.convert("RGBA"), dtype=np.int16)
            b = np.asarray(oimg.convert("RGBA"), dtype=np.int16)
            if a.shape == b.shape:
                report["verify_maxdiff"] = int(np.abs(a - b).max())
                report["verify"] = report["verify_maxdiff"] == 0
                if not report["verify"]:
                    report["verify_note"] = ("CDN re-encode (palette/lossy source): "
                                             "pixels approximate the original")
            else:
                report["verify"] = False
                report["verify_note"] = "size mismatch vs original"
            report["original_phys"] = png_phys(orig)
    report["phys"] = png_phys(open(out_path, "rb").read())
    return report


# --------------------------------------------------------------------------
# page-state extraction: comments (nested), journals, profiles
# --------------------------------------------------------------------------
def _json_object(text, start):
    """Brace-match a JSON object starting at text[start] == '{'."""
    depth = 0
    in_str = esc = False
    for i in range(start, len(text)):
        c = text[i]
        if in_str:
            if esc:
                esc = False
            elif c == "\\":
                esc = True
            elif c == '"':
                in_str = False
        elif c == '"':
            in_str = True
        elif c == "{":
            depth += 1
        elif c == "}":
            depth -= 1
            if depth == 0:
                return text[start:i + 1]
    return None


_JS_SIMPLE_ESCAPES = {
    "n": "\n", "t": "\t", "r": "\r", "b": "\b", "f": "\f", "v": "\v",
    "0": "\0", "'": "'", '"': '"', "\\": "\\", "/": "/", "\n": "",
}


def _js_string_literal(text, start):
    """Decode the JS string literal beginning at text[start] == '"'.

    This must NOT be done with `json.loads`: DeviantArt's blob is a
    *JavaScript* string literal, and it contains `\\'` escapes (apostrophes in
    description text and in inline `performance.mark(\\'x\\')` calls).  `\\'` is
    legal in JS and illegal in JSON, so a JSON decoder aborts on essentially
    every real page -- which is how the whole `__INITIAL_STATE__` parse came to
    return None silently.  Decoding as JS yields the inner JSON text, which
    then parses cleanly.
    """
    out = []
    i = start + 1
    n = len(text)
    while i < n:
        c = text[i]
        if c == '"':
            return "".join(out)
        if c != "\\":
            out.append(c)
            i += 1
            continue
        i += 1
        if i >= n:
            return None
        e = text[i]
        if e == "u":
            hex4 = text[i + 1:i + 5]
            if len(hex4) == 4:
                try:
                    out.append(chr(int(hex4, 16)))
                    i += 5
                    continue
                except ValueError:
                    pass
            out.append(e)
            i += 1
        elif e == "x":
            hex2 = text[i + 1:i + 3]
            if len(hex2) == 2:
                try:
                    out.append(chr(int(hex2, 16)))
                    i += 3
                    continue
                except ValueError:
                    pass
            out.append(e)
            i += 1
        elif e in _JS_SIMPLE_ESCAPES:
            out.append(_JS_SIMPLE_ESCAPES[e])
            i += 1
        else:
            out.append(e)          # JS: unknown escape = the character itself
            i += 1
    return None


def initial_state(html):
    """Parse the window.__INITIAL_STATE__ JSON blob embedded in DA pages.

    Two serializations occur in the wild.  Live pages and some captures embed
    the object literally; most DeviantArt HTML (and every Wayback capture
    examined) instead embeds it double-escaped inside a string argument::

        window.__INITIAL_STATE__ = JSON.parse("{\\"@@HEAD\\":{...}}");

    Only the first form is valid JSON at the brace level, so the object form
    must be decoded as a JS string literal before parsing.  Getting this wrong
    is silent: the blob is present, `json.loads` fails, and every downstream
    extractor (comments, journal, profile, deviation metadata) returns empty.
    """
    i = html.find("__INITIAL_STATE__")
    if i < 0:
        return None
    window = html[i:i + 8000000]
    k = window.find("JSON.parse(")
    if k >= 0:
        q = window.find('"', k)
        if q >= 0:
            inner = _js_string_literal(window, q)
            if inner:
                for candidate in (inner, inner.replace("\\'", "'")):
                    # The second form matters: DA escapes apostrophes for the
                    # JavaScript literal, and depending on how many passes the
                    # page went through a stray backslash-apostrophe can survive
                    # into the inner text, where JSON rejects it.
                    try:
                        return json.loads(candidate)
                    except Exception:
                        continue
    j = window.find("{")
    if j < 0:
        return None
    blob = _json_object(window, j)
    if not blob:
        return None
    try:
        return json.loads(blob)
    except Exception:
        return None


def _author_name(node):
    a = node.get("author") or node.get("user") or node.get("authorInfo") or {}
    if isinstance(a, dict):
        return a.get("username") or a.get("name")
    return a


# --------------------------------------------------------------------------
# TipTap / ProseMirror markup: how DeviantArt stores journal, literature and
# comment bodies.  `textContent.html.markup` is a JSON *string* holding
# {"version":"1","document":{"type":"doc","content":[...]}}.
# --------------------------------------------------------------------------
_BLOCK_NODES = ("paragraph", "heading", "listItem", "blockquote", "codeBlock")


def _tiptap_text(node):
    """Render one TipTap node to readable plain text (lossy by design)."""
    if isinstance(node, str):
        return node
    if not isinstance(node, dict):
        return ""
    t = node.get("type")
    kids = node.get("content") or []
    if t == "text":
        txt = node.get("text") or ""
        for mark in node.get("marks") or []:
            mt = mark.get("type")
            if mt == "bold":
                txt = "**%s**" % txt
            elif mt == "italic":
                txt = "*%s*" % txt
            elif mt == "underline":
                txt = "_%s_" % txt
            elif mt == "strike":
                txt = "~~%s~~" % txt
            elif mt == "link":
                href = (mark.get("attrs") or {}).get("href")
                if href:
                    txt = "%s <%s>" % (txt, href)
        return txt
    if t == "da-deviation":
        d = (node.get("attrs") or {}).get("deviation") or {}
        label = d.get("title") or d.get("deviationId") or "?"
        return "[embedded deviation %s: %s]" % (label, d.get("url") or d.get("shortUrl") or "")
    if t == "image":
        a = node.get("attrs") or {}
        return "[image %s]" % (a.get("src") or a.get("title") or "")
    if t == "da-hashtag":
        return "#" + str((node.get("attrs") or {}).get("tag") or "")
    inner = "".join(_tiptap_text(k) for k in kids)
    if t in ("paragraph", "blockquote"):
        return inner + "\n"
    if t == "heading":
        lvl = (node.get("attrs") or {}).get("level") or 1
        return "#" * int(lvl) + " " + inner + "\n"
    if t == "listItem":
        return "  - " + inner.strip() + "\n"
    if t in ("orderedList", "bulletList"):
        return inner + "\n"
    if t == "hardBreak":
        return "\n"
    if t == "horizontalRule":
        return "\n---\n"
    return inner


def decode_markup(markup):
    """Decode a `textContent.html.markup` payload to plain text.

    Accepts the JSON string form (the usual case), an already-parsed dict, or
    None.  Returns "" when there is nothing to decode.
    """
    if not markup:
        return ""
    doc = markup
    if isinstance(markup, str):
        try:
            doc = json.loads(markup)
        except Exception:
            return markup            # not markup after all: plain text
    if isinstance(doc, dict):
        doc = doc.get("document") or doc
    content = doc.get("content") if isinstance(doc, dict) else None
    if not isinstance(content, list):
        return ""
    return "".join(_tiptap_text(c) for c in content).strip()


def _comment_body(node):
    """Comment/journal body text from either the legacy `body` field or the
    current TipTap `textContent.html.markup`."""
    if isinstance(node.get("body"), str):
        return node["body"]
    tc = node.get("textContent")
    if isinstance(tc, dict):
        html = tc.get("html")
        if isinstance(html, dict):
            txt = decode_markup(html.get("markup"))
            if txt:
                return txt
        if isinstance(tc.get("excerpt"), str) and tc["excerpt"]:
            return tc["excerpt"]
    return None


def walk_comments(node, out=None, depth=0):
    """Recursively collect comment objects, nested replies included.

    A 'comment' is any dict carrying a string ``body`` plus an author/user
    key; replies live under arbitrary nesting (replies/items/children/...)
    and are picked up by the recursion, with ``depth`` and ``parent``
    preserving the thread shape.

    This only sees whatever comments DeviantArt's own server-rendered
    initial page state embeds -- confirmed by reading this project's own
    call site (`extract_comments`), which calls this exactly once per page
    fetch with no follow-up request of any kind. For a lightly-commented
    page that's everything; for a heavily-commented one it's a partial,
    front-page-only capture, not a complete thread. The real comment-
    pagination endpoint (`/api/v1/oauth2/comments/deviation/<id>`) needs an
    OAuth2 access token, which this project deliberately doesn't use
    anywhere else (see README) -- so this is a real, acknowledged gap, not
    an oversight to quietly paper over with an inaccurate docstring.
    """
    if out is None:
        out = []
    if isinstance(node, dict):
        body = None
        # A deviation entity also carries `author` + `textContent`, so it would
        # otherwise be mistaken for a comment on itself. Real comment items are
        # identified by commentId/body and never carry deviationId/entityId.
        if not (node.get("deviationId") or node.get("entityId")):
            if "commentId" in node or "body" in node or "authorInfo" in node \
                    or "author" in node or "user" in node:
                body = _comment_body(node)
        is_comment = body is not None
        if is_comment:
            out.append({
                "id": node.get("id") or node.get("commentId"),
                "parent": node.get("parentId") or node.get("parent"),
                "author": _author_name(node),
                "body": body,
                "depth": depth,
                "ts": node.get("created") or node.get("datePosted")
                      or node.get("posted"),
                "itemId": node.get("itemId"),
                "typeId": node.get("typeId"),
            })
        for v in node.values():
            walk_comments(v, out, depth + 1 if is_comment else depth)
    elif isinstance(node, list):
        for v in node:
            walk_comments(v, out, depth)
    return out


def extract_comments(html):
    state = initial_state(html)
    return walk_comments(state) if state else []


def _walk_first(node, keys):
    if isinstance(node, dict):
        for k in keys:
            if isinstance(node.get(k), str) and len(node[k]) > 40:
                return node
        for v in node.values():
            got = _walk_first(v, keys)
            if got:
                return got
    elif isinstance(node, list):
        for v in node:
            got = _walk_first(v, keys)
            if got:
                return got
    return None


def _iter_state(state, key):
    """Yield every value stored under `key` anywhere in the state tree."""
    stack = [state]
    seen = 0
    while stack and seen < 200000:
        seen += 1
        node = stack.pop()
        if isinstance(node, dict):
            for k, v in node.items():
                if k == key:
                    yield v
                stack.append(v)
        elif isinstance(node, list):
            stack.extend(node)


def extract_journal(html):
    """Journal / literature / poem body text from the embedded state.

    DeviantArt stores prose as TipTap markup at
    `@@entities/deviation/<typeId>-<deviationId>/textContent/html/markup` --
    there is no `journalText` string field, which is why the previous
    implementation always returned None.  Embedded images and Sta.sh items are
    reported separately (with their ops/download tokens, if the page carries
    them) so a journal's media can be archived alongside its text.
    """
    state = initial_state(html)
    if not state:
        return None
    best = None
    for ent in _iter_state(state, "deviation"):
        if not isinstance(ent, dict):
            continue
        for key, d in ent.items():
            if not isinstance(d, dict):
                continue
            tc = d.get("textContent")
            if not isinstance(tc, dict):
                continue
            markup = (tc.get("html") or {}).get("markup") if isinstance(
                tc.get("html"), dict) else None
            text = decode_markup(markup)
            if not text:
                continue
            rec = {
                "deviationId": d.get("deviationId"),
                "entityId": d.get("entityId") or key,
                "typeId": d.get("typeId"),
                "title": d.get("title"),
                "author": _author_name(d),
                "isJournal": d.get("isJournal"),
                "filetype": d.get("filetype"),
                "publishedTime": d.get("publishedTime"),
                "license": d.get("license"),
                "excerpt": tc.get("excerpt"),
                "text": text,
                "chars": len(text),
                "markup": markup,          # verbatim, for lossless re-render
            }
            if best is None or rec["chars"] > best["chars"]:
                best = rec
    if not best:
        # Legacy/other shapes: some pages carry the prose as a plain string
        # field rather than TipTap markup.
        keys = ("journalText", "textContent", "journal_text")
        node = _walk_first(state, keys)
        if node:
            return {"title": node.get("title"), "author": _author_name(node),
                    "text": next(node[k] for k in keys
                                 if isinstance(node.get(k), str)),
                    "embedded": [], "markup": None}
        return None
    # `author` on a deviation entity is often just a numeric userId; resolve it
    # through @@entities/user when the page carries the mapping.
    if isinstance(best.get("author"), int) or (
            isinstance(best.get("author"), str) and best["author"].isdigit()):
        for users in _iter_state(state, "user"):
            if isinstance(users, dict):
                u = users.get(str(best["author"])) or users.get(best["author"])
                if isinstance(u, dict) and u.get("username"):
                    best["authorId"] = best["author"]
                    best["author"] = u["username"]
                    break
    embeds = []
    try:
        doc = json.loads(best["markup"]) if isinstance(best["markup"], str) else best["markup"]
    except Exception:
        doc = None
    for node in _iter_state(doc or {}, "deviation"):
        if isinstance(node, dict) and (node.get("url") or node.get("media")):
            media = node.get("media") or {}
            embeds.append({
                "deviationId": node.get("deviationId"),
                "title": node.get("title"),
                "url": node.get("url"),
                "shortUrl": node.get("shortUrl"),
                "isGif": node.get("isGif"),
                "isDownloadable": node.get("isDownloadable"),
                "baseUri": media.get("baseUri") if isinstance(media, dict) else None,
                "has_ops_token": bool(isinstance(media, dict) and media.get("token")),
            })
    best["embedded"] = embeds
    return best


def _about_module_data(state):
    """The current profile page's "about" module's data, or None.

    DA's profile page is a modular layout, not a flat object:
    `layout.<page>.zones.*.installedModulesIds` lists module ids per zone,
    and the content lives in `modules[id].moduleData`, keyed by
    `modules[id].type`. Measured on a real 2022-12-28 `/about` page capture:
    the "about" module's data has structured fields (`tagline`, `country`,
    `website`, `specialty`, `gender`, ...) and the actual bio paragraph at
    `textContent.excerpt` (plain text) / `textContent.html.markup` (Draft.js
    blocks, `{"blocks":[...],"entityMap":{}}` -- NOT the TipTap shape
    `decode_markup()` handles; `excerpt` is already plain text, so no
    decoding is needed for the common case).
    """
    if not isinstance(state, dict):
        return None
    modules = state.get("modules") or {}
    for layout in (state.get("layout") or {}).values():
        if not isinstance(layout, dict):
            continue
        for zone in (layout.get("zones") or {}).values():
            if not isinstance(zone, dict):
                continue
            for mid in zone.get("installedModulesIds") or []:
                mod = modules.get(mid) or modules.get(str(mid))
                if isinstance(mod, dict) and mod.get("type") == "about":
                    return mod.get("moduleData")
    return None


def extract_profile(html):
    """Profile bio + avatar from a user page (best effort).

    Checks the legacy flat `profileText`/`aboutText`/`bioText` fields first
    (kept for whatever page shape they were written for); DA's current page
    structure doesn't have any of those at all (measured: every real profile
    page capture checked across several accounts returned none), so this
    falls back to the "about" module's own data when they're absent -- see
    `_about_module_data()`. Without this fallback, `extract_profile()`
    silently returned None for every modern page, exactly the kind of
    overclaimed-coverage bug `extract_journal()` had before its own fix.
    """
    state = initial_state(html) or {}
    node = _walk_first(state, ("profileText", "aboutText", "bioText"))
    m = re.search(r'"username"\s*:\s*"([^"]+)"', html)
    avatar = re.search(r"https://a\.deviantart\.net/avatars[^\"\s\\]+", html)
    bio = ((node or {}).get("profileText") or (node or {}).get("aboutText")
          or (node or {}).get("bioText"))
    username = (node or {}).get("username") or (m.group(1) if m else None)
    about = None
    if not bio:
        about = _about_module_data(state)
        if about:
            username = username or about.get("username")
            tc = about.get("textContent") or {}
            bio = tc.get("excerpt") or decode_markup(
                (tc.get("html") or {}).get("markup")
                if isinstance(tc.get("html"), dict) else None) or None
    if not node and not m and not about:
        return None
    return {"username": username, "bio": bio,
            "avatar": avatar.group(0) if avatar else None,
            # Structured "about" fields, when the module-based page supplied
            # them: a user's own website is a real off-DeviantArt link
            # worth the same treatment as one found in prose (see
            # extract_outlinks()), not just metadata to discard.
            "website": (about or {}).get("website") or None,
            "tagline": (about or {}).get("tagline") or None}


# --------------------------------------------------------------------------
# outlinks: candidates for ArchiveTeam's URLs project (tracker `urls`, not
# the unrelated URLTeam project)
# --------------------------------------------------------------------------
# DeviantArt's own domains, including its two shortlink services (sta.sh for
# stash items, fav.me for favourites/deviation permalinks): links to these
# resolve back onto DeviantArt itself, which this archiver already covers
# directly, so they are not "outlinks" in the sense a human curating
# ArchiveTeam/urls-sources would care about.
_INTERNAL_DOMAINS = ("deviantart.com", "deviantart.net", "wixmp.com",
                    "sta.sh", "fav.me")
_OUTLINK_RE = re.compile(r'https?://[^\s<>"\')\]]+')


def extract_outlinks(rec):
    """External links in a page's journal/comment/profile text.

    `decode_markup()` already renders TipTap `link` marks as inline
    `text <https://...>` (see `_tiptap_text`), so a plain URL regex over the
    already-decoded text finds them without re-walking the markup tree.

    This function only collects candidates into `rec["outlinks"]`; it does
    not submit them anywhere itself. ArchiveTeam's real, official `*-grab`
    projects feed outlinks into the URLs project automatically, at archive
    time, via a live backfeed API (`POST
    https://v1.api.tracker.archiveteam.org/backfeed/legacy/<key>`, confirmed directly
    from deviantart-grab/reddit-grab/etc.'s own source -- see
    warcutil.submit_backfeed's docstring); `pipeline.py` implements that
    identical mechanism behind an off-by-default operator setting, since
    the key is a credential only ArchiveTeam issues once a project is
    registered, which this reimplementation isn't. Here, this just returns
    the candidates -- the same role `rec["comments"]`/`rec["journal"]`
    already play for their own content.
    """
    texts = []
    journal = rec.get("journal")
    if journal and journal.get("text"):
        texts.append(journal["text"])
    for c in rec.get("comments") or []:
        if c.get("body"):
            texts.append(c["body"])
    profile = rec.get("profile")
    if profile and profile.get("bio"):
        # Bio is usually plain text, but on pages where it is itself TipTap
        # markup, decode it first so its `link` marks surface the same way;
        # decode_markup() already falls back to returning plain text as-is.
        texts.append(decode_markup(profile["bio"]) or profile["bio"])
    if profile and profile.get("website"):
        # A user's own linked website: a real off-DeviantArt link the same
        # way one found in prose is, just carried as its own structured field
        # (the "about" module) rather than embedded in text -- so, unlike the
        # text sources above, it isn't necessarily already a bare "https://"
        # URL the regex below would match (could be stored schemeless).
        site = profile["website"]
        texts.append(site if site.startswith("http") else "https://" + site)

    seen, out = set(), []
    for text in texts:
        for url in _OUTLINK_RE.findall(text):
            url = url.rstrip(").,;:!?’'\"")
            # A real, confirmed live crash found while adding this same
            # extract_outlinks convention to this warrior family's
            # newsmth-grab sibling: some real free text produces a
            # URL-shaped substring urlsplit() raises ValueError on
            # ("Invalid IPv6 URL") rather than just finding no hostname.
            # Never let failing to extract one outlink abort the whole
            # archive.
            try:
                host = (urllib.parse.urlsplit(url).hostname or "").lower()
            except ValueError:
                continue
            if not host or any(host == d or host.endswith("." + d)
                              for d in _INTERNAL_DOMAINS):
                continue
            if url not in seen:
                seen.add(url)
                out.append(url)
    return out


# --------------------------------------------------------------------------
# sitemap discovery (robots.txt: Sitemap: .../sitemap-index.xml.gz)
# --------------------------------------------------------------------------
def fetch_text_maybe_gz(url):
    """Fetch (or read, for local paths) a possibly-gzipped XML document."""
    if os.path.exists(url):
        with open(url, "rb") as fh:
            data = fh.read()
    else:
        data, _ = http_get(url)
    if data[:2] == b"\x1f\x8b":
        import gzip as _gzip
        data = _gzip.decompress(data)
    return data.decode("utf-8", "replace")


LOC_RE = re.compile(r"<loc>\s*([^<]+?)\s*</loc>")


def sitemap_children(index_url):
    xml = fetch_text_maybe_gz(index_url)
    if "<sitemapindex" not in xml:
        return [index_url]
    return LOC_RE.findall(xml)


def sitemap_urls(child_url):
    return LOC_RE.findall(fetch_text_maybe_gz(child_url))


# --------------------------------------------------------------------------
# whole-page archiving (single source of truth for crawler AND warrior)
# --------------------------------------------------------------------------
def _slug(url):
    return re.sub(r"[^A-Za-z0-9_.-]+", "_", url.split("?")[0].rstrip("/"))[-120:]


def archive_url(url, out_dir, warc=None, cookies=None, verify=False,
                skip_bases=(), seen_images=None, log=print, delay=0.0):
    """Archive one page: raw HTML, images (crop technique), comments,
    journal text, profile. Returns a provenance record (manifest line).

    `delay` is forwarded to `download_fullres()` to pace the probe/tile
    requests a single image can burst at the CDN; it is independent of
    whatever delay the caller applies *between* pages/sub-items.

    `skip_bases` silently omits a `base_uri` with no WARC record at all --
    for cases where there is nothing to refer a `revisit` record to (e.g. a
    base_uri known from a previous, separate run's state). `seen_images`,
    when given, is a dict the caller owns across a whole batch (one 1000-item
    WARC, one `da_crawl.py` run, ...): a `base_uri` already in it skips the
    re-fetch and instead writes one `revisit` record per original window
    (ISO 28500: duplicate content, not a second download or a second copy in
    the WARC), and every newly-archived image gets added to it so later
    duplicates in the same batch are caught too."""
    rec = {"url": url, "images": [], "comments": [], "journal": None,
           "profile": None, "outlinks": [], "files": [], "html_path": None,
           "skipped_assets": []}
    if "wixmp.com" in url:
        metas = meta_from_preview_url(url)
    else:
        raw_head = []
        html = fetch_page_html(url, cookies=cookies, raw_sink=raw_head)
        slug = _slug(url)
        hp = os.path.join(out_dir, "html", slug + ".html")
        os.makedirs(os.path.dirname(hp), exist_ok=True)
        with open(hp, "w", encoding="utf-8") as fh:
            fh.write(html)
        rec["files"].append(hp)
        rec["html_path"] = hp
        if warc:
            page_hdrs = raw_head[0] if raw_head else {}
            head = page_hdrs.get("__raw_head__") or \
                b"HTTP/1.1 200 OK\r\nContent-Type: text/html; charset=utf-8\r\n\r\n"
            warc.write_record("response", url, html.encode("utf-8"),
                              "text/html; charset=utf-8", http_head=head,
                              ip=page_hdrs.get("__ip__"),
                              request_line=page_hdrs.get("__request_line__"),
                              request_headers=page_hdrs.get("__request_headers__"))
        metas = extract_metadata(html)
        rec["comments"] = extract_comments(html)
        rec["journal"] = extract_journal(html)
        rec["profile"] = extract_profile(html)
        for key, fn in (("comments", "comments.json"),
                        ("journal", "journal.json"),
                        ("profile", "profile.json")):
            if rec[key]:
                p = os.path.join(out_dir, "meta", slug + "." + fn)
                os.makedirs(os.path.dirname(p), exist_ok=True)
                with open(p, "w", encoding="utf-8") as fh:
                    json.dump(rec[key], fh, indent=1)
                rec["files"].append(p)
                if warc:
                    with open(p, "rb") as fh:
                        warc.write_record("resource", url + "#" + fn,
                                          fh.read(), "application/json")
        rec["outlinks"] = extract_outlinks(rec)
        if rec["outlinks"]:
            p = os.path.join(out_dir, "meta", slug + ".outlinks.txt")
            os.makedirs(os.path.dirname(p), exist_ok=True)
            with open(p, "w", encoding="utf-8") as fh:
                fh.write("\n".join(rec["outlinks"]) + "\n")
            rec["files"].append(p)
            if warc:
                with open(p, "rb") as fh:
                    warc.write_record("resource", url + "#outlinks.txt",
                                      fh.read(), "text/plain")
    for meta in metas:
        base = meta["base_uri"]
        if seen_images is not None and base in seen_images:
            prior = seen_images[base]
            if warc:
                for t in prior.get("warc_targets") or []:
                    warc.write_revisit(t["url"], t["url"], t["date"], t["digest"])
            rec["images"].append({
                "base_uri": base, "pretty_name": prior.get("pretty_name"),
                "page_url": url, "revisit_of_page": prior.get("page_url"),
                "tiles": 0, "route": "revisit",
            })
            continue
        if base in skip_bases:
            continue
        # Either token is enough: `download_fullres` takes the whole-file
        # `file.download` route when one is present and only needs
        # `image.operations` for probing/cropping. This used to read
        # `if not meta.get("ops_token"): continue`, which silently discarded
        # download-token-only assets -- and those are exactly the animated ones
        # (measured: 1 of 19 assets on a real journal page, a 14-frame GIF that
        # `download_fullres` archives byte-exactly when called directly). The
        # route was implemented but unreachable from here.
        if not (meta.get("ops_token") or meta.get("download_token")):
            rec.setdefault("skipped_assets", []).append(meta["base_uri"])
            continue
        rep = download_fullres(meta, os.path.join(out_dir, "images"),
                               verify=verify, log=log, warc=warc, delay=delay)
        rep["page_url"] = url
        rec["images"].append(rep)
        if seen_images is not None:
            seen_images[base] = rep
        # No `#assembled` resource record: every byte of it is already in the
        # WARC, either as the single whole-file/maximal-window `response`
        # record (exact bytes, duplicate) or as the N tile `response` records
        # (stitch target, re-derivable). Writing it again just to have one
        # contiguous file on hand cost ~1x the image size per deviation for
        # no new information; `warcextract.py --rebuild` reconstructs it from
        # the response records whenever it's actually needed.
    return rec
