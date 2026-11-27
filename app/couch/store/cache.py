"""Shop cache (E99): one version instead of five nearly identical copies (Steam, GOG, Epic,
Battle.net, Ubisoft, Rockstar).

Answers are stored as JSON in <cache>/store/<shop>/<key>.json. Younger than ttl: from the file.
Otherwise fetch anew; if that fails, the last state applies without network, otherwise StoreError with a German
sentence. Blocking (disk, network), belongs in a worker thread.
"""
from __future__ import annotations

import json
import os
import re
import threading
import time


class StoreError(Exception):
    """A German sentence for the UI."""


def path_for(cache_dir: str, key: str) -> str:
    return os.path.join(cache_dir, re.sub(r"[^\w.-]", "_", key)[:150] + ".json")


def _read(path: str):
    with open(path, encoding="utf-8") as fh:
        return json.load(fh)


def write(cache_dir: str, path: str, data) -> None:
    """Store atomically; a disk error is no error here (then simply without cache).
    The temporary file belongs to exactly this thread: two worker threads with the same key would
    otherwise write into the same file, and the cache would hold a mix of both answers."""
    tmp = "%s.%d-%d.neu" % (path, os.getpid(), threading.get_ident())
    try:
        os.makedirs(cache_dir, exist_ok=True)
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(data, fh)
        os.replace(tmp, path)
    except OSError:
        try:
            os.unlink(tmp)                  # only our own temporary file
        except OSError:
            pass


def cached(cache_dir: str, key: str, fetch, ttl: float, *, clock=time.time, force: bool = False, check=None,
           unreachable: str = "The store can't be reached right now.", on_error=None, keep: tuple = ()):
    """fetch() returns the answer. check(data) may raise: an error response counts like no network.
    on_error(e) is called on every error (e.g. to close an HTTP response). keep: exceptions
    that pass through unchanged, without falling back to the last state (already a sentence for the UI)."""
    path = path_for(cache_dir, key)
    try:
        age = clock() - os.path.getmtime(path)
    except OSError:
        age = None
    if age is not None and age < ttl and not force:
        try:
            return _read(path)
        except (OSError, ValueError):
            pass
    try:
        data = fetch()
        if check is not None:
            check(data)
    except keep:
        raise
    except Exception as e:      # urllib raises very different exceptions depending on the situation
        if on_error is not None:
            on_error(e)
        if age is not None:
            try:
                return _read(path)      # without network: the last state
            except (OSError, ValueError):
                pass
        raise StoreError(unreachable) from e
    write(cache_dir, path, data)
    return data
