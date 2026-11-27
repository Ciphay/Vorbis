"""File picker for the archive installer (read-only).

Only fixed roots passed by the caller are shown: in the product paths.install_roots
(Downloads, Documents, Pictures, Videos, Music per XDG, ~ itself and every disk that is already
mounted, E99/E104), otherwise default_roots (Downloads, Documents, mounted disks).
Nothing gets mounted. Ascent only up to the root; symlinks that lead out of the roots
are not followed; hidden entries stay out.

Sparing with the disk (finding 21: never search NTFS over FUSE): only the one folder is ever
listed, never recursively; stat only for archives (size, date); the peek into the file header only
for files without a meaningful extension and never on slow mounts.

list_dir() blocks (disk): belongs in a thread.
"""
from __future__ import annotations

import os
import re

from . import InstallError
from . import probe, setupexe, trash

ENTRY_LIMIT = 500        # at most this many entries go to the UI
SCAN_LIMIT = 5000        # at most this many directory entries are read
ARCHIVE_SUFFIXES = (".zip", ".7z", ".rar")
# Formats that are shown as an archive so that probe() can explain why they do not work
OTHER_ARCHIVE_SUFFIXES = (".tar", ".tar.gz", ".tgz", ".tar.xz", ".tar.zst", ".tar.bz2")
# unfinished downloads look like archives by their file header
PARTIAL_SUFFIXES = (".part", ".partial", ".crdownload", ".fdmdownload", ".download", ".!qb", ".tmp", ".aria2")
SLOW_FSTYPES = ("fuse", "ntfs", "exfat", "vfat", "msdos", "cifs", "smb", "nfs", "9p", "sshfs", "mtp")


class BrowseError(InstallError):
    """Folder cannot be shown. message is a German sentence."""


def default_roots(home: str | None = None, media_dir: str | None = None, mounts=None) -> list:
    """The roots of the file picker: [{"name", "path", "kind": "downloads"|"documents"|"disk"}]. Read-only.

    Downloads and Documents per XDG (E104, user-dirs.dirs, otherwise the German or English names);
    their labels stay German. Disks only count if they are really mounted (checked against
    /proc/self/mountinfo); without media_dir all places from paths.media_roots (also /run/media/<name> and
    /media/<user>)."""
    from .. import paths
    roots = []
    for label, kind, xdg in (("Downloads", "downloads", "DOWNLOAD"), ("Documents", "documents", "DOCUMENTS")):
        path = paths.user_dir_at(xdg, home) if home else paths.user_dir(xdg)
        if os.path.isdir(path):
            roots.append({"name": label, "path": os.path.realpath(path), "kind": kind})
    try:
        mounted = set((mounts or trash.read_mounts)())
        if media_dir:
            names = sorted(os.listdir(media_dir), key=str.casefold)
            disks = [(name, os.path.join(media_dir, name)) for name in names if not name.startswith(".")]
        else:
            disks = [(os.path.basename(p), p) for p in paths.media_roots(ismount=lambda p: True)]
    except OSError:
        return roots
    for name, raw in disks:
        path = os.path.realpath(raw)
        if path in mounted and all(r["path"] != path for r in roots):
            roots.append({"name": name, "path": path, "kind": "disk"})
    return roots


def _root_of(real: str, roots: list) -> dict | None:
    """The root under which real lies (the longest match), or None."""
    best = None
    for root in roots:
        base = root["path"]
        if (real == base or real.startswith(base.rstrip("/") + "/")) and (best is None or len(base) > len(best["path"])):
            best = root
    return best


def _slow_filesystem(real: str, mountinfo: str = "/proc/self/mountinfo") -> bool:
    """Is real on FUSE, NTFS, a network drive or the like? Then read only the bare minimum."""
    best, fstype = "", ""
    try:
        with open(mountinfo, encoding="utf-8", errors="surrogateescape") as fh:
            for line in fh:
                left, _, right = line.partition(" - ")
                fields = left.split(" ")
                if len(fields) < 5:
                    continue
                point = re.sub(r"\\([0-7]{3})", lambda m: chr(int(m.group(1), 8)), fields[4])
                if (real == point or real.startswith(point.rstrip("/") + "/")) and len(point) >= len(best):
                    best, fstype = point, right.split(" ")[0]
    except OSError:
        return True
    return fstype.lower().startswith(SLOW_FSTYPES)


def archive_type_by_name(name: str) -> str | None:
    """"archive", "other" or None (= the extension says nothing, the file header decides)."""
    low = name.lower()
    if low.endswith(PARTIAL_SUFFIXES):
        return "other"
    if low.endswith(ARCHIVE_SUFFIXES) or low.endswith(OTHER_ARCHIVE_SUFFIXES):
        return "archive"
    if any(rx.match(name) for rx, _kind in probe.VOLUME_PATTERNS):
        return "archive"
    ext = os.path.splitext(low)[1]
    if ext == "" or ext[1:].isdigit():
        return None
    return "other"


def list_dir(path: str | None = None, *, roots: list | None = None, limit: int = ENTRY_LIMIT) -> dict:
    """Lists a folder of the file picker. Blocking, read-only, never recursive.

    path=None returns the roots. Returns:
      {"path", "parent", "name", "entries": [{"name", "path", "type": "dir"|"archive"|"installer"|"other", "size"}],
       "truncated": bool, "total": int, "message": str}
    "installer" (E114): setup.exe or .msi, with size and date like an archive.
    parent is None at a root (from there it only goes back to the list of roots).
    size is only set for archives and installers (the sum for multi-part ones; plus "parts"), otherwise None.
    Multi-part archives appear as one entry (their first part).
    Raises BrowseError with a German text if the folder is outside the roots or not readable."""
    roots = default_roots() if roots is None else roots
    if path is None or path == "":
        entries = [{"name": r["name"], "path": r["path"], "type": "dir", "size": None, "kind": r.get("kind", "disk")}
                   for r in roots]
        return {"path": None, "parent": None, "name": "", "entries": entries, "truncated": False,
                "total": len(entries), "message": ""}
    if not isinstance(path, str) or not os.path.isabs(path) or "\0" in path:
        raise BrowseError("bad-path", "This folder can't be displayed.")
    real = os.path.realpath(path)
    root = _root_of(real, roots)
    if root is None:
        raise BrowseError("outside-roots", "This folder is outside the allowed locations.")
    inside = real[len(root["path"].rstrip("/")):].strip("/")
    if any(part.startswith(".") for part in inside.split("/") if part):
        raise BrowseError("hidden", "Hidden folders are not shown.")
    if not os.path.isdir(real):
        raise BrowseError("not-a-dir", "This folder doesn't exist.")
    slow = _slow_filesystem(real)

    # Pass 1: only names and kind from the directory itself (no stat per entry)
    dirs, files, scanned, truncated = [], [], 0, False
    try:
        with os.scandir(real) as it:
            for entry in it:
                if entry.name.startswith("."):
                    continue
                scanned += 1
                if scanned > SCAN_LIMIT:
                    truncated = True
                    break
                try:
                    if entry.is_symlink():
                        target = os.path.realpath(entry.path)
                        if _root_of(target, roots) is None:
                            files.append((entry.name, "other"))      # leads outside: show, do not follow
                        elif os.path.isdir(target):
                            dirs.append(entry.name)
                        else:
                            files.append((entry.name, None))
                    elif entry.is_dir(follow_symlinks=False):
                        dirs.append(entry.name)
                    elif entry.is_file(follow_symlinks=False):
                        files.append((entry.name, None))
                    else:
                        files.append((entry.name, "other"))          # FIFO, socket, device
                except OSError:
                    continue
    except OSError:
        raise BrowseError("unreadable", "This folder can't be read.")

    # Multi-part archives: only the first existing part remains as an entry
    names = [name for name, _forced in files]
    old_style = any(re.search(r"(?i)\.[rz]\d{2}$", name) for name in names)   # does name.r00 / name.z01 exist?
    volume_parts, hidden_parts = {}, set()
    for name, forced in files:
        if forced == "other" or name in hidden_parts or name in volume_parts:
            continue
        numbered = any(rx.match(name) for rx, _kind in probe.VOLUME_PATTERNS)
        if not numbered and not (old_style and name.lower().endswith((".rar", ".zip"))):
            continue
        vols = probe.volume_set(os.path.join(real, name), names)
        if vols["kind"] != "single" and len(vols["parts"]) > 1:
            parts = [os.path.basename(p) for p in vols["parts"]]
            lead = os.path.basename(vols["first"]) if vols["first"] else parts[0]
            volume_parts[lead] = parts
            hidden_parts.update(part for part in parts if part != lead)
    shown = [(name, forced) for name, forced in files if name not in hidden_parts]

    dirs.sort(key=str.casefold)
    shown.sort(key=lambda item: item[0].casefold())
    total = len(dirs) + len(shown)
    if total > limit:
        truncated = True
    dirs = dirs[:limit]
    shown = shown[:max(0, limit - len(dirs))]

    # Pass 2: determine the kind only for the shown files; stat only for archives and installers
    entries = [{"name": name, "path": os.path.join(real, name), "type": "dir", "size": None} for name in dirs]
    budget = None if slow else setupexe.Budget()     # peek into the file header only for a few .exe, never on slow disks
    for name, forced in shown:
        full = os.path.join(real, name)
        kind = forced or archive_type_by_name(name)
        if kind is None:
            kind = "archive" if (not slow and probe.sniff(full, deep=False) in probe.SUPPORTED_FORMATS) else "other"
        item = {"name": name, "path": full, "type": kind, "size": None}
        if kind == "other" and not forced and name.lower().endswith((".exe", ".msi")):
            # E114: installers (detected, or the name says so: then the check explains)
            try:
                st = os.stat(full)
            except OSError:
                st = None
            if st is not None and (setupexe.listing_flag(full, name, st.st_size, budget) or setupexe.is_setup_name(name)):
                item.update(type="installer", size=st.st_size, mtime=st.st_mtime)
        if kind == "archive":
            parts = volume_parts.get(name, [name])
            size, mtime = 0, None
            for part in parts:
                try:
                    st = os.stat(os.path.join(real, part))
                except OSError:
                    continue
                size += st.st_size
                mtime = st.st_mtime if mtime is None else max(mtime, st.st_mtime)
            item.update(size=size, mtime=mtime)
            if len(parts) > 1:
                item["parts"] = len(parts)
        entries.append(item)

    parent = None if real == root["path"] else os.path.dirname(real)
    message = "Only the first %d entries are shown." % len(entries) if truncated else ""
    return {"path": real, "parent": parent, "name": root["name"] if parent is None else os.path.basename(real),
            "entries": entries, "truncated": truncated, "total": total, "message": message, "slow": slow}


def is_allowed_archive(path: str, roots: list | None = None) -> bool:
    """Is the file (resolved) under one of the roots and not in a hidden folder? Read-only."""
    if not isinstance(path, str) or not os.path.isabs(path):
        return False
    roots = default_roots() if roots is None else roots
    real = os.path.realpath(path)
    root = _root_of(real, roots)
    if root is None or not os.path.isfile(real):
        return False
    inside = real[len(root["path"].rstrip("/")):].strip("/")
    return not any(part.startswith(".") for part in inside.split("/") if part)
