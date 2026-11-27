"""What belongs to you at Steam (blueprint E68): via the sign-in in the Vorbis OS browser.

The Store asks the same place as the shop page (store.steampowered.com/dynamicstore/userdata/)
with the cookies the browser saved after signing in to Steam
(<data>/browser/cookies.sqlite). couch never knows a password; signing out means, in the browser,
"Delete data" or signing out at Steam. Cookie values never go into the log.
"""
from __future__ import annotations

import contextlib
import json
import os
import shutil
import sqlite3
import tempfile
import time
import urllib.parse
import urllib.request

USERDATA = "https://store.steampowered.com/dynamicstore/userdata/"
# After the sign-in Steam redirects to redir; the browser recognizes the marker vorbis=angemeldet ("logged in") and
# closes itself (back to the Store)
LOGIN = "https://store.steampowered.com/login/?redir=account%2F%3Fvorbis%3Dangemeldet&redir_ssl=1"
LOGIN_DONE = "vorbis=angemeldet"
HOSTS = ("store.steampowered.com", ".store.steampowered.com", "steampowered.com", ".steampowered.com")
NAMES = ("steamLoginSecure", "sessionid", "browserid", "steamCountry")
USER_AGENT = "Mozilla/5.0 (X11; Linux x86_64) VorbisOS"


# Copy of the cookie database: the file, its write-ahead log and its index; when
# cleaning up also a -journal, in case SQLite creates one itself
_COPY = "c.sqlite"
_COPIED = ("", "-wal", "-shm")
_DROPPED = _COPIED + ("-journal",)


def _drop_copy(tmp: str) -> None:
    """Clean up the copy of the cookie database: only its own files, then the empty folder. No
    second recursive deletion place (SAFETY 13, E99): if anything else is inside, the folder stays."""
    for suffix in _DROPPED:
        with contextlib.suppress(OSError):
            os.unlink(os.path.join(tmp, _COPY + suffix))
    with contextlib.suppress(OSError):
        os.rmdir(tmp)


def cookie_rows(db: str, sql: str, params: tuple = ()) -> list | None:
    """Rows of a query on the browser's cookie database, read from a copy (the
    browser may have the file open right now); None if it is missing or unreadable. Shared
    by Steam, Battle.net and Rockstar."""
    if not os.path.isfile(db):
        return None
    tmp = tempfile.mkdtemp(prefix="couch-cookies-")
    try:
        for suffix in _COPIED:
            if os.path.isfile(db + suffix):
                shutil.copy2(db + suffix, os.path.join(tmp, _COPY + suffix))
        con = sqlite3.connect(os.path.join(tmp, _COPY))
        try:
            return con.execute(sql, params).fetchall()
        finally:
            con.close()
    except (sqlite3.Error, OSError):       # OSError: file vanished while copying (browser was just closing)
        return None
    finally:
        _drop_copy(tmp)


def browser_cookies(db: str, clock=time.time) -> dict:
    """{name: value} of the Steam cookies from the browser's cookie database ({} without a sign-in)."""
    rows = cookie_rows(db, "select name, value, host, expiry from moz_cookies where name in (%s) and host in (%s)"
                       % (",".join("?" * len(NAMES)), ",".join("?" * len(HOSTS))), NAMES + HOSTS)
    if rows is None:
        return {}
    now = clock()
    out = {}
    for name, value, host, expiry in rows:
        if expiry and int(expiry) < now:
            continue
        if name not in out or host.lstrip(".") == "store.steampowered.com":
            out[name] = value
    return out


def _get(url: str, cookies: dict, timeout: float = 15.0) -> dict:
    jar = "; ".join("%s=%s" % kv for kv in sorted(cookies.items()))
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT, "Accept": "application/json", "Cookie": jar})
    with urllib.request.urlopen(req, timeout=timeout) as resp:      # noqa: S310 (fixed https address)
        return json.loads(resp.read(16 * 1024 * 1024).decode("utf-8"))


def country(cookies: dict) -> str:
    """Country of the Steam shop from the cookie steamCountry ("DE%7C<checksum>"), lowercase; "" without the cookie. For
    the wishlist prices (E122): Steam calculates in the currency of this country."""
    raw = urllib.parse.unquote(str(cookies.get("steamCountry") or "")).split("|")[0].strip().lower()
    return raw if len(raw) == 2 and raw.isalpha() else ""


def userdata(cookies: dict, get=_get, clock=time.time) -> dict:
    """{"logged_in", "owned": set, "wishlist": set, "ignored": set, "country"}. Everything empty without a sign-in.
    rgWishlist comes in the order of the wishlist; "wishlist_order" keeps it (E122 checks the first ones first
    for very long lists)."""
    empty = {"logged_in": False, "owned": set(), "wishlist": set(), "ignored": set(), "wishlist_order": [],
             "country": country(cookies)}
    if not cookies.get("steamLoginSecure"):
        return empty
    try:
        data = get("%s?t=%d" % (USERDATA, int(clock())), cookies)
    except Exception:       # network gone, response broken: like signed out, the Store stays usable
        return dict(empty, error=True)
    if not isinstance(data, dict):
        return dict(empty, error=True)
    owned = {int(x) for x in data.get("rgOwnedApps") or [] if str(x).isdigit()}
    packages = data.get("rgOwnedPackages") or []
    order = list(dict.fromkeys(int(x) for x in data.get("rgWishlist") or [] if str(x).isdigit()))
    return {"logged_in": bool(owned or packages), "owned": owned,
            "wishlist": set(order), "wishlist_order": order,
            "ignored": {int(x) for x in (data.get("rgIgnoredApps") or {}) if str(x).isdigit()},
            "country": country(cookies)}
