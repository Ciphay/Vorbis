"""Self-update from GitHub (E116): wiring, attached via wiring.PARTS (as the last part).

  wiring.self_update      selfupdate.SelfUpdate; the settings fetch it late via deps.extra["late"]
                          (settings/system.py, page system.launcher under Updates)
  Check                   FIRST_S after the ready signal, then hourly check whether 24 h are up (by the
                          wall clock, selfupdate.check): the timer runs on the monotonic clock, which stands still during
                          sleep. Never while a game is starting (shell.running_view: launching), and only with
                          update.check on. In test mode without an injected network function (wiring.selfupdate_open)
                          not at all.
  Notification            once per version ("Vorbis OS X.Y.Z is here"); remembered in <state>/selfupdate.json
  Dot on the gear         wiring_settings.push_update_badge counts a new version too
  busy_checks             while downloading or installing, power off and restart ask first
  Download and install    in their own thread (up to 15 minutes): the shared pool stays free
  What's new (E133)       after the ready signal: first start of a higher version -> notification "Vorbis OS X is
                          installed" and sys.state.whatsnew {version, since} (Home offers the changelog once);
                          RPC update.notes {which?, since?} -> changelog.payload in the UI language,
                          update.seen {version} -> whatsnew cleared (docs/RPC.md)
"""
from __future__ import annotations

import threading
from typing import Any, Callable

from . import i18n, log, paths, selfupdate

_log = log.get("wiring.selfupdate")

FIRST_S = 300.0          # first check five minutes after start: by then the network is there and the start is over
TICK_S = 3600.0          # then check hourly whether a day is up
LAUNCH_WAIT_S = 600.0    # a game is starting: try again this much later
PAGES = ("system.launcher", "system.apps", "system.software", "updates")    # E133: the "Updates" overview


def _thread(fn: Callable, *args: Any) -> threading.Thread:
    t = threading.Thread(target=fn, args=args, name="couch-selfupdate", daemon=True)
    t.start()
    return t


def _badge(wiring: Any) -> None:
    """Worker thread: refresh the dot on the gear (counts apps, Proton, games and now also Vorbis OS)."""
    try:
        from . import wiring_settings
        wiring_settings.push_update_badge(wiring)
    except Exception:
        _log.exception("Update marker")


def launching(app: Any) -> bool:
    """Is a game or an app starting? Then the check waits (main loop)."""
    view = getattr(getattr(app, "shell", None), "running_view", None)
    try:
        return any(r.get("launching") for r in (view() if callable(view) else []) if isinstance(r, dict))
    except Exception:
        _log.exception("running_view")
        return True                 # when in doubt, later


def extend(wiring: Any) -> None:
    app = wiring.app
    injected = getattr(wiring, "selfupdate_open", None)       # tests and test runs: network dummy

    def show() -> None:
        tree = getattr(wiring, "tree", None)
        if tree is not None:
            for page in PAGES:
                tree.changed(page)

    svc = selfupdate.SelfUpdate(
        open_url=injected, notify=lambda title, body: app.notify.push(title, body, icon="update"),
        background=getattr(wiring, "selfupdate_thread", None) or _thread,
        changed=lambda: wiring.main.post(show), **(getattr(wiring, "selfupdate_options", None) or {}))
    wiring.self_update = svc
    wiring.busy_checks.append(svc.busy_text)

    def publish_whatsnew() -> None:
        try:
            value = svc.whats_new()
        except Exception:
            _log.exception("What's new: state")
            value = None
        state = getattr(app, "state", None)
        if state is not None:
            wiring.main.post(lambda: state.update(whatsnew=value))

    def after_start() -> None:                  # worker thread; nobody reads its result
        try:
            svc.cleanup_leftovers()
        except Exception:                       # otherwise "first start" and "What's new" would silently fail
            _log.exception("Self-update: clean up leftovers")
        try:
            version = svc.first_start()
        except Exception:
            _log.exception("What's new: first start")
            version = ""
        if version:
            # Only into the list: Home asks anyway with "Later | What's new" (update-notes.js), otherwise the same
            # sentence would appear twice
            app.notify.push("Vorbis OS %s is installed" % version,
                            "See what's new under Settings › Updates › What's new.", icon="update", silent=True)
        publish_whatsnew()

    wiring.after_ready.append(lambda: wiring._bg(after_start))

    def notes(params: dict) -> dict:
        which = "new" if params.get("which") == "new" else "all"
        return svc.notes(lang=i18n.language(wiring.config), which=which, since=str(params.get("since") or ""))

    def seen(params: dict) -> dict:
        svc.seen_notes(str(params.get("version") or ""))
        publish_whatsnew()
        return {}

    rpc = getattr(app, "rpc", None)
    if rpc is not None:
        rpc.register("update.notes", lambda params: wiring._bg(notes, dict(params or {})))
        rpc.register("update.seen", lambda params: wiring._bg(seen, dict(params or {})))

    sched = getattr(getattr(app, "shell", None), "sched", None)
    timer: dict = {"handle": None, "closed": False}

    def arm(seconds: float) -> None:
        if timer["closed"] or sched is None:
            return
        timer["handle"] = sched.later(seconds * 1000, tick)

    def run_check() -> None:
        svc.check()
        _badge(wiring)

    def tick() -> None:                         # Hauptschleife
        timer["handle"] = None
        if timer["closed"]:
            return
        if not wiring.config.get("update.check", True):
            arm(TICK_S)                         # switched off: check whether it is on again
            return
        if launching(app):
            arm(LAUNCH_WAIT_S)
            return
        wiring._bg(run_check)
        arm(TICK_S)

    def start() -> None:
        if paths.test_mode() and injected is None:
            return                              # test mode: no network, no check
        wiring._bg(_badge, wiring)              # show what the last check found right away
        arm(FIRST_S)

    def close() -> None:
        timer["closed"] = True
        handle, timer["handle"] = timer["handle"], None
        if handle is not None and sched is not None:
            try:
                sched.cancel(handle)
            except Exception:
                _log.exception("Check timer")

    wiring.after_ready.append(start)
    wiring.shutdown_hooks.append(close)
