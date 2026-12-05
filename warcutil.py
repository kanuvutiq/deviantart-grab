"""warcutil.py - a small, hand-rolled WARC/1.0 writer. No warcio.

ArchiveTeam's own wiki (The WARC Ecosystem) rates warcio "No" for writing
WARCs -- "long-standing bugs regarding correct preservation of data as sent
by the server" -- and only "Acceptable" for reading. qwarc, AT's own
rapid-archiving framework, reached the same conclusion from the other
direction: its `master` branch (warcio-based) is marked "outdated... should
not be used", and current `0.2` work removes warcio for writing entirely,
replacing it with a small stdlib-only writer (hashlib/zlib/uuid). This file
follows that same direction: no WARC library dependency at all, just the
handful of rules actually needed to produce a correct WARC/1.0 record:

  * WARC-Record-ID (a `urn:uuid:`) and WARC-Date (second precision, matching
    WARC/1.0 -- WARC/1.1 is the one with microseconds) generated per record
  * Content-Length counted on the exact bytes written, not assumed
  * WARC-Payload-Digest (body only) vs WARC-Block-Digest (head+body for an
    HTTP-framed record, the same bytes twice over for everything else) kept
    separate per ISO 28500 -- and omitted for `warcinfo`, which the spec
    treats as fields, not a payload
  * `sha1:<base32>` digest encoding -- the convention every public WARC (the
    IIPC spec's own examples, Common Crawl, Heritrix) actually uses
  * `request`/`response` pairing via WARC-Concurrent-To (both directions),
    and the right WARC-level Content-Type per record type (`application/http;
    msgtype=...` for request/response/revisit, the real media type only for
    `resource`)
  * revisit records via the standard identical-payload-digest profile
  * `warcinfo` carries WARC-Filename (the IIPC/wget-at convention), never
    WARC-Target-URI (ISO 28500 5.14 forbids it on this record type)

Every non-warcinfo record also carries `WARC-Warcinfo-ID`, pointing back at
this file's one `warcinfo` record -- confirmed against a real wget-at WARC's
`request` record, and the only way a record says which warcinfo describes it
without relying on file order; a multi-item WARC can hold up to 1000
deviations' worth of records sharing that one warcinfo.

The `.warc.zst` container (ArchiveTeam/wget-at's zstd-compressed WARC, one
frame per record, with an optional shared trained dictionary in a leading
skippable frame) is still handled here too, via the `zstandard` package --
that part is a container format no Python WARC library speaks either way.

Cross-checked against a REAL WARC (not just the spec's worked examples):
a local HTTP server captured with plain `wget --warc-file` (GNU Wget 1.21.3,
the direct upstream of Wget-AT's own WARC writer) and the identical
transaction captured here instead, diffed record by record. Every digest --
`WARC-Block-Digest` and `WARC-Payload-Digest`, for every record type -- came
out byte-identical between the two, proving the digest *algorithm* and the
payload/block byte-range split are both right, not just plausible. Two
literal differences were found and are intentional, not oversights:

  * Wget brackets `WARC-Target-URI` (`<http://...>`); this file does not.
    ArchiveTeam's own wiki documents the brackets as a wget-only quirk
    ("No other software is known to do this, and many WARC readers are
    unable to handle [them]") that AT itself asked upstream to remove --
    copying a documented bug into new code would be the wrong lesson to
    take from the comparison.
  * Content-Type parameters are written with no space (`application/http;
    msgtype=response`, matching wget's literal bytes) -- cosmetic either
    way (`; msgtype=` is equally valid HTTP grammar and is what the spec's
    own prose examples use), but free to match exactly, so it does.
"""
from __future__ import annotations

import base64
import hashlib
import io
import json
import os
import socket
import struct
import time
import uuid
import zlib

SOFTWARE = "deviantart-grab/0.1 (warcutil, no warcio)"
DICTIONARY_API = "https://legacy-api.arpa.li/dictionary"


def sha1_digest(data):
    """`sha1:<base32>` -- the convention the IIPC spec's own examples, Common
    Crawl and Heritrix all use. Anything that needs to recompute a digest to
    compare against a WARC header (an audit tool, a dedup check) must hash
    this way, not hex, or it will never match."""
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


BACKFEED_HOST = "https://legacy-api.arpa.li/backfeed/legacy/"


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
    IDENTITY, WITHOUT AUTHORIZATION -- never do that. This project has no
    registered project id and so has no key of its own (see README/
    SUBMISSION.md); callers must leave `key` unset until one is actually
    issued, at which point this function needs no other change to go live.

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
    import time as _time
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
            _time.sleep(2 ** tries)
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


def _gzip_member(raw):
    """One complete, standalone gzip member wrapping `raw` -- plain
    `zlib.compressobj` with the gzip wrapper bits (`16 + MAX_WBITS`) rather
    than the `gzip` module, so nothing OS-specific (mtime, filename) leaks
    into the header and every record is independently decompressible, same
    as wget-at's own one-member-per-record `.warc.gz` layout.
    """
    co = zlib.compressobj(9, zlib.DEFLATED, 16 + zlib.MAX_WBITS)
    return co.compress(raw) + co.flush()


def _warc_date():
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


class WarcWriter:
    """Append-only WARC/1.0 writer. `extra_fields` are merged into the
    warcinfo record on top of the standard IIPC field set (`software`,
    `format`, `conformsTo`, `robots`, `hostname`) this file fills in itself --
    warrior runs pass the per-item fields current ArchiveTeam wget-at
    projects conventionally add (`operator`, `x-wget-at-project-version`,
    `x-wget-at-project-name`, `x-wget-at-project-item-name`,
    `http-header-user-agent`), so a WARC says which project, which item,
    which pipeline version, and which UA produced it.
    """

    REVISIT_PROFILE = "http://netpreserve.org/warc/1.0/revisit/identical-payload-digest"

    def __init__(self, path, software=SOFTWARE, extra_fields=None,
                 compress="gzip", zstd_dict=None, zstd_level=19):
        self.path = path
        self.compress = compress
        parent = os.path.dirname(os.path.abspath(path))
        os.makedirs(parent, exist_ok=True)
        self._fh = open(path, "wb")
        self._warcinfo_id = None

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
            self._frame = lambda raw: self._fh.write(cctx.compress(raw))
        else:
            # A fresh deflate stream per record, so the file stays one-
            # gzip-member-per-record -- individually seekable, and
            # concatenation-safe.
            self._frame = lambda raw: self._fh.write(_gzip_member(raw))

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
            # IIPC github URL used elsewhere.
            "conformsTo":
                "http://bibnum.bnf.fr/WARC/WARC_ISO_28500_version1_latestdraft.pdf",
            # The 1994 robots exclusion rules ARE honoured here (robots.txt's
            # Crawl-delay and Disallow -- see README "Legal / etiquette"), so
            # this is not aspirational.
            "robots": "classic",
            "hostname": hostname,
        }
        info.update(extra_fields or {})
        # warc-fields format (key: value per line) -- the standard warcinfo
        # body format (IIPC spec's own worked example), Content-Type
        # "application/warc-fields". `None` values are dropped rather than
        # written as the literal string "None".
        fields_text = "".join(
            "%s: %s\r\n" % (k, v) for k, v in info.items() if v is not None)
        self._warcinfo_id, _ = self._write_record_raw(
            "warcinfo", None, fields_text.encode("utf-8"),
            content_type="application/warc-fields",
            # WARC-Filename, not WARC-Target-URI: ISO 28500 5.14 forbids a
            # warcinfo record from carrying the latter.
            extra_headers=[("WARC-Filename", os.path.basename(path))])

    def _write_record_raw(self, rtype, target, body, content_type=None,
                          extra_headers=None, rec_id=None, warc_date=None,
                          payload_digest=None):
        rec_id = rec_id or ("<urn:uuid:%s>" % uuid.uuid4())
        date = warc_date or _warc_date()
        headers = [("WARC-Type", rtype),
                  ("WARC-Record-ID", rec_id),
                  ("WARC-Date", date)]
        if target is not None:
            headers.append(("WARC-Target-URI", target))
        if rtype != "warcinfo" and self._warcinfo_id:
            headers.append(("WARC-Warcinfo-ID", self._warcinfo_id))
        headers.extend(extra_headers or [])
        if payload_digest is not None:
            headers.append(("WARC-Payload-Digest", payload_digest))
        if content_type:
            headers.append(("Content-Type", content_type))
        headers.append(("Content-Length", str(len(body))))
        headers.append(("WARC-Block-Digest", sha1_digest(body)))
        head_text = ("WARC/1.0\r\n"
                    + "".join("%s: %s\r\n" % kv for kv in headers) + "\r\n")
        self._frame(head_text.encode("utf-8") + body + b"\r\n\r\n")
        return rec_id, date

    def write_record(self, rtype, target, payload, ctype, http_head=None,
                     ip=None, request_line=None, request_headers=None):
        """rtype: 'response' for a captured HTTP transaction, 'resource' for a
        derived/local file.

        Pass `http_head` (raw status line + headers, ending in CRLFCRLF) for a
        `response` record: WARC-Payload-Digest covers `payload` alone and
        WARC-Block-Digest covers `http_head + payload`, so the caller does not
        track byte offsets by hand. A `resource` record (no `http_head`) gets
        a WARC-Payload-Digest too, equal to its WARC-Block-Digest, since the
        whole body IS the payload there -- the one record type that does NOT
        get a payload digest at all is `warcinfo` (see `__init__`), which
        ISO 28500 treats as fields, not a payload.

        `ip`, `request_line`, `request_headers` (all optional, all exactly
        what `dacore.http_get`'s returned headers dict carries under its
        `__ip__`/`__request_line__`/`__request_headers__` keys) add
        WARC-IP-Address to the response record and emit a paired `request`
        record via WARC-Concurrent-To in both directions -- the convention
        every other ArchiveTeam/IIPC WARC follows, so a `response` record is
        never the only evidence of what was actually asked for.
        """
        resp_id = "<urn:uuid:%s>" % uuid.uuid4()
        req_id = ("<urn:uuid:%s>" % uuid.uuid4()
                 if (http_head and request_line) else None)
        date = _warc_date()

        extra = []
        if ip and http_head:
            extra.append(("WARC-IP-Address", ip))
        if req_id:
            extra.append(("WARC-Concurrent-To", req_id))

        if http_head:
            http_head = _sanitize_http_head(http_head)
            body = http_head + payload
            content_type = "application/http;msgtype=response"
            payload_digest = sha1_digest(payload)
        else:
            body = payload
            content_type = ctype
            payload_digest = sha1_digest(payload)

        self._write_record_raw(rtype, target, body, content_type=content_type,
                               extra_headers=extra, rec_id=resp_id,
                               warc_date=date, payload_digest=payload_digest)

        if req_id:
            req_lines = [request_line]
            for k, v in (request_headers or []):
                req_lines.append("%s: %s" % (k, v))
            req_raw = ("\r\n".join(req_lines) + "\r\n\r\n").encode(
                "utf-8", "replace")
            req_extra = [("WARC-Concurrent-To", resp_id)]
            if ip:
                req_extra.append(("WARC-IP-Address", ip))
            self._write_record_raw(
                "request", target, req_raw,
                content_type="application/http;msgtype=request",
                extra_headers=req_extra, rec_id=req_id, warc_date=date)

        return date, resp_id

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
        extra = [
            ("WARC-Profile", self.REVISIT_PROFILE),
            ("WARC-Refers-To-Target-URI", refers_to_target),
            ("WARC-Refers-To-Date", refers_to_date),
        ]
        rec_id, date = self._write_record_raw(
            "revisit", target, b"",
            content_type="application/http;msgtype=response",
            extra_headers=extra, payload_digest=payload_digest)
        return date, rec_id

    def close(self):
        self._fh.close()


def _sanitize_http_head(http_head):
    """Strip Transfer-Encoding header lines when storing an already-dechunked
    HTTP body in a WARC response record, so CheckIntegrity and WARC readers do
    not treat the unchunked payload as chunked framing."""
    if not http_head:
        return http_head
    sep = b"\r\n\r\n"
    head_part = http_head.split(sep, 1)[0]
    lines = head_part.split(b"\r\n")
    if not lines:
        return http_head
    kept = [lines[0]]
    for line in lines[1:]:
        if line.lower().startswith(b"transfer-encoding:"):
            continue
        kept.append(line)
    return b"\r\n".join(kept) + sep


def verify_warc_integrity(path, zstd_dict=None, log=print):
    """Streaming WARC/1.0 integrity check modeled on ArchiveTeam's CheckIntegrity.

    Verifies every record's WARC headers, Content-Length, WARC-Block-Digest,
    WARC-Payload-Digest (including chunked payloads if Transfer-Encoding:
    chunked is genuinely present), revisit targets, and record separators for
    both .warc.gz and .warc.zst containers.
    """
    if path.endswith(".zst"):
        import zstandard
        dict_data = zstandard.ZstdCompressionDict(zstd_dict) if zstd_dict else None
        dctx = zstandard.ZstdDecompressor(dict_data=dict_data)
        raw_fh = open(path, "rb")
        f = dctx.stream_reader(raw_fh)
    else:
        import gzip
        raw_fh = None
        f = gzip.open(path, "rb")

    def _read_exact(n):
        chunks = []
        rem = n
        while rem > 0:
            chunk = f.read(rem)
            if not chunk:
                break
            chunks.append(chunk)
            rem -= len(chunk)
        return b"".join(chunks)

    def _readline():
        buf = bytearray()
        while True:
            b1 = f.read(1)
            if not b1:
                break
            buf.extend(b1)
            if b1 == b"\n":
                break
        return bytes(buf)

    seen_digests = set()
    records = 0
    chunksize = 1024 ** 2
    try:
        d = _readline()
        if not d:
            raise Exception("WARC is empty -- no records found")
        while True:
            while b"\r\n\r\n" not in d:
                chunk = _readline()
                if not chunk:
                    raise Exception("Incomplete WARC headers.")
                d += chunk
            warc_headers_raw = d.split(b"\r\n\r\n", 1)[0]
            warc_headers = {}
            for header in warc_headers_raw.split(b"\r\n"):
                if b": " not in header:
                    continue
                k, v = header.split(b": ", 1)
                warc_headers[k.decode("utf-8", "replace")] = v
            if "WARC-Type" not in warc_headers or "WARC-Record-ID" not in warc_headers:
                raise Exception("Missing required WARC headers.")
            if log:
                log("Checking %s %s." % (
                    warc_headers["WARC-Type"].decode("utf-8", "replace"),
                    warc_headers["WARC-Record-ID"].decode("utf-8", "replace"),
                ))
            records += 1
            block_digest = hashlib.sha1()
            has_payload = (
                "WARC-Payload-Digest" in warc_headers
                and warc_headers["WARC-Type"] != b"revisit"
            )
            if warc_headers["WARC-Type"] == b"revisit":
                if warc_headers.get("WARC-Payload-Digest") not in seen_digests:
                    raise Exception("Revisit digest not seen earlier in WARC.")
            payload_digest = None
            is_http_response = (
                warc_headers["WARC-Type"] == b"response"
                and warc_headers.get("Content-Type", b"").startswith(b"application/http")
            )
            data = b""
            chunked = False
            length = None
            content_length = int(warc_headers["Content-Length"])
            remaining = content_length
            while remaining > 0:
                piece = _read_exact(min(chunksize, remaining))
                if len(piece) != min(chunksize, remaining):
                    raise Exception("Incomplete WARC record.")
                remaining -= len(piece)
                if has_payload:
                    if is_http_response:
                        if payload_digest is None:
                            data += piece
                            if b"\r\n\r\n" in data:
                                http_headers_raw, data = data.split(b"\r\n\r\n", 1)
                                payload_digest = hashlib.sha1()
                                if b"transfer-encoding: chunked" in http_headers_raw.lower():
                                    chunked = True
                                if not chunked:
                                    payload_digest.update(data)
                                    data = b""
                        elif chunked:
                            data += piece
                        else:
                            payload_digest.update(piece)
                        if chunked:
                            while length != -1:
                                if length is None:
                                    if b"\r\n" not in data:
                                        break
                                    line, data = data.split(b"\r\n", 1)
                                    length = int(line.split(b";", 1)[0], 16)
                                    if length < 0:
                                        raise Exception("Invalid chunked payload.")
                                    if length == 0:
                                        length = -1
                                        break
                                if length > 0:
                                    chunk = data[:length]
                                    payload_digest.update(chunk)
                                    length -= len(chunk)
                                    data = data[len(chunk):]
                                    if length > 0:
                                        break
                                if len(data) < 2:
                                    break
                                if data[:2] != b"\r\n":
                                    raise Exception("Invalid chunked payload.")
                                data = data[2:]
                                length = None
                            if length == -1:
                                data = b""
                    else:
                        if payload_digest is None:
                            payload_digest = hashlib.sha1()
                        payload_digest.update(piece)
                block_digest.update(piece)

            if content_length == 0 and has_payload and payload_digest is None:
                payload_digest = hashlib.sha1()

            block_b32 = b"sha1:" + base64.b32encode(block_digest.digest())
            if block_b32 != warc_headers["WARC-Block-Digest"]:
                raise Exception("Block digests do not match. Got %s, expected %s."
                                % (block_b32, warc_headers["WARC-Block-Digest"]))
            if chunked and length != -1:
                raise Exception("Incomplete chunked payload.")
            if has_payload:
                if payload_digest is None:
                    raise Exception("Missing HTTP header/body separator in response record.")
                payload_b32 = b"sha1:" + base64.b32encode(payload_digest.digest())
                if payload_b32 != warc_headers["WARC-Payload-Digest"]:
                    raise Exception("Payload digests do not match. Got %s, expected %s."
                                    % (payload_b32, warc_headers["WARC-Payload-Digest"]))
                seen_digests.add(payload_b32)
            if _read_exact(4) != b"\r\n\r\n":
                raise Exception("Invalid WARC separator.")
            d = _readline()
            if not d:
                break
    finally:
        f.close()
        if raw_fh is not None:
            raw_fh.close()
    return records


def read_records(path, zstd_dict=None):
    """Yield (header_text, payload_bytes) from a .warc.gz or .warc.zst.

    `payload_bytes` is the full WARC block verbatim (HTTP head + body for a
    `response`/`request`/`revisit` record, the raw bytes for anything else) --
    callers that need the HTTP head split off do that themselves (see
    `warcextract.iter_records`), matching the writer's own record layout.

    Used by warcextract.py and the tests; handles both containers. A
    dictionary-written `.warc.zst` needs the SAME dictionary to read back --
    pass the bytes from `fetch_zstd_dict()`, or zstd raises "Dictionary
    mismatch".
    """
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
    else:
        import gzip
        # gzip.decompress() transparently concatenates multiple members (the
        # same way `zcat` does), which is exactly this writer's one-member-
        # per-record layout -- no manual member-splitting needed.
        raw = gzip.decompress(data)

    pos, n = 0, len(raw)
    while pos < n:
        sep = raw.find(b"\r\n\r\n", pos)
        if sep == -1:
            break
        header_text = raw[pos:sep].decode("utf-8", "replace")
        length = 0
        for line in header_text.split("\r\n")[1:]:
            if line.lower().startswith("content-length:"):
                length = int(line.split(":", 1)[1].strip())
                break
        body_start = sep + 4
        payload = raw[body_start:body_start + length]
        yield header_text, payload
        pos = body_start + length + 4   # skip the trailing record-separator CRLFCRLF
