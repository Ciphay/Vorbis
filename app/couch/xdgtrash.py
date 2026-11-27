"""System trash for the file explorer: list, put back, delete permanently, empty.

Wish 2026-10-21: "In the file manager there is no trash that I could empty." The explorer
puts deleted things away with Gio.File.trash, following the XDG rule: for the own folder under
/.local/share/Trash, on other drives in <drive>/.Trash-<uid> (or .Trash/<uid>). For each
entry files/<name> and info/<name>.trashinfo (Path=, DeletionDate=) lie side by side.

- Putting back is a rename on the same drive, to the old place (if the folder is missing, it is
  created; if the name is taken, it becomes "Name (2)"). Nothing is ever overwritten.
- Permanent deletion only by installer/trash.remove_own_dir (folder: no symlink, same device,
  no mount inside) or os.unlink (file, link): the one deletion site of the product.
- An entry is touched only if it lies directly in files/ of one of the found trash folders.

Standard library only; everything blocks and runs in the jobs of files.FileOps or in the
worker thread. Only sizes that do not fit into the deadline are measured by a thread of its own (read-only).
"""
from __future__ import annotations

import os
import stat
import threading
import time
import urllib.parse
import uuid

from . import paths

INFO_SUFFIX = ".trashinfo"
SIZE_BUDGET_S = 10.0            # sizes of the entries: after that continue without a size (large game folders)
TEXT_GONE = "This entry is no longer in the Trash."

# Measured sizes (E99): (path, device, inode, mtime_ns) -> bytes. In the trash an
# entry no longer changes; without a cache every opening measured all trees anew (a moved
# game folder with 100,000 files occupied a worker thread every time).
_sizes: dict[tuple, int] = {}
_sizes_lock = threading.Lock()
# What does not fit into the deadline is finished by a thread without a deadline (E99), one after the other
# and only once per entry. Otherwise a large tree ran for the whole deadline again on every opening,
# the entries behind it were never measured, and the total size never appeared.
_later: list[tuple[tuple, str]] = []
_later_keys: set[tuple] = set()
_later_running = False


def home_trash() -> str:
    """The own trash (XDG). In test mode only in the sandbox (E99): XDG_DATA_HOME applies there only
    if it lies in the sandbox, otherwise <COUCH_TEST_ROOT>/home/.local/share/Trash. A test with
    "Empty trash" would otherwise have emptied the user's real trash."""
    given = os.environ.get("XDG_DATA_HOME") or ""
    root = paths.test_root()
    if root and not (given and paths.is_under(given, [root])):
        given = ""
    base = given or paths.user_place(os.path.join(".local", "share"))
    return os.path.join(base, "Trash")


def trash_dirs(places: list[dict]) -> list[tuple[str, str | None]]:
    """[(trash, top folder of the drive | None)]: the own one and those of the drives
    under the places, only existing ones. The top folder applies to relative paths in .trashinfo."""
    uid = os.getuid()
    out: list[tuple[str, str | None]] = []
    seen: set[str] = set()

    def add(folder: str, top: str | None) -> None:
        if os.path.islink(folder) or not os.path.isdir(os.path.join(folder, "files")):
            return
        real = os.path.realpath(folder)
        if real not in seen:
            seen.add(real)
            out.append((folder, top))

    add(home_trash(), None)
    for place in places:
        if place.get("kind") != "storage":
            continue
        top = str(place.get("path") or "")
        add(os.path.join(top, ".Trash-%d" % uid), top)
        shared = os.path.join(top, ".Trash")
        if os.path.isdir(shared) and not os.path.islink(shared):
            add(os.path.join(shared, str(uid)), top)
    return out


def _info_path(trash: str, name: str) -> str:
    return os.path.join(trash, "info", name + INFO_SUFFIX)


def parse_info(path: str, top: str | None) -> tuple[str, float]:
    """(old place, time of deletion) from a .trashinfo; ("", 0.0) if unreadable."""
    orig, deleted = "", 0.0
    try:
        with open(path, "rb") as f:
            blob = f.read(64 * 1024)
    except OSError:
        return orig, deleted
    for line in blob.splitlines():
        line = line.strip()
        if line.startswith(b"Path="):
            orig = os.fsdecode(urllib.parse.unquote_to_bytes(line[5:]))
            if orig and not os.path.isabs(orig) and top:
                orig = os.path.join(top, orig)
        elif line.startswith(b"DeletionDate="):
            try:
                deleted = time.mktime(time.strptime(line[13:].decode("ascii", "replace")[:19], "%Y-%m-%dT%H:%M:%S"))
            except (ValueError, OverflowError):
                deleted = 0.0
    return (orig if os.path.isabs(orig) else ""), deleted


def list_items(dirs: list[tuple[str, str | None]], sizes: bool = True) -> list[dict]:
    """All entries, most recently deleted first: [{id, name, orig, deleted, size, dir}].
    id is the path under files/; size None if the time for sizes ran out (then a
    thread keeps measuring, and a later call returns the size from the cache)."""
    from .files import SizeTimeout, walk_size
    items: list[dict] = []
    deadline = time.monotonic() + SIZE_BUDGET_S
    measured: dict[tuple, int] = {}
    seen: set[tuple] = set()
    for trash, top in dirs:
        try:
            names = os.listdir(os.path.join(trash, "files"))
        except OSError:
            continue
        for name in names:
            path = os.path.join(trash, "files", name)
            try:
                st = os.lstat(path)
            except OSError:
                continue
            orig, deleted = parse_info(_info_path(trash, name), top)
            size = None
            if sizes:
                key = (path, st.st_dev, st.st_ino, st.st_mtime_ns)
                seen.add(key)
                with _sizes_lock:
                    size = _sizes.get(key)
                    later = key in _later_keys
                if size is None and not later and time.monotonic() < deadline:
                    try:
                        # The deadline also applies within a tree (E99), not only before each entry
                        size = walk_size(path, deadline=deadline)[0]
                    except SizeTimeout:
                        size = None
                if size is not None:
                    measured[key] = size
                elif not later:
                    _measure_later(key, path)
            items.append({"id": path, "name": os.path.basename(orig) if orig else name, "orig": orig,
                          "deleted": deleted or st.st_mtime, "size": size, "dir": stat.S_ISDIR(st.st_mode)})
    if sizes:
        with _sizes_lock:                       # keep only what still exists
            kept = {k: v for k, v in _sizes.items() if k in seen}
            kept.update(measured)
            _sizes.clear()
            _sizes.update(kept)
    items.sort(key=lambda i: i["deleted"], reverse=True)
    return items


def _measure_later(key: tuple, path: str) -> None:
    """Measure the size of path without a deadline in the background (read-only, follows no link)."""
    global _later_running
    with _sizes_lock:
        if key in _later_keys:
            return
        _later_keys.add(key)
        _later.append((key, path))
        if _later_running:                      # the running thread takes it along
            return
        _later_running = True
    try:
        threading.Thread(target=_measure_queue, name="couch-trash-size", daemon=True).start()
    except RuntimeError:                        # no more thread possible: again on the next opening
        with _sizes_lock:
            _later_running = False
            _later.clear()
            _later_keys.clear()


def _measure_queue() -> None:
    global _later_running
    from .files import walk_size
    while True:
        with _sizes_lock:
            if not _later:
                _later_running = False          # under the lock: nothing is left unmeasured
                return
            key, path = _later.pop(0)
        size = None
        try:
            st = os.lstat(path)
            if (path, st.st_dev, st.st_ino, st.st_mtime_ns) == key:     # meanwhile gone or replaced: nothing
                size = walk_size(path)[0]
        except Exception:  # noqa: BLE001 – the thread must never die with _later_running set
            size = None
        with _sizes_lock:
            if size is not None:
                _sizes[key] = size
            _later_keys.discard(key)


def _forget_size(path: str) -> None:
    with _sizes_lock:
        for key in [k for k in _sizes if k[0] == path]:
            del _sizes[key]


def locate(item_id: object, dirs: list[tuple[str, str | None]]) -> tuple[str, str | None, str] | None:
    """(trash, top folder, name) if item_id lies directly in files/ of a trash."""
    if not isinstance(item_id, str) or not os.path.isabs(item_id):
        return None
    folder, name = os.path.split(item_id)
    if not name or name in (".", ".."):
        return None
    real = os.path.realpath(folder)
    for trash, top in dirs:
        if real == os.path.realpath(os.path.join(trash, "files")):
            return trash, top, name
    return None


def restore(item_id: str, dirs: list[tuple[str, str | None]]) -> str:
    """Puts the entry back in its old place. Returns the new path; raises ValueError/OSError."""
    from .files import rename_free
    where = locate(item_id, dirs)
    if where is None or not os.path.lexists(item_id):
        raise ValueError(TEXT_GONE)
    trash, top, name = where
    orig, _deleted = parse_info(_info_path(trash, name), top)
    if not orig:
        raise ValueError("This entry's original location is unknown.")
    parent = os.path.dirname(orig)
    os.makedirs(parent, exist_ok=True)
    # the same trash lies on the same drive; never over something that has arisen there in the meantime
    target = rename_free(item_id, parent, os.path.basename(orig))
    _unlink_quiet(_info_path(trash, name))
    return target


def delete(item_id: str, dirs: list[tuple[str, str | None]]) -> None:
    """Deletes the entry permanently. Raises ValueError/OSError; what is not gone by then, stays."""
    from .installer import trash as own
    where = locate(item_id, dirs)
    if where is None:
        raise ValueError(TEXT_GONE)
    trash, _top, name = where
    info = _info_path(trash, name)
    _forget_size(item_id)                       # even a half attempt changes the size
    try:
        st = os.lstat(item_id)
    except FileNotFoundError:
        _unlink_quiet(info)                     # only the description was still there
        return
    if stat.S_ISDIR(st.st_mode):
        path = item_id
        if name.startswith("."):
            # remove_own_dir does not touch hidden folders: first rename visibly. The
            # .trashinfo moves along (E99): if the folder is left half there, it still appears under
            # its name in the list and can be put back (before: "alter Ort unbekannt")
            hidden = "vorbis-loeschen-" + uuid.uuid4().hex[:10]
            moved_info = _rename_quiet(info, _info_path(trash, hidden))
            path = os.path.join(trash, "files", hidden)
            try:
                os.rename(item_id, path)
            except OSError:
                if moved_info:
                    _rename_quiet(_info_path(trash, hidden), info)
                raise
            if moved_info:
                info = _info_path(trash, hidden)
        try:
            own.remove_own_dir(path)
        except own.Refuse as e:
            raise ValueError(e.message) from None
    else:
        os.unlink(item_id)
    _unlink_quiet(info)


def _unlink_quiet(path: str) -> None:
    try:
        os.unlink(path)
    except OSError:
        pass


def _rename_quiet(src: str, dst: str) -> bool:
    try:
        os.rename(src, dst)
        return True
    except OSError:
        return False
