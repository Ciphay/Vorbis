"""Media gallery (E120) and custom Home background (E121): wiring, hooked in via wiring.PARTS.

  gallery.list {sources?: ["screenshots", "wallpapers"], game?, id?, all?, limit?}
                                                           -> {ok, items, truncated, folders, current, game?}
               game: only the screenshots of this game (entry title; with all: true all of them are kept, the
               answer only names the title as in the file name); id: instead of game, the ID of an entry (the title
               then comes from the library, untranslated); limit: the newest n (1..500)
  gallery.thumbs {paths: [...]}                            -> {thumbs: {path: couch://art/… | null}}
  gallery.delete {path}                                    -> {ok, message}   (trash, after the page asks for confirmation)
  gallery.setBackground {path}                             -> {ok, message}   (sets "Custom image")
  gallery.backdrop {after?}                                -> {mode, interval, url, key, count?}
  sys.state.background {mode, interval, slides, key}       on every change of ui.background*
  Event gallery.changed {reason: "capture" | "delete"}     to the Home page: the gallery reloads

Everything with PIL (thumbnails, background variants) runs one after another in a dedicated worker thread
(lane "couch-gallery"): a full gallery thus occupies at most one thread and never the pool that answers
settings and on/off (E99). Listing and deleting run in the pool (wiring._bg).

The cache <cache>/gallery is registered as a root for couch://art before the first window
(paths.add_art_root, ui/host.py reads the list once).
"""
from __future__ import annotations

from typing import Any

from . import gallery, log, paths
from .rpc import RpcError

_log = log.get("wiring.gallery")


def extend(wiring: Any) -> None:
    app = wiring.app
    rpc = app.rpc
    config = wiring.config
    cache = gallery.Cache()
    if cache.ensure() and not paths.add_art_root(cache.folder):
        _log.warning("Media gallery: %s cannot be registered as an image root", cache.folder)
    service = gallery.Gallery(config, cache)
    wiring.gallery = service
    from .wiring_settings import Lane
    lane = (getattr(wiring, "lane_factory", None) or Lane)("couch-gallery")

    def sources(params: dict) -> Any:
        raw = (params or {}).get("sources")
        if raw is not None and not (isinstance(raw, list) and all(isinstance(s, str) for s in raw)):
            raise RpcError("sources is a list of “screenshots” and “wallpapers”.", "BadValue")
        return raw

    def list_(params: dict) -> Any:
        params = params or {}
        wanted = sources(params)
        game, limit = params.get("game"), params.get("limit")
        if game is not None and not isinstance(game, str):
            raise RpcError("game is the title of a game.", "BadValue")
        if limit is not None and (isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= 500):
            raise RpcError("limit is a number from 1 to 500.", "BadValue")
        keep_all = params.get("all") is True
        entry_id = params.get("id")

        def run() -> Any:
            title = game
            if isinstance(entry_id, str) and entry_id:
                # The title on the page went through translation; the file name carries the real one
                try:
                    entry = wiring.app.library.get(entry_id)
                except Exception:  # noqa: BLE001
                    entry = None
                title = str(getattr(entry, "title", "") or "") or game
            return service.list(wanted, title, limit, keep_all)
        return wiring._bg(run)

    def thumbs(params: dict) -> Any:
        return lane.submit(service.thumbs, (params or {}).get("paths"))

    def delete(params: dict) -> Any:
        path = (params or {}).get("path")

        def run() -> dict:
            out = service.delete(path)
            if out.get("ok"):
                rpc.emit("gallery.changed", {"reason": "delete"}, "home")
            return out
        return wiring._bg(run)

    def set_background(params: dict) -> Any:
        return wiring._bg(service.set_background, (params or {}).get("path"))

    def backdrop(params: dict) -> Any:
        return lane.submit(service.backdrop, (params or {}).get("after") or "")

    for name, fn in (("gallery.list", list_), ("gallery.thumbs", thumbs), ("gallery.delete", delete),
                     ("gallery.setBackground", set_background), ("gallery.backdrop", backdrop)):
        rpc.register(name, fn)

    # Background for the page: only the settings, no file access (the page requests the image itself)
    def push() -> None:
        wiring.main.post(lambda: app.state.update(background=gallery.ui_background(config)))
    app.state.update(background=gallery.ui_background(config))
    config.on_change("ui.background", lambda _key, _value: push())

    # New screenshot: an open gallery reloads. capture.Capture only comes into existence in
    # wiring_settings.started(), i.e. after the parts are hooked in
    def attach() -> None:
        cap = getattr(wiring, "capture", None)
        if cap is not None:
            cap.on_saved = lambda path: rpc.emit("gallery.changed", {"reason": "capture"}, "home")
    wiring.after_ready.append(attach)
    wiring.shutdown_hooks.append(lane.close)
