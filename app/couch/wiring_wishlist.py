"""Deals on the Steam wishlist (E122): wiring, hooked in via wiring.PARTS (after "store").

  Schedule    FIRST_S after the ready signal, then check hourly whether 24 h have passed (store/wishlist.py,
              by wall clock; the timer runs on the monotonic clock and stands still during sleep). Never while a
              game is starting (wiring_selfupdate.launching), and only with notify.wishlist on. Like the self-update
              (E116), just ten minutes later: not both at once shortly after startup.
  Account     wiring.store_steam_account (wiring_store.get_account): without a Steam login in the store nothing happens,
              not even a fetch; the check then does not count as done.
  Notice      one per new deal (more than three at once: two individually, the rest together), icon "store".
              Notices have no action (notify.py): the store page is opened in the store itself.
  Check mode  without a plugged-in network function (wiring.wishlist_get) nothing at all.
"""
from __future__ import annotations

from typing import Any

from .store import steam as steam_store
from . import i18n, log, paths
from .store import wishlist

_log = log.get("wiring.wishlist")

FIRST_S = 900.0          # first check a quarter of an hour after startup
TICK_S = 3600.0          # then look hourly whether a day has passed
LAUNCH_WAIT_S = 600.0    # a game is starting: try again that much later
DEFAULTS = {"notify.wishlist": True}
ICON = "store"


def _real_get(url: str) -> bytes:
    from .store import steam_info
    return steam_info._get(url)


def extend(wiring: Any) -> None:
    app = wiring.app
    add = getattr(app.config, "add_defaults", None)
    if add is not None:
        add(dict(DEFAULTS))
    injected = getattr(wiring, "wishlist_get", None)        # tests and check runs: network dummy
    deals = wishlist.WishlistDeals(paths.state_dir(), injected or _real_get,
                                   **(getattr(wiring, "wishlist_options", None) or {}))
    wiring.wishlist = deals
    sched = getattr(getattr(app, "shell", None), "sched", None)
    timer: dict = {"handle": None, "closed": False}

    def account() -> dict:
        fn = getattr(wiring, "store_steam_account", None)
        if not callable(fn):
            return {}
        try:
            return fn() or {}
        except Exception:  # noqa: BLE001 (account not readable: not today)
            _log.exception("Steam account for the wishlist")
            return {}

    def run_check() -> None:
        """Worker thread. Without a login no fetch and no note: the check follows soon after login."""
        if not deals.due():
            return
        acct = account()
        if not acct.get("logged_in") or acct.get("error"):
            return
        order = list(acct.get("wishlist_order") or sorted(acct.get("wishlist") or ()))
        found = deals.check(order, str(acct.get("country") or steam_store.CC), i18n.language(wiring.config))
        for title, body in wishlist.messages(found):
            app.notify.push(title, body, icon=ICON)

    def arm(seconds: float) -> None:
        if timer["closed"] or sched is None:
            return
        timer["handle"] = sched.later(seconds * 1000, tick)

    def tick() -> None:                         # main loop
        timer["handle"] = None
        if timer["closed"]:
            return
        if not wiring.config.get("notify.wishlist", True):
            arm(TICK_S)                         # switched off: check whether it is back on
            return
        from .wiring_selfupdate import launching
        if launching(app):
            arm(LAUNCH_WAIT_S)
            return
        wiring._bg(run_check)
        arm(TICK_S)

    def start() -> None:
        if paths.test_mode() and injected is None:
            return                              # check mode: no network, no check
        arm(FIRST_S)

    def close() -> None:
        timer["closed"] = True
        handle, timer["handle"] = timer["handle"], None
        if handle is not None and sched is not None:
            try:
                sched.cancel(handle)
            except Exception:
                _log.exception("Wishlist timer")

    wiring.after_ready.append(start)
    wiring.shutdown_hooks.append(close)
