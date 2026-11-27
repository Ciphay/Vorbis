"""Emulator games (blueprint E13, E105).

Switch (Eden) and Wii U (Cemu) from the Steam ROM Manager: through the user's own launchers (~/.local/bin/eden-launch
and cemu-launch) with --raw (they set the controller mapping and start the Flatpak; E13 still applies there).
EmuDeck's start scripts under Emulation/tools/launchers are never used (two git pulls per start,
they overwrite themselves, may install emulators later; 06 section 4.4). If these launchers are missing,
the same Flatpak path is used as for the source "rom".

Source "rom" (E105, ROM folder without SRM): directly through the Flatpak of the catalog emulator,
    flatpak run --socket=x11 --nosocket=wayland --filesystem=<emu.root>:ro <flatpak> <args>
with the catalog arguments ({rom}, {core}). The emulator may only read the emulator folder, nothing is left
behind (no permanent grant). Never --file-forwarding: that goes through the documents portal (FUSE), the damage of
2026-10-12 came through such a mount. RetroArch: core from
~/.var/app/org.libretro.RetroArch/config/retroarch/cores/<core>_libretro.so (only read; it is loaded in
RetroArch itself). Start arguments are unconfirmed (to be checked per emulator on the TV).

Blocking: build() with check=True and preflight() query the disk (stat).
"""
from __future__ import annotations

import os

from . import flatpak
from .native import clean_env, expand, missing, split_args
from .spec import STEAM_LEFTOVERS, LaunchError, LaunchSpec

EMULATORS = {
    "eden": {"starter": ".local/bin/eden-launch", "flatpak": "dev.eden_emu.eden", "label": "Eden"},
    "cemu": {"starter": ".local/bin/cemu-launch", "flatpak": "info.cemu.Cemu", "label": "Cemu"},
}
_BY_SOURCE = {"switch": "eden", "wiiu": "cemu"}
RA_CORES = ".var/app/org.libretro.RetroArch/config/retroarch/cores"
FORBIDDEN_FLAGS = ("--file-forwarding",)
TEXT_NO_EMULATOR = "No emulator is set up for this system."


def _emulator(entry) -> tuple:
    name = str(entry.detail.get("emulator") or _BY_SOURCE.get(entry.source) or "").lower()
    if name not in EMULATORS:
        raise LaunchError(TEXT_NO_EMULATOR, "emulator=%r system=%r" % (name, entry.detail.get("system")),
                          reason="no-launcher")
    return name, EMULATORS[name]


def _rom(entry, ctx) -> str:
    rom = expand(entry.detail.get("rom") or "", ctx.home)
    if not rom:
        raise LaunchError("No game file is set for this game.", reason="no-exe")
    return rom


def _rpx_in(folder: str) -> str | None:
    """Wii U games are folders; Cemu wants the .rpx under code/."""
    code = os.path.join(folder, "code")
    try:
        found = sorted(n for n in os.listdir(code) if n.lower().endswith(".rpx"))
    except OSError:
        return None
    return os.path.join(code, found[0]) if len(found) == 1 else None


def _starter_ok(ctx, emu: dict) -> bool:
    starter = os.path.join(ctx.home, emu["starter"])
    return os.path.isfile(starter) and os.access(starter, os.X_OK)


# ---------------------------------------------------------------- Flatpak-Weg (E105)
def _catalog_emu(entry) -> dict:
    """Catalog emulator of an entry: detail.emulator, for switch/wiiu Eden or Cemu."""
    from ..setup import catalog
    name = str(entry.detail.get("emulator") or _BY_SOURCE.get(entry.source) or "").lower()
    emu = catalog.emulator(name)
    if emu is None or not emu["args"]:
        raise LaunchError(TEXT_NO_EMULATOR, "emulator=%r system=%r" % (name, entry.detail.get("system")),
                          reason="no-launcher")
    return emu


def _fs_root(entry, ctx, rom: str) -> str:
    """Folder the emulator may read: the emulator folder if the game file lies below it, otherwise
    the game's folder (Wii U: title folder) or the file's."""
    candidates = [expand(str(entry.detail.get("root") or ""), ctx.home)]
    if entry.source in _BY_SOURCE:
        from .. import setup
        from ..setup import folders
        candidates.append(folders.emu_root(setup.abspath_setting("emu.root"), ctx.home, None))
    real = os.path.realpath(rom)
    for root in candidates:
        if root and os.path.isabs(root):
            top = os.path.realpath(root)
            if real.startswith(top.rstrip(os.sep) + os.sep):
                return os.path.normpath(root)
    game_dir = expand(str(entry.detail.get("game_dir") or ""), ctx.home)
    if game_dir and os.path.isabs(game_dir):
        return os.path.normpath(game_dir)
    return os.path.dirname(os.path.normpath(rom))


def _core(entry, ctx, emu: dict) -> str:
    """RetroArch core for the system (first available one from the catalog). LaunchError if there is none."""
    from ..setup import catalog
    system = str(entry.detail.get("system") or "")
    names = emu["cores"].get(system) or ()
    folder = os.path.join(ctx.home, RA_CORES)
    for name in names:
        path = os.path.join(folder, "%s_libretro.so" % name)
        if os.path.isfile(path):
            return path
    raise LaunchError("RetroArch doesn't have a core for %s yet. Open RetroArch under Settings › Games › Emulators"
                      " and download it via Online Updater › Core Downloader." % catalog.system_title(system),
                      "Cores %s missing in %s" % ("/".join(names) or "?", folder), reason="no-core")


def _flatpak_plan(entry, ctx, check: bool) -> tuple:
    emu = _catalog_emu(entry)
    rom = _rom(entry, ctx)
    if emu["id"] == "cemu" and os.path.isdir(rom):
        rom = _rpx_in(rom) or rom
    core = ""
    if "{core}" in emu["args"]:
        try:
            core = _core(entry, ctx, emu)
        except LaunchError:
            if check:
                raise
            core = os.path.join(ctx.home, RA_CORES, "%s_libretro.so" % ((emu["cores"].get(
                str(entry.detail.get("system") or "")) or ("?",))[0]))
    args = [a.replace("{rom}", rom).replace("{core}", core) for a in emu["args"]]
    args += split_args(entry.option("args"))
    fs = "--filesystem=%s:ro" % _fs_root(entry, ctx, rom)
    argv = flatpak.run_argv(emu["flatpak"], *args, flatpak_args=(fs,))
    if any(a in FORBIDDEN_FLAGS or str(a).startswith(FORBIDDEN_FLAGS) for a in argv):
        raise LaunchError("This launch isn't allowed.", "--file-forwarding", reason="no-launcher")
    return emu, rom, argv


def _flatpak_preflight(entry, ctx) -> list:
    emu, rom, _argv = _flatpak_plan(entry, ctx, check=True)
    if not flatpak.is_installed(emu["flatpak"], ctx):
        raise LaunchError("%s isn't installed." % emu["title"], "Flatpak %s is missing" % emu["flatpak"],
                          reason="not-installed")
    if not os.path.exists(rom):
        raise missing(rom, ctx, "The game file")
    return []


def _uses_flatpak(entry, ctx) -> bool:
    """Source rom always; switch/wiiu only without the user's own launchers, and only if the Flatpak is present."""
    if entry.source == "rom":
        return True
    name, emu = _emulator(entry)
    return not _starter_ok(ctx, emu) and flatpak.is_installed(emu["flatpak"], ctx)


# ---------------------------------------------------------------- Eigene Starter (E13)
def _plan(entry, ctx) -> tuple:
    name, emu = _emulator(entry)
    starter = os.path.join(ctx.home, emu["starter"])
    rom = _rom(entry, ctx)
    if name == "cemu" and os.path.isdir(rom):
        rom = _rpx_in(rom) or rom
    argv = [starter, "--raw", "-f", "-g", rom, *split_args(entry.option("args"))]
    return name, emu, starter, rom, argv


def preflight(entry, ctx) -> list:
    """Hard errors as LaunchError: launcher missing (and no Flatpak), emulator not installed, core
    missing, game file missing or disk not mounted. Returns: hints. Blocking (disk)."""
    if _uses_flatpak(entry, ctx):
        return _flatpak_preflight(entry, ctx)
    _name, emu, starter, rom, _argv = _plan(entry, ctx)
    if not os.path.isfile(starter) or not os.access(starter, os.X_OK):
        raise LaunchError("The emulator launcher is missing: %s" % starter, reason="not-installed")
    if not flatpak.is_installed(emu["flatpak"], ctx):
        raise LaunchError("%s isn't installed." % emu["label"], "Flatpak %s is missing" % emu["flatpak"],
                          reason="not-installed")
    if not os.path.isfile(rom):
        raise missing(rom, ctx, "The game file")
    return []


def build(entry, ctx, *, check: bool = True) -> LaunchSpec:
    """Entry (source "switch", "wiiu" or "rom") -> LaunchSpec.

    switch/wiiu with launcher: argv [~/.local/bin/eden-launch, "--raw", "-f", "-g", <rom>] or cemu-launch … <rpx>.
    Sonst: flatpak run … --filesystem=<emu.root>:ro <flatpak> <Katalog-Argumente>.
    """
    if _uses_flatpak(entry, ctx):
        _emu, _rom_path, argv = _flatpak_plan(entry, ctx, check)
    else:
        _name, _emu, _starter, _rom_path, argv = _plan(entry, ctx)
    if check:
        preflight(entry, ctx)
    return LaunchSpec(
        entry_id=entry.id,
        argv=argv,
        env=clean_env(entry.option("env")),
        # With SteamGameId/SteamAppId in the environment, the launchers switch to Steam's virtual
        # pad, which does not exist in our session
        unset=list(STEAM_LEFTOVERS),
        cwd=ctx.home,
        kind="emulator",
        freeze=bool(entry.option("freeze")),
        mouse=False,
        polite_stop=flatpak.stop_argv(entry.id, ctx),
        title=entry.title,
    )
