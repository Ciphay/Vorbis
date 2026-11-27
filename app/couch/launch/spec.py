"""Launch job. Launchers build it from a library entry, the AppManager executes it."""
from __future__ import annotations

import fnmatch
from dataclasses import dataclass, field

APP_KINDS = ("game", "emulator", "media", "browser", "desktop", "tool")

# Leftovers of a Steam or Lutris parent process (03 section 5.3). They tip Proton into Steam mode,
# make launchers and games believe they run under Steam (eden-launch then takes Steam's virtual pad,
# SDL hides real pads) or drag in old Wine settings. One list for all launchers and
# the AppManager (E99). "*" = pattern (strip_env). The individual names next to "STEAM_COMPAT_*" are intentional:
# proton.build_env drops the pattern if it would hit a variable set on purpose.
STEAM_LEFTOVERS = (
    "SteamAppId", "SteamGameId", "SteamOverlayGameId", "SteamClientLaunch", "SteamEnv",
    "STEAM_COMPAT_*",
    "STEAM_COMPAT_APP_ID", "STEAM_COMPAT_CLIENT_INSTALL_PATH", "STEAM_COMPAT_CONFIG",
    "STEAM_COMPAT_DATA_PATH", "STEAM_COMPAT_FLAGS", "STEAM_COMPAT_INSTALL_PATH",
    "STEAM_COMPAT_LAUNCHER_SERVICE", "STEAM_COMPAT_LIBRARY_PATHS", "STEAM_COMPAT_MEDIA_PATH",
    "STEAM_COMPAT_MOUNTS", "STEAM_COMPAT_SHADER_PATH", "STEAM_COMPAT_TOOL_PATHS",
    "STEAM_COMPAT_TRANSCODED_MEDIA_PATH",
    "STEAM_FOSSILIZE_DUMP_PATH", "DXVK_STATE_CACHE_PATH",
    "SteamVirtualGamepadInfo*", "SteamVirtualGamepadInfo", "SteamVirtualGamepadInfo_Proton",
    "SDL_GAMECONTROLLER_ALLOW_STEAM_VIRTUAL_GAMEPAD", "SDL_GAMECONTROLLER_IGNORE_DEVICES",
    "ENABLE_VK_LAYER_VALVE_steam_overlay_1", "ENABLE_VK_LAYER_VALVE_steam_fossilize_1",
    "LD_PRELOAD", "WINEPREFIX", "WINEARCH", "WINEDLLOVERRIDES", "PROTON_ENABLE_HDR",
    "PROTON_VERB", "UMU_ID", "EXE",
    # Shell functions of the game mode session (gamescope-session-plus exports them): they do not belong in any game
    # and filled umu's log and the error window (2026-10-24)
    "BASH_FUNC_*",
)


def strip_env(base: dict, names) -> dict:
    """base without the variables in names (spec.unset); names with "*" are patterns (fnmatch, case
    sensitive). One rule for everyone who applies spec.unset (E99): before, only an unused helper
    function evaluated patterns, while the AppManager compared literally."""
    names = [str(n) for n in (names or ())]
    exact = {n for n in names if "*" not in n}
    patterns = [n for n in names if "*" in n]
    return {key: val for key, val in base.items()
            if key not in exact and not any(fnmatch.fnmatchcase(key, p) for p in patterns)}


class LaunchError(Exception):
    """Launch not possible. message is a German sentence for the UI.

    reason is a short identifier of the cause for the UI (event app.error, field
    code), e.g. "needs-exe": it then opens the selection of the executable. Empty = generic.
    Deliberately not "code": that is the field from which rpc.error_object takes the error's name
    for the response, and that stays "LaunchError"."""

    def __init__(self, message: str, detail: str = "", reason: str = ""):
        super().__init__(message)
        self.message = message
        self.detail = detail
        self.reason = reason


@dataclass
class LaunchSpec:
    entry_id: str
    argv: list
    env: dict = field(default_factory=dict)        # additions to the cleaned base environment
    unset: list = field(default_factory=list)      # variables to remove in addition
    cwd: str | None = None
    kind: str = "game"                             # one of APP_KINDS
    freeze: bool = True                            # may be frozen when our UI is in front
    mouse: bool | str = False                      # padmouse active while the app is in front; "keys" = keys only (KEYS_TV);
                                                   # "game" = keyboard and mouse for games without controller support (E64);
                                                   # "term" = "Claude Code" terminal (E72); "cards" = pointer (E97)
    polite_stop: list | None = None                # command for a polite stop, otherwise SIGTERM to the main child
    prelaunch: list = field(default_factory=list)  # list of commands (each an argv list), before the start
    title: str = ""                                # for the loading screen and error messages
    # No number of its own in the picture: every app, even a Steam game, carries the AppId of its reaper (E57,
    # correction 2026-10-18). Windows that Steam renames with STEAM_GAME are reset by gs/focus.py (E71).
    start_timeout: float | None = None             # seconds until the first frame, otherwise shell.launch_timeout
    # only freeze while it has a window: Steam games (Steam is otherwise just cleaning up) and since E99
    # also games via a launcher (do not freeze without a game window: startup and wind-down)
    freeze_needs_window: bool = False
    kill_grace: float | None = None                # seconds between the request and SIGKILL, otherwise COUCH_KILL_GRACE
    # Games via a publisher's launcher (E94): the console does not show windows of these programs (small, e.g.
    # "battle.net.exe"); the loading screen stays visible until the game appears
    hide_windows: tuple = ()
    # E109: key mapping in game mode {key: target} (option pad_keys, only mouse == "game"; {} = E64). Captured at
    # start (apply_pad_keys): takes effect from the next start and is carried along in running.json
    pad_keys: dict = field(default_factory=dict)
    # E139: started in the background (Shell.launch_background, Discord with the session): no loading screen, does not come
    # to the front by itself, no play time until it has been in front once. Carried along in running.json, otherwise changes nothing about the run
    background: bool = False


# Games played only with the mouse (E97): with "Controller > Automatic" the pad becomes a pointer
# (padmouse profile "cards"), otherwise nothing happens with the controller. Value = jump spots
# (padmouse.LAYOUTS), "" = pointer and mouse buttons only. Key: (launcher, launcher's code).
POINTER_GAMES = {
    ("battlenet", "WTCG"): "hearthstone",      # Hearthstone: mouse and touch only on PC
    ("battlenet", "S1"): "",                   # StarCraft: Remastered
    ("battlenet", "S2"): "",                   # StarCraft II
    ("battlenet", "W3"): "",                   # Warcraft III: Reforged
    ("battlenet", "Hero"): "",                 # Heroes of the Storm
    ("battlenet", "D3"): "",                   # Diablo III (controller only on consoles)
}


def _pointer_key(entry) -> tuple:
    d = entry.detail if entry.source == "local" else {}
    return (str(d.get("launcher") or ""), str(d.get("launcher_code") or ""))


def pad_mode(entry) -> bool | str:
    """spec.mouse of a game from the "Controller" game settings: "game" (As keyboard and
    mouse, E64), "cards" (As mouse, E97; also with Automatic for POINTER_GAMES), otherwise False."""
    pad = entry.option("pad")
    if pad == "kbm":
        return "game"
    if pad == "mouse" or (pad == "auto" and _pointer_key(entry) in POINTER_GAMES):
        return "cards"
    return False


def pad_layout(entry) -> str:
    """Jump spots of pointer mode for this game (padmouse.LAYOUTS) or ""."""
    return POINTER_GAMES.get(_pointer_key(entry), "") if pad_mode(entry) == "cards" else ""


def pad_spots(entry) -> dict:
    """Custom jump spots of pointer mode (option pad_spots, E99): {key: {x, y, w, h}}. They sit
    on top of those from pad_layout and apply to every game in pointer mode. Unusable values count as empty."""
    from ..library.model import pad_spots_value
    try:
        return pad_spots_value(entry.option("pad_spots") or {})
    except (ValueError, TypeError, AttributeError):
        return {}


def pad_keys(entry) -> dict:
    """Custom key mapping of game mode (option pad_keys, E109): {key: target}, validated as in
    library.model.pad_keys_value. Unusable values count as empty, i.e. the E64 mapping."""
    from ..library.model import pad_keys_value
    try:
        return pad_keys_value(entry.option("pad_keys") or {})
    except (ValueError, TypeError, AttributeError):
        return {}


def apply_pad_keys(spec: LaunchSpec, entry) -> LaunchSpec:
    """spec.pad_keys from the entry's option, only when the pad runs as keyboard and mouse
    (spec.mouse == "game", E64); otherwise {}. The shell calls this at start, after build_spec (E109)."""
    spec.pad_keys = pad_keys(entry) if getattr(spec, "mouse", False) == "game" else {}
    return spec
