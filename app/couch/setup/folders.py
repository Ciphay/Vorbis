"""Emulator folder (E105, blueprint 4.6 and 8.8): where it lives and how roms/<system> and bios are created.

emu_root(): setting emu.root (absolute), otherwise the EmuDeck folder (parent of romsDirectory of
Steam ROM Manager, otherwise emulationPath from ~/.config/EmuDeck/settings.sh; both read only), otherwise
<games location>/Emulation.

make(): mkdir only, level by level, only under the chosen location (realpath comparison), without following
links; the result is the list of folders it created itself (goes to setup.json). undo(): only
rmdir of empty folders it created itself, deepest first, never recursive (SAFETY 13). For an
EmuDeck folder the wizard creates nothing there; there are no hint files in ROM folders.
"""
from __future__ import annotations

import json
import os
import re
import stat

from . import catalog

_LINE = re.compile(r"^\s*([A-Za-z_][A-Za-z0-9_]*)=(.*)$")


def emudeck_settings(home: str) -> dict:
    """Key=value from ~/.config/EmuDeck/settings.sh (read only, nothing is executed)."""
    out: dict = {}
    try:
        with open(os.path.join(home, ".config/EmuDeck/settings.sh"), encoding="utf-8", errors="replace") as fh:
            for line in fh.read(256 * 1024).splitlines():
                m = _LINE.match(line)
                if m:
                    out[m.group(1)] = m.group(2).strip().strip("\"'")
    except OSError:
        pass
    return out


def emudeck_path(home: str) -> str:
    """emulationPath of EmuDeck ("" = no EmuDeck or no absolute path)."""
    value = emudeck_settings(home).get("emulationPath") or ""
    return os.path.normpath(value) if value and os.path.isabs(value) else ""


def srm_root(home: str, srm_dir: str | None = None) -> str:
    """Emulator folder from Steam ROM Manager: parent of romsDirectory if that is called "roms"."""
    path = os.path.join(srm_dir or os.path.join(home, ".config/steam-rom-manager/userData"), "userSettings.json")
    try:
        with open(path, encoding="utf-8", errors="replace") as fh:
            roms = (json.load(fh).get("environmentVariables") or {}).get("romsDirectory")
    except (OSError, ValueError, AttributeError):
        return ""
    if isinstance(roms, str) and os.path.isabs(roms) and os.path.basename(roms.rstrip("/")) == catalog.ROMS_DIR:
        return os.path.dirname(os.path.normpath(roms))
    return ""


def emudeck_root(home: str, srm_dir: str | None = None) -> str:
    """Existing EmuDeck folder: from the SRM configuration (romsDirectory; the "emulators" source
    reads it the same way), otherwise emulationPath from settings.sh. On the development machine settings.sh
    still names an old location, the SRM configuration the current one (read 2026-10-24)."""
    return srm_root(home, srm_dir) or emudeck_path(home)


def emu_root(setting: str, home: str, games_disk: str | None, srm_dir: str | None = None) -> str:
    """The emulator folder according to 4.6 ("" only if there is no clue at all)."""
    if setting and os.path.isabs(setting):
        return os.path.normpath(setting)
    found = emudeck_root(home, srm_dir)
    if found:
        return found
    return os.path.join(games_disk, "Emulation") if games_disk else ""


def roms_dir(root: str) -> str:
    return os.path.join(root, catalog.ROMS_DIR) if root else ""


def wanted(root: str, systems) -> list:
    """Folders that should exist for these systems (roms, roms/<system> …, bios), without checking."""
    if not root:
        return []
    out = [roms_dir(root)]
    for system in systems:
        if system in catalog.SYSTEMS and os.path.join(roms_dir(root), system) not in out:
            out.append(os.path.join(roms_dir(root), system))
    out.append(os.path.join(root, catalog.BIOS_DIR))
    return out


class FolderError(Exception):
    """A German sentence for the UI."""


def _under(path: str, base: str) -> bool:
    real, top = os.path.realpath(path), os.path.realpath(base)
    return real == top or real.startswith(top.rstrip(os.sep) + os.sep)


def _mkdir_steps(target: str, base: str, created: list) -> None:
    """Create target under base, each missing level individually, never through a link."""
    base = os.path.normpath(base)
    rel = os.path.relpath(os.path.normpath(target), base)
    if rel == "." or rel.startswith(".."):
        raise FolderError("The folder %s isn't inside %s." % (target, base))
    current = base
    for part in rel.split(os.sep):
        current = os.path.join(current, part)
        try:
            st = os.lstat(current)
        except FileNotFoundError:
            try:
                os.mkdir(current, 0o755)
            except FileExistsError:
                st = os.lstat(current)
            else:
                created.append(current)
                continue
        if stat.S_ISLNK(st.st_mode):
            raise FolderError("%s is a symlink. The wizard doesn't follow symlinks." % current)
        if not stat.S_ISDIR(st.st_mode):
            raise FolderError("%s isn't a folder." % current)
        if not _under(current, base):
            raise FolderError("The folder %s isn't inside %s." % (current, base))


def make(root: str, systems, base: str, emudeck: str = "") -> list:
    """Create roms/<system> and bios under root. base: root of the chosen location (mount point or,
    for internal storage, the personal folder), under which root must lie; it itself must
    already exist (mounted) and is never created, intermediate levels like ~/Games are. emudeck: the
    EmuDeck folder, nothing is created there. Returns: created folders (in order). FolderError
    with a German sentence if something does not fit; what was created up to then is in err.created."""
    created: list = []
    if not root or not base:
        raise FolderError("No location for emulator games has been chosen.")
    if emudeck and os.path.realpath(root) == os.path.realpath(emudeck):
        return created                          # EmuDeck folders stay as they are
    try:
        st = os.lstat(base)
    except OSError:
        raise FolderError("The chosen location can't be reached (%s)." % base) from None
    if stat.S_ISLNK(st.st_mode) and not os.path.isdir(base):
        raise FolderError("The chosen location can't be reached (%s)." % base)
    if not os.path.isdir(base):
        raise FolderError("The chosen location isn't a folder (%s)." % base)
    # only after the name (root often does not exist yet); _mkdir_steps additionally checks each existing level
    # via realpath and lstat
    nroot, nbase = os.path.normpath(root), os.path.normpath(base)
    if nroot != nbase and not nroot.startswith(nbase.rstrip(os.sep) + os.sep):
        raise FolderError("The emulator folder must be in the chosen location.")
    try:
        if os.path.normpath(root) != os.path.normpath(base):
            _mkdir_steps(root, base, created)
        for folder in wanted(root, systems):
            _mkdir_steps(folder, root, created)
    except FolderError as e:
        e.created = list(created)               # type: ignore[attr-defined]
        raise
    except OSError as e:
        err = FolderError("Couldn't create the folder: %s" % (e.strerror or e))
        err.created = list(created)             # type: ignore[attr-defined]
        raise err from e
    return created


def undo(created: list) -> list:
    """Remove folders it created itself, only if empty and not a link (rmdir, deepest first).
    Returns: what was removed. Anything not empty stays."""
    gone = []
    for path in sorted({os.path.normpath(p) for p in created if isinstance(p, str) and os.path.isabs(p)},
                       key=lambda p: p.count(os.sep), reverse=True):
        try:
            st = os.lstat(path)
            if stat.S_ISLNK(st.st_mode) or not stat.S_ISDIR(st.st_mode):
                continue
            os.rmdir(path)
            gone.append(path)
        except OSError:
            continue
    return gone
