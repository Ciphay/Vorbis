"""Attach the library's images to the core (blueprint E34, E42).

The ArtResolver is created here (wiring._make_art calls make_art) with everything it needs from the
core: locations, settings, the browse roots for preview images and the information whether the
network may be used. What happens with the images (thread, RPC, automatically for a new
tile) is wired by the library part via wiring.art:

    resolve(entry) · wants_fetch(entry) · fetch(entry, kinds=None, force=False) · fetch_detail(…)
    candidates(entry, query=None) · fetch_candidate(entry, candidate) · clear_choice(entry_id)
    preview(path) · set_user_art / clear_user_art / clear_cache

All of it except wants_fetch blocks and belongs in a worker thread (wiring._bg).

Check mode: with COUCH_TEST_ROOT Home queries no real service (check runs with invented
titles should not bother a shop). COUCH_ART_NET=1 lifts that for a deliberate run.
COUCH_ART_FAKE_STORE=http://127.0.0.1:<port> redirects the fetch in check mode to a dummy of the
Steam store (tests/features/art/fake_store.py); there are no other sources then.
"""
from __future__ import annotations

import os
from typing import Any

from . import log, paths

_log = log.get("wiring.art")

SGDB_KEY = "library.sgdb_key"
# Defaults of the own keys (E22/E34). library.fetch_art is already in config.py.
DEFAULTS = {
    SGDB_KEY: "",                      # own SteamGridDB key; empty = the source stays off
}


def fake_store() -> str | None:
    """Address of a store dummy for check runs: only in check mode and only on this machine."""
    from .library.artsources.base import host_of, is_loopback
    base = os.environ.get("COUCH_ART_FAKE_STORE") or ""
    if not paths.test_mode() or not base.startswith("http://") or not is_loopback(host_of(base)):
        return None
    return base.rstrip("/")


def net_allowed() -> bool:
    """May Home use the network for images? In check mode only with COUCH_ART_NET=1 (real services)
    or against a dummy on this machine."""
    return (not paths.test_mode() or os.environ.get("COUCH_ART_NET") == "1" or fake_store() is not None)


def make_art(wiring: Any) -> Any:
    """Creates the ArtResolver. Runs at startup in the main loop: only build objects, no
    disk, no network."""
    from .library import art as art_mod
    from .library import artfetch
    src = wiring.sources
    home = src.home if src is not None else paths.home()

    def online() -> bool:
        return net_allowed() and (fake is not None or artfetch.default_online())

    fake = fake_store()
    fetcher = None
    if fake is not None:
        # check run against the dummy: only the Steam source, without wait times
        fetcher = artfetch.ArtFetcher(
            paths.cache_dir(), wiring.config, online=online, min_interval=0.0,
            search_url=fake + "/search", items_url=fake + "/items", cdn_url=fake + "/cdn/",
            choices_path=os.path.join(paths.data_dir(), "art", art_mod.CHOICES_FILE),
            log=lambda text: _log.info("Images: %s", text))
    ctx = art_mod.ArtContext(
        data_dir=paths.data_dir(), cache_dir=paths.cache_dir(), config=wiring.config,
        steam_roots=(src.steam_root,) if src is not None else (os.path.join(home, ".local/share/Steam"),),
        # E134: the images once copied from Lutris; the resolver no longer reads Lutris' own folders
        imported_dir=paths.lutris_import_dir(),
        online=online, fetcher=fetcher,
        # only what the file picker may show gets a preview image
        browse_roots=paths.browse_roots,
        log=lambda text: _log.info("Images: %s", text))
    if src is not None and not src.is_real:
        ctx.app_icon_roots = tuple(os.path.join(d, "exports/share/icons") for d in src.flatpak_dirs)
    return art_mod.ArtResolver(ctx)


def sources_state(app: Any) -> list[dict]:
    """Which image sources exist and whether they are usable right now (for a settings page
    or the report): [{"name", "label", "available", "resting_s"}]. Fast, no network."""
    resolver = getattr(getattr(app, "wiring", None), "art", None)
    if resolver is None:
        return []
    fetcher = resolver._get_fetcher()
    return [{"name": s.name, "label": s.label, "available": bool(s.available()),
             "resting_s": int(fetcher.service_blocked(s.name))} for s in fetcher.sources]


def extend(wiring: Any) -> None:
    app = wiring.app
    add = getattr(app.config, "add_defaults", None)
    if add is not None:
        add(dict(DEFAULTS))
    if wiring.art is None:
        _log.warning("Library images missing: no fetch from the network, no preview images")
        return
    if not net_allowed():
        _log.info("Check mode: images are not loaded from the network (COUCH_ART_NET=1 allows it)")

    def stop() -> None:
        # a running fetch aborts on the next request; none of it is recorded
        if wiring.art is not None:
            wiring.art.cancel()
    wiring.shutdown_hooks.append(stop)
    on_change = getattr(app.config, "on_change", None)
    if on_change is not None:
        on_change(SGDB_KEY, lambda key, value: sgdb_key_changed(wiring, value))


def sgdb_key_changed(wiring: Any, value: Any) -> None:
    """A new SteamGridDB key lifts the pause after "key rejected" (E99). Otherwise
    the source would stay off for up to 60 minutes, and the settings, which ask again right after
    entering it, would keep showing "Pause, noch N Min.". Other pauses (too many requests, network) stay.
    Runs in the config.set observer: only the fetcher's small state file, no network. The
    key itself never reaches the log."""
    resolver = wiring.art
    if resolver is None or not (isinstance(value, str) and value.strip()):
        return
    try:
        if resolver._get_fetcher().lift_service("sgdb", "key-rejected"):
            _log.info("Images: new SteamGridDB key, the pause is lifted")
    except Exception:  # noqa: BLE001 (the key is saved anyway)
        _log.exception("Lift the SteamGridDB pause")
