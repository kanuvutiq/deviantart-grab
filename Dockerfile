# ArchiveTeam/grab-base-df builds a wget-lua + Python 3.9 base and declares
# `ONBUILD COPY . /grab` + `ONBUILD RUN ... sh warrior-install.sh`, so a
# project's own Dockerfile is normally just this one line; warrior-install.sh
# (next to this file) does the project-specific setup.
#
# pipeline.py sits at this repo's root (next to dacore.py/warcutil.py), which
# is what grab-base-df's own entrypoint.sh expects:
#   exec /usr/bin/tini -- run-pipeline3 --disable-web-server pipeline.py "$@"
# -- no entrypoint override needed.
#
# NOTE: pin this to a specific tag or digest before a real submission --
# `latest` drifts, and this project has never been built against it (no
# container runtime was available in the environment that produced it).
FROM atdr.meo.ws/archiveteam/grab-base-df:latest

LABEL version="20261127.01"
