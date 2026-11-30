# deviantart-grab (native-resolution, proposed)

**Unofficial.** Not an ArchiveTeam repository; a proposed replacement for the
download stage of [ArchiveTeam/deviantart-grab](https://github.com/ArchiveTeam/deviantart-grab),
built independently and not yet reviewed or adopted by ArchiveTeam. The real
`deviantart-grab` ran 2024-03-22 → 2024-06-13 ("Qualified Success") and
intentionally never touches `wixmp.com` asset URLs, so it archived DeviantArt's
page **renditions**, not native-resolution images — ArchiveTeam's own wiki
still lists DeviantArt's archiving status as "Not saved yet (Others)" for
everything outside group galleries. This project derives the native file
instead, two ways, in order of preference: **(1)** when the page carries a
`file.download` token (the uploader allowed downloading), one request
returns the exact original bytes — this route *does* use `file.download`;
**(2)** otherwise, when only an `image.operations` token is present, the
WixMP `/v1/crop/` window technique
([gallery-dl#9217, comment 6396571273](https://github.com/mikf/gallery-dl/issues/9217#issuecomment-6396571273))
reconstructs an image at the **same resolution** as the original (measured:
pixel-exact for truecolor PNG sources, visually/numerically close for
palette PNG and JPEG — see `dacore.py`'s `download_fullres()` docstring for
the fidelity table) without touching `file.download`, which that token
doesn't authorize anyway.

Companion repo: [deviantart-items](../../deviantart-items) — the item-discovery
half (sitemap walking, item-name emission). This repo is the download/pipeline
half only; a from-scratch technical writeup of the technique, fidelity
measurements and the full list of known gaps lives in `dacore.py`'s and
`pipeline.py`'s own docstrings/comments, which this README summarizes.

## What this does

Archives one DeviantArt page per item: raw HTML, the native-resolution image
(single maximal crop window when it fits, tiled otherwise, or the whole file
via a `file.download` token when the page has one — the only route that
preserves animation), nested comments, journal/literature text, profile bio,
and external (off-DeviantArt) links found in that text. Every HTTP response is
a real, framed WARC `response` record; nothing is archived twice (a deviation
recurring within one run gets a `revisit` record, not a second fetch).

**Known gaps, read before relying on this:** mature/gated content needs
`--cookies`; the ops token for gated content can additionally carry a
cryptographic `blur` constraint that no client-side trick removes (see
`dacore.py`'s `meta_from_wayback`); DeviantArt's HTML routes 403 from
datacenter IPs (its WAF), which is untested from a real warrior IP; this has
never been run against the real ArchiveTeam tracker. **Recommended
concurrency: 2**, conservative pending real-world reports (see
`pipeline.py`'s `WAF_ABORT`/`DELAY` comments for the reasoning). Running this
exposes your IP to deviantart.com/the wixmp CDN and to whatever tracker/rsync
target you configure, same as any crawler.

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

## Other problems

This is an independent proposal, not an ArchiveTeam project — there is no
official channel for it. Open an issue here.
