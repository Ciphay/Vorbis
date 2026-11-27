"""Sources for covers, backgrounds, logos and tiles from the network (blueprint E34).

Each source is a small module with the same shape (``base.Source``):

    search(title, hints)  -> candidates
    details(candidates)   -> candidates with kind (game or accessory) and image data
    images(candidate)     -> {"cover"|"hero"|"logo"|"tile": [{"url", "width", "height"}, …]}

Order for PC games: Steam, Microsoft Store, SteamGridDB (only with a key).
For Switch and Wii U games: Nintendo, SteamGridDB. Which source wins per image kind and
which candidate counts as a safe match is decided by ``artfetch.ArtFetcher`` with ``match``.
"""
from __future__ import annotations

from . import match
from .base import FetchError, Http, Source
from .msstore import MsStoreSource
from .nintendo import NintendoSource
from .sgdb import SgdbSource
from .steam import SteamSource

ORDER = ("steam", "msstore", "nintendo", "sgdb")
CLASSES = {"steam": SteamSource, "msstore": MsStoreSource, "nintendo": NintendoSource, "sgdb": SgdbSource}
LABELS = {name: cls.label for name, cls in CLASSES.items()}

__all__ = ["ORDER", "CLASSES", "LABELS", "FetchError", "Http", "Source", "match", "build"]


def build(http: Http, config=None, names=ORDER, steam: SteamSource | None = None, overrides: dict | None = None) -> list:
    """Create the sources in the agreed order.

    steam      keep using an already created Steam source
    overrides  {name: {parameter: value}} for tests (addresses of a dummy)
    """
    out = []
    for name in ORDER:
        if name not in names:
            continue
        extra = dict((overrides or {}).get(name) or {})
        if name == "steam" and steam is not None and not extra:
            out.append(steam)
        elif name == "sgdb":
            out.append(SgdbSource(http, config, **extra))
        else:
            out.append(CLASSES[name](http, **extra))
    return out
