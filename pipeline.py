# encoding=utf8
"""ArchiveTeam warrior pipeline for DeviantArt.

Item names (as handed out by the tracker):

    deviation:<id-or-base36-or-url>   one deviation page (art / journal / literature)
    user:<username>                   a user's gallery root
    url:<https://...>                 any DeviantArt page, verbatim

Every item is archived by `dacore.archive_url()`: raw HTML, all
native-resolution images (see "Why this is not wget-lua" below), nested
comments, journal/literature text and profile bio, plus one WARC per item
carrying every fetched byte and every crop window as its own record.

###########################################################################
Why this is not wget-lua
###########################################################################
The conventional ArchiveTeam grab is `WgetDownload` plus a Lua hook: wget
crawls, the hook rewrites urls and queues what it finds, and wget writes the
WARC. DeviantArt's full-resolution images cannot be reached that way.

The native file is not linked from anywhere. It has to be *derived*: read the
`image.operations` JWT embedded in the page, note that its `width`/`height`
claims are per-window CAPS and not the image size, binary-probe the true native
dimensions against the CDN, compute a tiling plan, fetch N `/v1/crop/` windows
and stitch them -- or, when the page also carries a `file.download` JWT, fetch
the original file in one request instead. That is stateful, multi-request,
arithmetic-driven logic with a fallback chain; a Lua hook has no way to express
"probe until the CDN stops returning 400, then tile".

So the download stage is a Python `SimpleTask` wrapping `dacore`, and it writes
the WARC itself (one gzip/zstd member per record, one `response` record per
crop window actually fetched, with real HTTP framing) so the full-resolution
image remains re-derivable and auditable from the WARC alone -- see
`warcextract.py`'s module docstring for the full record-type table. Everything
else -- tracker protocol, per-item WARC naming, stats, rsync upload, done
notification -- follows the standard pipeline exactly.

Consequence to be aware of: because the WARC is written by `warcutil` and not
by wget, a generic WARC replay tool will see the individual crop-window
responses but has no way to know that several of them tile one logical image;
`warcextract.py --rebuild` is what reconstructs that.

###########################################################################
Deployment
###########################################################################
`dacore.py`, `warcutil.py` and `warcextract.py` live right here, at the repo
root, alongside this file -- that is deliberate: `grab-base-df`'s own
Dockerfile/`Warrior.install_project()`'s git-clone path both expect
`pipeline.py` at the repository root, so this layout works with both without
needing a custom entrypoint override.

Run like any other project:

    run-pipeline --concurrent 2 pipeline.py YOURNICKHERE
"""
from __future__ import annotations

import collections
import collections.abc
import datetime
import hashlib
import json
import os
import re
import shutil
import socket
import sys
import tempfile
import time

# seesaw (last released 2017) imports these off `collections` directly; they
# moved to `collections.abc` in 3.3 and were removed from `collections` itself
# in 3.10. This is the actual reason seesaw "doesn't install on a modern
# Python" -- it installs and imports fine (tornado 4.5.3 does too, including
# its IOLoop); it just can't satisfy this one import without the alias.
for _name in ("MutableMapping", "Mapping", "MutableSequence", "Sequence",
             "Callable", "Iterable", "Container"):
    if not hasattr(collections, _name):
        setattr(collections, _name, getattr(collections.abc, _name))

_IS_WORKER = (__name__ == "__main__" and "--worker" in sys.argv[1:])

if not _IS_WORKER:
    import seesaw
    from seesaw.config import realize, NumberConfigValue
    from seesaw.externalprocess import ExternalProcess
    from seesaw.item import ItemInterpolation, ItemValue
    from seesaw.pipeline import Pipeline
    from seesaw.project import Project
    from seesaw.task import SimpleTask, LimitConcurrent
    from seesaw.tracker import GetItemFromTracker, PrepareStatsForTracker, \
        UploadWithTracker, SendDoneToTracker
else:
    class _DummyTask(object):
        pass
    SimpleTask = ExternalProcess = PrepareStatsForTracker = _DummyTask
    UploadWithTracker = SendDoneToTracker = _DummyTask

def _version_tuple(text):
    return tuple(int(p) for p in re.findall(r"\d+", text)[:3])


# Other grabs use distutils.version.StrictVersion here, but distutils was
# removed in Python 3.12 -- and a plain string compare is wrong anyway
# ("0.10.0" < "0.8.5" lexicographically).
if not _IS_WORKER and _version_tuple(seesaw.__version__) < (0, 8, 5):
    raise Exception("This pipeline needs seesaw version 0.8.5 or higher "
                    "(found %s)." % seesaw.__version__)

# seesaw's run-pipeline loads this file by reading its text and exec()-ing it
# (seesaw/script/run_pipeline.py:load_pipeline) after os.chdir()-ing into its
# directory -- `__file__` is never bound in that namespace, so relying on it
# NameErrors on every real run-pipeline invocation (seesaw's own convention
# for this, e.g. ArchiveTeam/greader-grab, is `PIPELINE_DIR = os.getcwd()`).
# But the test suite does a normal `import pipeline`, where __file__ IS bound
# and the caller's cwd is not this directory. Try __file__ first; only a
# seesaw-style exec() leaves it unbound.
try:
    HERE = os.path.dirname(os.path.abspath(__file__))
except NameError:
    HERE = os.getcwd()
sys.path.insert(0, HERE)   # dacore.py/warcutil.py live right here, repo root
import dacore                                              # noqa: E402
import warcutil
from warcutil import WarcWriter, SOFTWARE, fetch_zstd_dict_meta, \
    submit_backfeed, verify_warc_integrity                                        # noqa: E402

###########################################################################
# The version number of this pipeline definition.
#
# Update this each time you make a non-cosmetic change.
# It is added to the WARC files and reported to the tracker.
VERSION = "20261127.01"
# Match the existing ArchiveTeam deviantart project rather than inventing our
# own conventions: same tracker host, same browser UA, same zstd dictionary,
# same hashed item directories and `%(dict_project)s.%(dict_id)s` upload names.
# The HTTP user-agent matches the existing project's; the warcinfo `operator`
# field is a separate convention and stays "Archive Team".
USER_AGENT = ("Mozilla/5.0 (X11; Linux i686; rv:124.0) "
              "Gecko/20100101 Firefox/124.0")
OPERATOR = "Archive Team"
TRACKER_ID = "deviantart2"
TRACKER_HOST = "legacy-api.arpa.li"
# deviantart-grab hands out MULTI_ITEM_SIZE ids per item, NUL-separated, so one
# WARC covers many deviations. This pipeline accepts that shape.
MULTI_ITEM_SIZE = 1000

# USER_AGENT above used to be dead: every request actually went out through
# dacore.http_get()'s own hardcoded UA, which did not match this one (or
# deviantart-grab's). Set the module-level default so every request this
# pipeline makes -- page HTML, crop windows, file.download, boundary probes --
# carries the UA this file documents, not a silently different one.
dacore.UA = USER_AGENT

# Politeness. robots.txt on deviantart.com says Crawl-delay: 1 and disallows
# /api/, /download/ and /*?*cursor=; this pipeline fetches only public page
# HTML and images-wixmp CDN assets, and honours the delay.
DELAY = float(os.environ.get("DA_DELAY", "1.5"))
# DELAY above only runs between whole deviations. Deriving ONE native image can
# be dozens of requests on its own -- probe_native()'s boundary search (up to
# ~20 requests per axis, each one on the unbounded side deliberately eliciting
# a 400) plus however many tile fetches the crop plan needs -- and none of that
# had a delay between requests, so one deviation could legitimately burst 40+
# requests at the CDN back to back. REQUEST_DELAY paces those.
REQUEST_DELAY = float(os.environ.get("DA_REQUEST_DELAY", "0.25"))

# `da_crawl.py` (the standalone tool) has had a WAF-streak circuit breaker
# (`--waf-abort`) from the start; the warrior task did not, so a blocked IP
# would otherwise grind through a whole 1000-item multi-item WARC at full
# request rate against a WAF that has already made its answer clear.
WAF_ABORT = int(os.environ.get("DA_WAF_ABORT", "5"))

# Entirely optional, off by default: ArchiveTeam's real, live, automated path
# for feeding a grab's discovered outlinks into the separate URLs project
# (tracker `urls`) -- confirmed from the official *-grab projects' own lua
# sources (see warcutil.submit_backfeed's docstring for the citations), not
# speculative. The key is a project-and-queue-specific credential only
# ArchiveTeam issues when a project is actually registered; this project is a
# reimplementation of deviantart-grab, not that official project itself, and
# has no key of its own, so this stays unset and submission falls back to the
# sidecar-only collection it has always done. NEVER set this to
# deviantart-grab's own real key (`urls-fx8zdet5bt0erac4`, visible in its
# public source) -- that would submit this project's discovered outlinks
# into a live production queue under someone else's project identity,
# without authorization.
URLS_BACKFEED_KEY = os.environ.get("DA_URLS_BACKFEED_KEY") or None

# Recommended `run-pipeline3 --concurrent` / warrior CONCURRENT_ITEMS: 2.
# ArchiveTeam channel topics conventionally state this; this project has never
# had a channel to state it in. DELAY/REQUEST_DELAY above already pace the CDN
# side, which has shown no rate-limiting across hundreds of real requests in
# testing; the actual unknown is deviantart.com's own WAF on the HTML side,
# untested at any concurrency from any warrior-like IP. 2 is the conservative
# default for a project with that open question, not a measured ceiling --
# see SUBMISSION.md Sec.9.

# `.warc.zst` with the project's shared trained dictionary is what current
# ArchiveTeam projects upload; measured on synthetic records it is ~46% smaller
# than the equivalent `.warc.gz`. Falls back to gzip when `zstandard` is absent
# or the dictionary cannot be fetched, so a warrior never fails to archive
# because of a compression preference.
class ZstdDict(object):
    """Cached dictionary fetcher (30-minute TTL, matching ArchiveTeam/deviantart-grab).
    Caches negative (unavailable/404) lookups too so unregistered projects fall
    back to gzip without probing legacy-api.arpa.li on every work unit."""
    created = 0.0
    data = None
    dict_id = None
    dict_path = None
    _cache_dir = None

    @classmethod
    def _get_cache_dir(cls):
        if cls._cache_dir:
            return cls._cache_dir
        for cand_base in (os.environ.get("DATA_DIR"),
                          os.path.expanduser("~/.cache/archiveteam"),
                          tempfile.gettempdir()):
            if not cand_base:
                continue
            cand = os.path.join(cand_base, "zstdict")
            try:
                os.makedirs(cand, exist_ok=True)
                cls._cache_dir = cand
                return cand
            except OSError:
                continue
        return None

    @classmethod
    def get_dict(cls):
        now = time.time()
        if cls.created and (now - cls.created) < 1800:
            return cls.data, cls.dict_id, cls.dict_path
        cls.created = now
        try:
            import zstandard  # noqa: F401
        except ImportError:
            cls.data, cls.dict_id, cls.dict_path = None, None, None
            return None, None, None
        cache_dir = cls._get_cache_dir()
        zdict, zid = fetch_zstd_dict_meta(TRACKER_ID, cache_dir=cache_dir)
        cls.data = zdict
        cls.dict_id = zid
        cls.dict_path = (
            os.path.join(cache_dir, "zstdict-%s-%s.zst" % (TRACKER_ID, zid))
            if (zdict and zid and cache_dir) else None
        )
        return cls.data, cls.dict_id, cls.dict_path


ZSTD_DICT, ZSTD_DICT_ID = None, None
WARC_EXT = "gz"
# MoveFiles/UploadWithTracker interpolate `%(dict_project)s.%(dict_id)s` into
# the upload filename (ArchiveTeam's convention: it tells ingest which shared
# dictionary to re-densify with). Nothing used to set these on the item --
# every real run would KeyError in MoveFiles; the one existing test that
# exercises MoveFiles only passed because it set them by hand before calling
# it directly, which hid this. PrepareDirectories sets them per item now.


###########################################################################
# Project-specific tasks.
###########################################################################
class CheckIP(SimpleTask):
    """Standard ArchiveTeam proxy/firewall detector."""

    def __init__(self):
        SimpleTask.__init__(self, "CheckIP")
        self._counter = 0

    def process(self, item):
        if self._counter <= 0:
            item.log_output("Checking IP address.")
            ip_set = set()
            for host in ("twitter.com", "youtube.com",
                         "microsoft.com", "icanhas.cheezburger.com",
                         "archiveteam.org"):
                ip_set.add(socket.gethostbyname(host))
            if len(ip_set) != 5:
                item.log_output("Got IP addresses: {0}".format(ip_set))
                item.log_output(
                    "Are you behind a firewall/proxy? That is a big no-no!")
                raise Exception(
                    "Are you behind a firewall/proxy? That is a big no-no!")
            self._counter = 10
        else:
            self._counter -= 1


class ResolveItem(SimpleTask):
    """Split `item_name` into item_type/item_value and derive the page url.

    Mirrors the `assert ':' in item_name` convention of other grabs, but also
    accepts a bare deviation id or a bare url so a tracker can hand out plain
    ids without a type prefix.
    """

    def __init__(self):
        SimpleTask.__init__(self, "ResolveItem")

    @staticmethod
    def url_for(item_type, item_value):
        if item_type == "url":
            return item_value
        if item_type == "user":
            return "https://www.deviantart.com/%s/gallery" % item_value
        if item_type == "deviation":
            if item_value.startswith("http"):
                return item_value
            if re.fullmatch(r"\d+", item_value):
                return "https://www.deviantart.com/d/%s" % dacore.b36(
                    int(item_value))
            return "https://www.deviantart.com/d/%s" % item_value
        raise Exception("Unknown item type: %r" % item_type)

    @classmethod
    def resolve_one(cls, item_name):
        """(item_type, item_value, url) for ONE item name."""
        # maxsplit matters: a `url:` item's value is itself a url and contains
        # "://" -- match the type prefix only.
        m = re.match(r"^(deviation|user|url):(.+)$", item_name, re.S)
        if m:
            item_type, item_value = m.group(1), m.group(2)
        elif item_name.startswith("http"):
            item_type, item_value = "url", item_name
        elif ":" in item_name:
            raise Exception("Unknown item type in %r (expected deviation:, "
                            "user: or url:)" % item_name)
        else:
            item_type, item_value = "deviation", item_name
        return item_type, item_value, cls.url_for(item_type, item_value)

    def process(self, item):
        item_name = item["item_name"]
        # Multi-item: deviantart-grab packs MULTI_ITEM_SIZE ids into one item,
        # NUL-separated. Treating that string as a single id would build one
        # bogus url and silently archive nothing, so split it.
        names = [n for n in item_name.split("\0") if n.strip()]
        if not names:
            raise Exception("empty item_name")
        subitems = []
        for name in names:
            t, v, u = self.resolve_one(name)
            subitems.append({"name": name, "type": t, "value": v, "url": u})
        item["subitems"] = subitems
        item["item_count"] = len(subitems)
        # Keep the singular keys pointed at the first sub-item so anything that
        # reads them (and the warcinfo headers) stays meaningful.
        item["item_type"] = subitems[0]["type"]
        item["item_value"] = subitems[0]["value"]
        item["url"] = subitems[0]["url"]
        item.log_output("resolved %d item(s); first: %s -> %s"
                 % (len(subitems), names[0], subitems[0]["url"]))


class PrepareDirectories(SimpleTask):
    def __init__(self, warc_prefix):
        SimpleTask.__init__(self, "PrepareDirectories")
        self.warc_prefix = warc_prefix

    def process(self, item):
        item_name = item["item_name"]
        # deviantart-grab hashes the item name for BOTH the directory and the
        # WARC base name, and that is not just tidiness: a multi-item name is
        # 1000 NUL-separated ids, and a NUL byte cannot appear in a filename
        # ("ValueError: embedded null byte"). Long single urls are also awkward.
        # The readable form is preserved in the warcinfo header and `_data.txt`.
        item_name_hash = hashlib.sha1(item_name.encode("utf8")).hexdigest()
        dirname = "/".join((item["data_dir"], item_name_hash))

        if os.path.isdir(dirname):
            shutil.rmtree(dirname)
        os.makedirs(dirname)

        item["item_dir"] = dirname
        item["item_name_hash"] = item_name_hash
        item["warc_file_base"] = "%s-%s-%s" % (
            self.warc_prefix, item_name_hash,
            time.strftime("%Y%m%d-%H%M%S"))

        zdict, zid, zpath = ZstdDict.get_dict()
        item["warc_ext"] = "zst" if (zdict and zid) else "gz"
        item["dict_project"] = TRACKER_ID
        item["dict_id"] = zid or ""
        item["zstd_dict_path"] = zpath
        item["warc_path"] = "%(item_dir)s/%(warc_file_base)s.warc.%(warc_ext)s" % item
        if zdict and zid:
            item["upload_warc_name"] = "%(warc_file_base)s.%(dict_project)s.%(dict_id)s.warc.zst" % item
        else:
            item["upload_warc_name"] = "%(warc_file_base)s.warc.gz" % item
        item["upload_warc_path"] = os.path.join(item["data_dir"], item["upload_warc_name"])
        item["data_txt_path"] = "%(item_dir)s/%(warc_file_base)s_data.txt" % item
        item["upload_data_txt_path"] = os.path.join(
            item["data_dir"], "%(warc_file_base)s_data.txt" % item)
        open(item["warc_path"], "w").close()
        open(item["data_txt_path"], "w").close()


def run_archive_item(item, log=print):
    """Run the archiver across every sub-item in `item` and write the WARC."""
    warc_path = item.get("warc_path") or ("%(item_dir)s/%(warc_file_base)s.warc." + item.get("warc_ext", "gz")) % item
    zdict = None
    zpath = item.get("zstd_dict_path")
    if zpath and os.path.exists(zpath):
        with open(zpath, "rb") as _zfh:
            zdict = _zfh.read()
    warc = WarcWriter(warc_path,
                      compress="zstd" if zdict else "gzip",
                      zstd_dict=zdict,
                      extra_fields={
                          "operator": OPERATOR,
                          "http-header-user-agent": USER_AGENT,
                          "x-wget-at-project-version": VERSION,
                          "x-wget-at-project-name": TRACKER_ID,
                          "x-wget-at-project-item-name":
                              item["item_name"].replace("\0", " ")[:200],
                          "x-wget-at-project-item-count": str(item["item_count"]),
                          "deviantart-item-type": item["item_type"],
                          "deviantart-item-value": item["item_value"],
                          "archiver": SOFTWARE,
                      })
    started = time.time()
    done, bad = [], []
    waf_streak = 0
    # Shared across every sub-item in this one WARC: a deviation reposted,
    # or linked from more than one page, used to be re-probed, re-tiled
    # and re-fetched from the CDN in full every time it recurred, with no
    # record at all tying the repeat occurrences together. Intra-WARC
    # only -- a single warrior has no way to know what any other warrior
    # (or its own past runs) already archived.
    seen_images = {}
    try:
        for i, sub in enumerate(item["subitems"]):
            if waf_streak >= WAF_ABORT:
                # da_crawl.py (the standalone tool) has had this circuit
                # breaker from the start; the warrior task did not, so a
                # blocked IP would otherwise grind through up to
                # MULTI_ITEM_SIZE sub-items at full request rate hammering
                # a WAF that has already made its answer clear. Mark the
                # rest aborted (not "ok", not individually retried) rather
                # than attempt them -- the tracker's claim on them simply
                # times out and another warrior gets a clean shot later.
                reason = ("aborted: %d consecutive WAF-like failures"
                         % waf_streak)
                for rest in item["subitems"][i:]:
                    bad.append((rest["name"], reason))
                log("  %s; not attempting the remaining %d "
                         "sub-item(s)" % (reason, len(item["subitems"]) - i))
                break
            try:
                rec = dacore.archive_url(sub["url"], item["item_dir"],
                                         warc=warc, verify=False,
                                         seen_images=seen_images,
                                         log=log, delay=REQUEST_DELAY)
            except Exception as exc:
                # One dead sub-item must not fail the whole 1000-item WARC.
                # Record it (the `_bad-items.txt` convention) and carry on;
                # the item as a whole only fails if nothing was archived.
                bad.append((sub["name"], "%s: %s" % (type(exc).__name__, exc)))
                log("  sub-item failed %s: %s" % (sub["name"], exc))
                waf_streak = waf_streak + 1 if "403" in str(exc) else 0
                time.sleep(DELAY)
                continue
            waf_streak = 0
            if not (rec.get("images") or rec.get("html_path")
                    or rec.get("journal") or rec.get("profile")
                    or rec.get("comments")):
                bad.append((sub["name"], "nothing archivable"))
                log("  sub-item empty %s" % sub["name"])
                time.sleep(DELAY)
                continue
            done.append({"name": sub["name"], "url": sub["url"],
                         "type": sub["type"], "record": rec})
            log("  archived %s: %d image(s), %d comment(s), "
                     "journal=%s" % (
                         sub["url"], len(rec.get("images") or []),
                         len(rec.get("comments") or []),
                         bool(rec.get("journal"))))
            time.sleep(DELAY)
    finally:
        warc.close()

    if not done:
        with open("%(item_dir)s/%(warc_file_base)s_bad-items.txt" % item, "w",
                  encoding="utf-8") as fh:
            for name, _why in bad:
                fh.write("%s\n" % name)
        item["bad_items"] = [b[0] for b in bad]
        item["bad_item_reasons"] = dict(bad)
        if os.path.exists(warc_path):
            os.remove(warc_path)
        log("all %d sub-item(s) failed transiently; marked bad for tracker retry"
            % len(item["subitems"]))
        return item

    # Bare item names, one per line -- the format SetBadUrls (and the
    # deviantart.lua `abort_item` hook) expect. The reasons go in
    # `_data.txt`, which is ours.
    with open("%(item_dir)s/%(warc_file_base)s_bad-items.txt" % item, "w",
              encoding="utf-8") as fh:
        for name, _why in bad:
            fh.write("%s\n" % name)
    item["bad_items"] = [b[0] for b in bad]
    item["bad_item_reasons"] = dict(bad)

    # Real, automated submission to ArchiveTeam's URLs project, when an
    # operator has one of its own (see URLS_BACKFEED_KEY above) -- off
    # by default, sidecar-only otherwise, same as always.
    if URLS_BACKFEED_KEY:
        all_outlinks = []
        seen_outlinks = set()
        for d in done:
            for url in (d["record"].get("outlinks") or []):
                if url not in seen_outlinks:
                    seen_outlinks.add(url)
                    all_outlinks.append(url)
        if all_outlinks:
            submit_backfeed(all_outlinks, URLS_BACKFEED_KEY,
                           log=log)

    # `_data.txt` is the conventional per-item sidecar: the manifest lives
    # there as well as in the WARC, so a reviewer can see what was fetched
    # without unpacking records.
    with open("%(item_dir)s/%(warc_file_base)s_data.txt" % item, "w",
              encoding="utf-8") as fh:
        fh.write(json.dumps({
            "item": item["item_name"][:200],
            "item_count": item["item_count"],
            "archived": len(done),
            "failed": len(bad),
            "bad_items": [b[0] for b in bad],
            # `_bad-items.txt` holds bare names for SetBadUrls; the reasons
            # live here, which is ours
            "bad_item_reasons": dict(bad),
            "pipeline_version": VERSION,
            "archiver": SOFTWARE,
            "seconds": round(time.time() - started, 2),
            "results": done,
        }, default=str) + "\n")

    log("item complete: %d/%d archived, %d failed, %.1fs"
             % (len(done), item["item_count"], len(bad),
                time.time() - started))


class ArchiveItem(ExternalProcess):
    """Non-blocking download stage running in a child OS process so Tornado's
    IOLoop stays responsive for concurrent items, uploads, and UI heartbeats."""

    def __init__(self):
        ExternalProcess.__init__(
            self,
            name="ArchiveItem",
            args=[sys.executable, os.path.join(HERE, "pipeline.py"), "--worker"],
            max_tries=1,
            accept_on_exit_code=[0],
            env=dict(os.environ, PYTHONIOENCODING="utf-8"),
        )

    def stdin_data(self, item):
        payload = {
            "item_name": item["item_name"],
            "item_dir": item["item_dir"],
            "warc_file_base": item["warc_file_base"],
            "warc_ext": item.get("warc_ext", "gz"),
            "warc_path": item.get("warc_path"),
            "item_count": item["item_count"],
            "subitems": item["subitems"],
            "item_type": item.get("item_type"),
            "item_value": item.get("item_value"),
            "dict_id": item.get("dict_id"),
            "zstd_dict_path": item.get("zstd_dict_path"),
        }
        return json.dumps(payload).encode("utf-8")


class SetBadUrls(SimpleTask):
    """Reduce `item_name` to the sub-items that were actually archived.

    deviantart-grab does this after WgetDownload and before
    PrepareStatsForTracker, so the tracker learns about only the ids we really
    fetched and an aborted sub-item is never reported as done. Their lua writes
    `_bad-items.txt` as it aborts; our ArchiveItem writes it from the exceptions
    it caught. Same file, same semantics.
    """

    def __init__(self):
        SimpleTask.__init__(self, "SetBadUrls")

    def process(self, item):
        item["item_name_original"] = item["item_name"]
        items = item["item_name"].split("\0")
        items_lower = [n.lower() for n in items]
        path = "%(item_dir)s/%(warc_file_base)s_bad-items.txt" % item
        if os.path.exists(path):
            with open(path, "r", encoding="utf-8") as fh:
                for aborted in fh:
                    aborted = aborted.strip().lower()
                    if not aborted:
                        continue
                    try:
                        index = items_lower.index(aborted)
                    except ValueError:
                        # not one of ours (or already removed) -- log, don't die
                        item.log_output("bad-items lists unknown id %r" % aborted)
                        continue
                    item.log_output("Item %s is aborted." % aborted)
                    items.pop(index)
                    items_lower.pop(index)
        item["item_name"] = "\0".join(items)


class CheckIntegrity(SimpleTask):
    def __init__(self):
        SimpleTask.__init__(self, "CheckIntegrity")

    def process(self, item):
        if len(item["item_name"]) == 0:
            item.log_output("Skipping CheckIntegrity.")
            return
        warc_path = item.get("warc_path") or (
            "%(item_dir)s/%(warc_file_base)s.warc.%(warc_ext)s" % item)
        zdict = None
        zpath = item.get("zstd_dict_path")
        if zpath and os.path.exists(zpath):
            with open(zpath, "rb") as fh:
                zdict = fh.read()
        warcutil.verify_warc_integrity(warc_path, zstd_dict=zdict, log=item.log_output)


class MaybePrepareStatsForTracker(PrepareStatsForTracker):
    def process(self, item):
        if len(item["item_name"]) == 0:
            item["stats"] = {}
            return
        return super(MaybePrepareStatsForTracker, self).process(item)


class MaybeUploadWithTracker(UploadWithTracker):
    def enqueue(self, item):
        if len(item["item_name"]) == 0:
            item.log_output("Skipping UploadWithTracker.")
            return self.complete_item(item)
        return super(MaybeUploadWithTracker, self).enqueue(item)


class MaybeSendDoneToTracker(SendDoneToTracker):
    def enqueue(self, item):
        if len(item["item_name"]) == 0:
            return self.complete_item(item)
        return super(MaybeSendDoneToTracker, self).enqueue(item)


class MoveFiles(SimpleTask):
    def __init__(self):
        SimpleTask.__init__(self, "MoveFiles")

    def process(self, item):
        if len(item["item_name"]) == 0:
            shutil.rmtree("%(item_dir)s" % item, ignore_errors=True)
            return
        warc_path = item.get("warc_path") or (
            "%(item_dir)s/%(warc_file_base)s.warc.%(warc_ext)s" % item)
        upload_warc_path = item.get("upload_warc_path") or (
            "%(data_dir)s/%(warc_file_base)s.warc.gz" % item)
        if os.path.exists("%(item_dir)s/%(warc_file_base)s.warc" % item):
            raise Exception("WARC was not compressed -- check warcutil output")
        if not os.path.exists(warc_path) or not os.path.getsize(warc_path):
            raise Exception("WARC is empty -- nothing was captured")
        os.rename(warc_path, upload_warc_path)
        # The real ArchiveTeam convention (confirmed directly from
        # pastebin-grab/reddit-grab/egloos-grab/github-grab/recroom-grab's own
        # live source -- all current, some updated within days of this check)
        # uploads the WARC AND its `_data.txt` stats sidecar together, as two
        # files in one RsyncUpload -- `files=[...warc.zst,
        # ..._data.txt]` in every one of those real pipelines.
        # RsyncUpload (what every one of those real projects actually uses,
        # same as this one) has no single-file restriction; that limit only
        # applies to the CurlUpload fallback path seesaw itself supports,
        # which none of them use. Promote `_data.txt` here too, before the
        # item_dir it currently lives in gets removed, or the per-item
        # archived/failed/outlinks/sub-item stats this records are lost
        # instead of landing in the real upload.
        data_txt_path = item.get("data_txt_path") or (
            "%(item_dir)s/%(warc_file_base)s_data.txt" % item)
        upload_data_txt_path = item.get("upload_data_txt_path") or (
            "%(data_dir)s/%(warc_file_base)s_data.txt" % item)
        if os.path.exists(data_txt_path):
            os.rename(data_txt_path, upload_data_txt_path)
        shutil.rmtree("%(item_dir)s" % item)


def get_hash(filename):
    with open(filename, "rb") as in_file:
        return hashlib.sha1(in_file.read()).hexdigest()


CWD = HERE   # see the sys.path.insert comment above re: __file__ vs exec()
PIPELINE_SHA1 = get_hash(os.path.join(CWD, "pipeline.py"))
DACORE_SHA1 = get_hash(os.path.join(CWD, "dacore.py"))
WARCUTIL_SHA1 = get_hash(os.path.join(CWD, "warcutil.py"))


def stats_id_function(item):
    """Accountability hashes reported to the tracker with each item."""
    return {
        "pipeline_hash": PIPELINE_SHA1,
        "dacore_hash": DACORE_SHA1,
        "warcutil_hash": WARCUTIL_SHA1,
        "python_version": sys.version,
    }


###########################################################################
# Initialize the project.
#
# This will be shown in the warrior management panel. The logo should not
# be too big. The deadline is optional.
if not _IS_WORKER:
    project = Project(
        title="DeviantArt",
        project_html="""
        <img class="project-logo" alt="logo"
             src="https://st.deviantart.net/minish/main/logo.png" height="50px"/>
        <h2>deviantart.com
            <span class="links">
                <a href="https://www.deviantart.com/">Website</a> &middot;
                <a href="https://tracker.archiveteam.org/deviantart/">Leaderboard</a>
            </span>
        </h2>
        <p>Native-resolution artwork, journals and comments.</p>
        """,
    )

    ###########################################################################
    # The pipeline.
    #
    # Items move through each task in order. Items are dicts, so tasks can set
    # properties and use properties set by earlier tasks (notably `item_name`).
    pipeline = Pipeline(
        CheckIP(),
        # `/multi=N/` is how a warrior asks the tracker for N ids per item;
        # deviantart-grab encodes it in the URL path, not as a keyword argument.
        GetItemFromTracker("https://%s/%s/multi=%d/"
                           % (TRACKER_HOST, TRACKER_ID, MULTI_ITEM_SIZE),
                           downloader, VERSION),
        ResolveItem(),
        PrepareDirectories(warc_prefix="deviantart"),
        ArchiveItem(),
        SetBadUrls(),
        CheckIntegrity(),
        MaybePrepareStatsForTracker(
            defaults={"downloader": downloader, "version": VERSION},
            file_groups={
                "data": [
                    ItemInterpolation("%(warc_path)s")
                ]
            },
            id_function=stats_id_function,
        ),
        MoveFiles(),
        LimitConcurrent(
            NumberConfigValue(min=1, max=4, default="1",
                              name="shared:rsync_threads", title="Rsync threads",
                              description="The maximum number of concurrent uploads."),
            MaybeUploadWithTracker(
                "https://%s/%s" % (TRACKER_HOST, TRACKER_ID),
                downloader=downloader,
                version=VERSION,
                files=[
                    ItemInterpolation("%(upload_warc_path)s"),
                    ItemInterpolation("%(upload_data_txt_path)s")
                ],
                rsync_target_source_path=ItemInterpolation("%(data_dir)s/"),
                rsync_extra_args=[
                    "--recursive",
                    "--partial",
                    "--partial-dir", ".rsync-tmp",
                    "--min-size", "1",
                    "--no-compress",
                    "--compress-level", "0"
                ]
            ),
        ),
        MaybeSendDoneToTracker(
            tracker_url="https://%s/%s" % (TRACKER_HOST, TRACKER_ID),
            stats=ItemValue("stats")
        )
    )


def _worker_main():
    payload = json.load(sys.stdin)
    run_archive_item(payload, log=lambda m: print(m, flush=True))
    return 0


if _IS_WORKER:
    sys.exit(_worker_main())
