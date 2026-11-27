"""Wiring of the "start game" part (blueprint E21, E24, E25, E31, E42).

Attaches the launchers (couch/launch) to the core's registry and gives the shell what it needs for
the prefix adoption. The launchers themselves stay free of GTK and RPC; the flows (confirmation,
loading screen, error events) live in couch/shell.py.

    setup_launchers(wiring)   called by Wiring._launchers: register launchers, set wiring.launch
    refresh_snapshot(wiring)  called by Wiring._refresh_snapshot
    extend(wiring)            hooks: busy_check, cleanup after the start, end of Home
    launch_entry(app, id)     for other parts ("Open EmuDeck" in the settings)

Launchers run in the worker thread (shell: app.background) and must not touch X. They therefore get
the HDR state and the size of the game screen as a snapshot that the main loop
keeps up to date.
"""
from __future__ import annotations

import time
from concurrent.futures import Future
from typing import Any, Callable

from . import launch as launch_mod
from . import log, paths
from .launch import builders, prefix
from .launch.spec import LaunchError, LaunchSpec
from .wiring import read3     # read-only system call in the launchers' form: (rc, stdout, stderr)

_log = log.get("wiring.launch")

ESTIMATE_BUDGET_S = 1.0         # the measuring of the copy may delay the confirmation this long
PROGRESS_STEP_S = 0.25          # the copy's progress goes into the main loop at most this often
CLEANUP_AGE_S = 3600.0          # the start removes older temporary folders of aborted copies

# Defaults of our own keys (E22); the settings part maintains the table in config.py
DEFAULTS = {
    "hints.mouse_mode_seen": False,     # mapping hint in mouse mode already shown
    "hints.cards_seen": {},             # pointer mode (E97): mapping hint shown, per game how often
    "hints.opti_seen": 0,               # OptiScaler menu (E118): mapping hint shown this often
}


# ---------------------------------------------------------------- Snapshot for the launchers
def refresh_snapshot(wiring: Any) -> None:
    """Capture the HDR output and size of Xwayland 1 (main loop). That is where the
    games and the browser go; only if there is no game server does the root of server 0 count."""
    gs = wiring.app.gs
    try:
        size = getattr(gs, "game_root_size", gs.root_size)()
        wiring._snapshot = {"hdr": bool(gs.hdr_output_active()),
                            "size": (int(size[0]), int(size[1]))}
    except Exception:
        _log.exception("Screen data for the launchers")


def _default_proton(app: Any) -> str:
    """Default Proton from the settings (wiring_settings.resolve_proton), late binding:
    if the part is missing or fails, launch/proton.py searches on its own."""
    try:
        from . import wiring_settings
        resolve = getattr(wiring_settings, "resolve_proton", None)
        return str(resolve(app) or "") if callable(resolve) else ""
    except ImportError:
        return ""
    except Exception:
        _log.exception("Default Proton from the settings")
        return ""


# ---------------------------------------------------------------- Register launchers
def make_context(wiring: Any) -> Any:
    app = wiring.app
    sources = wiring.sources
    return builders.LaunchContext(
        config=wiring.config,
        hdr_active=lambda: wiring._snapshot["hdr"],
        screen_size=lambda: wiring._snapshot["size"],
        data_dir=paths.data_dir(), state_dir=paths.state_dir(), app_dir=paths.app_dir(),
        # In test mode the library's home points into the dummy tree: the launchers
        # (eden-launch, Proton builds) then search there too, never in the user's real home
        home=sources.home if sources is not None else paths.home(),
        run_read=read3,
        default_proton=lambda: _default_proton(app),
        # the same Flatpak folders as the library: otherwise in test mode the launcher would consider
        # installed what only exists on the real machine (and vice versa)
        flatpak_roots=tuple(getattr(sources, "flatpak_dirs", None) or ()))


def setup_launchers(wiring: Any) -> None:
    """Register launchers for proton, local, native, switch, wiiu and app; Steam games and
    Steam shortcuts stay with the core's launcher (handover, launch.steam_launcher)."""
    app = wiring.app
    refresh_snapshot(wiring)
    app.gs.watch(lambda what: wiring._refresh_snapshot())
    app.config.on_change("display.", lambda key, value: wiring._refresh_snapshot())

    ctx = make_context(wiring)
    wiring.launch = ctx

    # E24: never copy without asking. The launchers report a pending adoption
    # (AdoptionRequired); the shell asks, then copies via adopt() in the worker thread and rebuilds
    # the job afterwards.
    found: dict[str, Callable] = {}
    builders.register_all(lambda source, fn: found.__setitem__(source, fn), ctx, auto_adopt=False)
    for source, fn in found.items():
        launch_mod.register_launcher(source, _wrap(source, fn))

    app.shell.adopt_prefix = lambda entry, cancel: adopt(wiring, entry, cancel)


def _wrap(source: str, fn: Callable) -> Callable:
    def launcher(entry: Any, second: Any = None) -> LaunchSpec:
        try:
            return fn(entry, second)
        except prefix.AdoptionRequired as needed:
            # We are already in the worker thread: measure the size of the copy for the confirmation
            # right away, but only briefly (sleeping disk, huge prefix -> then without size)
            try:
                needed.info = prefix.copy_estimate(needed.src, needed.dst, ESTIMATE_BUDGET_S)
            except Exception:
                _log.exception("Size of the copy for %s", entry.id)
            raise
    return launcher


def adopt(wiring: Any, entry: Any, cancel: Any) -> Any:
    """Prefix adoption for the shell. BLOCKING (seconds to minutes), runs in the
    worker thread. Progress goes throttled into the main loop (shell.adopt_progress)."""
    shell = wiring.app.shell
    last = [0.0]

    def progress(done: int, total: int) -> None:
        now = time.monotonic()
        if done < total and now - last[0] < PROGRESS_STEP_S:
            return
        last[0] = now
        try:
            wiring.main.post(shell.adopt_progress, entry.id, done, total)
        except Exception:               # Home is ending: the copy aborts by itself shortly
            pass
    return builders.adopt(entry, wiring.launch, progress, cancel)


# ---------------------------------------------------------------- Hooks (E42)
def cleanup_prefixes(wiring: Any) -> list:
    """Remove temporary folders of aborted adoptions. BLOCKING, in the worker thread."""
    ctx = getattr(wiring, "launch", None)
    if ctx is None:
        return []
    try:
        removed = prefix.cleanup_unfinished(ctx.prefix_root_dir(), CLEANUP_AGE_S)
    except Exception:
        _log.exception("Cleaning up unfinished prefix copies")
        return []
    for path in removed:
        _log.info("unfinished prefix copy removed: %s", path)
    return removed


def extend(wiring: Any) -> None:
    app = wiring.app
    add = getattr(app.config, "add_defaults", None)
    if callable(add):
        add(dict(DEFAULTS))
    shell = getattr(app, "shell", None)
    if shell is None:
        return

    # If a prefix copy is running, shutting down, logging out or the handover would abort it
    wiring.busy_checks.append(shell.copy_sentence)

    # After the ready signal, not before: the start does not wait for any disk
    wiring.after_ready.append(lambda: wiring._bg(cleanup_prefixes, wiring))

    def stop_preparing() -> None:
        # No copy may keep running at the end of Home: otherwise its worker thread would hold up
        # the process exit until the supervisor kills it hard. After the abort the copy cleans
        # up its temporary folder itself.
        count = shell.cancel_preparing()
        if count:
            _log.info("Home is ending: %d start(s) in preparation aborted", count)
    wiring.shutdown_hooks.append(stop_preparing)


# ---------------------------------------------------------------- For other parts
def launch_entry(app: Any, entry_id: str) -> None:
    """Starts an entry via the shell, as if its tile had been pressed (for
    "Open EmuDeck" and the like). Callable from any thread; returns as soon as the start is accepted
    and does not wait for the window.

    Raises LaunchError (German sentence) if the start is rejected immediately: entry missing,
    not installed, disk gone, the console is being shut down, or another game is still running
    (none is ever closed here without asking). What only shows up during preparation reaches
    the UI as an app.error event, like for any tile."""
    shell = getattr(app, "shell", None)
    if shell is None:
        raise LaunchError("Can't start right now.", "no shell", reason="unavailable")

    def start() -> Any:
        return shell.launch(str(entry_id))

    wiring = getattr(app, "wiring", None)
    main = getattr(wiring, "main", None)
    result = main.call(start) if main is not None else start()
    if isinstance(result, Future):
        return
    if isinstance(result, dict) and result.get("needsConfirm"):
        other = (result.get("other") or {}).get("title") or "Another game"
        raise LaunchError("“%s” is still running. Close it first." % other, reason="other-running")
