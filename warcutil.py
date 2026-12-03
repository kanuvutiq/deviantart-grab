"""warcutil.py - WARC writer built on warcio, not a hand-rolled serializer.

ArchiveTeam's own Python-based grab projects (NewsGrabber-Warrior,
instaudio-grab, ...) import `warcio.warcwriter.WARCWriter` directly rather
than writing WARC records by hand, and so does this file now. warcio owns:

  * WARC-Record-ID / WARC-Date generation
  * Content-Length and the WARC-Payload-Digest / WARC-Block-Digest split for
    HTTP-framed records (parsed straight out of the raw status-line+headers+
    body bytes, not tracked by hand) -- payload digest covers the body only,
    block digest covers head+body, per ISO 28500
  * `sha1:<base32>` digest encoding -- the convention every public WARC
    (the IIPC spec's own examples, Common Crawl, Heritrix) actually uses.
    A previous version of this file hex-encoded the digest instead: spec-legal,
    but not what anything else in the ecosystem produces or expects, which is
    exactly the kind of divergence worth catching before a real submission.
  * `request`/`response` pairing via WARC-Concurrent-To, and the correct
    WARC-level Content-Type for each record type (`application/http;
    msgtype=...` for request/response/revisit, the real media type only for
    `resource` -- getting this backwards, which the old code did, is a second
    divergence from the spec's own worked examples)
  * revisit records via the standard identical-payload-digest profile

Every record also carries `WARC-Warcinfo-ID`, pointing back at this file's one
`warcinfo` record -- confirmed against a real wget-at WARC's `request` record,
and the only way a record says which warcinfo describes it without relying on
file order, which matters here specifically: a multi-item WARC can hold up to
1000 deviations' worth of records sharing that one warcinfo.

What warcio does NOT do -- no Python library does -- is write the
ArchiveTeam/wget-at `.warc.zst` container: a ordinary WARC record stream,
zstd-compressed one frame per record (for the same random-access reason
`.warc.gz` is one gzip member per record), with an optional shared trained
dictionary in a leading skippable frame. That part is still bespoke here
(`_ZstdFrameOutput` and `_zstd_dict_frame`), built as a thin output-layer
wrapper around warcio's own record writer so the bytes it compresses are
identical to what warcio would have written uncompressed -- only the
container differs.
"""
from __future__ import annotations

import base64
import hashlib
import io
import json
import os
import socket
import struct

import importlib.metadata

from warcio.recordbuilder import RecordBuilder as _RecordBuilder
from warcio.warcwriter import WARCWriter as _WARCWriter

try:
    _WARCIO_VERSION = importlib.metadata.version("warcio")
except Exception:
    _WARCIO_VERSION = "?"
SOFTWARE = "da-archiver/0.6 (warcio/%s)" % _WARCIO_VERSION
DICTIONARY_API = "https://v1.api.tracker.archiveteam.org/dictionary"


def sha1_digest(data):
    """`sha1:<base32>`, matching warcio's WARC-Payload-Digest/WARC-Block-Digest
    encoding -- the convention the IIPC spec's own examples, Common Crawl and
    Heritrix all use. Anything that needs to recompute a digest to compare
    against a WARC header (an audit tool, a dedup check) must hash this way,
    not hex, or it will never match."""
    return "sha1:" + base64.b32encode(hashlib.sha1(data).digest()).decode("ascii")


def fetch_zstd_dict_meta(project, cache_dir=None, log=print):
    """Like `fetch_zstd_dict`, but also returns the dictionary's id.

    ArchiveTeam's upload naming convention is `<warc>.<project>.<dict_id>.warc`
    (so ingest knows which dictionary to re-densify with); a caller needs the
    id for that, not just the bytes.  Returns (raw_bytes, dict_id), or
    (None, None) when the dictionary is unavailable.
    """
    if cache_dir:
        os.makedirs(cache_dir, exist_ok=True)
    try:
        import urllib.request
        with urllib.request.urlopen(
                "%s?project=%s" % (DICTIONARY_API, project), timeout=60) as r:
            meta = json.loads(r.read().decode("utf-8"))
        dict_id = str(meta["id"])
        cached = os.path.join(cache_dir or "/tmp",
                              "zstdict-%s-%s.zst" % (project, dict_id))
        if not os.path.exists(cached):
            with urllib.request.urlopen(meta["url"], timeout=120) as r:
                raw = r.read()
            if hashlib.sha256(raw).hexdigest() != meta["sha256"]:
                raise ValueError("dictionary sha256 mismatch")
            import zstandard
            if raw[:4] == b"\x28\xb5\x2f\xfd":
                raw = zstandard.ZstdDecompressor().decompress(raw)
            with open(cached, "wb") as fh:
                fh.write(raw)
            log("cached zstd dictionary %s (%d bytes)" % (dict_id, len(raw)))
        with open(cached, "rb") as fh:
            return fh.read(), dict_id
    except Exception as exc:
        log("zstd dictionary unavailable (%s); falling back to gzip" % exc)
        return None, None


BACKFEED_HOST = "https://v1.api.tracker.archiveteam.org/backfeed/legacy/"


def submit_backfeed(items, key, log=print, max_batch=1000, max_tries=5):
    """Submit discovered items/URLs to an ArchiveTeam project's tracker queue
    -- most relevantly here, a project's own backfeed key for ArchiveTeam's
    URLs project (tracker `urls`), the real, live, automated path a grab's
    discovered outlinks take into that project. This is not speculative:
    confirmed directly from the real, official `*-grab` projects' own
    `wget.callbacks.finish` hooks (`deviantart-grab/deviantart.lua`,
    `reddit-grab/reddit.lua`, `subscene-grab/subscene.lua`,
    `bufftoon-grab/bufftoon.lua`, `youtube-grab/youtube.lua`, and others),
    all of which POST to this exact endpoint, and from ArchiveTeam's own
    `offload-sender` tool, which does the identical thing from Python.

    `key` is a project-and-queue-specific credential ArchiveTeam issues when
    a project is actually registered -- e.g. deviantart-grab's own real,
    live key for its outlinks queue is `urls-fx8zdet5bt0erac4`, visible in
    its public source. That key belongs to that official project; USING IT
    HERE WOULD MEAN INJECTING THIS PROJECT'S DISCOVERED OUTLINKS INTO A
    REAL, LIVE, PRODUCTION ARCHIVETEAM QUEUE UNDER SOMEONE ELSE'S PROJECT
    IDENTITY, WITHOUT AUTHORIZATION -- never do that. This project (a
    reimplementation of deviantart-grab, not that official project itself)
    has no registered project id and so has no key of its own; callers must
    leave `key` unset until one is actually issued, at which point this
    function needs no other change to go live.

    Protocol, matched exactly to the lua sources above: each batch of up to
    `max_batch` items is NUL-joined with a trailing NUL and POSTed as the
    request body to `BACKFEED_HOST + key`; retried with exponential backoff
    (`max_tries` attempts) on any non-200 response or `status_code` other
    than 200 in a JSON response body, matching deviantart-grab's own check
    (some official projects check only the HTTP status; this follows the
    stricter variant). Raises after exhausting retries -- the real lua
    hooks treat backfeed failure as fatal to the whole grab run
    (`kill_grab()`), not a soft failure to shrug off, because a discovered
    outlink silently dropped here is gone for good.
    """
    import time
    import urllib.request
    import urllib.error

    items = list(items)
    for i in range(0, len(items), max_batch):
        batch = items[i:i + max_batch]
        body = ("\0".join(batch) + "\0").encode("utf-8")
        tries = 0
        while tries < max_tries:
            try:
                req = urllib.request.Request(
                    BACKFEED_HOST + key, data=body, method="POST")
                with urllib.request.urlopen(req, timeout=60) as r:
                    status = r.getcode()
                    resp_body = r.read()
            except urllib.error.HTTPError as exc:
                status, resp_body = exc.code, exc.read()
            except Exception as exc:
                status, resp_body = None, str(exc).encode("utf-8")

            ok = False
            if status == 200:
                try:
                    ok = json.loads(resp_body.decode("utf-8", "replace")
                                    ).get("status_code") == 200
                except ValueError:
                    ok = True   # some official projects check HTTP status only
            if ok:
                log("submitted %d item(s) to backfeed %s" % (len(batch), key))
                break
            log("backfeed submission failed (status=%s): %s; retrying"
               % (status, resp_body[:200] if resp_body else resp_body))
            tries += 1
            time.sleep(2 ** tries)
        else:
            raise Exception(
                "failed to submit %d item(s) to backfeed %s after %d "
                "tries" % (len(batch), key, max_tries))


def fetch_zstd_dict(project, cache_dir=None, log=print):
    """Download (and cache) a project's shared zstd dictionary.

    Returns raw dictionary bytes, or None when unavailable -- callers should
    then fall back to gzip rather than fail. Callers that also need the
    dictionary id (to name uploads per ArchiveTeam convention) should use
    `fetch_zstd_dict_meta` instead.
    """
    return fetch_zstd_dict_meta(project, cache_dir=cache_dir, log=log)[0]


ZSTD_DICT_FRAME_MAGIC = 0x184D2A5D   # IIPC .warc.zst spec: dictionary frame


def _zstd_dict_frame(raw_dict, level=19):
    """A standalone skippable dict-frame per the .warc.zst spec: magic +
    little-endian size + content, where the content is `raw_dict` itself
    compressed as one ordinary zstd frame (content size + checksum, no
    dictionary of its own) -- matching wget-at's documented default of
    compressing the dictionary before embedding it.
    """
    import zstandard
    cctx = zstandard.ZstdCompressor(level=level, write_checksum=True,
                                    write_content_size=True)
    payload = cctx.compress(raw_dict)
    return (struct.pack("<I", ZSTD_DICT_FRAME_MAGIC)
           + struct.pack("<I", len(payload)) + payload)


class _ZstdFrameOutput:
    """A file-like `out` for warcio's `_write_warc_record`, which calls
    `.write()` several times (WARC headers, HTTP head, body chunks, trailing
    CRLFCRLF) per record and `.flush()` exactly once at the end of each.
    Buffering across those writes and compressing on `flush()` yields exactly
    one zstd frame per record -- the same one-compressed-unit-per-record
    layout warcio's own `GzippingWrapper` gives the gzip path (a fresh
    compressor per record there too), just with zstd instead of deflate.
    """

    def __init__(self, out, cctx):
        self.out = out
        self.cctx = cctx
        self._buf = []

    def write(self, buf):
        self._buf.append(buf)

    def flush(self):
        blob = b"".join(self._buf)
        self._buf = []
        self.out.write(self.cctx.compress(blob))
        self.out.flush()


class _ZstdWARCWriter(_WARCWriter):
    """warcio's WARCWriter, with its hardcoded gzip-or-nothing output layer
    swapped for `_ZstdFrameOutput`. Everything else -- record construction,
    digests, pairing -- is unmodified warcio.
    """

    def __init__(self, filebuf, cctx, *a, **kw):
        kw["gzip"] = False
        super().__init__(filebuf, *a, **kw)
        self.cctx = cctx

    def write_record(self, record, params=None):
        self._write_warc_record(_ZstdFrameOutput(self.out, self.cctx), record)

    def _do_write_req_resp(self, req, resp, params):
        self._write_warc_record(_ZstdFrameOutput(self.out, self.cctx), resp)
        self._write_warc_record(_ZstdFrameOutput(self.out, self.cctx), req)


class WarcWriter:
    """Append-only WARC/1.0 writer. `extra_fields` are merged into the
    warcinfo record on top of the standard IIPC field set (`software`,
    `format`, `conformsTo`, `robots`, `hostname`) this file fills in itself --
    warrior runs pass the per-item fields ArchiveTeam projects conventionally
    add (`operator`, `<project>-dld-script-version`, `<project>-item`,
    `http-header-user-agent`), so a WARC says which item, which pipeline
    version, and which UA produced it.
    """

    # Written records declare "WARC/1.0" (see __init__), so warcio's
    # create_revisit_record() picks the 1.0, not 1.1, profile URI for them --
    # match that here instead of hardcoding the newer one.
    REVISIT_PROFILE = _RecordBuilder.REVISIT_PROFILE

    def __init__(self, path, software=SOFTWARE, extra_fields=None,
                 compress="gzip", zstd_dict=None, zstd_level=19):
        self.path = path
        self.compress = compress
        parent = os.path.dirname(os.path.abspath(path))
        os.makedirs(parent, exist_ok=True)
        self._fh = open(path, "wb")
        if compress == "zstd":
            import zstandard
            dict_data = None
            if zstd_dict:
                # The dict-frame must be the very first bytes of the file
                # (spec: "a Zstandard-compressed WARC file must begin with
                # either a Zstandard frame or a dictionary frame"), so it has
                # to be written before the warcinfo record below, not after.
                self._fh.write(_zstd_dict_frame(zstd_dict, level=zstd_level))
                dict_data = zstandard.ZstdCompressionDict(zstd_dict)
            # write_checksum: every frame must carry Content_Checksum per
            # spec; python-zstandard defaults this OFF.
            cctx = zstandard.ZstdCompressor(level=zstd_level,
                                            dict_data=dict_data,
                                            write_checksum=True)
            self._builder = _ZstdWARCWriter(self._fh, cctx)
        else:
            # gzip=True (default): a fresh deflate stream per record, so the
            # file stays one-gzip-member-per-record -- individually seekable,
            # and concatenation-safe, same as everything else in this file.
            self._builder = _WARCWriter(self._fh)

        try:
            hostname = socket.gethostname()
        except Exception:
            hostname = None
        info = {
            "software": software,
            "format": "WARC File Format 1.0",
            # The literal value real ArchiveTeam WARCs carry -- it's hardcoded
            # into wget-at's own C source as its WARC/1.0 conformsTo constant,
            # confirmed by inspecting a real wget-at warcinfo record -- not
            # the (equally valid, but not what anything else out there writes)
            # IIPC github URL used here before.
            "conformsTo":
                "http://bibnum.bnf.fr/WARC/WARC_ISO_28500_version1_latestdraft.pdf",
            # The 1994 robots exclusion rules ARE honoured here (robots.txt's
            # Crawl-delay and Disallow -- see README "Legal / etiquette"), so
            # this is not aspirational.
            "robots": "classic",
            "hostname": hostname,
        }
        info.update(extra_fields or {})
        rec = self._builder.create_warcinfo_record(
            os.path.basename(path), info)
        self._builder.write_record(rec)
        # Every other record below stamps WARC-Warcinfo-ID back to this one --
        # the standard way a record says which warcinfo describes it, and the
        # only way to do that at all in a multi-item WARC (up to 1000
        # deviations sharing one warcinfo record here) without relying on file
        # order. Confirmed against a real wget-at WARC's `request` record.
        self._warcinfo_id = rec.rec_headers.get_header("WARC-Record-ID")

    def write_record(self, rtype, target, payload, ctype, http_head=None,
                     ip=None, request_line=None, request_headers=None):
        """rtype: 'response' for a captured HTTP transaction, 'resource' for a
        derived/local file.

        Pass `http_head` (raw status line + headers, ending in CRLFCRLF) for a
        `response` record: warcio parses it back out of the raw stream itself
        and splits WARC-Payload-Digest (body only) from WARC-Block-Digest
        (head+body), so the caller does not track byte offsets by hand.

        `ip`, `request_line`, `request_headers` (all optional, all exactly
        what `dacore.http_get`'s returned headers dict carries under its
        `__ip__`/`__request_line__`/`__request_headers__` keys) add
        WARC-IP-Address to the response record and emit a paired `request`
        record via WARC-Concurrent-To -- the convention every other
        ArchiveTeam/IIPC WARC follows, so a `response` record is never the
        only evidence of what was actually asked for.
        """
        warc_headers = {"WARC-Warcinfo-ID": self._warcinfo_id}
        if ip and http_head:
            warc_headers["WARC-IP-Address"] = ip
        if http_head:
            raw = http_head + payload
            resp = self._builder.create_warc_record(
                target, rtype, payload=io.BytesIO(raw), length=len(raw),
                warc_headers_dict=warc_headers)
        else:
            resp = self._builder.create_warc_record(
                target, rtype, payload=io.BytesIO(payload), length=len(payload),
                warc_content_type=ctype, warc_headers_dict=warc_headers)
        if http_head and request_line:
            req_lines = [request_line]
            for k, v in (request_headers or []):
                req_lines.append("%s: %s" % (k, v))
            req_raw = ("\r\n".join(req_lines) + "\r\n\r\n").encode(
                "utf-8", "replace")
            req = self._builder.create_warc_record(
                target, "request", payload=io.BytesIO(req_raw),
                length=len(req_raw),
                warc_headers_dict={"WARC-Warcinfo-ID": self._warcinfo_id})
            self._builder.write_request_response_pair(req, resp)
        else:
            self._builder.write_record(resp)
        return (resp.rec_headers.get_header("WARC-Date"),
               resp.rec_headers.get_header("WARC-Record-ID"))

    def write_revisit(self, target, refers_to_target, refers_to_date,
                      payload_digest, ctype=None):
        """A `revisit` record: `target`'s content is byte-identical to a
        capture already in this WARC (`refers_to_target` at `refers_to_date`,
        matching `payload_digest`), so it is not fetched or stored again --
        per ISO 28500/WARC 1.1's "identical payload digest" profile. The block
        is empty; what proves the identity is `payload_digest` matching the
        original record's, not any bytes carried here.

        This is intra-WARC dedup (the same base_uri turning up twice within
        one multi-item batch, e.g. a deviation reposted or linked from more
        than one page) -- not cross-run or cross-operator dedup, which would
        need a shared index outside any single warrior's reach.
        """
        rec = self._builder.create_revisit_record(
            target, payload_digest, refers_to_target, refers_to_date,
            warc_headers_dict={"WARC-Warcinfo-ID": self._warcinfo_id})
        self._builder.write_record(rec)
        return (rec.rec_headers.get_header("WARC-Date"),
               rec.rec_headers.get_header("WARC-Record-ID"))

    def close(self):
        self._fh.close()


def read_records(path, zstd_dict=None):
    """Yield (header_text, payload_bytes) from a .warc.gz or .warc.zst.

    `payload_bytes` is the full WARC block verbatim (HTTP head + body for a
    `response`/`request`/`revisit` record, the raw bytes for anything else) --
    callers that need the HTTP head split off do that themselves (see
    `warcextract.iter_records`), matching the old contract this replaces.

    Used by warcextract.py and the tests; handles both containers. A
    dictionary-written `.warc.zst` needs the SAME dictionary to read back --
    pass the bytes from `fetch_zstd_dict()`, or zstd raises "Dictionary
    mismatch".
    """
    from warcio.archiveiterator import ArchiveIterator

    data = open(path, "rb").read()
    # Plain zstd-frame magic, or our leading dictionary skippable frame
    # (spec: a .warc.zst file begins with either).
    if path.endswith(".zst") or data[:4] in (b"\x28\xb5\x2f\xfd",
                                             b"\x5d\x2a\x4d\x18"):
        import zstandard
        dctx = zstandard.ZstdDecompressor(
            dict_data=zstandard.ZstdCompressionDict(zstd_dict)
            if zstd_dict else None)
        # One-shot `decompress()` stops at the end of the FIRST frame; this
        # writer emits one frame per record, so stream all of them.
        with dctx.stream_reader(io.BytesIO(data)) as r:
            raw = r.read()
        fileobj = io.BytesIO(raw)
    else:
        fileobj = io.BytesIO(data)

    # no_record_parse=True: keep the HTTP head+body together as one block
    # (ArchiveIterator would otherwise split http_headers out separately),
    # matching the "full block verbatim" contract above.
    for rec in ArchiveIterator(fileobj, no_record_parse=True):
        header_text = rec.rec_headers.to_str()
        payload = rec.content_stream().read()
        yield header_text, payload
