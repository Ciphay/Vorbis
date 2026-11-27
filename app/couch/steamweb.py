"""Steam web session for Vorbis's browsers (the overlay's little window and the browser): Aurelia hands over the account's cookies
(`aurelia web-session`), and the user never has to log in there.

The cookies are secrets: they only stay in memory (short cache) and, for the fullscreen browser, in a 0600 file that it deletes on
import (paths.steam_cookies_file). None of this goes into the log.
"""
from __future__ import annotations

import json
import os
import subprocess
import threading
import time
import urllib.parse

from . import log, paths

_log = log.get("steamweb")

TTL_S = 15 * 60                     # Aurelia's web token is short-lived: refresh from time to time
HOSTS = ("steampowered.com", "steamcommunity.com")

_lock = threading.Lock()
_cache: dict = {"at": 0.0, "cookies": []}


def is_steam_url(url: str) -> bool:
    host = (urllib.parse.urlsplit(url or "").hostname or "").lower()
    return any(host == h or host.endswith("." + h) for h in HOSTS)


def cached() -> list[dict]:
    """The cookies already fetched and still fresh (empty list if there are none). Never blocks."""
    with _lock:
        if _cache["cookies"] and time.monotonic() - _cache["at"] < TTL_S:
            return list(_cache["cookies"])
    return []


def fetch(timeout: float = 40.0) -> list[dict]:
    """Asks Aurelia for the cookies (about 2 s) and stores them. Blocks: call from a worker thread. Empty on failure
    (Aurelia missing, account not connected, test mode)."""
    fresh = cached()
    if fresh:
        return fresh
    if paths.test_mode():
        return []
    from .launch import aurelia_binary, aurelia_env
    exe = aurelia_binary(None)
    if not exe:
        return []
    try:
        done = subprocess.run([exe, "--json", "web-session"], stdin=subprocess.DEVNULL, env=aurelia_env(), capture_output=True,
                              text=True, timeout=timeout)
        event = json.loads((done.stdout or "").strip().splitlines()[-1]) if done.returncode == 0 and done.stdout.strip() else {}
    except (OSError, ValueError, IndexError, subprocess.SubprocessError):
        _log.info("Steam web session: Aurelia did not hand over the cookies")
        return []
    cookies = [c for c in (event.get("cookies") or []) if isinstance(c, dict) and c.get("name") and c.get("value")]
    if not cookies:
        return []
    with _lock:
        _cache["at"], _cache["cookies"] = time.monotonic(), cookies
    _log.info("Steam web session: %d cookies from Aurelia", len(cookies))
    return list(cookies)


def warm() -> None:
    """Fetches the cookies in the background (at Vorbis start), so that the first page already opens logged in."""
    threading.Thread(target=fetch, name="couch-steamweb", daemon=True).start()


def write_file() -> bool:
    """For the fullscreen browser: writes the fresh cookies to steam_cookies_file (0600); it imports them and deletes the file."""
    cookies = cached()
    if not cookies:
        return False
    path = paths.steam_cookies_file()
    try:
        tmp = path + ".neu"
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump({"at": time.time(), "cookies": cookies}, fh)
        os.replace(tmp, path)
    except OSError:
        _log.warning("Steam web session: the file for the browser was not written")
        return False
    return True
