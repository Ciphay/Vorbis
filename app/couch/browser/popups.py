"""Windows that a page opens itself (window.open), E89.

Request 2026-10-21: "The browser has problems when there are pop-ups or ad pages. I can't see them,
but the actual page can't be controlled any more either." Until then every window sat
as a second view above the page (needed for logins with window.opener); an empty
or ad-blocker-blocked ad window covered it and swallowed every click.

Now verdict() decides based on the address the window loads:
    ALLOW  same site as the opener or a known login: show the window with a frame
    WAIT   still empty (about:blank): wait invisibly until it loads an address, then judge again
    BLOCK  anything else: no window, a notice; the bar offers "Open pop-up"
Standard library only (testable without GTK).
"""
from __future__ import annotations

import urllib.parse

from . import adblock

ALLOW, WAIT, BLOCK = "allow", "wait", "block"

# Logins and payments that come as their own window ("Sign in with Google" etc.); itch.io
# (E100) also signs in via GitHub, Google, X/Twitter and Facebook, which are already here
LOGIN_SITES = frozenset("""
google.com apple.com microsoftonline.com live.com microsoft.com steampowered.com steamcommunity.com
gog.com epicgames.com facebook.com discord.com twitch.tv github.com paypal.com amazon.de amazon.com
x.com twitter.com klarna.com itch.io
""".split())
# Second level under country codes: example.co.uk is a site, co.uk is not
_SECOND_LEVEL = frozenset("co com org net gov ac edu or ne go".split())


def site(uri: str) -> str:
    """Rough site of an address (last two parts of the name, three for co.uk & co.)."""
    host = (urllib.parse.urlsplit(uri or "").hostname or "").lower().rstrip(".")
    labels = host.split(".")
    if len(labels) < 3 or host.replace(".", "").isdigit() or ":" in host:
        return host
    n = 3 if labels[-2] in _SECOND_LEVEL and len(labels[-1]) == 2 else 2
    return ".".join(labels[-n:])


def verdict(uri: str, opener: str) -> str:
    uri = (uri or "").strip()
    if not uri or uri == "about:blank":
        return WAIT
    if uri.startswith("blob:"):                     # blob:https://site/… belongs to the site behind it
        uri = uri[len("blob:"):]
    if urllib.parse.urlsplit(uri).scheme not in ("http", "https") or adblock.is_ad(uri):
        return BLOCK
    own = site(uri)
    if own in LOGIN_SITES or (own and own == site(opener)):
        return ALLOW
    return BLOCK
