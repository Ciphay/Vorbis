"""Start Linux programs directly (Linux games taken over from Lutris, E134; archive games with a Linux start file).

This also holds the small check helpers shared by all launchers: missing file or
missing disk, splitting arguments. The leftovers of a Steam parent process (STEAM_LEFTOVERS)
live in spec.py, together with the AppManager (E99). Everything only computes and checks; nothing
is started.

Blocking: build() with check=True and preflight() query the disk (stat). On a
sleeping USB disk that can take longer than 50 ms, so call it in a thread.
"""
from __future__ import annotations

import os
import re
import shlex

from .spec import STEAM_LEFTOVERS, LaunchError, LaunchSpec, pad_mode

TEXT_NEEDS_STEAM = "This game needs the Steam client running. Start it through Steam."
TEXT_DISK = "The games location isn't mounted."
TEXT_EMUDECK_LAUNCHER = ("EmuDeck's own launch scripts aren't used here. Start the game from its tile in the "
                         "emulator games.")
TEXT_STEAM_DETOUR = ("This entry would launch the emulator through Steam. Start the game from its tile in the "
                     "emulator games.")

# The user's own emulator launchers: without --raw they take the detour via a
# Steam shortcut (steam-shortcut-run) in Game Mode and would start Steam in the middle of our session.
_STEAM_DETOUR_WRAPPERS = ("eden-launch", "cemu-launch")
_ENV_NAME = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")


def expand(path: str, home: str) -> str:
    """Resolve "~/x" against the plugged-in home (not against $HOME of the process)."""
    path = str(path or "")
    if path == "~":
        return home
    if path.startswith("~/"):
        return os.path.join(home, path[2:])
    return path


def split_args(value) -> list:
    """Arguments from Lutris/options: string (shell notation) or a ready-made list."""
    if value is None or value == "":
        return []
    if isinstance(value, (list, tuple)):
        return [str(v) for v in value]
    try:
        return shlex.split(str(value))
    except ValueError as err:
        raise LaunchError("The launch arguments are malformed.",
                          "%s: %r" % (err, value), reason="bad-args") from None


def clean_env(mapping) -> dict:
    """Only valid variable names, all values as text."""
    out = {}
    for key, val in (mapping or {}).items():
        key = str(key)
        if _ENV_NAME.match(key) and val is not None:
            out[key] = str(val)
    return out


def mount_root(path: str, media_roots) -> str | None:
    """Mount point of a removable drive under which path lies, otherwise None.

    media_roots: pairs (root, depth), e.g. ("/run/media", 2) for /run/media/<user>/<name>.
    """
    path = os.path.abspath(path)
    for root, depth in media_roots:
        root = os.path.abspath(root)
        if not path.startswith(root + os.sep):
            continue
        parts = path[len(root) + 1:].split(os.sep)
        if len(parts) > depth:
            return os.path.join(root, *parts[:depth])
    return None


def missing(path: str, ctx, what: str = "The executable") -> LaunchError:
    """Matching error for a missing file: disk gone or only the file."""
    mount = mount_root(path, ctx.media_roots)
    if mount and not os.path.ismount(mount):
        return LaunchError(TEXT_DISK, "not mounted: %s (looked for: %s)" % (mount, path),
                           reason="disk-missing")
    return LaunchError("%s is missing: %s" % (what, path), reason="missing-file")


def require_file(path: str, ctx, what: str = "The executable", executable: bool = False) -> None:
    """LaunchError if the file is missing (or not executable). Blocking (disk)."""
    if not path or not os.path.isfile(path):
        raise missing(path, ctx, what)
    if executable and not os.access(path, os.X_OK):
        raise LaunchError("%s isn't executable: %s" % (what, path), reason="not-executable")


def require_exe(entry, path: str, ctx, executable: bool = False) -> None:
    """Like require_file for a game's start file. For an archive game whose folder
    is there but whose start file is missing, the cause is "needs-exe": then choosing
    the start file helps (the UI opens it), not looking at the disk."""
    try:
        require_file(path, ctx, executable=executable)
    except LaunchError as err:
        folder = expand(entry.detail.get("install_dir") or "", ctx.home) if entry.source == "local" else ""
        if err.reason == "missing-file" and folder and os.path.isdir(folder):
            err.reason = "needs-exe"
        raise


def inside(path: str, folder: str) -> bool:
    """Is path (resolved) inside folder? /home is a link to /var/home, hence realpath."""
    real, base = os.path.realpath(path), os.path.realpath(folder)
    return real == base or real.startswith(base + os.sep)


def is_emudeck_launcher(path: str) -> bool:
    """E13: scripts under Emulation/tools/launchers pull updates via git at every start."""
    parts = os.path.normpath(path).split(os.sep)
    for i in range(len(parts) - 3):
        if parts[i:i + 3] == ["Emulation", "tools", "launchers"]:
            return True
    return False


def local_exe(entry, ctx) -> tuple:
    """(exe, args, folder) of an archive game; the start file must not leave the game folder."""
    d = entry.detail
    folder = expand(d.get("install_dir") or "", ctx.home)
    rel = str(entry.option("exe") or d.get("exe") or "")
    if not folder or not rel:
        # The installer could not decide (marker needs-exe): the user picks
        raise LaunchError("No executable is set for this game.",
                          "install_dir=%r exe=%r" % (folder, rel), reason="needs-exe")
    exe = rel if os.path.isabs(rel) else os.path.join(folder, rel)
    exe = os.path.normpath(exe)
    if not inside(exe, folder):
        raise LaunchError("The executable is outside the game folder: %s" % exe,
                          reason="needs-exe")
    return exe, split_args(d.get("args")), folder


def _paths(entry, ctx) -> tuple:
    d = entry.detail
    if entry.source == "local":
        exe, args, folder = local_exe(entry, ctx)
        return exe, args, os.path.dirname(exe) or folder
    exe = expand(d.get("exe") or "", ctx.home)
    if not exe:
        raise LaunchError("No executable is set for this entry.", reason="no-exe")
    cwd = expand(d.get("working_dir") or "", ctx.home) or os.path.dirname(exe)
    return exe, split_args(d.get("args")), cwd


def _plan(entry, ctx) -> tuple:
    if "needs-steam" in (entry.tags or []):
        raise LaunchError(TEXT_NEEDS_STEAM, reason="needs-steam")
    exe, args, cwd = _paths(entry, ctx)
    if is_emudeck_launcher(exe):
        raise LaunchError(TEXT_EMUDECK_LAUNCHER, exe, reason="wrong-launcher")
    if os.path.basename(exe) in _STEAM_DETOUR_WRAPPERS and args[:1] != ["--raw"]:
        raise LaunchError(TEXT_STEAM_DETOUR, "%s %s" % (exe, " ".join(args)), reason="wrong-launcher")
    args = args + split_args(entry.option("args"))
    return exe, args, cwd


def preflight(entry, ctx) -> list:
    """Hard errors as LaunchError, hints as a list of German sentences. Blocking (disk)."""
    exe, _args, cwd = _plan(entry, ctx)
    require_exe(entry, exe, ctx, executable=True)
    warnings = []
    if cwd and not os.path.isdir(cwd):
        warnings.append("The working folder is missing (%s); starting in the executable's folder." % cwd)
    return warnings


def build(entry, ctx, *, check: bool = True) -> LaunchSpec:
    """Entry (source "native" or "local" with platform "linux") -> LaunchSpec.

    check=True additionally checks the disk (blocking) and raises LaunchError.
    """
    exe, args, cwd = _plan(entry, ctx)
    if check:
        preflight(entry, ctx)
    if cwd and not os.path.isdir(cwd) and os.path.isdir(os.path.dirname(exe)):
        cwd = os.path.dirname(exe)
    # Linux games taken over from Lutris (E134) bring their environment along (defaults, runner, game: e.g.
    # LD_PRELOAD or LD_LIBRARY_PATH to bundled libraries), on top of that the env option (E99)
    env = clean_env(entry.detail.get("env")) if entry.source == "native" else {}
    env.update(clean_env(entry.option("env")))
    return LaunchSpec(
        entry_id=entry.id,
        argv=[exe, *args],
        env=env,
        unset=list(STEAM_LEFTOVERS),
        cwd=cwd or None,
        kind="game",
        freeze=bool(entry.option("freeze")),
        mouse=pad_mode(entry),
        polite_stop=None,
        title=entry.title,
    )
