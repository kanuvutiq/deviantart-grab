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

import seesaw
from seesaw.config import realize, NumberConfigValue
from seesaw.item import ItemInterpolation, ItemValue
from seesaw.pipeline import Pipeline
from seesaw.project import Project
from seesaw.task import SimpleTask, LimitConcurrent
from seesaw.tracker import GetItemFromTracker, PrepareStatsForTracker, \
    UploadWithTracker, SendDoneToTracker

def _version_tuple(text):
    return tuple(int(p) for p in re.findall(r"\d+", text)[:3])


# Other grabs use distutils.version.StrictVersion here, but distutils was
# removed in Python 3.12 -- and a plain string compare is wrong anyway
# ("0.10.0" < "0.8.5" lexicographically).
if _version_tuple(seesaw.__version__) < (0, 8, 5):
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
from warcutil import WarcWriter, SOFTWARE, fetch_zstd_dict_meta, \
    submit_backfeed                                        # noqa: E402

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
def _dict_cache_dir():
    for base in (os.environ.get("DA_DATA_DIR"),
                 os.path.getenviron and os.environ.get("DATA_DIR"),
                 os.path.expanduser("~/.cache/da-archiver"),
                 tempfile.gettempdir()):
        if not base:
            continue
        cand = os.path.join(base, "zstdict")
        try:
            os.makedirs(cand, exist_ok=True)
            probe = os.path.join(cand, ".w")
            open(probe, "w").close()
            os.remove(probe)
            return cand
        except OSError:
            continue
    return None


try:
    import zstandard                                       # noqa: F401
    ZSTD_DICT, ZSTD_DICT_ID = fetch_zstd_dict_meta(TRACKER_ID,
                                                   cache_dir=_dict_cache_dir())
except Exception:
    ZSTD_DICT, ZSTD_DICT_ID = None, None
WARC_EXT = "zst" if ZSTD_DICT else "gz"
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
            for host in ("twitter.com", "facebook.com", "youtube.com",
                         "microsoft.com", "icanhas.cheezburger.com",
                         "archiveteam.org"):
                ip_set.add(socket.gethostbyname(host))
            if len(ip_set) != 6:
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

        item["warc_ext"] = WARC_EXT
        # ArchiveTeam's `<warc>.<dict_project>.<dict_id>.warc` upload naming
        # convention, read by MoveFiles/UploadWithTracker; "nodict" is only hit
        # when the shared dictionary was unavailable and WARC_EXT fell back to
        # gzip, so the filename stays meaningful either way.
        item["dict_project"] = TRACKER_ID
        item["dict_id"] = ZSTD_DICT_ID or "nodict"
        open(("%(item_dir)s/%(warc_file_base)s.warc." + WARC_EXT) % item,
             "w").close()
        open("%(item_dir)s/%(warc_file_base)s_data.txt" % item, "w").close()


class ArchiveItem(SimpleTask):
    """The download stage: run the archiver, write the per-item WARC.

    Replaces `WgetDownload` -- see the module docstring. Failures are raised so
    seesaw retries the item and the tracker eventually requeues it.
    """

    def __init__(self):
        SimpleTask.__init__(self, "ArchiveItem")

    def process(self, item):
        warc_path = ("%(item_dir)s/%(warc_file_base)s.warc." + WARC_EXT) % item
        warc = WarcWriter(warc_path,
                          compress="zstd" if ZSTD_DICT else "gzip",
                          zstd_dict=ZSTD_DICT,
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
                    item.log_output("  %s; not attempting the remaining %d "
                             "sub-item(s)" % (reason, len(item["subitems"]) - i))
                    break
                try:
                    rec = dacore.archive_url(sub["url"], item["item_dir"],
                                             warc=warc, verify=False,
                                             seen_images=seen_images,
                                             log=item.log_output, delay=REQUEST_DELAY)
                except Exception as exc:
                    # One dead sub-item must not fail the whole 1000-item WARC.
                    # Record it (the `_bad-items.txt` convention) and carry on;
                    # the item as a whole only fails if nothing was archived.
                    bad.append((sub["name"], "%s: %s" % (type(exc).__name__, exc)))
                    item.log_output("  sub-item failed %s: %s" % (sub["name"], exc))
                    waf_streak = waf_streak + 1 if "403" in str(exc) else 0
                    time.sleep(DELAY)
                    continue
                waf_streak = 0
                if not (rec.get("images") or rec.get("html_path")
                        or rec.get("journal") or rec.get("profile")
                        or rec.get("comments")):
                    bad.append((sub["name"], "nothing archivable"))
                    item.log_output("  sub-item empty %s" % sub["name"])
                    time.sleep(DELAY)
                    continue
                done.append({"name": sub["name"], "url": sub["url"],
                             "type": sub["type"], "record": rec})
                item.log_output("  archived %s: %d image(s), %d comment(s), "
                         "journal=%s" % (
                             sub["url"], len(rec.get("images") or []),
                             len(rec.get("comments") or []),
                             bool(rec.get("journal"))))
                time.sleep(DELAY)
        finally:
            warc.close()

        if not done:
            raise Exception("all %d sub-item(s) failed; first error: %s"
                            % (len(item["subitems"]),
                               bad[0][1] if bad else "unknown"))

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
                               log=item.log_output)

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

        item.log_output("item complete: %d/%d archived, %d failed, %.1fs"
                 % (len(done), item["item_count"], len(bad),
                    time.time() - started))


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


class MaybeSendDoneToTracker(SendDoneToTracker):
    """Release the claim without reporting stats when nothing survived.

    In deviantart-grab this fires when the lua aborted every sub-item. Our
    ArchiveItem raises instead when everything fails -- a total failure here is
    normally a WAF block, and silently completing would drop up to
    MULTI_ITEM_SIZE deviations -- so this branch is a safety net rather than the
    common path. The stage shape still has to match theirs for the tracker to
    see a conventional pipeline.
    """

    def enqueue(self, item):
        if len(item["item_name"]) == 0:
            return self.complete_item(item)
        return super(MaybeSendDoneToTracker, self).enqueue(item)


class MoveFiles(SimpleTask):
    def __init__(self):
        SimpleTask.__init__(self, "MoveFiles")

    def process(self, item):
        # An uncompressed .warc alongside the .gz means something wrote it raw.
        if os.path.exists("%(item_dir)s/%(warc_file_base)s.warc" % item):
            raise Exception("WARC was not compressed -- check warcutil output")
        if not os.path.getsize(
                ("%(item_dir)s/%(warc_file_base)s.warc." + WARC_EXT) % item):
            raise Exception("WARC is empty -- nothing was captured")

        # deviantart-grab's upload name carries the tracker's project and
        # dictionary ids, which seesaw interpolates at upload time.
        os.rename(("%(item_dir)s/%(warc_file_base)s.warc." + WARC_EXT) % item,
                  ("%(data_dir)s/%(warc_file_base)s.%(dict_project)s."
                   "%(dict_id)s.warc." + WARC_EXT) % item)
        os.rename("%(item_dir)s/%(warc_file_base)s_data.txt" % item,
                  "%(data_dir)s/%(warc_file_base)s_data.txt" % item)
        bad = "%(item_dir)s/%(warc_file_base)s_bad-items.txt" % item
        if os.path.exists(bad) and os.path.getsize(bad):
            os.rename(bad, "%(data_dir)s/%(warc_file_base)s_bad-items.txt" % item)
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
    PrepareStatsForTracker(
        defaults={"downloader": downloader, "version": VERSION},
        file_groups={
            "data": [
                ItemInterpolation(
                    "%(item_dir)s/%(warc_file_base)s.warc." + WARC_EXT)
            ]
        },
        id_function=stats_id_function,
    ),
    MoveFiles(),
    LimitConcurrent(
        NumberConfigValue(min=1, max=4, default="1",
                          name="shared:rsync_threads", title="Rsync threads",
                          description="The maximum number of concurrent uploads."),
        UploadWithTracker(
            "https://%s/%s" % (TRACKER_HOST, TRACKER_ID),
            downloader=downloader,
            version=VERSION,
            files=[
                ItemInterpolation(
                    "%(data_dir)s/%(warc_file_base)s.%(dict_project)s."
                    "%(dict_id)s.warc." + WARC_EXT),
                ItemInterpolation("%(data_dir)s/%(warc_file_base)s_data.txt")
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
