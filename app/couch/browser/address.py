"""What is in the address bar -> address to load (E59)."""
from __future__ import annotations

import re
import urllib.parse

DEFAULT_SEARCH = "https://www.google.com/search?q=%s"
_SCHEME = re.compile(r"^[a-zA-Z][a-zA-Z0-9+.-]*:")
_HOSTLIKE = re.compile(r"^(localhost|\[[0-9a-fA-F:]+\]|[^\s/?#]+\.[^\s/?#]{2,}|\d{1,3}(\.\d{1,3}){3})(:\d{1,5})?([/?#].*)?$")
ALLOWED_SCHEMES = ("http", "https", "file", "about")


def to_uri(text: str, search: str = DEFAULT_SEARCH) -> str:
    """An address with a scheme stays as is (only http, https, file, about), a hostname with a dot gets
    https://, everything else is searched for. Empty -> ""."""
    text = (text or "").strip()
    if not text:
        return ""
    if _SCHEME.match(text) and not re.match(r"^[^\s/]+:\d", text):
        scheme = text.split(":", 1)[0].lower()
        if scheme in ALLOWED_SCHEMES:
            return text
        return search_uri(text, search)
    if " " not in text and _HOSTLIKE.match(text):
        return "https://" + text
    return search_uri(text, search)


def search_uri(text: str, search: str = DEFAULT_SEARCH) -> str:
    if "%s" not in search or not search.startswith(("https://", "http://")):
        search = DEFAULT_SEARCH
    return search.replace("%s", urllib.parse.quote_plus(text.strip()))


def shown(uri: str) -> str:
    """How an address appears in the bar: https without a scheme, the start page empty."""
    if not uri or uri.startswith(("file:", "about:")):
        return ""
    return uri[len("https://"):] if uri.startswith("https://") else uri
