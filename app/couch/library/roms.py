"""Source "rom" (E105): emulator games from the ROM folders <emu.root>/roms/<system>, without Steam ROM Manager.

Read-only, blocking (one directory read per system). Reads only if library.roms is on (for existing data
portable.migrate sets it to False once), and only the systems whose emulator has library in the catalog
(setup/catalog.py). One level deep, never recursive (so never through FUSE/NTFS), no
links: neither a linked system folder nor linked files. Switch and Wii U only if there is no
SRM configuration; otherwise the "emulators" source delivers them (no duplicates).

Result per file:
  Entry(id="rom:<system>:<10 hex characters of the sha1 of the realpath>", source="rom", kind="game",
        badge=short name of the system ("GAMECUBE", "PS2" …), installed=emulator Flatpak installed,
        detail={system, rom, emulator (catalog ID), flatpak, root (emulator folder), alternatives})
Title from the file name (bracketed additions such as "(Europe)" removed). An .m3u hides the files it names,
and .cue/.chd of the same name; multi-part ("(Disc 1)", "(Disc 2)") appears once.

Settings (library.roms, emu.root, library.games_disk) come via couch.setup.setting (bound by
wiring_setup); tests can set roms_enabled, emu_root and flatpak_installed on the context.
"""
from __future__ import annotations

import hashlib
import os
import re
import stat

from .model import Entry
from .sources import clean_text, sort_title

MAX_FILES = 5000                      # per system; the source reads no more (time budget)
_DISC = re.compile(r"\s*[\(\[]\s*(disc|disk|cd|dvd)\s*\d+\s*(of\s*\d+)?\s*[\)\]]", re.I)


def rom_id(system: str, path: str) -> str:
    real = os.path.realpath(path)
    return "rom:%s:%s" % (system, hashlib.sha1(real.encode("utf-8", "surrogateescape")).hexdigest()[:10])


def enabled(ctx) -> bool:
    """Does the source read right now (library.roms; overridable on the context)? Also for the index: a
    switched-off source does not count as seen (seen_sources, E108)."""
    from .. import setup
    value = getattr(ctx, "roms_enabled", None)
    return value if isinstance(value, bool) else bool(setup.flag("library.roms", True))


def _settings(ctx) -> tuple:
    """(on?, emu.root setting, library.games_disk setting)."""
    from .. import setup
    root = getattr(ctx, "emu_root", None)
    if not isinstance(root, str):
        root = setup.abspath_setting("emu.root")
    disk = setup.abspath_setting("library.games_disk")
    return enabled(ctx), root, disk


def has_srm(ctx) -> bool:
    return os.path.isfile(os.path.join(ctx.srm_dir, "userConfigurations.json"))


def emu_root(ctx) -> str:
    """The emulator folder of this context (setup/folders.emu_root); "" = none known."""
    from ..setup import folders
    _enabled, setting, disk = _settings(ctx)
    return folders.emu_root(setting, ctx.home, disk or ctx.games_disk, ctx.srm_dir)


def flatpak_installed(ctx, app_id: str) -> bool:
    fn = getattr(ctx, "flatpak_installed", None)
    if callable(fn):
        return bool(fn(app_id))
    return any(os.path.isdir(os.path.join(root, "app", app_id, "current", "active")) for root in ctx.flatpak_dirs)


def clean_title(name: str) -> str:
    from .emulators import clean_title as clean
    return clean(_DISC.sub("", name))


def _files(folder: str, exts: tuple) -> list:
    """Regular files directly in folder with a matching extension, sorted. Links do not count."""
    out = []
    try:
        with os.scandir(folder) as it:
            for entry in it:
                if len(out) >= MAX_FILES:
                    break
                if entry.name.startswith("."):
                    continue
                try:
                    if not entry.is_file(follow_symlinks=False):
                        continue
                except OSError:
                    continue
                low = entry.name.lower()
                if any(low.endswith(e) for e in exts):
                    out.append(entry.name)
    except OSError:
        return []
    return sorted(out, key=str.casefold)


def _m3u_hidden(folder: str, names: list) -> set:
    """What an .m3u in the same folder names (file names there only) and .cue/.chd with their name."""
    hidden: set = set()
    for name in names:
        if not name.lower().endswith(".m3u"):
            continue
        stem = name[:-4]
        for other in names:
            if other != name and other.rsplit(".", 1)[0] == stem and other.lower().endswith((".cue", ".chd")):
                hidden.add(other)
        try:
            with open(os.path.join(folder, name), encoding="utf-8", errors="replace") as fh:
                for line in fh.read(64 * 1024).splitlines():
                    line = line.strip()
                    if line and not line.startswith("#") and "/" not in line:
                        hidden.add(line)
        except OSError:
            continue
    return hidden


def _system_dir(roms: str, system: str) -> str | None:
    path = os.path.join(roms, system)
    try:
        st = os.lstat(path)
    except OSError:
        return None
    return path if stat.S_ISDIR(st.st_mode) else None          # no link, no file name


def load(ctx) -> list:
    """Entries of the ROM folders. Blocking; never raises, problems go to ctx.warnings."""
    from ..setup import catalog
    enabled, _setting, _disk = _settings(ctx)
    if not enabled:
        return []
    root = emu_root(ctx)
    if not root:
        return []
    roms = os.path.join(root, catalog.ROMS_DIR)
    try:
        st = os.lstat(roms)
    except OSError:
        return []
    if stat.S_ISLNK(st.st_mode) or not stat.S_ISDIR(st.st_mode):
        ctx.warn("roms: %s is not a folder (the source doesn't follow links)" % roms)
        return []
    srm = has_srm(ctx)
    out = []
    for system, emus in catalog.library_systems(srm).items():
        folder = _system_dir(roms, system)
        if folder is None:
            continue
        exts = catalog.extensions(system, srm)
        names = _files(folder, exts)
        if len(names) >= MAX_FILES:
            ctx.warn("roms: %s has more than %d files; only the first ones appear" % (folder, MAX_FILES))
        hidden = _m3u_hidden(folder, names) if any(n.lower().endswith(".m3u") for n in names) else set()
        emu = next((e for e in emus if flatpak_installed(ctx, e["flatpak"])), emus[0])
        installed = flatpak_installed(ctx, emu["flatpak"])
        seen: dict = {}
        badge = catalog.system_badge(system)
        for name in names:
            if name in hidden:
                continue
            path = os.path.join(folder, name)
            raw = name.rsplit(".", 1)[0]
            title = clean_text(clean_title(raw), raw)
            key = title.casefold()
            if key in seen:
                seen[key].detail["alternatives"].append(path)       # another disc, same version
                continue
            entry = Entry(id=rom_id(system, path), title=title, kind="game", source="rom", badge=badge,
                          sort_title=sort_title(title), available=True, installed=installed,
                          detail={"system": system, "rom": path, "emulator": emu["id"], "flatpak": emu["flatpak"],
                                  "root": root, "title_raw": raw, "alternatives": []})
            if not installed:
                entry.detail["hint"] = "%s isn't installed." % emu["title"]
                if emu.get("offer"):          # only offered ones; Eden/Ryujinx (question 3) only with a hint
                    entry.detail["setup_id"] = emu["id"]
                    entry.tags.append("setup:" + emu["id"])
            seen[key] = entry
            out.append(entry)
    out.sort(key=lambda e: (e.detail["system"], e.sort_title))
    return out
