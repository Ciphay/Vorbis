"""Free up space (E110, part P13): scan for what takes up space and can be released safely.

scan(ctx) only reads. There is no delete site here (SAFETY 13): the UI (screens/cleanup.js) calls an existing
path per entry, and only after a confirmation prompt that defaults to Cancel:

    action   path                                  group
    purge    install.purge {trashId: ref}          console-trash  the console's trash (installer/trash.py)
    empty    files.op {op: "empty"}                system-trash   the system trash (xdgtrash, E81)
    trash    files.op {op: "trash", paths: ref}    archives       into the system trash, restorable
    open     file explorer in folder ref           downloads      nothing is changed
    show     display only                          prefixes, shadercache

Result: {groups: [{id, title, size, count, more, items, note, action}], total_reclaimable, complete, free}.
Per entry {id, title, path, size, age_days, action, ref, note}. size in bytes (space used, st_blocks),
None = not measured. total_reclaimable counts what this page can free itself (both trash bins,
archives). complete is False if the time budget (20 s) was not enough. free: [{id, label, path, free, total}].

Limits of the scan: never into FUSE, NTFS or network drives (storage._UNSAFE_FS, not even listing),
do not follow symlinks, sizes only on the folder's own filesystem (st_dev: no mount point inside it).
Runs in the worker thread (wiring_cleanup).
"""
from __future__ import annotations

import json
import os
import re
import stat
import threading
import time
from dataclasses import dataclass, field
from typing import Any, Callable

from .settings.storage import fstype_of, steam_libraries, unsafe_fs

BUDGET_S = 20.0                     # whole scan (blueprint 9.5)
QUICK_S = 2.0                       # of which held back for the console trash list without sizes
MIN_DOWNLOAD = 500 * 1000 ** 2      # large downloads: from 500 MB …
MIN_DOWNLOAD_DAYS = 7               # … and older than a week
LIST_MAX = 20                       # entries per group, the rest is only counted ("more")
SHADER_MAX = 10                     # Steam's shader cache: the ten largest
DAY = 86400
JOBS_FILE = "install-jobs.json"
ACTIVE_JOBS = ("queued", "running", "finishing", "installing", "needs-choice")
RECLAIMABLE = ("console-trash", "system-trash", "archives")
TRASH_ID_RE = re.compile(r"^[A-Za-z0-9._-]{1,200}$")

TITLES = {
    "console-trash": "Console Trash",
    "system-trash": "System trash",
    "archives": "Archives of installed games",
    "downloads": "Large downloads",
    "prefixes": "Prefixes without a game",
    "shadercache": "Steam shader cache",
}
NOTE_LATE = "Scan not finished yet."
NOTE_UNSAFE = "Is on a drive that isn't scanned here (FUSE, NTFS or network)."
NOTE_LINK = "The folder is a symlink and won't be scanned."
NOTE_SIZES = "Sizes are still being measured."
NOTE_PREFIXES = "A prefix holds settings and saves for some games. It's only shown here."
NOTE_SHADERS = "Steam recreates it the next time it starts."


@dataclass
class Context:
    """What the scan needs; the wiring (wiring_cleanup) fills it, tests plug in dummies."""
    state_dir: str = ""                                  # <state>/install-jobs.json of the archive installer
    games_root: str = ""                                 # folder of the installer (with .couch-trash in it)
    downloads: str = ""                                  # paths.user_dir("DOWNLOAD")
    prefix_root: str = ""                                # games.prefix_root (own prefixes)
    steam_roots: list = field(default_factory=list)      # Steam roots; libraries from libraryfolders.vdf
    entries: Callable[[], list] | None = None            # library entries (id, available, …)
    prefix_name: Callable[[Any], str] | None = None      # launch.prefix.prefix_name
    console_trash: Callable[[], dict] | None = None      # installer.trash_list() -> {items, days}
    # the same without sizes (only the small companion files), if the sizes do not fit into the budget
    console_trash_quick: Callable[[], dict] | None = None
    system_trash: Callable[[], list] | None = None       # xdgtrash.list_items(…, sizes=True)
    allowed: Callable[[str], bool] | None = None         # files.allowed: may the explorer put things in the trash there?
    volumes: list = field(default_factory=list)          # [(id, label, path)] for "Free: …"
    mountinfo: str = "/proc/self/mountinfo"
    min_download: int = MIN_DOWNLOAD
    min_download_days: int = MIN_DOWNLOAD_DAYS
    budget: float = BUDGET_S
    now: float | None = None
    clock: Callable[[], float] = time.monotonic


class _Run:
    def __init__(self, ctx: Context):
        self.ctx = ctx
        self.now = time.time() if ctx.now is None else ctx.now
        self.deadline = ctx.clock() + max(0.0, float(ctx.budget))
        self.complete = True
        self.cut = 0                            # how often the budget has cut something off

    def left(self) -> float:
        return self.deadline - self.ctx.clock()

    def late(self) -> bool:
        if self.left() <= 0:
            self.complete = False
            self.cut += 1
            return True
        return False

    def age(self, stamp: Any) -> int | None:
        if isinstance(stamp, bool) or not isinstance(stamp, (int, float)) or stamp <= 0:
            return None
        return int(max(0.0, self.now - float(stamp)) // DAY)

    def safe(self, real: str) -> bool:
        """May this folder be looked into? Not into FUSE, NTFS, network or unknown."""
        return not unsafe_fs(fstype_of(real, self.ctx.mountinfo))


def _item(group: str, key: str, title: str, path: str, size: int | None, age: int | None, action: str,
          ref: Any = None, note: str = "") -> dict:
    return {"id": "%s:%s" % (group, key), "title": title, "path": path, "size": size, "age_days": age,
            "action": action, "ref": ref, "note": note}


def _group(gid: str, items: list, note: str = "", action: str | None = None, limit: int = LIST_MAX) -> dict:
    items = sorted(items, key=lambda i: (-(i["size"] or 0), str(i["title"]).casefold()))
    return {"id": gid, "title": TITLES[gid], "size": sum(i["size"] or 0 for i in items), "count": len(items),
            "more": max(0, len(items) - limit), "items": items[:limit], "note": note,
            "action": action if items else None}


def _timed(run: _Run, fn: Callable | None, reserve: float = 0.0) -> tuple[bool, Any]:
    """fn in its own thread, at most until reserve seconds before the end of the budget. (done, result). A
    thread that takes too long (trash sizes) runs to completion on its own; its service remembers the
    sizes, and the next scan gets them right away."""
    if fn is None:
        return True, None
    if run.late():
        return False, None
    box: dict = {}

    def work() -> None:
        try:
            box["result"] = fn()
        except Exception as e:  # noqa: BLE001
            box["error"] = e
    worker = threading.Thread(target=work, name="couch-cleanup", daemon=True)
    worker.start()
    worker.join(max(0.0, run.left() - reserve))
    if worker.is_alive():
        run.complete = False
        run.cut += 1
        return False, None
    return "error" not in box, box.get("result")


def tree_size(path: str, run: _Run) -> int | None:
    """Space used by a folder (st_blocks): follows no symlink, enters no mount point (st_dev of the
    folder), with the run's budget. None if time ran out or the folder is not readable."""
    try:
        st = os.lstat(path)
    except OSError:
        return None
    if stat.S_ISLNK(st.st_mode):
        return 0
    if not stat.S_ISDIR(st.st_mode):
        return st.st_blocks * 512
    total, stack, seen = st.st_blocks * 512, [path], 0
    while stack:
        if run.late():
            return None
        current = stack.pop()
        try:
            listing = os.scandir(current)
        except OSError:
            continue
        with listing:
            for entry in listing:
                seen += 1
                if seen % 256 == 0 and run.late():
                    return None
                try:
                    s = entry.stat(follow_symlinks=False)
                except OSError:
                    continue
                if s.st_dev != st.st_dev:
                    continue                    # mount point in the folder: neither enter nor count
                total += s.st_blocks * 512
                if stat.S_ISDIR(s.st_mode):
                    stack.append(entry.path)
    return total


def _plain_file(path: str) -> os.stat_result | None:
    try:
        st = os.lstat(path)
    except OSError:
        return None
    return st if stat.S_ISREG(st.st_mode) else None


# ---------------------------------------------------------------- Gruppen
def _console_trash(run: _Run) -> dict:
    ctx = run.ctx
    quick = ctx.console_trash_quick
    done, result = _timed(run, ctx.console_trash, QUICK_S if quick is not None else 0.0)
    pending = False
    if not done and quick is not None:
        done, result = _timed(run, quick)       # entries without sizes: they can still be deleted
        pending = done
    if not done:
        return _group("console-trash", [], NOTE_LATE)
    result = result if isinstance(result, dict) else {}
    items = []
    for it in result.get("items") or []:
        if not isinstance(it, dict) or not it.get("present") or it.get("purging"):
            continue                            # missing on disk or already being deleted for good
        trash_id = it.get("trash_id")
        if not isinstance(trash_id, str) or not TRASH_ID_RE.match(trash_id):
            continue
        size = it.get("size_bytes")
        size = size if isinstance(size, int) and not isinstance(size, bool) and size >= 0 else None
        path = os.path.join(ctx.games_root, ".couch-trash", trash_id) if ctx.games_root else ""
        items.append(_item("console-trash", trash_id, str(it.get("title") or it.get("name") or trash_id), path, size,
                           run.age(it.get("deleted")), "purge", trash_id))
    days = result.get("days")
    note = ("Empties itself %d days after deletion." % days
            if items and isinstance(days, int) and not isinstance(days, bool) and days >= 1 else "")
    if pending and items:
        note = NOTE_SIZES
    return _group("console-trash", items, note, "purge")


def _system_trash(run: _Run) -> dict:
    done, result = _timed(run, run.ctx.system_trash)
    if not done:
        return _group("system-trash", [], NOTE_LATE)
    items, unsized = [], False
    for it in result if isinstance(result, list) else []:
        if not isinstance(it, dict) or not isinstance(it.get("id"), str):
            continue
        size = it.get("size")
        if not isinstance(size, int) or isinstance(size, bool):
            size, unsized = None, True
        items.append(_item("system-trash", it["id"], str(it.get("name") or os.path.basename(it["id"])),
                           str(it.get("orig") or it["id"]), size, run.age(it.get("deleted")), "show"))
    if unsized:
        run.complete = False                    # xdgtrash keeps measuring the remaining sizes in the background
    return _group("system-trash", items, NOTE_SIZES if unsized else "", "empty")


def _read_jobs(state_dir: str) -> list:
    try:
        with open(os.path.join(state_dir, JOBS_FILE), encoding="utf-8") as fh:
            data = json.load(fh)
    except (OSError, ValueError):
        return []
    jobs = data.get("jobs") if isinstance(data, dict) else None
    return [j for j in jobs if isinstance(j, dict)] if isinstance(jobs, list) else []


def _archive_parts(path: str) -> list[str]:
    """All existing parts of a (multi-part) archive, real files only, no symlinks. For an
    installer (E114) its .bin files next to it (setup_x-1.bin …)."""
    try:
        if path.lower().endswith((".exe", ".msi")):
            from .installer.setupexe import companions
            parts = [path] + companions(path)
        else:
            from .installer.probe import volume_set
            parts = volume_set(path).get("parts") or [path]
    except Exception:  # noqa: BLE001  (without part detection: only the file itself)
        parts = [path]
    return [p for p in parts if _plain_file(p) is not None]


def _archives(run: _Run, available: dict) -> dict:
    """Jobs of the archive installer: done, the archive is still there, the game is available in the
    library. If a job is still running for the same archive, it stays out."""
    ctx = run.ctx
    jobs = _read_jobs(ctx.state_dir)
    busy = {os.path.realpath(j["archive"]) for j in jobs
            if j.get("state") in ACTIVE_JOBS and isinstance(j.get("archive"), str)}
    items, seen = [], set()
    for job in jobs:
        if run.late():
            break
        archive = job.get("archive")
        if job.get("state") != "done" or not isinstance(archive, str) or not os.path.isabs(archive):
            continue
        entry_id = job.get("entry_id") or ("local:" + str(job.get("entry_uuid") or ""))
        if available.get(entry_id) is not True:
            continue                            # no longer in the library or currently not available
        real = os.path.realpath(archive)
        st = _plain_file(archive)
        if real in seen or real in busy or st is None:
            continue
        if not run.safe(os.path.dirname(real)):
            continue                            # FUSE, NTFS, network: not searched there
        found = [(p, _plain_file(p)) for p in _archive_parts(archive)]
        parts = [p for p, s in found if s is not None]
        if not parts or any(os.path.realpath(p) in busy for p in parts):
            continue
        seen.update(os.path.realpath(p) for p in parts)
        size = sum(s.st_blocks * 512 for _p, s in found if s is not None)
        movable = ctx.allowed is None or all(ctx.allowed(p) for p in parts)
        note = "Game “%s” is installed." % str(job.get("title") or "")
        if len(parts) > 1:
            note += " %d parts." % len(parts)
        items.append(_item("archives", str(job.get("id") or real), os.path.basename(archive), archive, size,
                           run.age(st.st_mtime), "trash" if movable else "show", list(parts) if movable else None,
                           note))
    return _group("archives", items, "", None) | {"_paths": seen}


def _downloads(run: _Run, skip: set) -> dict:
    """Large, old files directly in the download folder (display only and open in the explorer)."""
    ctx = run.ctx
    folder = ctx.downloads
    if not folder or not os.path.isdir(folder):
        return _group("downloads", [])
    if os.path.islink(folder):
        return _group("downloads", [], NOTE_LINK)
    real = os.path.realpath(folder)
    if not run.safe(real):
        return _group("downloads", [], NOTE_UNSAFE)
    items = []
    try:
        listing = os.scandir(folder)
    except OSError:
        return _group("downloads", [])
    with listing:
        for entry in listing:
            if run.late():
                break
            try:
                st = entry.stat(follow_symlinks=False)
            except OSError:
                continue
            if not stat.S_ISREG(st.st_mode):
                continue                        # symlinks, folders and devices not
            size = st.st_blocks * 512
            age = run.age(st.st_mtime)
            if size < ctx.min_download or age is None or age < ctx.min_download_days:
                continue
            if os.path.realpath(entry.path) in skip:
                continue                        # already listed under "Archives of already installed games"
            items.append(_item("downloads", entry.name, entry.name, entry.path, size, age, "open", folder))
    return _group("downloads", items)


def _prefixes(run: _Run, names: set) -> dict:
    """Folders in the own prefix folder that no library entry belongs to (display only). names:
    the folder names of the prefixes of all entries (launch.prefix.prefix_name). The configured folder itself
    is resolved (~/Games may point to another disk); no symlink is followed inside it."""
    ctx = run.ctx
    root = ctx.prefix_root
    if not root or not os.path.isdir(root):
        return _group("prefixes", [])
    real = os.path.realpath(root)
    if not run.safe(real):
        return _group("prefixes", [], NOTE_UNSAFE)
    try:
        root_dev = os.lstat(real).st_dev
        listing = os.scandir(real)
    except OSError:
        return _group("prefixes", [])
    items = []
    with listing:
        for entry in listing:
            if run.late():
                break
            if entry.name.startswith(".") or entry.name in names:
                continue
            try:
                st = entry.stat(follow_symlinks=False)
            except OSError:
                continue
            if not stat.S_ISDIR(st.st_mode) or st.st_dev != root_dev:
                continue                        # only real folders, no symlinks, no mount points
            items.append(_item("prefixes", entry.name, entry.name, entry.path, tree_size(entry.path, run),
                               run.age(st.st_mtime), "show"))
    return _group("prefixes", items, NOTE_PREFIXES if items else "")


def _manifest_name(library: str, appid: str) -> str:
    try:
        with open(os.path.join(library, "steamapps", "appmanifest_%s.acf" % appid), encoding="utf-8",
                  errors="replace") as fh:
            found = re.search(r'"name"\s+"([^"]*)"', fh.read(65536))
    except OSError:
        return ""
    return found.group(1) if found else ""


def _shadercache(run: _Run) -> dict:
    """Steam's shader cache per game (steamapps/shadercache/<appid>), the ten largest."""
    items = []
    for library in steam_libraries(list(run.ctx.steam_roots or [])):
        cache = os.path.join(library, "steamapps", "shadercache")
        if run.late() or not os.path.isdir(cache) or os.path.islink(cache):
            continue
        if not run.safe(os.path.realpath(cache)):
            continue
        try:
            listing = os.scandir(cache)
        except OSError:
            continue
        with listing:
            for entry in listing:
                if run.late():
                    break
                if not entry.name.isdigit() or not entry.is_dir(follow_symlinks=False):
                    continue
                title = _manifest_name(library, entry.name) or "App %s" % entry.name
                try:
                    mtime = entry.stat(follow_symlinks=False).st_mtime
                except OSError:
                    mtime = None
                items.append(_item("shadercache", "%s:%s" % (library, entry.name), title, entry.path,
                                   tree_size(entry.path, run), run.age(mtime), "show"))
    return _group("shadercache", items, NOTE_SHADERS if items else "", None, SHADER_MAX)


def _free(ctx: Context) -> list:
    """Free space per volume (statvfs, no scanning). If the games location is on the same one as the
    home folder (~/Games), it appears only once, as home folder."""
    found = []
    for vid, label, path in ctx.volumes:
        try:
            st = os.statvfs(path)
            dev = os.stat(path).st_dev
        except OSError:
            continue                            # disk currently gone: nothing to say
        found.append((dev, {"id": vid, "label": label, "path": path, "free": st.f_bavail * st.f_frsize,
                            "total": st.f_blocks * st.f_frsize}))
    homes = {dev for dev, v in found if v["id"] == "home"}
    out, devices = [], set()
    for dev, v in found:
        if dev in devices or (dev in homes and v["id"] != "home"):
            continue
        devices.add(dev)
        out.append(v)
    return out


def _step(run: _Run, fn: Callable, *args: Any) -> dict:
    """A group; if the budget cut something off, its note says so (an empty group then is
    not "nothing found" but not fully searched)."""
    before = run.cut
    group = fn(run, *args)
    if run.cut != before and (not group["items"] or not group["note"]):
        group["note"] = NOTE_LATE
    return group


def scan(ctx: Context) -> dict:
    """The scan (blocking, worker thread). Only reads; see the header of the file."""
    run = _Run(ctx)
    available: dict = {}
    names: set = set()
    for entry in (ctx.entries() if ctx.entries else []) or []:
        entry_id = getattr(entry, "id", None)
        if not isinstance(entry_id, str):
            continue
        available[entry_id] = bool(getattr(entry, "available", False)) and bool(getattr(entry, "installed", True))
        if ctx.prefix_name is not None:
            try:
                names.add(ctx.prefix_name(entry))
            except Exception:  # noqa: BLE001
                continue
    groups = [_step(run, _console_trash), _step(run, _system_trash)]
    archives = _step(run, _archives, available)
    skip = archives.pop("_paths")
    groups += [archives, _step(run, _downloads, skip), _step(run, _prefixes, names), _step(run, _shadercache)]
    return {"groups": groups, "total_reclaimable": sum(g["size"] for g in groups if g["id"] in RECLAIMABLE),
            "complete": run.complete, "free": _free(ctx)}
