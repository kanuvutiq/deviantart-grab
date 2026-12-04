# deviantart-grab (native-resolution)

**Proposed ArchiveTeam project — not yet reviewed or accepted.** Built
independently of ArchiveTeam and awaiting their review, not a hobby side-tool;
intended to be submitted and run as a real warrior project.

## Why this matters

DeviantArt limited accounts to 10 downloads **per week** earlier this year —
including for personal backup of your own favourites — effectively ending
full-resolution downloading for ordinary users. The only known workaround —
recovering native resolution via the WixMP
`/v1/crop/` window technique — was proposed as a **theoretical** comment on a
GitHub issue ([gallery-dl#9217, comment 6396571273](https://github.com/mikf/gallery-dl/issues/9217#issuecomment-6396571273)),
seen by almost no one, and never implemented by any actual tool before this
project.

What this project does is better than that theoretical proposal, and in one
respect better than the pre-quota status quo ever was:

* When the uploader allowed downloading, it gets the **true original file**
  — not a same-resolution reconstruction, the actual bytes — and it does this
  **with no DeviantArt account at all**. Even before the quota existed,
  downloading required being logged in; this doesn't.
* Even logged-in users today can only get a **thumbnail** for anything not
  explicitly marked downloadable. For exactly that content, this project's
  fallback — the crop-window reconstruction — recovers an image at the
  **same resolution** as the original (not byte-identical, but measured
  pixel-exact for truecolor PNG sources). A reconstructed full-resolution
  image is leagues ahead of a thumbnail.

**This is a narrow, possibly closing window.** The technique depends on a
specific, apparently-unintentional CDN behavior (crop windows up to the
full canvas are served without checking the quota that gates whole-file
downloads). DeviantArt changes its infrastructure regularly, and nothing
about this behavior is documented or guaranteed — it could be patched,
intentionally or as a side effect of unrelated work, at any time. There is no
assurance this opportunity will still exist by the time anyone reads this.

## What ArchiveTeam has, and hasn't, already done

ArchiveTeam's own [DeviantArt wiki page](https://wiki.archiveteam.org/index.php/DeviantArt)
lists archiving status as **"Saved! (Groups) / Not saved yet (Others)."**
That first part is the real, completed `deviantart-grab` project
(2024-03-22 → 2024-06-13, "Qualified Success") — run specifically because
DeviantArt's 2023-2024 Groups redesign was migrating and **deleting** group
data (widgets, favourites, affiliations, admin forums) by 2024-04-08. It
rescued the Groups feature against that deadline. It was never a general
DeviantArt crawl, and **this project is not a replacement for it** — the
"Others" category it left untouched is effectively all of DeviantArt's actual
artwork, galleries, journals and comments, which no ArchiveTeam effort has
ever attempted. This project is a proposal to finally do that, with
substantially better image fidelity than even the Groups run achieved (that
one, like every general-purpose crawler including gallery-dl, archived
whatever downscaled rendition the page handed it — never native resolution).

A comprehensive, sitemap-driven crawl (the discovery half: see
[deviantart-items](../../deviantart-items)) is a fair description of "all of
DeviantArt" — the alternative is recursive link-following, which is
structurally incomplete by comparison. That a sitemap can't list deleted or
private content isn't a limitation worth qualifying; that's what "deleted"
and "private" mean, for any method. Likewise, mature content requiring
`--cookies` to download isn't a flaw in the crawling/discovery process (the
sitemap still finds and queues it) — it's a standard, common, and expected
restriction at the download step, the same one every other DeviantArt tool
has.

## What this does

Archives one DeviantArt page per item: raw HTML, the native-resolution image
(single maximal crop window when it fits, tiled otherwise, or the whole file
via a `file.download` token when the page has one — the only route that
preserves animation), nested comments, journal/literature text, profile bio,
and external (off-DeviantArt) links found in that text. Every HTTP response is
a real, framed WARC `response` record; nothing is archived twice (a deviation
recurring within one run gets a `revisit` record, not a second fetch).

**Known gaps, read before relying on this:** mature/gated content needs
`--cookies` to download (not to discover); the ops token for gated content can
additionally carry a cryptographic `blur` constraint that no client-side
trick removes (see `dacore.py`'s `meta_from_wayback`); DeviantArt's HTML
routes 403 from datacenter IPs (its WAF), which is untested from a real
warrior IP; this has never been run against the real ArchiveTeam tracker;
**comments are whatever DeviantArt's own server-rendered initial page state
embeds, not a guaranteed-complete thread** -- a lightly-commented page gets
everything, a heavily-commented one gets a front-page-only partial capture,
since the real comment-pagination endpoint needs an OAuth2 access token
this project deliberately doesn't use anywhere (see `dacore.py`'s
`walk_comments`).
**Recommended concurrency: 2**, conservative pending real-world reports (see
`pipeline.py`'s `WAF_ABORT`/`DELAY` comments for the reasoning). Running this
exposes your IP to deviantart.com/the wixmp CDN and to whatever tracker/rsync
target you configure, same as any crawler.

## Corpus size: a real estimate, not a guess

Methodology (see `deviantart-items`' `da_items.py` for the full
methodology and sampling code): DeviantArt's own sitemap index lists
9,588 child sitemaps; a 12-child stratified random sample (seed
20261127) measured:

```
art 71.5%  gallery 6.6%  favourites 5.9%  profile-root/about/posts/shop
3.1% each  status-update 1.8%  poll 0.8%  journal 0.7%  + commission,
blog, tier, aboutus

urls/child: mean 41,073  median 50,000  min 8,698  max 50,000
```

**Estimate: ≈3.94×10⁸ URLs total, ≈2.82×10⁸ of them `/art/<slug>-<id>`
deviation pages** — close enough to DeviantArt's own ~2.4×10⁸
submission-id estimate to be the strongest available evidence that the
sitemaps enumerate essentially all publicly listed deviations, not a
small slice of them. This is sitemap-listed, currently-public content
only — deleted, private, and withheld-from-sitemap content is invisible
to this method by construction (see `deviantart-items`' README).

## Setup instructions

### Docker (recommended)

```
docker build -t deviantart-grab .
docker run deviantart-grab --concurrent 2 YOURNICKHERE
```

### Without Docker

```
pip install -r requirements.txt
pip install git+https://github.com/ArchiveTeam/seesaw-kit.git
run-pipeline --concurrent 2 pipeline.py YOURNICKHERE
```

Seesaw-kit (last released 2017) needs a small Python 3.10+ compatibility shim
for both itself and its pinned `tornado` dependency; `warrior-install.sh`
installs it automatically inside Docker. Outside Docker, on Python 3.10+,
install it yourself before running anything that imports `seesaw`:

```
python3 -c "import sysconfig,shutil; p=sysconfig.get_paths()['purelib']; \
  shutil.copy('_da_archiver_compat.py', p); \
  open(p+'/_da_archiver_compat.pth','w').write('import _da_archiver_compat')"
```

## Tests

```
pip install pillow numpy zstandard
python3 tests/test_core.py tests/test_extract.py tests/test_warc_windows.py \
        tests/test_tiling.py tests/test_pipeline.py
python3 tests/test_integration.py /path/to/a/saved/deviation/page.html
```

The first five are offline except `test_tiling.py` (hits the live WixMP CDN
only, read-only). `test_integration.py` runs the full warrior task chain
against the live CDN; it needs a saved page capture because DeviantArt's WAF
blocks datacenter IPs on the HTML routes (see "Known gaps" above).

A sibling project in this same family (`newsmth-grab`), while adding its
own version of the outlinks feature this project already had, found that
`urlsplit()` can raise `ValueError` ("Invalid IPv6 URL") on some real
URL-shaped text instead of just finding no hostname -- a previously
undiscovered latent crash risk in `dacore.extract_outlinks()`, present
here too (just never triggered by this project's own sampled real
content). Fixed with a `try/except`, with a regression test
(`test_outlinks_survives_an_unparseable_url_shaped_string` in
`tests/test_extract.py`).

## WARC output

Records are written by a small, hand-rolled WARC/1.0 writer
(`warcutil.py`) with no WARC-library dependency at all. ArchiveTeam's own
wiki ("The WARC Ecosystem") rates `warcio` "No" for writing WARCs —
"long-standing bugs regarding correct preservation of data as sent by the
server" — and only "Acceptable" for reading; `qwarc`, AT's own
rapid-archiving framework, reached the same conclusion from the other
direction (its `warcio`-based `master` branch is marked "outdated... should
not be used", and current work removes `warcio` from its writer for the
same reason). This project follows that same direction: digest encoding
(`sha1:<base32>`, matching the IIPC spec's own examples, Common Crawl and
Heritrix), `response`/`request` pairing via `WARC-Concurrent-To` (both
directions) with `WARC-IP-Address` set, and the `application/http;
msgtype=...` vs real-media-type `Content-Type` distinction are all done by
hand in `warcutil.py`, verified by this project's own test suite
(`tests/test_warc_windows.py`) rather than a third-party library's CLI.
ArchiveTeam's `.warc.zst` container (zstd with a shared-dictionary
skippable frame, one frame per record) is handled the same way it always
was — no Python WARC library writes that container either way, so nothing
changed there.

## Other problems

This hasn't gone through ArchiveTeam's review process yet — there is no
official channel for it. Open an issue here in the meantime.
