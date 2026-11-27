"""Source "lutris" (E134): the games that Vorbis OS once imported from Lutris.

Lutris is no longer needed (request 2026-10-27): on the first read after the update or after the first
installation, library/lutris_import.py reads Lutris exactly once (pga.db, YAML, images). After that the launcher
never reads pga.db, Lutris' YAML or its image folder again, not even if games are added there later.
These games were already launched without Lutris before (E10: umu and Proton, the game's prefix in place
or copied once, launch/prefix.py).

The source name stays "lutris" and the IDs stay "lutris:<slug>" or "lutris:<slug>~<row>": play time,
options and everything else in library.json "meta", order in the Home, favorites, copied prefixes (folder named after the
slug), save-game backups, images, retrospective and key bindings hang on the ID and stay without rewriting
attached; library-cache.json and seen_sources see the same source, nothing counts as newly installed.

load(ctx), blocking like every source, does not raise:
  done (<state_dir>/lutris-import.json)
      -> snapshot from library.json, section "imported" -> "lutris" (read only; library.json is written
         by the LibraryIndex alone). If it is missing there (library.json was broken and started anew), the backup
         in the state file applies, and the index gets it back (ctx.keep_imported).
  not done yet
      -> lutris_import.read(ctx): no database = done with 0 games, forever. Database locked or
         broken = not done, ctx.fail("lutris") (the library's last state stays), warning, again at the
         next start. If read: copy images once to <data_dir>/lutris-import/<slug>/ and pass the
         snapshot to the index via ctx.keep_imported. Only once it is on disk in library.json
         does finish() write the state file (if the Home dies in between, it is imported once
         more at the next start, with the same result).
      Without ctx.keep_imported (command line, launch plan, source checks) it only reads: nothing copied,
      nothing remembered.
  Every run refreshes the entries as for own games: available (launch file present), FSR scan of the
  game folder, tags vr and battlenet, prefix state. needs-steam (E25) and "last played" or
  favorites from Steam shortcuts are added by sources.run_source as before.

State file: {"version": 1, "done": true, "time": unix, "count": n, "ids": [...], "backup": [entries]}.

The helpers that other sources need (game folder of an exe, emulator starters) also live here: lutris_import
loads only this module, never the other way around except in _take_over (SAFETY: only the import reads Lutris).
"""
from __future__ import annotations

import json
import os
import re
import threading
import time

from .. import log
from . import fsr as fsr_mod
from .model import Entry
from .sources import err_text, title_key

_log = log.get("library.import")

SOURCE = "lutris"                       # Name of the source (registry, library-cache.json, seen_sources)
STATE_FILE = "lutris-import.json"       # in <state_dir>
ART_DIR = "lutris-import"               # in <data_dir>: the images copied once, one folder per slug
LIBRARY_FILE = "library.json"
SECTION = "imported"

# Lutris entries that only call the user's own emulator starters: the emulator source provides these games.
EMULATOR_STARTERS = {"eden-launch", "cemu-launch"}
NEEDS_STEAM = {"rocksmith-launch"}

# Subfolders in which the exe lives while the game starts further up (bin/x64, Binaries/Win64)
_BIN_DIRS = {"binaries", "bin", "bin64", "bin32", "win64", "win32", "x64", "x86", "x86_64", "wingdk", "retail"}

# Pure VR titles without a flat-screen mode whose name does not reveal that (compared via title_key).
KNOWN_VR_ONLY = {
    "beatsaber", "halflifealyx", "gunmancontracts", "boneworks", "bonelab", "bladeandsorcery",
    "pistolwhip", "jobsimulator", "thewalkingdeadsaintssinners", "intotheradius", "pavlovvr",
}
_VR_WORD = re.compile(r"(?<![A-Za-z0-9])VR(?![A-Za-z0-9])", re.I)
# Tags that every run determines anew (the others, e.g. needs-steam, come from the snapshot)
_FRESH_TAGS = {"fsr4", "fsr4-upgrade", "vr", "battlenet"}

_finish_lock = threading.Lock()


# ---------------------------------------------------------------- Helpers (also for other sources)

def prefix_state(prefix: str) -> str:
    """State of a Wine prefix (03, section 4.2). Only lstat/readlink in the game's prefix, fast.

    "missing"  folder missing or no prefix entered
    "empty"    folder present but never started (no system.reg)
    "proton"   Proton's marker (file version or tracked_files), DXVK from Proton
    "mixed"    Proton's marker, but system32/dxgi.dll is a link into Lutris' DXVK (a wine-staging start
               replaced Proton's files; only the link's target is read, never Lutris' file)
    "wine"     no Proton marker (Lutris Wine, e.g. wine-staging)
    """
    if not prefix or not os.path.isdir(prefix):
        return "missing"
    # Lutris names the folder containing drive_c; Steam-style prefixes have pfx/ below it.
    roots = [prefix, os.path.join(prefix, "pfx")]
    if not any(os.path.isfile(os.path.join(r, "system.reg")) for r in roots):
        return "empty"
    proton_mark = False
    for name in ("version", "tracked_files"):
        try:
            proton_mark = proton_mark or os.path.getsize(os.path.join(prefix, name)) > 0
        except OSError:
            pass
    lutris_dxvk = False
    for r in roots:
        dxgi = os.path.join(r, "drive_c/windows/system32/dxgi.dll")
        try:
            if os.path.islink(dxgi) and "/lutris/runtime/" in os.readlink(dxgi).replace("\\", "/"):
                lutris_dxvk = True
        except OSError:
            pass
    if proton_mark:
        return "mixed" if lutris_dxvk else "proton"
    return "wine"


def game_root(exe: str, directory: str = "", mounts=None, home: str = "") -> str:
    """Game folder for an exe (this is the folder the FSR scan searches).

    The starting point is the exe's folder. If it is named like a program subfolder (bin/x64,
    Binaries/Win64), it goes up to three levels; for Unreal games (folder Engine next to the
    project folder) one more. Never up to a mount point or the Home. If "directory"
    (for imported games the game folder from Lutris, for shortcuts the start folder) lies above it,
    that applies.
    """
    mounts = mounts or {}
    home_real = os.path.realpath(home) if home else ""

    def forbidden(path: str) -> bool:
        real = os.path.realpath(path)
        return not path or real == "/" or real in mounts or (home_real and real == home_real)

    base = os.path.dirname(exe)
    cur = base
    for _ in range(3):
        parent = os.path.dirname(cur)
        if os.path.basename(cur).lower() in _BIN_DIRS and not forbidden(parent):
            cur = parent
        else:
            break
    parent = os.path.dirname(cur)
    if cur != base and not forbidden(parent) and os.path.isdir(os.path.join(parent, "Engine")):
        cur = parent
    if directory and not forbidden(directory):
        d = os.path.realpath(directory)
        c = os.path.realpath(cur)
        if c != d and c.startswith(d.rstrip("/") + "/"):
            cur = directory
    return cur


def is_vr_title(title: str, slug: str, root: str, scan: dict | None) -> bool:
    """Careful VR detection: better no tag than a wrong one.

    Condition 1: the game folder contains a VR runtime (openvr_api.dll, OVRPlugin.dll,
    openxr_loader.dll …) or the folder game/hlvr (Source 2 VR). That alone is not enough:
    Cyberpunk 2077, Resident Evil Village, Superliminal and every Unreal game ship such
    DLLs without being VR games.
    Condition 2: the title is recognizably not a flat-screen game: game/hlvr present, or "VR"
    appears as a word of its own in the title, the slug or the game folder's name, or the title is
    in the small list KNOWN_VR_ONLY.
    """
    files = (scan or {}).get("files") or {}
    if files.get("vr_marker"):
        return True
    if not files.get("vr"):
        return False
    words = "%s %s %s" % (title, (slug or "").replace("-", " "), os.path.basename(root.rstrip("/")))
    return bool(_VR_WORD.search(words)) or title_key(title) in KNOWN_VR_ONLY


def art_folder(slug: str) -> str:
    """Folder name of a slug's copied images under <data_dir>/lutris-import: harmless characters only."""
    name = re.sub(r"[^A-Za-z0-9._-]+", "-", str(slug or "")).strip("-.")
    return name or "spiel"


# ---------------------------------------------------------------- State

def state_path(ctx) -> str:
    return os.path.join(ctx.state_dir, STATE_FILE) if getattr(ctx, "state_dir", None) else ""


def read_state(ctx) -> dict | None:
    """The state file if the import is done; otherwise None (missing, broken, not done).
    A broken file counts as "not done": then it is imported once more, which does no harm."""
    path = state_path(ctx)
    if not path:
        return None
    try:
        with open(path, encoding="utf-8", errors="replace") as fh:
            data = json.load(fh)
    except FileNotFoundError:
        return None
    except (OSError, ValueError) as e:
        ctx.warn("lutris: %s not readable (%s), the import runs again" % (STATE_FILE, err_text(e)))
        return None
    return data if isinstance(data, dict) and data.get("done") is True else None


def write_state(ctx, records: list) -> None:
    """Record the import as done (atomically, in the own state folder). Raises OSError."""
    from .. import jsontext, system
    data = {"version": 1, "done": True, "time": round(time.time(), 1), "count": len(records),
            "ids": [r.get("id") for r in records], "backup": records}
    system.write_atomic(state_path(ctx), jsontext.dumps(data, indent=1, sort_keys=True) + "\n")


def _usable(records) -> list | None:
    """List of entries as an object (id and title text), otherwise None."""
    if not isinstance(records, list):
        return None
    return [r for r in records if isinstance(r, dict) and isinstance(r.get("id"), str) and r["id"]
            and isinstance(r.get("title"), str)]


def snapshot(ctx) -> list | None:
    """The snapshot from library.json (section "imported" -> "lutris"), read only. None if the file
    or the section is missing or unreadable. It is read only if the file changed (mtime, size)."""
    path = os.path.join(ctx.data_dir, LIBRARY_FILE) if getattr(ctx, "data_dir", None) else ""
    if not path:
        return None
    try:
        st = os.stat(path)
    except OSError:
        return None
    key = (st.st_mtime_ns, st.st_size)
    memo = getattr(ctx, "_imported_memo", None)
    if memo and memo[0] == (path, key):
        return memo[1]
    try:
        with open(path, encoding="utf-8", errors="replace") as fh:
            data = json.load(fh)
    except (OSError, ValueError) as e:
        ctx.warn("lutris: %s not readable (%s)" % (LIBRARY_FILE, err_text(e)))
        return None
    section = data.get(SECTION) if isinstance(data, dict) else None
    records = _usable(section.get(SOURCE)) if isinstance(section, dict) else None
    try:
        ctx._imported_memo = ((path, key), records)
    except AttributeError:
        pass
    return records


def finish(ctx, records: list, flushed: bool = True) -> bool:
    """After saving the snapshot (the index has written library.json): if it is really on the
    disk, the import is recorded. True only the first time (then the notification comes); False if it was
    already recorded or library.json lacks the section (then it counts as open at the next start)."""
    # Runs after the source's run (callback of the index): warnings therefore go to the log, not to ctx.warnings
    if not flushed:
        _log.warning("Import from Lutris: library.json is not written yet, it stays open")
        return False
    with _finish_lock:
        if read_state(ctx) is not None:
            return False
        on_disk = snapshot(ctx) or []
        have = {r["id"] for r in on_disk}
        if any(r.get("id") not in have for r in records):
            _log.warning("Import from Lutris: the games are not in library.json; it runs again at the next "
                         "start")
            return False
        try:
            write_state(ctx, records)
        except OSError as e:
            _log.warning("Import from Lutris: %s not writable (%s); it runs again at the next start "
                         "once more", STATE_FILE, err_text(e))
            return False
    ctx._pending_import = None
    _log.info("Import from Lutris done: %d games, Lutris is no longer read", len(records))
    return True


# ---------------------------------------------------------------- Source

def load(ctx) -> list[Entry]:
    """The imported games as entries. Blocking; does not raise, problems are in ctx.warnings."""
    state = read_state(ctx)
    if state is not None:
        records = snapshot(ctx)
        if records is None:
            # library.json without the section (broken and started anew): the backup in the state file, and
            # the index gets it back. Lutris is not read again
            records = _usable(state.get("backup")) or []
            keep = getattr(ctx, "keep_imported", None)
            if records and keep is not None:
                ctx.warn("lutris: library.json no longer knows the imported games, they come from %s"
                         % STATE_FILE)
                keep(SOURCE, records, None)
    else:
        records = _take_over(ctx)
        if records is None:
            return []
    out: list[Entry] = []
    for record in records:
        try:
            out.append(refresh(ctx, record))
        except Exception as e:
            ctx.warn("lutris: %s skipped (%s)" % (record.get("title") or record.get("id"), err_text(e)))
    return out


def _take_over(ctx) -> list | None:
    """The import (once per machine): read Lutris, copy images, hand them to the index. None = failed."""
    pending = getattr(ctx, "_pending_import", None)
    if pending is not None:
        return pending                      # already read in this run, the index is still writing
    from . import lutris_import             # the only place where Lutris is read
    status, entries = lutris_import.read(ctx)
    if status == "failed":
        return None
    from .index import entry_to_dict
    records = [entry_to_dict(e) for e in entries]
    keep = getattr(ctx, "keep_imported", None)
    if keep is None:
        return records                      # read only: command line, launch plan, source checks
    if status == "none" or not records:
        try:
            write_state(ctx, [])            # no Lutris (or no games): done, forever
        except OSError as e:
            ctx.warn("lutris: %s not writable (%s)" % (STATE_FILE, err_text(e)))
        return []
    lutris_import.copy_art(ctx, records)
    ctx._pending_import = records
    # For the notification, what the library shows counts: needs-steam entries with a Steam game are dropped (E25);
    # games removed from the list beforehand (E91) are subtracted by the wiring, which knows library.json "meta"
    try:
        from .sources import _drop_needs_steam
        shown = [e.id for e in _drop_needs_steam(ctx, list(entries))]
    except Exception:
        shown = [r["id"] for r in records]
    keep(SOURCE, records, lambda flushed: finish(ctx, records, flushed), shown)
    return records


def refresh(ctx, record: dict) -> Entry:
    """An entry of the snapshot, refreshed on every read like a game of its own."""
    from .index import entry_from_dict
    entry = entry_from_dict(record)                     # deep copy, the snapshot stays unchanged
    d = entry.detail
    exe = d.get("exe") if isinstance(d.get("exe"), str) else ""
    entry.available = bool(exe) and os.path.isfile(exe)
    entry.installed = True
    if entry.source != "proton":
        return entry                                    # Linux games: tags (needs-steam) as imported
    root = d.get("game_dir") if isinstance(d.get("game_dir"), str) and d.get("game_dir") else ""
    if not root and exe:
        root = game_root(exe, "", ctx.fsr.mounts(), ctx.home)
        d["game_dir"] = root
    # If the exe is missing (disk gone), the scanner returns its last known result or "missing"
    scan = ctx.fsr.scan(root) if root else None
    tags = fsr_mod.tags_for(scan)
    if is_vr_title(entry.title, str(d.get("slug") or ""), root, scan):
        tags.append("vr")
    if d.get("store") == "battlenet":
        tags.append("battlenet")
    entry.tags = tags + [t for t in entry.tags if t not in _FRESH_TAGS and t not in tags]
    d["fsr"] = fsr_mod.summary(scan)
    d["prefix_state"] = prefix_state(str(d.get("prefix") or ""))
    return entry
