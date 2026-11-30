"""Python 3.10+ compatibility shim for seesaw-kit AND tornado 4.5.3 (the
pinned dependency seesaw-kit itself installs), neither released since ~2017.

Both do `class Foo(collections.MutableMapping)` or similar
(`seesaw/item.py:ItemData`, `tornado/httputil.py:HTTPHeaders`); those names
moved to `collections.abc` in Python 3.3 and were removed from `collections`
itself in 3.10. Confirmed on the actual pinned commit `grab-base-df` installs
(`c4b92408328524abf3c3b770204804d7c6b80f40`), and the wall is hit from TWO
independent places -- plain `import tornado.ioloop` does NOT trigger it (only
`tornado.httputil`, pulled in by `tornado.httpclient`, which seesaw's tracker
code and `run-warrior3`'s web UI both need), so testing only the IOLoop path
undersells how load-bearing this shim actually is.

This must run before ANYTHING imports seesaw or tornado -- including inside
`run-pipeline3`/`run-warrior3` themselves, which import seesaw before ever
reading pipeline.py, so a fix at the top of pipeline.py is too late. A plain
`sitecustomize.py` dropped into site-packages is NOT reliable for this: Python
imports only the FIRST `sitecustomize` found on `sys.path`, and base images
commonly already ship one of their own for unrelated reasons (this sandbox's
own system Python has one, for Ubuntu's apport crash handler) -- which
silently shadows a second one with no error. A `.pth` file's `import` line
does not have that problem: every `.pth` file in every site-packages directory
gets processed, not just the first. warrior-install.sh drops this file plus a
one-line `_da_archiver_compat.pth` containing `import _da_archiver_compat`.
"""
import collections
import collections.abc

for _name in ("MutableMapping", "Mapping", "MutableSequence", "Sequence",
             "Callable", "Iterable", "Container"):
    if not hasattr(collections, _name):
        setattr(collections, _name, getattr(collections.abc, _name))
