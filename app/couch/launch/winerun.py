"""Start Windows games with wine-run instead of Proton (request 2026-10-28: "Then please make it possible to start games
with wine-run in Vorbis OS too").

wine-run is the user's own script (~/.local/bin/wine-run; on the desktop the same as double-clicking an exe
or "Run with Wine"): a Wine Staging build with DXVK and VKD3D in one shared prefix, default
~/Games/prefixes/windows. It is not part of Vorbis OS; the page offers the option runner = "wine-run" only
if the script exists (script()). Without the script a game set this way does not start (LaunchError with a sentence),
instead of silently switching to Proton.

It is launched as on the desktop: start file as first argument, working directory the start file's folder, without
WINEPREFIX (the script uses its own prefix). Never in the game's prefix under Proton: it consists of
links into the Proton folder, a different Wine would write through them (E101, 2026-10-28). Proton switches
(Proton version, FSR 4, HDR, OptiScaler, DXVK) and taking over a prefix do not apply here; start options
(option args), option env, pausing and the pad modes keyboard/mouse and pointer do.

Only computing and stat; blocking like native.py (disk), call in the worker thread.
"""
from __future__ import annotations

import os
import shutil

from .. import paths
from .native import clean_env, require_exe, require_file
from .spec import STEAM_LEFTOVERS, LaunchError, LaunchSpec, pad_mode

RUNNER = "wine-run"
SCRIPT = os.path.join(".local", "bin", "wine-run")      # under the home
TEXT_MISSING = ("This game is set to “Launch with: wine-run”, but ~/.local/bin/wine-run is missing. Switch it to "
                "Proton in the game settings.")
# Would divert the script from its prefix and its Wine (inherited from Steam, Lutris or a session)
UNSET = ("WINEPREFIX", "WINEARCH", "WINELOADER", "WINESERVER", "WINEDLLPATH", "PROTONPATH", "STEAM_COMPAT_DATA_PATH")


def script(home: str) -> str | None:
    """Path to wine-run or None: <home>/.local/bin/wine-run, otherwise from PATH (not in test mode; there only
    the script in the dummy home). Fast (stat)."""
    path = os.path.join(home, SCRIPT)
    if os.path.isfile(path) and os.access(path, os.X_OK):
        return path
    if paths.test_mode():
        return None
    return shutil.which("wine-run")


def wanted(entry) -> bool:
    """Is this game set to wine-run? Only own Windows games (source proton or local with platform
    windows), not Epic and not games via a vendor launcher: those need their prefix."""
    if entry.option("runner") != RUNNER:
        return False
    d = entry.detail
    if entry.source == "proton":
        return True
    return (entry.source == "local" and str(d.get("platform") or "") == "windows"
            and not d.get("epic") and not d.get("launcher") and not d.get("launcher_app"))


def _plan(entry, ctx) -> tuple:
    from .proton import game_paths           # the same start file including start options (option args) as under Proton
    return game_paths(entry, ctx)


def preflight(entry, ctx) -> list:
    """Hard errors as LaunchError (script missing, start file missing or disk gone). Blocking (disk)."""
    tool = script(ctx.home)
    if not tool:
        raise LaunchError(TEXT_MISSING, os.path.join(ctx.home, SCRIPT), reason="tool-missing")
    require_file(tool, ctx, "wine-run", executable=True)
    exe, _args, cwd = _plan(entry, ctx)
    require_exe(entry, exe, ctx)
    if cwd and not os.path.isdir(cwd):
        return ["The working folder is missing (%s); starting in the executable's folder." % cwd]
    return []


def build(entry, ctx, *, check: bool = True) -> LaunchSpec:
    """Entry -> LaunchSpec: [wine-run, start file, *arguments]. check=True checks beforehand (blocking)."""
    if check:
        preflight(entry, ctx)
    exe, args, cwd = _plan(entry, ctx)
    if not cwd or (check and not os.path.isdir(cwd)):
        cwd = os.path.dirname(exe)
    tool = script(ctx.home) or os.path.join(ctx.home, SCRIPT)
    return LaunchSpec(
        entry_id=entry.id,
        argv=[tool, exe, *args],
        env=clean_env(entry.option("env")),
        unset=list(STEAM_LEFTOVERS) + [n for n in UNSET if n not in STEAM_LEFTOVERS],
        cwd=cwd or None,
        kind="game",
        freeze=bool(entry.option("freeze")),
        mouse=pad_mode(entry),
        polite_stop=None,
        title=entry.title,
    )
