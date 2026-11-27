"""Test source "fixture": entries from <COUCH_FIXTURES>/library.json instead of from Steam, Lutris
and co. Only active when COUCH_FIXTURES is set AND the home runs in test mode (tests; a real
game is never read). In real operation it returns nothing, even if the variable is set
by mistake. If the file is missing (fixtures folder only with a dummy tree for the
real sources), there are silently no entries.

File format:
  {"entries": [
     {"id": "fixture:rot", "title": "Rotes Spiel", "kind": "game", "badge": "PROTON",
      "art": {"cover": "rot.png"},                      relative paths count from COUCH_FIXTURES
      "launch": {"argv": ["{fake_app}", "--title", “Red”], "env": {}, "kind": "game",
                 "freeze": true, "mouse": false, "error": null, "handover": null}},
     …]}
All other fields of Entry (source, tags, available, installed, options, detail …) are
allowed. "launch" ends up in entry.detail["launch"] and is evaluated by launch/fixture.py.
"""
from __future__ import annotations

import json
import os
import urllib.parse

from .. import log, paths
from .index import _ENTRY_FIELDS, register_source
from .model import Entry

_log = log.get("library.fixture")


def art_url(path: str) -> str:
    """couch://art/<URL-encoded absolute path>"""
    return "couch://art" + urllib.parse.quote(os.path.abspath(path))


def load(directory: str | None = None) -> list[Entry]:
    directory = directory or paths.fixtures_dir()
    if not directory or not paths.test_mode():
        return []
    path = os.path.join(directory, "library.json")
    try:
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
    except FileNotFoundError:
        return []                               # folder without a test library: not an error
    except (OSError, ValueError) as e:
        _log.warning("Test library %s not readable: %s", path, e)
        return []
    items = data.get("entries", []) if isinstance(data, dict) else []
    out: list[Entry] = []
    for raw in items if isinstance(items, list) else []:
        if not isinstance(raw, dict) or not isinstance(raw.get("id"), str) \
                or not isinstance(raw.get("title"), str):
            _log.warning("Test library: entry without id/title skipped")
            continue
        fields = {k: v for k, v in raw.items() if k in _ENTRY_FIELDS}
        fields.setdefault("source", "fixture")
        entry = Entry(**fields)
        art = {}
        for key, value in (entry.art or {}).items():
            if isinstance(value, str) and value and "://" not in value:
                value = art_url(value if os.path.isabs(value) else os.path.join(directory, value))
            art[key] = value
        entry.art = art
        if isinstance(raw.get("launch"), dict):
            entry.detail = {**entry.detail, "launch": raw["launch"]}
        out.append(entry)
    return out


def setup() -> bool:
    """Registers the source if COUCH_FIXTURES is set (test mode only)."""
    if not paths.fixtures_dir() or not paths.test_mode():
        return False
    register_source("fixture", load)
    _log.info("Test source active: %s", paths.fixtures_dir())
    return True
