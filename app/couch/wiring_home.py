"""Order of the tiles in Home (blueprint E69, E140): "Move tile" in the options menu.

Request 2026-10-19: "moving, i.e. sorting should be added"; 2026-10-29 (E140): "The cards should also be
movable for sorting" – since then a separate list per row. The identifiers are stored in
<config>/home-order.json ({"games": [...], "apps": [...], "media": [...]}); an older file with only "games" stays
valid. Empty means: as default (games by last played, apps and media in the order of the core).
Games that are not in the list (newly installed) are shown first by Home, new apps and media last.
RPC home.order -> {games, apps, media, hidden}, home.setOrder {games?, apps?, media?} -> {ok}: only the named rows
are replaced.

E141 (request 2026-10-30: "Yes" to "Should one be able to hide apps? … Way back"): tiles that are not entries of the
library (the own screens "Files" and "Media gallery", TILES) are hidden by "Hide" via this file
("hidden": [...], only identifiers from TILES). Apps of the library are hidden by lib.hide (meta.hidden in the index).
RPC home.setHidden {id, hidden} -> {ok}; afterwards the event home.changed (Home reads again, also when
Settings › Apps › Hidden apps brings the tile back).
"""
from __future__ import annotations

import json
import os
import threading
from typing import Any

from . import log, paths

_log = log.get("wiring.home")
MAX_IDS = 5000
ROWS = ("games", "apps", "media")
HIDDEN = "hidden"
# E141: tiles of the page itself (home.js FILES_TILE, GALLERY_TILE) that can be hidden
TILES = ("sys:files", "sys:gallery")


def order_file() -> str:
    return os.path.join(paths.config_dir(), "home-order.json")


def _clean(ids: Any) -> list[str]:
    clean, seen = [], set()
    for i in ids if isinstance(ids, list) else []:
        if isinstance(i, str) and i and len(i) < 300 and i not in seen:
            seen.add(i)
            clean.append(i)
    return clean[:MAX_IDS]


def _hidden(ids: Any) -> list[str]:
    return [i for i in _clean(ids) if i in TILES]


def read_orders() -> dict[str, list[str]]:
    """{games, apps, media, hidden}: per row the saved list (if one is missing it is empty), plus the
    hidden tiles of the page (E141)."""
    try:
        with open(order_file(), encoding="utf-8") as fh:
            data = json.load(fh)
    except (OSError, ValueError):
        data = None
    data = data if isinstance(data, dict) else {}
    out = {row: _clean(data.get(row)) for row in ROWS}
    out[HIDDEN] = _hidden(data.get(HIDDEN))
    return out


def read_order() -> list[str]:
    """Only the games (as before E140)."""
    return read_orders()["games"]


# Read, change, write in one go: the main loop (home.setOrder, setHidden) and worker threads write
# (restoring a backup, showing apps again), all via the same .neu file
_orders_lock = threading.RLock()


def write_orders(changes: dict) -> dict[str, list[str]]:
    """Replaces the lists of the named rows (and "hidden"), the others stay. Returns the new state. OSError
    on writing."""
    with _orders_lock:
        orders = read_orders()
        for row in ROWS:
            if row in changes:
                orders[row] = _clean(changes[row])
        if HIDDEN in changes:
            orders[HIDDEN] = _hidden(changes[HIDDEN])
        os.makedirs(paths.config_dir(), exist_ok=True)
        tmp = order_file() + ".neu"
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(orders, fh, indent=1)
        os.replace(tmp, order_file())
        return orders


def write_order(ids: list) -> list[str]:
    """Only the games (as before E140)."""
    return write_orders({"games": ids})["games"]


def set_tile_hidden(tile: str, hidden: bool) -> list[str]:
    """E141: hide or show again a tile from TILES. Returns the hidden ones. ValueError, OSError."""
    if tile not in TILES:
        raise ValueError(tile)
    with _orders_lock:
        now = [i for i in read_orders()[HIDDEN] if i != tile]
        if hidden:
            now.append(tile)
        return write_orders({HIDDEN: now})[HIDDEN]


def extend(wiring: Any) -> None:
    rpc = wiring.app.rpc

    def changed() -> None:
        emit = getattr(rpc, "emit", None)
        if callable(emit):
            emit("home.changed", {})
    wiring.home_changed = changed               # E141: also Settings › Apps › Hidden apps reports it

    def get(params: dict) -> dict:
        return read_orders()

    def set_hidden(params: dict) -> dict:
        tile = str((params or {}).get("id") or "")
        if tile not in TILES:
            return {"ok": False, "message": "This tile can't be hidden here."}
        try:
            set_tile_hidden(tile, (params or {}).get("hidden", True) is not False)
        except OSError as e:
            return {"ok": False, "message": "That couldn't be saved: %s" % e}
        _log.info("Tile %s %s", tile, "hidden" if (params or {}).get("hidden", True) is not False else "shown")
        changed()
        return {"ok": True}

    def set_order(params: dict) -> dict:
        changes = {row: (params or {}).get(row) for row in ROWS if row in (params or {})}
        if not changes:
            return {"ok": False, "message": "The row whose order should be saved is missing."}
        try:
            orders = write_orders(changes)
        except OSError as e:
            return {"ok": False, "message": "Couldn't save the order: %s" % e}
        _log.info("Tile order: %s", ", ".join("%s %d" % (row, len(orders[row])) for row in changes))
        return {"ok": True}

    rpc.register("home.order", get)
    rpc.register("home.setOrder", set_order)
    rpc.register("home.setHidden", set_hidden)
