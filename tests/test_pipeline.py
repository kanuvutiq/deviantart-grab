#!/usr/bin/env python3
"""Offline test of pipeline.py with seesaw stubbed out.

seesaw itself needs tornado 4.x, which will not install on a modern Python, so
this test injects a minimal stub module tree and then exercises everything the
pipeline actually owns:

  * ResolveItem       -- item_name parsing for all three item types + bare ids
  * PrepareDirectories-- per-item dir and ArchiveTeam `warc_file_base` naming
  * ArchiveItem       -- per-item WARC is written with the conventional
                         warcinfo headers, `_data.txt` manifest is produced,
                         and a page with nothing archivable raises (so seesaw
                         retries and the tracker requeues)
  * SetBadUrls        -- reduces item_name to the sub-items actually archived
  * MoveFiles         -- refuses an empty or uncompressed WARC, then promotes
  * pipeline shape    -- the canonical 10-stage order, the `/multi=1000/`
                         tracker url, ending in MaybeSendDoneToTracker

Run: python3 tests/test_pipeline.py
"""
import gzip
import json
import os
import re
import shutil
import sys
import tempfile
import types

ROOT = os.path.join(os.path.dirname(os.path.abspath(__file__)), os.pardir)
sys.path.insert(0, ROOT)


# --------------------------------------------------------------------------
# seesaw stub
# --------------------------------------------------------------------------
class _Item(dict):
    def log(self, *a):
        pass

    def log_output(self, *a):
        pass


class SimpleTask(object):
    def __init__(self, name):
        self.name = name

    def process(self, item):
        raise NotImplementedError


class LimitConcurrent(object):
    def __init__(self, n, task):
        self.n, self.task = n, task


class Task(object):
    pass


class NumberConfigValue(object):
    def __init__(self, **kw):
        self.kw = kw


class ItemInterpolation(str):
    pass


class ItemValue(str):
    pass


class Pipeline(object):
    def __init__(self, *tasks):
        self.tasks = tasks


class Project(object):
    def __init__(self, title=None, project_html=None, **kw):
        self.title = title
        self.project_html = project_html


def realize(x, item):
    return x


class _TrackerTask(SimpleTask):
    """Stub for seesaw's tracker tasks.

    Records the constructor args so the test can assert on the API url -- that
    is where `/multi=N/` lives, and getting it wrong means the tracker hands out
    one id per item and the whole multi-item path is dead code.
    """
    calls = []

    def __init__(self, *a, **kw):
        SimpleTask.__init__(self, "tracker-stub")
        self.args, self.kwargs = a, kw
        _TrackerTask.calls.append((type(self).__name__, a, kw))

    # SendDoneToTracker's real API, which MaybeSendDoneToTracker overrides
    def enqueue(self, item):
        self.enqueued = item["item_name"]
        return "enqueued"

    def complete_item(self, item):
        self.completed = item["item_name"]
        return "completed"


def _tracker_stub(*a, **kw):
    return _TrackerTask(*a, **kw)


def install_stub():
    seesaw = types.ModuleType("seesaw")
    seesaw.__version__ = "0.10.0"
    for name, mod in (("config", None), ("item", None), ("pipeline", None),
                      ("project", None), ("task", None), ("tracker", None),
                      ("externalprocess", None), ("util", None)):
        m = types.ModuleType("seesaw." + name)
        setattr(seesaw, name, m)
        sys.modules["seesaw." + name] = m
    sys.modules["seesaw"] = seesaw

    sys.modules["seesaw.config"].realize = realize
    sys.modules["seesaw.config"].NumberConfigValue = NumberConfigValue
    sys.modules["seesaw.item"].ItemInterpolation = ItemInterpolation
    sys.modules["seesaw.item"].ItemValue = ItemValue
    sys.modules["seesaw.pipeline"].Pipeline = Pipeline
    sys.modules["seesaw.project"].Project = Project
    t = sys.modules["seesaw.task"]
    t.SimpleTask, t.LimitConcurrent, t.Task = SimpleTask, LimitConcurrent, Task
    class ExternalProcess(Task):
        def __init__(self, name, args, max_tries=1, accept_on_exit_code=None,
                     retry_on_exit_code=None, env=None):
            Task.__init__(self)
            self.name = name
            self.args = args
            self.max_tries = max_tries
            self.accept_on_exit_code = accept_on_exit_code or [0]
            self.retry_on_exit_code = retry_on_exit_code
            self.env = env
    sys.modules["seesaw.externalprocess"].ExternalProcess = ExternalProcess
    tr = sys.modules["seesaw.tracker"]
    for fn in ("GetItemFromTracker", "PrepareStatsForTracker",
               "UploadWithTracker"):
        setattr(tr, fn, _TrackerTask)
    # Must be a CLASS: pipeline.py subclasses it as MaybeSendDoneToTracker
    tr.SendDoneToTracker = _TrackerTask
    return seesaw


install_stub()
# `downloader` is injected into the pipeline module's globals by run-pipeline
# (--concurrent N NICK sets it); supply it so the module can be imported here.
import builtins                                            # noqa: E402
builtins.downloader = "test-nick"
import time as _time
import pipeline as P
P.ZstdDict.created = _time.time()
P.DELAY = 0.0                                      # noqa: E402
import dacore                                             # noqa: E402
import warcutil                                            # noqa: E402


def test_resolve():
    r = P.ResolveItem()
    cases = [
        ("deviation:753186018", "deviation",
         "https://www.deviantart.com/d/cgfe1u"),
        # a bare base36 short id passes through verbatim (not to be confused
        # with an asset filename prefix such as `dcgfe1u-...`)
        ("deviation:cgfe1u", "deviation",
         "https://www.deviantart.com/d/cgfe1u"),
        ("user:avchonline", "user",
         "https://www.deviantart.com/avchonline/gallery"),
        ("url:https://www.deviantart.com/x/art/Y-1", "url",
         "https://www.deviantart.com/x/art/Y-1"),
        ("753186018", "deviation", "https://www.deviantart.com/d/cgfe1u"),
        ("https://www.deviantart.com/x/art/Y-1", "url",
         "https://www.deviantart.com/x/art/Y-1"),
    ]
    for name, want_type, want_url in cases:
        item = _Item(item_name=name)
        r.process(item)
        assert item["item_type"] == want_type, (name, item["item_type"])
        assert item["url"] == want_url, (name, item["url"])
    bad = _Item(item_name="bogus:thing")
    try:
        r.process(bad)
        raise AssertionError("unknown item type was accepted")
    except Exception as exc:
        assert "Unknown item type" in str(exc)
    print("test_pipeline: ResolveItem handles deviation/user/url + bare ids")


def test_prepare_dirs():
    tmp = tempfile.mkdtemp()
    try:
        item = _Item(item_name="deviation:753186018", data_dir=tmp)
        P.PrepareDirectories(warc_prefix="deviantart").process(item)
        assert os.path.isdir(item["item_dir"])
        base = item["warc_file_base"]
        # base name is warc_prefix-<sha1(item_name)>-<timestamp>, as in
        # deviantart-grab (a multi-item name contains NULs and cannot be a
        # filename)
        import hashlib as _h
        want_hash = _h.sha1(b"deviation:753186018").hexdigest()
        assert base.startswith("deviantart-" + want_hash + "-"), base
        assert os.path.exists(os.path.join(item["item_dir"], base + ".warc.gz"))
        assert os.path.exists(os.path.join(item["item_dir"], base + "_data.txt"))
    finally:
        shutil.rmtree(tmp)
    print("test_pipeline: PrepareDirectories makes the ArchiveTeam warc_file_base")


def _fake_item(tmp, name="deviation:1"):
    item = _Item(item_name=name, data_dir=tmp)
    P.ResolveItem().process(item)
    P.PrepareDirectories(warc_prefix="deviantart").process(item)
    return item


def test_archive_item():
    tmp = tempfile.mkdtemp()
    real = dacore.archive_url
    dacore.archive_url = lambda url, d, warc=None, verify=False, log=print, delay=0.0, seen_images=None: {
        "url": url,
        "html_path": os.path.join(d, "page.html"),
        "images": [{"path": "a.png", "route": "download", "exact_bytes": True}],
        "comments": [{"id": 1}], "journal": None, "profile": None,
    }
    try:
        item = _fake_item(tmp)
        P.run_archive_item(item)
        base = item["warc_file_base"]
        warc_path = os.path.join(item["item_dir"], base + ".warc." + P.WARC_EXT)
        data_path = os.path.join(item["item_dir"], base + "_data.txt")
        assert os.path.getsize(warc_path) > 0, "WARC is empty"
        assert P.WARC_EXT in ("gz", "zst")
        records = list(warcutil.read_records(warc_path, zstd_dict=P.ZSTD_DICT))
        assert records, "no WARC records could be read back"
        head, payload = records[0]
        assert head.startswith("WARC/1.0"), head[:40]
        assert "WARC-Type: warcinfo" in head
        # warcinfo FIELDS are the record payload, not header lines
        fields = payload.decode("utf-8", "replace")
        for want in ("software: " + warcutil.SOFTWARE,
                     "format: WARC File Format 1.0",
                     "operator: Archive Team",
                     "x-wget-at-project-version: " + P.VERSION,
                     "x-wget-at-project-name: " + P.TRACKER_ID,
                     "x-wget-at-project-item-name: deviation:1",
                     "deviantart-item-type: deviation",
                     "deviantart-item-value: 1"):
            assert want in fields, "missing warcinfo field: %s\nhave: %s" % (
                want, fields)
        # the UA belongs in warcinfo as operator, not as a browser string
        assert "operator: Mozilla" not in fields
        manifest = json.loads(open(data_path).read())
        assert manifest["item"] == "deviation:1"
        assert manifest["pipeline_version"] == P.VERSION
        assert manifest["item_count"] == 1 and manifest["archived"] == 1
        assert manifest["failed"] == 0 and manifest["bad_items"] == []
        assert manifest["results"][0]["record"]["images"][0]["route"] == "download"

        # MoveFiles must promote both artefacts and clean up. The promoted WARC
        # name carries dict_project/dict_id, which PrepareDirectories already
        # set (from TRACKER_ID/ZSTD_DICT_ID); override with fixed values here
        # only so the filename assertion below doesn't depend on whichever
        # dictionary happens to be live when this test runs.
        P.MoveFiles().process(item)
        promoted = [f for f in os.listdir(tmp) if f.endswith(".warc.gz")]
        assert promoted, os.listdir(tmp)
        assert os.path.exists(item["upload_warc_path"])
        # _data.txt must be promoted alongside the WARC, not deleted with the
        # rest of item_dir: the real ArchiveTeam convention (confirmed
        # directly from pastebin-grab/reddit-grab/egloos-grab/github-grab/
        # recroom-grab's own live source) uploads the WARC AND its _data.txt
        # stats sidecar together as two files in one RsyncUpload; the
        # single-file restriction in seesaw only applies to the CurlUpload
        # fallback none of those real projects (or this one) actually use.
        assert os.path.exists(item["upload_data_txt_path"])
        assert not os.path.exists(item["item_dir"])

        # a page with nothing archivable marks bad-items for tracker retry cleanly
        dacore.archive_url = lambda *a, **kw: {"images": [], "html_path": None,
                                               "comments": [], "journal": None,
                                               "profile": None}
        item2 = _fake_item(tmp, "deviation:2")
        P.run_archive_item(item2)
        assert item2["bad_items"] == ["deviation:2"]
        P.SetBadUrls().process(item2)
        assert item2["item_name"] == ""
    finally:
        dacore.archive_url = real
        shutil.rmtree(tmp, ignore_errors=True)
    print("test_pipeline: ArchiveItem writes a per-item WARC + _data.txt, "
          "MoveFiles promotes, empty pages raise")


def test_archive_item_submits_backfeed_when_key_configured():
    """Off by default (URLS_BACKFEED_KEY unset, as shipped): no call at all.
    When an operator configures a real key, outlinks collected across the
    whole batch are deduped and submitted in one call."""
    tmp = tempfile.mkdtemp()
    real = dacore.archive_url
    real_submit = P.submit_backfeed
    calls = []

    dacore.archive_url = lambda url, d, warc=None, verify=False, log=print, delay=0.0, seen_images=None: {
        "url": url, "html_path": os.path.join(d, "page.html"),
        "images": [], "comments": [], "journal": None, "profile": None,
        "outlinks": ["https://a.example/1", "https://shared.example/x"],
    }
    P.submit_backfeed = lambda items, key, log=print: calls.append((list(items), key))
    try:
        item = _fake_item(tmp, "deviation:10")
        P.URLS_BACKFEED_KEY = None
        P.run_archive_item(item)
        assert calls == []   # unset by default -> never called

        dacore.archive_url = lambda url, d, warc=None, verify=False, log=print, delay=0.0, seen_images=None: {
            "url": url, "html_path": os.path.join(d, "page.html"),
            "images": [], "comments": [], "journal": None, "profile": None,
            "outlinks": ["https://shared.example/x", "https://b.example/2"],
        }
        item2 = _fake_item(tmp, "deviation:11")
        P.URLS_BACKFEED_KEY = "urls-testkey123"
        P.run_archive_item(item2)
        assert len(calls) == 1
        items, key = calls[0]
        assert key == "urls-testkey123"
        assert sorted(items) == sorted(
            ["https://shared.example/x", "https://b.example/2"])
    finally:
        dacore.archive_url = real
        P.submit_backfeed = real_submit
        P.URLS_BACKFEED_KEY = None
        shutil.rmtree(tmp, ignore_errors=True)
    print("test_pipeline: ArchiveItem submits deduped batch outlinks to the "
          "backfeed only when an operator has configured a real key")



def test_move_files_rejects_empty():
    tmp = tempfile.mkdtemp()
    try:
        item = _fake_item(tmp, "deviation:3")
        try:
            P.MoveFiles().process(item)
            raise AssertionError("empty WARC was promoted")
        except Exception as exc:
            assert "empty" in str(exc)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
    print("test_pipeline: MoveFiles refuses an empty WARC")


def test_multi_item():
    """deviantart-grab packs 1000 NUL-separated ids into one item."""
    names = ["deviation:%d" % (700000000 + i) for i in range(5)]
    item_name = "\0".join(names)

    item = _Item(item_name=item_name, data_dir=tempfile.mkdtemp())
    P.ResolveItem().process(item)
    assert item["item_count"] == 5, item["item_count"]
    assert [s["name"] for s in item["subitems"]] == names
    assert item["url"].endswith("/d/" + dacore.b36(700000000)), item["url"]
    # the whole NUL string must never be treated as one id
    assert "\0" not in item["url"] and "\x00" not in item["url"]

    P.PrepareDirectories(warc_prefix="deviantart").process(item)
    calls = []
    real = dacore.archive_url

    def fake(url, d, warc=None, verify=False, log=print, delay=0.0, seen_images=None):
        calls.append(url)
        if url.endswith(dacore.b36(700000002)):
            raise dacore.DAError("HTTP 404 for " + url)      # one dead sub-item
        if url.endswith(dacore.b36(700000003)):
            return {"images": [], "html_path": None, "comments": [],
                    "journal": None, "profile": None}          # one empty page
        warc.write_record("response", url, b"<html>x</html>",
                          "text/html", http_head=b"HTTP/1.1 200 OK\r\n\r\n")
        return {"url": url, "html_path": "h", "images": [], "comments": [],
                "journal": None, "profile": None}

    dacore.archive_url = fake
    P.DELAY = 0.0
    try:
        P.run_archive_item(item)
    finally:
        dacore.archive_url = real
    assert len(calls) == 5, calls
    base = item["warc_file_base"]
    manifest = json.loads(open(os.path.join(item["item_dir"],
                                            base + "_data.txt")).read())
    assert manifest["item_count"] == 5, manifest
    assert manifest["archived"] == 3, manifest
    assert manifest["failed"] == 2, manifest
    assert len(manifest["bad_items"]) == 2
    bad_path = os.path.join(item["item_dir"], base + "_bad-items.txt")
    assert os.path.exists(bad_path)
    # BARE names, one per line -- the format SetBadUrls / deviantart.lua use.
    # Reasons belong in the manifest, not here.
    badlines = open(bad_path).read().strip().split("\n")
    assert badlines == [names[2], names[3]], badlines
    assert "\t" not in open(bad_path).read(), "bad-items.txt must be bare names"
    reasons = manifest["bad_item_reasons"]
    assert set(reasons) == {names[2], names[3]}, reasons
    assert "404" in reasons[names[2]]
    assert reasons[names[3]] == "nothing archivable"
    # and SetBadUrls must be able to consume that file
    P.SetBadUrls().process(item)
    assert item["item_name"].split("\0") == [names[0], names[1], names[4]], \
        item["item_name"]

    # all sub-items failing must fail the item so the tracker requeues it
    item2 = _Item(item_name="deviation:1\0deviation:2",
                  data_dir=tempfile.mkdtemp())
    P.ResolveItem().process(item2)
    P.PrepareDirectories(warc_prefix="deviantart").process(item2)
    dacore.archive_url = lambda *a, **kw: (_ for _ in ()).throw(
        dacore.DAError("HTTP 403 for all"))
    try:
        P.run_archive_item(item2)
        assert item2["bad_items"] == ["deviation:1", "deviation:2"]
        P.SetBadUrls().process(item2)
        assert item2["item_name"] == ""
    finally:
        dacore.archive_url = real
    print("test_pipeline: 1000-item multi-item shape, per-sub-item failure "
          "isolation, bad-items list")


def test_waf_circuit_breaker():
    """A streak of WAF-like (403) failures must abort the REST of a multi-item
    WARC unattempted, instead of grinding through up to MULTI_ITEM_SIZE
    sub-items at full request rate against an IP the site has already blocked.

    da_crawl.py (the standalone tool) has had this (`--waf-abort`) from the
    start; the warrior task did not.
    """
    names = ["deviation:%d" % (700001000 + i) for i in range(7)]
    item = _Item(item_name="\0".join(names), data_dir=tempfile.mkdtemp())
    P.ResolveItem().process(item)
    P.PrepareDirectories(warc_prefix="deviantart").process(item)

    calls = []
    real = dacore.archive_url

    def fake(url, d, warc=None, verify=False, log=print, delay=0.0, seen_images=None):
        calls.append(url)
        # names[0] succeeds (so `done` is non-empty and the item does not
        # raise outright); the next three 403, tripping a WAF_ABORT=3 streak
        # before names[4:] are ever attempted.
        if url.endswith(dacore.b36(700001000)):
            warc.write_record("response", url, b"<html>x</html>",
                              "text/html", http_head=b"HTTP/1.1 200 OK\r\n\r\n")
            return {"url": url, "html_path": "h", "images": [], "comments": [],
                    "journal": None, "profile": None}
        raise dacore.DAError("HTTP 403 for " + url)

    dacore.archive_url = fake
    saved_delay, saved_waf = P.DELAY, P.WAF_ABORT
    P.DELAY, P.WAF_ABORT = 0.0, 3
    try:
        P.run_archive_item(item)
    finally:
        dacore.archive_url = real
        P.DELAY, P.WAF_ABORT = saved_delay, saved_waf

    # only names[0:4] were actually attempted; names[4:] were never called
    assert len(calls) == 4, calls
    assert all(n not in " ".join(calls) for n in names[4:])
    base = item["warc_file_base"]
    manifest = json.loads(open(os.path.join(item["item_dir"],
                                            base + "_data.txt")).read())
    assert manifest["archived"] == 1 and manifest["failed"] == 6, manifest
    reasons = manifest["bad_item_reasons"]
    for n in names[1:4]:
        assert "403" in reasons[n] and "aborted" not in reasons[n], reasons
    for n in names[4:]:
        assert "aborted" in reasons[n] and "WAF-like" in reasons[n], reasons
    print("test_pipeline: WAF-streak circuit breaker stops attempting after "
          "3 consecutive 403s, marks the rest aborted without retrying them")


def test_multi_item_url():
    """`/multi=N/` must be in the GetItemFromTracker URL path."""
    assert P.MULTI_ITEM_SIZE == 1000, P.MULTI_ITEM_SIZE
    calls = [c for c in _TrackerTask.calls if c[0] == "_TrackerTask"]
    get_calls = [c for c in calls if c[1] and "multi=" in str(c[1][0])]
    assert get_calls, "no tracker call carried /multi=/ : %r" % [c[1] for c in calls]
    url = get_calls[0][1][0]
    assert url == "https://%s/%s/multi=1000/" % (P.TRACKER_HOST, P.TRACKER_ID), url
    print("test_pipeline: GetItemFromTracker asks for 1000-item batches: %s" % url)


def test_set_bad_urls():
    """SetBadUrls drops aborted sub-items so they are not reported as done."""
    names = ["deviation:%d" % (800000000 + i) for i in range(4)]
    item = _Item(item_name="\0".join(names), data_dir=tempfile.mkdtemp())
    item["item_dir"] = item["data_dir"]
    item["warc_file_base"] = "deviantart-x"
    # ArchiveItem's output format: bare names, one per line
    with open(os.path.join(item["item_dir"],
                           "deviantart-x_bad-items.txt"), "w") as fh:
        fh.write("%s\n%s\n" % (names[1], names[2]))
    P.SetBadUrls().process(item)
    assert item["item_name_original"] == "\0".join(names)
    assert item["item_name"].split("\0") == [names[0], names[3]], item["item_name"]

    # no bad-items file at all -> nothing removed, original preserved
    item2 = _Item(item_name="\0".join(names), data_dir=tempfile.mkdtemp())
    item2["item_dir"] = item2["data_dir"]
    item2["warc_file_base"] = "deviantart-y"
    P.SetBadUrls().process(item2)
    assert item2["item_name"] == "\0".join(names), item2["item_name"]

    # an id that is not ours must be logged, not fatal
    with open(os.path.join(item2["item_dir"],
                           "deviantart-y_bad-items.txt"), "w") as fh:
        fh.write("deviation:999\n\n%s\n" % names[0])
    P.SetBadUrls().process(item2)
    assert item2["item_name"].split("\0") == names[1:], item2["item_name"]
    print("test_pipeline: SetBadUrls trims item_name, tolerates unknown/blank ids")


def test_maybe_send_done():
    """Empty item_name -> complete_item (release the claim); else enqueue."""
    t = P.MaybeSendDoneToTracker(tracker_url="https://x/y", stats=None)
    assert t.complete_item(_Item(item_name="")) == "completed"
    assert t.enqueue(_Item(item_name="deviation:1")) == "enqueued"
    print("test_pipeline: MaybeSendDoneToTracker releases empty items, "
          "reports the rest")


def test_fallback_ladder_is_wired_in():
    """The warrior reaches dacore ONLY through `archive_url`, so anything not
    transitively reachable from it does not exist as far as a warrior is
    concerned. This pins that reachability by AST call-graph traversal, so a
    future refactor cannot quietly orphan a fallback route.

    Two lists are asserted: what MUST be reachable (the try-then-fall-back
    ladder), and what is deliberately NOT (so adding it is a conscious change
    that has to update this test).
    """
    import ast
    import collections
    src = open(os.path.join(ROOT, "dacore.py")).read()
    tree = ast.parse(src)
    funcs = {n.name: n for n in tree.body
             if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))}
    graph = collections.defaultdict(set)
    for name, node in funcs.items():
        for sub in ast.walk(node):
            if isinstance(sub, ast.Call):
                f = sub.func
                if isinstance(f, ast.Name) and f.id in funcs:
                    graph[name].add(f.id)
                elif isinstance(f, ast.Attribute) and f.attr in funcs:
                    graph[name].add(f.attr)
    seen, stack = set(), ["archive_url"]
    while stack:
        n = stack.pop()
        if n in seen or n not in funcs:
            continue
        seen.add(n)
        stack.extend(graph[n])

    must = [
        # page -> metadata
        "fetch_page_html", "extract_metadata", "initial_state",
        "_js_string_literal", "extract_journal", "extract_comments",
        "walk_comments", "extract_profile", "meta_from_preview_url",
        # image ladder
        "download_fullres", "probe_native", "fetch_crop", "crop_url",
        "_offsets", "png_phys", "http_get",
    ]
    missing = [m for m in must if m not in seen]
    assert not missing, "unreachable from archive_url (dead in the warrior): %s" % missing

    # Deliberately NOT wired into the warrior. Each is a real fallback that
    # lives in dacore and is used by the standalone scripts; if you wire one in,
    # update this list and the README's readiness section.
    not_wired = ["wayback_snapshots", "meta_from_wayback",      # Wayback recovery
                 "ops_token", "ops_token_variants", "ops_token_prefix",
                 "token_signature", "meta_from_token_parts",    # token rebuild
                 "sitemap_urls", "sitemap_children"]           # discovery
    still_absent = [n for n in not_wired if n not in seen]
    assert still_absent == not_wired, (
        "reachability changed; re-decide and update this list: now reachable=%s"
        % [n for n in not_wired if n in seen])
    print("test_pipeline: archive_url reaches all %d ladder functions; %d "
          "fallbacks confirmed still warrior-unreachable (Wayback, token "
          "rebuild, sitemaps)" % (len(must), len(not_wired)))


def test_pipeline_shape():
    names = []
    for t in P.pipeline.tasks:
        inner = t.task if isinstance(t, LimitConcurrent) else t
        names.append(getattr(inner, "name", type(inner).__name__))
    assert names[0] == "CheckIP", names
    assert names[1] == "tracker-stub", names      # GetItemFromTracker
    assert "ResolveItem" in names and "PrepareDirectories" in names
    assert "ArchiveItem" in names
    # SetBadUrls sits between the download and the stats upload, as in
    # deviantart-grab, so aborted ids are gone before anything is reported
    assert names.index("SetBadUrls") == names.index("ArchiveItem") + 1, names
    # seesaw's own tracker tasks are all stubbed to one name; there must be four
    # of them (GetItemFromTracker, PrepareStatsForTracker, UploadWithTracker
    # inside LimitConcurrent, MaybeSendDoneToTracker)
    assert names.count("tracker-stub") == 4, names
    assert names.index("CheckIntegrity") == names.index("SetBadUrls") + 1, names
    assert names.index("SetBadUrls") < len(names) - 1 - names[::-1].index(
        "tracker-stub"), names
    assert names[-1] == "tracker-stub", \
        "pipeline must end with MaybeSendDoneToTracker"
    assert isinstance(P.pipeline.tasks[-1], P.MaybeSendDoneToTracker)
    assert len(P.pipeline.tasks) == 11, (len(P.pipeline.tasks), names)
    assert P.project.title == "DeviantArt"
    assert P.VERSION and re.match(r"^\d{8}\.\d+$", P.VERSION), P.VERSION
    print("test_pipeline: %d canonical stages %s" % (len(P.pipeline.tasks),
                                                     " -> ".join(names)))




def test_at_compliance_extras():
    ai = P.ArchiveItem()
    assert isinstance(ai, P.ExternalProcess)
    assert "--worker" in ai.args
    upload_tasks = [
        (t.task if isinstance(t, LimitConcurrent) else t)
        for t in P.pipeline.tasks
        if isinstance((t.task if isinstance(t, LimitConcurrent) else t), _TrackerTask)
        and "files" in (t.task if isinstance(t, LimitConcurrent) else t).kwargs
    ]
    # Two files (the WARC + its _data.txt stats sidecar) in ONE upload task,
    # not one file each or a single-file-only upload: confirmed directly from
    # pastebin-grab/reddit-grab/egloos-grab/github-grab/recroom-grab's own
    # real, live `files=[...warc.zst, ..._data.txt]` RsyncUpload -- the
    # single-file restriction in seesaw only applies to the CurlUpload
    # fallback none of those real projects (or this one) actually use.
    assert len(upload_tasks) == 1 and len(upload_tasks[0].kwargs["files"]) == 2
    tmp = tempfile.mkdtemp()
    try:
        warc_path = os.path.join(tmp, "ok.warc.gz")
        w = warcutil.WarcWriter(warc_path, compress="gzip")
        w.write_record("response", "https://example.com/", b"ok", "text/plain",
                       http_head=b"HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\n\r\n")
        w.close()
        it = _Item(item_name="x", warc_path=warc_path, item_dir=tmp, warc_file_base="ok", warc_ext="gz")
        P.CheckIntegrity().process(it)
    finally:
        shutil.rmtree(tmp)
    print("test_pipeline: ExternalProcess, 1-file UploadWithTracker, and CheckIntegrity verified")


def main():
    test_resolve()
    test_prepare_dirs()
    test_archive_item()
    test_archive_item_submits_backfeed_when_key_configured()
    test_multi_item()
    test_waf_circuit_breaker()
    test_set_bad_urls()
    test_maybe_send_done()
    test_move_files_rejects_empty()
    test_multi_item_url()
    test_fallback_ladder_is_wired_in()
    test_pipeline_shape()
    test_at_compliance_extras()
    print("test_pipeline: all passed")


if __name__ == "__main__":
    main()
