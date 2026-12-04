#!/bin/sh
# Run by the base image's ONBUILD trigger during `docker build`
# (ArchiveTeam/grab-base-df: `(test -x warrior-install.sh || touch
# warrior-install.sh) && sh warrior-install.sh`), after `COPY . /grab`. The
# base image already has seesaw (via seesaw-kit), requests, zstandard and
# wget-lua; this installs only what this project adds on top of that.
set -e

pip install --no-cache-dir -r requirements.txt

# See _da_archiver_compat.py for why this is needed and why it has to
# be a .pth file (processed for every site-packages dir found) rather than a
# sitecustomize.py (only the FIRST one found on sys.path is ever imported --
# base images commonly already ship one for unrelated reasons, which silently
# shadows a second one with no error).
# Only needed on Python 3.10+ (grab-base uses Python 3.9, where collections.MutableMapping
# still exists). Pick purelib if writable, else user site-packages so non-root runs succeed.
if python3 -c "import sys; sys.exit(0 if sys.version_info >= (3, 10) else 1)"; then
  SITE_PACKAGES="$(python3 -c 'import os, site, sysconfig
p = sysconfig.get_paths()["purelib"]
if not os.access(p, os.W_OK):
    p = site.getusersitepackages()
    os.makedirs(p, exist_ok=True)
print(p)')"
  if [ -w "$SITE_PACKAGES" ]; then
    cp _da_archiver_compat.py "$SITE_PACKAGES/_da_archiver_compat.py"
    echo "import _da_archiver_compat" > "$SITE_PACKAGES/_da_archiver_compat.pth"
  fi
fi
