"""Launcher: a library entry becomes a launch job (LaunchSpec). Nothing is started here;
that is done by the AppManager or, for Steam, by the hand-over to the supervisor.

Dispatch is by entry.source through a registry:
    register_launcher("proton", fn)        fn(entry, app) -> LaunchSpec, LaunchError on failure
build_spec() runs in a worker thread: a launcher may block (disk, /proc), but must
touch neither GTK nor X. It copies nothing: if a prefix adoption is pending, it raises
AdoptionRequired, and the shell asks and copies (E24). LaunchError.reason tells the
UI the cause (event app.error, field code).

Steam games ("steam:<appid>") are started by couch-aurelia-game as an ordinary app: the Aurelia replaces the Steam client,
Home stays on (E57). There is no Steam client any more, neither as a hand-over nor in the background.
"""
from __future__ import annotations

import os
from typing import Any, Callable

from ..library.model import Entry
from .spec import APP_KINDS, LaunchError, LaunchSpec

Launcher = Callable[[Entry, Any], LaunchSpec]

_LAUNCHERS: dict[str, Launcher] = {}

NO_LAUNCHER = "There's no launcher for this type of game yet."


def register_launcher(source: str, fn: Launcher) -> None:
    _LAUNCHERS[source] = fn


def unregister_launcher(source: str) -> None:
    _LAUNCHERS.pop(source, None)


def has_launcher(source: str) -> bool:
    return source in _LAUNCHERS


def build_spec(entry: Entry, app: Any = None) -> LaunchSpec:
    """Builds the launch job for entry. Raises LaunchError with a German sentence."""
    fn = None
    if "fixture" in _LAUNCHERS and isinstance(entry.detail.get("launch"), dict):
        fn = _LAUNCHERS["fixture"]          # test entries bring their own launch command
    if fn is None:
        fn = _LAUNCHERS.get(entry.source)
    if fn is None:
        raise LaunchError(NO_LAUNCHER, "source=%s id=%s" % (entry.source, entry.id),
                          reason="no-launcher")
    spec = fn(entry, app)
    if not isinstance(spec, LaunchSpec):
        raise LaunchError(NO_LAUNCHER, "Launcher for %s returned %r" % (entry.source, type(spec)),
                          reason="no-launcher")
    if spec.kind not in APP_KINDS:
        raise LaunchError("The starter returned an unknown app type.", str(spec.kind),
                          reason="no-launcher")
    spec.entry_id = entry.id
    if not spec.title:
        spec.title = entry.title
    if not spec.argv:
        raise LaunchError("No launch command is set for this entry.", entry.id,
                          reason="no-launcher")
    if entry.option("freeze") is False:
        spec.freeze = False                 # per-game setting: never pause
    return spec


# ---------------------------------------------------------------- Steam
SHORTCUT_PREFIX = "steam:shortcut:"
SHORTCUT_FLAG = 0x02000000          # lower half of a shortcut's game ID (E25)


def is_shortcut(entry: Entry) -> bool:
    return str(entry.id).startswith(SHORTCUT_PREFIX)


def _digits(value: Any) -> str:
    """A number as a digit string, else "". Negative values (that is how the appid of a
    shortcut appears in shortcuts.vdf) are read as their lower 32 bits."""
    if isinstance(value, bool):
        return ""
    text = str(value if value is not None else "").strip()
    if text.isdigit():
        return text
    if text.startswith("-") and text[1:].isdigit():
        return str(int(text) & 0xFFFFFFFF)
    return ""


def steam_app_id(entry: Entry) -> str:
    """App number from detail.appid (shortcuts: detail.shortcut_appid) or from the ID
    ("steam:<n>", "steam:shortcut:<n>")."""
    appid = _digits(entry.detail.get("appid")) or _digits(entry.detail.get("shortcut_appid"))
    if not appid and str(entry.id).startswith("steam:"):
        appid = _digits(str(entry.id).rsplit(":", 1)[1])
    if not appid:
        raise LaunchError("This Steam game is missing its app ID.", entry.id, reason="no-appid")
    return appid


def steam_game_id(entry: Entry) -> str:
    """The number for steam://rungameid/…: for games the app number, for shortcuts
    detail.gameid or (appid << 32) | 0x02000000 (E25; the appid is in shortcuts.vdf
    signed, what is meant is its lower 32 bits)."""
    if not is_shortcut(entry):
        return steam_app_id(entry)
    gameid = _digits(entry.detail.get("gameid"))
    if gameid:
        return gameid
    return str(((int(steam_app_id(entry)) & 0xFFFFFFFF) << 32) | SHORTCUT_FLAG)


STEAM_START_TIMEOUT = 330.0         # cold start of the Aurelia daemon including login


def _hdr_snapshot(app: Any) -> bool:
    """Is the session currently outputting HDR? From the snapshot that the main loop maintains
    (app.wiring.launch = LaunchContext, wiring_launch.refresh_snapshot). Never app.gs: build_spec
    runs in the worker thread, and python-xlib has no locks without Xlib.threaded (E99)."""
    ctx = getattr(getattr(app, "wiring", None), "launch", None)
    hdr_active = getattr(ctx, "hdr_active", None)
    try:
        return bool(hdr_active() if callable(hdr_active) else hdr_active)
    except Exception:
        return False


def steam_game_env(entry: Entry, app: Any = None) -> dict:
    """Switches from Settings › Games and the per-game settings (fsr4, hdr; E99) for a game
    that the Aurelia starts. couch-aurelia-game hands them to the Aurelia, which passes them on to the game
    (Proton evaluates DXVK_HDR and PROTON_FSR4_UPGRADE). Same rules as for
    own launches (proton.py)."""
    from .proton import FSR4_VERSION, global_switch

    class _Ctx:
        config = getattr(app, "config", None)

    env = {}
    if entry.option("fsr4") == "off" or not global_switch(_Ctx, "games.fsr4"):
        env["FSR4_UPGRADE"] = "0"
    else:
        env["PROTON_FSR4_UPGRADE"] = FSR4_VERSION
    hdr = entry.option("hdr") != "off" and global_switch(_Ctx, "games.hdr") and _hdr_snapshot(app)
    env["DXVK_HDR"] = "1" if hdr else "0"
    # OptiScaler (2026-10-24): "0" switches off an inherited value (Proton: check_environment)
    env["PROTON_USE_OPTISCALER"] = "1" if entry.option("optiscaler") == "on" else "0"
    # DXVK per game (2026-10-28): "0" switches off an inherited value, Steam's launch options apply afterwards
    env["PROTON_USE_WINED3D"] = "1" if entry.option("dxvk") == "off" else "0"
    return env


AURELIA_KILL_GRACE = 75.0          # polite stop (up to 20 s) + cloud sync after the game (up to 30 s), with some room

_AURELIA_APP: Any = None
_AURELIA_DISPLAY = ""


def bind_aurelia_env(app: Any) -> None:
    """Main loop, after gamescope: stores the app and the DISPLAY of the games (the second X server of gamescope)."""
    global _AURELIA_APP, _AURELIA_DISPLAY
    _AURELIA_APP = app
    try:
        _AURELIA_DISPLAY = str(app.gs.game_display() or "")
    except Exception:       # noqa: BLE001 (without gamescope: the environment stays as it is)
        _AURELIA_DISPLAY = ""


JOIN_ARGS: dict = {}        # appid -> "+connect…" command line to join a friend's match (used once)


def aurelia_env() -> dict:
    """Environment of the `aurelia` processes that the core runs (list, account, install). The first of them starts the
    Aurelia daemon, and it is the daemon that starts the games, with its own environment: here it already comes as that of the games (their DISPLAY and
    the global FSR4/HDR options). Before, it inherited Home's DISPLAY and the game opened outside gamescope."""
    env = dict(os.environ)
    # The console session has no unlocked OS keyring (no kwallet/gnome-keyring after an automatic login): the Aurelia
    # session is stored as owner-only plaintext (`aurelia session-plain`), and the keyring is never asked for
    env.setdefault("AURELIA_DISABLE_KEYRING", "1")
    if _AURELIA_DISPLAY:
        env["DISPLAY"] = _AURELIA_DISPLAY
        try:
            env.update(steam_game_env(Entry(id="steam:0", title="", kind="game", source="steam", detail={"appid": 0}),
                                      _AURELIA_APP))
        except Exception:   # noqa: BLE001
            pass
    return env


def aurelia_binary(app: Any = None) -> str:
    """Path of aurelia, or "". Order: COUCH_AURELIA_CMD, games.aurelia_path, PATH, ~/.local/bin,
        ~/.cargo/bin. In test mode only COUCH_AURELIA_CMD counts (never the real aurelia)."""
    import shutil
    given = os.environ.get("COUCH_AURELIA_CMD", "").strip()
    if given:
        return given
    if os.environ.get("COUCH_TEST_ROOT") or os.environ.get("COUCH_TEST") == "1":
        return ""
    cfg = getattr(getattr(app, "config", None), "get", None)
    path = str(cfg("games.aurelia_path", "") or "").strip() if callable(cfg) else ""
    if path and os.access(path, os.X_OK):
        return path
    found = shutil.which("aurelia")
    if found:
        return found
    home = os.path.expanduser("~")
    for rel in (".local/bin/aurelia", ".cargo/bin/aurelia"):
        cand = os.path.join(home, rel)
        if os.access(cand, os.X_OK):
            return cand
    return ""


def steam_launcher(entry: Entry, app: Any = None) -> LaunchSpec:
    """Steam games (E57): couch-aurelia-game starts the game through the Aurelia (shim instead of Steam client). Home
    stays on and shows the loading screen until Gamescope reports a window of the app. Gamescope takes the outermost
    reaper of the parent chain, i.e. ours: the game window carries our number, not the Steam app number.
    The game is stopped while the console is in front and it has a window."""
    from .. import paths
    if is_shortcut(entry):
        raise LaunchError("Steam shortcuts are no longer supported. Add the program through the file explorer.",
                          entry.id, reason="no-launcher")
    exe = aurelia_binary(app)
    if not exe:
        raise LaunchError("Aurelia isn't installed, and Steam games need it. See Settings > Modules.", entry.id, reason="no-launcher")
    appid = int(steam_app_id(entry)) & 0xFFFFFFFF
    if appid <= 0:
        raise LaunchError("This Steam game is missing its app ID.", entry.id, reason="no-appid")
    bin_dir = os.path.join(os.path.dirname(os.path.dirname(os.path.dirname(os.path.realpath(__file__)))), "bin")
    env = steam_game_env(entry, app)
    helper = os.path.join(bin_dir, "couch-aurelia-game")
    env["COUCH_AURELIA_LOG"] = paths.app_log("aurelia-play")
    env["COUCH_AURELIA_CMD"] = exe                           # the helper does not depend on the session's PATH
    env["COUCH_AURELIA_OVERLAY"] = paths.aurelia_overlay_socket()    # overlay requests from the game (wiring_overlay.py)
    join = JOIN_ARGS.pop(int(appid), "")
    if join:                                                 # join a friend's match (wiring_friends)
        env["AURELIA_PLUS_GAME_ARGS"] = join
    proton = str(entry.option("proton") or "").strip()
    if proton:                                               # Proton chosen for this game (game settings)
        import shlex
        env["COUCH_AURELIA_ARGS"] = "--proton " + shlex.quote(proton)
    return LaunchSpec(
        entry_id=entry.id, argv=[helper, steam_game_id(entry), str(appid), entry.title],
        env=env, kind="game", freeze=True, title=entry.title, freeze_needs_window=True,
        start_timeout=STEAM_START_TIMEOUT, kill_grace=AURELIA_KILL_GRACE)


register_launcher("steam", steam_launcher)

__all__ = ["LaunchError", "LaunchSpec", "build_spec", "register_launcher", "unregister_launcher",
           "has_launcher", "steam_launcher", "steam_game_id", "steam_app_id",
           "is_shortcut", "aurelia_binary", "NO_LAUNCHER"]
