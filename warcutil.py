"""warcutil.py - minimal dependency-free WARC/1.0 writer.

One compressed member per record, so records stay individually addressable and
the file remains concatenatable (ISO 28119). Enough for archive-grade
deliverables: every archived byte (page HTML, image, extracted sidecar) becomes
a record with target URI, SHA-1 payload digest and timestamp, so a stitch or a
page capture is fully provable after the fact.

Two container compressions are supported:

  gzip   -- `.warc.gz`, dependency-free, always available. This is what the
            local tools and the test-suite use.
  zstd   -- `.warc.zst`, what current ArchiveTeam projects upload. Requires the
            `zstandard` package and, for real submissions, the project's shared
            trained dictionary (fetched from
            `https://legacy-api.arpa.li/dictionary?project=<id>`), which makes
            small records compress far better and lets the archive be
            re-densified consistently with everyone else's data.

The zstd path writes one frame per record, mirroring the gzip member layout,
per the IIPC ".warc.zst" v1.0 spec
(https://iipc.github.io/warc-specifications/specifications/warc-zstd/) that
wget-at also implements: a leading dictionary skippable frame when a
dictionary is used, and a Content_Checksum on every frame. (An earlier
version of this file produced neither -- confirmed by inspecting the actual
zstandard frame headers, not just "unverified" -- see README "Warrior
readiness" for the measurement.) Byte-for-byte equality with wget-at's own
writer -- block layout, flag choices beyond what the spec mandates -- still
has NOT been verified against a real ArchiveTeam ingest.
"""
from __future__ import annotations

import gzip
import hashlib
import json
import os
import struct
import time
import uuid

SOFTWARE = "da-archiver/0.6"
DICTIONARY_API = "https://legacy-api.arpa.li/dictionary"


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


class WarcWriter:
    """Append-only WARC/1.0 writer, one compressed member per record.

    `extra_fields` are added to the warcinfo record. Warrior runs pass the
    per-item headers ArchiveTeam projects conventionally put there
    (`operator`, `<project>-dld-script-version`, `<project>-item`), so a WARC
    says which item and which pipeline version produced it.
    """

    def __init__(self, path, software=SOFTWARE, extra_fields=None,
                 compress="gzip", zstd_dict=None, zstd_level=19):
        self.path = path
        self.compress = compress
        self._cctx = None
        parent = os.path.dirname(os.path.abspath(path))
        os.makedirs(parent, exist_ok=True)
        if compress == "zstd":
            import zstandard
            if zstd_dict:
                # The dict-frame must be the very first bytes of the file
                # (spec: "a Zstandard-compressed WARC file must begin with
                # either a Zstandard frame or a dictionary frame"), so it has
                # to be written before the warcinfo record below, not after.
                with open(path, "wb") as fh:
                    fh.write(_zstd_dict_frame(zstd_dict, level=zstd_level))
                zstd_dict = zstandard.ZstdCompressionDict(zstd_dict)
            # write_checksum: every frame must carry Content_Checksum per
            # spec; python-zstandard defaults this OFF.
            self._cctx = zstandard.ZstdCompressor(level=zstd_level,
                                                  dict_data=zstd_dict,
                                                  write_checksum=True)
        fields = ["software: %s" % software, "format: WARC File Format 1.0"]
        for k, v in (extra_fields or {}).items():
            fields.append("%s: %s" % (k, v))
        self._record("warcinfo", None,
                     ("\r\n".join(fields) + "\r\n").encode("utf-8"),
                     "application/warc-fields")

    def _compress(self, blob):
        if self.compress == "zstd":
            return self._cctx.compress(blob)
        return gzip.compress(blob)

    def _record(self, rtype, target, payload, ctype, payload_offset=0,
               extra_header_fields=None, payload_digest=None):
        # ISO 28500: WARC-Block-Digest covers the whole block, while
        # WARC-Payload-Digest covers only the *payload* -- for an HTTP-framed
        # `response` record that is the body AFTER the status line and headers.
        # Computing both over the same bytes (as this used to) made the payload
        # digest wrong for every framed record.
        block_digest = "sha1:" + hashlib.sha1(payload).hexdigest()
        digest = payload_digest or (
            "sha1:" + hashlib.sha1(payload[payload_offset:]).hexdigest()
            if payload_offset else block_digest)
        date = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
        record_id = str(uuid.uuid4())
        head = ("WARC/1.0\r\n"
                "WARC-Type: %s\r\n"
                "WARC-Date: %s\r\n"
                "WARC-Record-ID: <urn:uuid:%s>\r\n"
                % (rtype, date, record_id))
        if target:
            head += "WARC-Target-URI: %s\r\n" % target
        for k, v in (extra_header_fields or {}).items():
            head += "%s: %s\r\n" % (k, v)
        head += ("Content-Type: %s\r\n"
                 "Content-Length: %d\r\n"
                 "WARC-Payload-Digest: %s\r\n"
                 "WARC-Block-Digest: %s\r\n"
                 "\r\n" % (ctype, len(payload), digest, block_digest))
        blob = head.encode("utf-8") + payload + b"\r\n\r\n"
        with open(self.path, "ab") as fh:
            fh.write(self._compress(blob))
        return date, record_id

    def write_record(self, rtype, target, payload, ctype, http_head=None):
        """rtype: 'response' for a captured HTTP transaction, 'resource' for a
        derived/local file.

        Pass `http_head` (raw status line + headers, ending in CRLFCRLF) for a
        `response` record: it is prepended to the block and excluded from the
        payload digest, exactly as the WARC spec requires. Callers that already
        concatenated the head themselves can pass `http_head` and the BODY only.
        """
        if http_head:
            return self._record(rtype, target, http_head + payload, ctype,
                                payload_offset=len(http_head))
        return self._record(rtype, target, payload, ctype)

    REVISIT_PROFILE = "http://netpreserve.org/warc/1.1/revisit/identical-payload-digest"

    def write_revisit(self, target, refers_to_target, refers_to_date,
                      payload_digest, ctype="application/octet-stream"):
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
        return self._record("revisit", target, b"", ctype,
                            payload_digest=payload_digest,
                            extra_header_fields={
                                "WARC-Profile": self.REVISIT_PROFILE,
                                "WARC-Refers-To-Target-URI": refers_to_target,
                                "WARC-Refers-To-Date": refers_to_date,
                            })

    def close(self):
        pass


def read_records(path, zstd_dict=None):
    """Yield (header_text, payload_bytes) from a .warc.gz or .warc.zst.

    Used by warcextract.py and the tests; handles both containers and both the
    one-member-per-record layout and a single-stream file. A dictionary-written
    `.warc.zst` needs the SAME dictionary to read back -- pass the bytes from
    `fetch_zstd_dict()`, or zstd raises "Dictionary mismatch".
    """
    data = open(path, "rb").read()
    blobs = []
    # Plain zstd-frame magic, or our leading dictionary skippable frame
    # (spec: a .warc.zst file begins with either).
    if path.endswith(".zst") or data[:4] in (b"\x28\xb5\x2f\xfd",
                                             b"\x5d\x2a\x4d\x18"):
        import zstandard
        import io as _io
        dctx = zstandard.ZstdDecompressor(
            dict_data=zstandard.ZstdCompressionDict(zstd_dict)
            if zstd_dict else None)
        # One-shot `decompress()` stops at the end of the FIRST frame; this
        # writer emits one frame per record, so stream all of them.
        with dctx.stream_reader(_io.BytesIO(data)) as r:
            blobs.append(r.read())
    else:
        # concatenated gzip members
        import io
        buf = io.BytesIO(data)
        while True:
            pos = buf.tell()
            if pos >= len(data):
                break
            try:
                with gzip.GzipFile(fileobj=buf) as gz:
                    blobs.append(gz.read())
            except (OSError, EOFError):
                break
            if buf.tell() == pos:
                break
    raw = b"".join(blobs)
    for chunk in raw.split(b"WARC/1.0\r\n")[1:]:
        head, _, rest = chunk.partition(b"\r\n\r\n")
        clen = 0
        for line in head.split(b"\r\n"):
            if line.lower().startswith(b"content-length:"):
                clen = int(line.split(b":")[1])
        yield ("WARC/1.0\r\n" + head.decode("utf-8", "replace"),
               rest[:clen])
