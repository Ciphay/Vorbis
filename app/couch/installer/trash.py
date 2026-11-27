"""Trash and deletion for archive installs (blueprint E17, review finding 5).

This is the ONLY place in the product allowed to remove folders RECURSIVELY (SAFETY.md
rule 13: purge, remove_own_dir; the explorer, the system trash, the prefix copy and the
updates call remove_own_dir) and to move installs into the own trash. Single files
are otherwise removed only by places that know exactly their own file (E99), e.g. files.py
(own partial copies), xdgtrash.delete (trash entries), fetcher._drop_part (own .part)
as well as own temp files, markers and credentials.
On 2026-10-12 an rm -rf through a mount destroyed 88 GB of game files.
Therefore the following applies here without exception:

  * Only a folder is touched that lies DIRECTLY in the games folder and contains our marker file
    (.couch-install.json) with the random value of the library entry. Foreign folders
    get one only after confirmation by the user with the full path (adopt_folder, E91).
    Only exception (E99): GOG games from the store lie one fixed level deeper, in
    <games folder>/GOG/<title> (STORE_LEVELS), likewise itch.io games in <games folder>/itch.io/<title>
    (E100). Only for entries with archive "GOG" or "itch.io", only exactly this level, with all
    checks also for the folder of the level itself and a marker that names the entry by name
    (entry_id).
  * "Delete" (delete_install) is only a rename to <games folder>/.couch-trash/<id>-<time>:
    same filesystem, instant, reversible with restore(). Nothing is removed in the process.
  * to_xdg_trash (E102) puts a folder outside the games folder (a Proton version in
    compatibilitytools.d) into the system trash by rename, with the same checks;
    restoring or removing it for good only via the explorer's trash (xdgtrash).
  * Only purge() removes for good, and only from the trash. It works via
    directory descriptors: symlinks are removed as an entry and never followed, every
    device or mount boundary aborts, the rest stays in place.
  * Prefixes and savegames are not in the games folder and are never touched here.
  * Every deviation is a refusal with a German reason. It is better to leave something in place.

Layout of the file: first small building blocks, each of which checks exactly one thing, then the
public functions that call these building blocks in order (numbered steps).

Standard library only, no imports from the rest of the project. All functions touch the disk
and are therefore blocking; they belong in a thread, not in the GLib loop.
"""
from __future__ import annotations

import ctypes
import errno
import json
import os
import re
import stat
import time
from typing import Callable

from .. import jsontext

MARKER_NAME = ".couch-install.json"   # lies in every game folder installed by us
TRASH_DIR = ".couch-trash"            # trash, directly in the games folder
STAGING_PREFIX = ".couch-staging-"    # staging folder of the extractor, directly in the games folder
STAGING_MARKER = ".couch-staging"     # file in the staging folder, content = its random value
MARKER_MAX_BYTES = 256 * 1024
# Fixed store levels (E99): archive of the library entry -> folder directly in the games folder in which
# the store puts its games. Never deeper, never another name.
STORE_LEVELS = {"GOG": "GOG", "itch.io": "itch.io"}

TOKEN_RE = re.compile(r"^[0-9a-f]{32}$")
ENTRY_ID_RE = re.compile(r"^local:([0-9a-f][0-9a-f-]{7,35})$")
TRASH_ID_RE = re.compile(r"^[0-9a-f][0-9a-f-]{7,35}-\d{8}T\d{6}(-[2-9])?$")
STAGING_NAME_RE = re.compile(r"^" + re.escape(STAGING_PREFIX) + r"([0-9a-f]{32})$")

# Open folders: never follow a symlink. Open files: additionally never hang on a FIFO.
_DIR_FLAGS = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC
_FILE_FLAGS = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC
_RENAME_NOREPLACE = 1                 # flag for renameat2(2)

Mounts = Callable[[], list]


class Refuse(Exception):
    """Refusal. message is a German sentence for the UI, code a fixed short identifier."""

    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code
        self.message = message

    def result(self) -> dict:
        return {"ok": False, "code": self.code, "message": self.message}


# ====================================================================== Building blocks

def read_mounts() -> list:
    """All mount points this process sees (field 5 of each line in /proc/self/mountinfo)."""
    points = []
    with open("/proc/self/mountinfo", encoding="utf-8", errors="surrogateescape") as fh:
        for line in fh:
            fields = line.split(" ")
            if len(fields) > 4:
                # spaces and the like appear there as an octal sequence (\040)
                points.append(re.sub(r"\\([0-7]{3})", lambda m: chr(int(m.group(1), 8)), fields[4]))
    return points


def _mount_id(fd: int) -> int:
    """Identifier of the mount an open descriptor belongs to.

    Unlike st_dev it also distinguishes bind mounts of the same filesystem."""
    with open("/proc/self/fdinfo/%d" % fd, encoding="ascii") as fh:
        for line in fh:
            if line.startswith("mnt_id:"):
                return int(line.split()[1])
    raise Refuse("no-mount-id", "Can't determine the folder's mount.")


def _refuse_mounts_below(real: str, mounts: Mounts | None) -> None:
    """Refuses if real itself is a mount point or one lies below it."""
    try:
        points = list((mounts or read_mounts)())
    except OSError:
        raise Refuse("mounts-unknown", "The list of mounts can't be read. Nothing will be moved or deleted.")
    for point in points:
        if point == real or str(point).startswith(real + "/"):
            raise Refuse("mount-inside", "A drive is mounted in this folder (%s). It won't be touched." % point)


def _split_path(path) -> tuple:
    """Splits an absolute path, purely as text, into (parent folder, last component).

    Refuses empty and relative paths, "/" and every path with "..". Does not touch the disk."""
    if not isinstance(path, str) or path.strip() == "":
        raise Refuse("empty-path", "No folder was specified.")
    if "\0" in path or not path.startswith("/"):
        raise Refuse("bad-path", "The given folder isn't a full path.")
    parts = [p for p in path.split("/") if p not in ("", ".")]
    if ".." in parts:
        raise Refuse("dotdot", "The path contains “..” and won't be touched.")
    if not parts:
        raise Refuse("is-root", "The root directory “/” is never touched.")
    return "/" + "/".join(parts[:-1]), parts[-1]


# Where a games folder must never lie (resolved paths): system folders, runtime and
# memory folders (lesson of 2026-10-12), temp folders. /run/media/<user>/… remains allowed.
_SYSTEM_ROOTS = ("/proc", "/sys", "/dev", "/etc", "/usr", "/boot", "/bin", "/sbin", "/lib", "/lib64",
                 "/var/lib", "/var/log", "/var/cache")
_TEMP_ROOTS = ("/tmp", "/var/tmp")


def root_refusal(games_root) -> str | None:
    """The ONE rule for which folder may be a games folder (installer and trash both ask
    here, so the installer never creates anything the trash may not remove again).
    None = allowed, otherwise a German sentence. Touches the disk only via realpath."""
    if not isinstance(games_root, str) or not games_root.startswith("/") or "\0" in games_root:
        return "No valid games folder is set."
    real = os.path.realpath(games_root)
    bad = "The configured games folder (%s) isn't allowed for this." % real
    home = os.path.realpath(os.path.expanduser("~"))
    test_root = os.environ.get("COUCH_TEST_ROOT")

    def under(roots) -> bool:
        return any(real == r or real.startswith(r + "/") for r in roots)

    if real == "/" or real.count("/") < 2:             # "/" and folders directly below it
        return bad
    if real == home or home.startswith(real + "/"):    # the home or something above it
        return bad
    if real.startswith(home + "/") and any(p.startswith(".") for p in real[len(home) + 1:].split("/")):
        return bad                                     # ~/.config, ~/.local/share/Steam …
    if under(_SYSTEM_ROOTS):
        return bad
    if under(("/run",)) and not under(("/run/media",)):
        return bad                                     # /run/user/<uid> (runtime folder, tmpfs)
    if under(_TEMP_ROOTS) and not test_root:
        # Lives in memory or gets cleaned up. In test mode everything lies in the sandbox under /tmp;
        # what lies outside it is rejected by the test mode rule with its own sentence
        return bad
    return None


def _open_root(games_root) -> tuple:
    """Opens the games folder. Returns: (resolved path, descriptor, fstat).

    The caller closes the descriptor. Refuses roots that can never be a games folder."""
    if not isinstance(games_root, str) or not games_root.startswith("/") or "\0" in games_root:
        raise Refuse("no-root", "No valid games folder is set.")
    real = os.path.realpath(games_root)
    refusal = root_refusal(games_root)
    if refusal is not None:
        raise Refuse("bad-root", refusal)
    test_root = os.environ.get("COUCH_TEST_ROOT")
    if test_root and not real.startswith(os.path.realpath(test_root) + "/"):
        # Test mode: never touch the user's real disk, not even with default settings
        raise Refuse("test-mode", "Test mode: the games folder (%s) is outside the test folder." % real)
    try:
        fd = os.open(real, _DIR_FLAGS)
    except OSError:
        raise Refuse("root-missing", "The games location isn't mounted (%s)." % games_root)
    return real, fd, os.fstat(fd)


def _open_child_dir(parent_fd: int, name: str, parent_st: os.stat_result) -> tuple:
    """Opens the subfolder name of the folder behind parent_fd. Returns: (descriptor, fstat).

    Refuses symlinks, anything that is not an own real folder, and every device or
    mount boundary between parent and subfolder."""
    try:
        st = os.stat(name, dir_fd=parent_fd, follow_symlinks=False)   # lstat: the entry itself
    except FileNotFoundError:
        raise Refuse("missing", "The folder “%s” doesn't exist." % name)
    if stat.S_ISLNK(st.st_mode):
        raise Refuse("symlink", "“%s” is a link (symlink), not a real folder. It won't be touched." % name)
    if not stat.S_ISDIR(st.st_mode):
        raise Refuse("not-a-dir", "“%s” is not a folder." % name)
    if st.st_uid != os.getuid():
        raise Refuse("foreign-owner", "“%s” belongs to another user." % name)
    if st.st_dev != parent_st.st_dev:
        raise Refuse("other-filesystem", "“%s” is on a different file system than the games folder." % name)
    fd = os.open(name, _DIR_FLAGS, dir_fd=parent_fd)
    try:
        opened = os.fstat(fd)
        if (opened.st_dev, opened.st_ino) != (st.st_dev, st.st_ino):
            raise Refuse("changed", "“%s” changed during the check." % name)
        if _mount_id(fd) != _mount_id(parent_fd):
            raise Refuse("mount-inside", "“%s” is itself a mount point and won't be touched." % name)
    except BaseException:
        os.close(fd)
        raise
    return fd, opened


def _read_file(dir_fd: int, name: str, limit: int) -> bytes:
    """Reads a small regular file from the folder behind dir_fd (no symlink, no FIFO)."""
    fd = os.open(name, _FILE_FLAGS, dir_fd=dir_fd)
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode) or st.st_size > limit:
            raise Refuse("marker-invalid", "“%s” is not a valid marker file." % name)
        data = b""
        while len(data) <= limit:
            chunk = os.read(fd, limit + 1 - len(data))
            if not chunk:
                break
            data += chunk
        return data
    finally:
        os.close(fd)


def _read_marker_fd(dir_fd: int) -> dict:
    """Reads the marker file of the folder behind dir_fd. Refuses if it is missing or invalid."""
    try:
        raw = _read_file(dir_fd, MARKER_NAME, MARKER_MAX_BYTES)
    except OSError:
        raise Refuse("marker-missing", "This folder is missing the console's marker file. It wasn't installed by "
                                       "the console and won't be touched.")
    try:
        marker = json.loads(raw.decode("utf-8"))
    except ValueError:
        raise Refuse("marker-invalid", "The marker file in this folder is damaged.")
    if not isinstance(marker, dict) or not _is_token(marker.get("token")):
        raise Refuse("marker-invalid", "The marker file in this folder is incomplete.")
    return marker


def read_marker(folder: str) -> dict:
    """Read the marker file of a game folder (read-only). Raises Refuse if there is no valid one."""
    try:
        fd = os.open(folder, _DIR_FLAGS)
    except OSError:
        raise Refuse("missing", "The folder doesn't exist or isn't a real folder.")
    try:
        return _read_marker_fd(fd)
    finally:
        os.close(fd)


def _is_token(value) -> bool:
    return isinstance(value, str) and TOKEN_RE.match(value) is not None


def _refuse_other_filesystem(marker: dict, dir_fd: int, dir_st: os.stat_result) -> None:
    """The folder must lie on the filesystem on which it was created.

    The marker records st_dev and the filesystem identifier (statvfs f_fsid). The device number
    of a USB/LVM drive can change after a reboot, the identifier (derived from the UUID
    on ext4 and btrfs) cannot. Therefore: if an identifier is recorded, it must match;
    only if there is none (0, e.g. NTFS over FUSE) does the device number decide."""
    recorded_fsid, recorded_dev = marker.get("fsid"), marker.get("st_dev")
    current_fsid = os.fstatvfs(dir_fd).f_fsid
    if isinstance(recorded_fsid, int) and not isinstance(recorded_fsid, bool) and recorded_fsid != 0 and current_fsid != 0:
        same = recorded_fsid == current_fsid
    else:
        same = isinstance(recorded_dev, int) and not isinstance(recorded_dev, bool) and recorded_dev == dir_st.st_dev
    if not same:
        raise Refuse("filesystem-changed", "This folder is no longer on the file system it was installed on. It "
                                           "won't be touched.")


def _open_trash(root_fd: int, root_st: os.stat_result, create: bool) -> tuple:
    """Opens <games folder>/.couch-trash, creates it if create=True. Returns: (descriptor, fstat)."""
    try:
        os.stat(TRASH_DIR, dir_fd=root_fd, follow_symlinks=False)
    except FileNotFoundError:
        if not create:
            raise Refuse("not-in-trash", "The Trash is empty.")
        os.mkdir(TRASH_DIR, 0o700, dir_fd=root_fd)
    return _open_child_dir(root_fd, TRASH_DIR, root_st)


def _write_new_file(dir_fd: int, name: str, data: bytes) -> None:
    """Creates a new file. Fails if the name already exists (nothing is overwritten)."""
    fd = os.open(name, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600, dir_fd=dir_fd)
    with os.fdopen(fd, "wb") as fh:
        fh.write(data)
        fh.flush()
        os.fsync(fh.fileno())


def _unlink_file(dir_fd: int, name: str) -> None:
    """Removes a single regular file (our companion files in the trash). Never a folder."""
    try:
        st = os.stat(name, dir_fd=dir_fd, follow_symlinks=False)
    except FileNotFoundError:
        return
    if not stat.S_ISREG(st.st_mode):
        raise Refuse("not-a-file", "“%s” is not a regular file and stays where it is." % name)
    os.unlink(name, dir_fd=dir_fd)


def _exists(dir_fd: int, name: str) -> bool:
    try:
        os.stat(name, dir_fd=dir_fd, follow_symlinks=False)
        return True
    except FileNotFoundError:
        return False


def rename_noreplace(src: str, dst: str, *, src_dir_fd: int | None = None, dst_dir_fd: int | None = None) -> None:
    """rename that never replaces anything: renameat2(2) with RENAME_NOREPLACE.

    If the target already exists (even as an empty folder or symlink), it raises FileExistsError.
    A rename only moves the directory entry; it copies and deletes no data."""
    at_fdcwd = -100
    src_fd = at_fdcwd if src_dir_fd is None else src_dir_fd
    dst_fd = at_fdcwd if dst_dir_fd is None else dst_dir_fd
    libc = ctypes.CDLL(None, use_errno=True)
    renameat2 = getattr(libc, "renameat2", None)
    if renameat2 is not None:
        renameat2.argtypes = [ctypes.c_int, ctypes.c_char_p, ctypes.c_int, ctypes.c_char_p, ctypes.c_uint]
        renameat2.restype = ctypes.c_int
        if renameat2(src_fd, os.fsencode(src), dst_fd, os.fsencode(dst), _RENAME_NOREPLACE) == 0:
            return
        err = ctypes.get_errno()
        if err not in (errno.EINVAL, errno.ENOSYS):
            raise OSError(err, os.strerror(err), dst)
    # This filesystem does not know the flag (e.g. FUSE): check first, then rename normally.
    try:
        os.stat(dst, dir_fd=dst_dir_fd, follow_symlinks=False)
    except FileNotFoundError:
        os.rename(src, dst, src_dir_fd=src_dir_fd, dst_dir_fd=dst_dir_fd)
        return
    raise FileExistsError(errno.EEXIST, os.strerror(errno.EEXIST), dst)


def _remove_tree(dir_fd: int, dev: int, mount_id: int, keep: str | None = None,
                 tick: Callable[[], None] | None = None) -> None:
    """Empties the folder behind dir_fd. The folder itself stays.

    Rules: Everything that is not a folder (file, symlink, FIFO) is removed as an entry; a
    symlink is therefore never followed, its target stays untouched. A subfolder is entered only
    if it lies on the same device AND in the same mount as the root. Every deviation
    raises Refuse or OSError; whatever has not been removed by then stays in place.
    keep: a top-level name that stays (the marker, so that a second attempt
    still recognizes the folder as ours).
    tick: is called BEFORE each removed entry (progress). If it raises Refuse, removal
    stops there (abort when the console quits); the rest stays in place."""
    for name in os.listdir(dir_fd):
        if name == keep:
            continue
        st = os.stat(name, dir_fd=dir_fd, follow_symlinks=False)      # lstat
        if not stat.S_ISDIR(st.st_mode):
            if tick is not None:
                tick()
            os.unlink(name, dir_fd=dir_fd)                            # removes the entry, never a target
            continue
        if st.st_dev != dev:
            raise Refuse("mount-inside", "There's another file system inside (%s). Stopped; the rest stays where it is." % name)
        fd = os.open(name, _DIR_FLAGS, dir_fd=dir_fd)
        try:
            opened = os.fstat(fd)
            if (opened.st_dev, opened.st_ino) != (st.st_dev, st.st_ino):
                raise Refuse("changed", "“%s” changed while being deleted. Stopped." % name)
            if _mount_id(fd) != mount_id:
                raise Refuse("mount-inside", "There's a mount point inside (%s). Stopped; the rest stays where it is." % name)
            os.fchmod(fd, 0o700)        # archives can contain read-only folders
            _remove_tree(fd, dev, mount_id, tick=tick)
        finally:
            os.close(fd)
        if tick is not None:
            tick()
        os.rmdir(name, dir_fd=dir_fd)   # fails if something is still inside


def _sum_tree(dir_fd: int, dev: int, value: Callable[[os.stat_result], int]) -> int:
    """Sum of value(lstat) over all entries below dir_fd (files, links and folders). Read-only;
    follows no symlink and does not leave the device (same boundaries as _remove_tree)."""
    total = 0
    for name in os.listdir(dir_fd):
        try:
            st = os.stat(name, dir_fd=dir_fd, follow_symlinks=False)
        except OSError:
            continue
        total += value(st)
        if stat.S_ISDIR(st.st_mode) and st.st_dev == dev:
            try:
                fd = os.open(name, _DIR_FLAGS, dir_fd=dir_fd)
            except OSError:
                continue
            try:
                total += _sum_tree(fd, dev, value)
            finally:
                os.close(fd)
    return total


def _count_tree(dir_fd: int, dev: int) -> int:
    """Number of entries below dir_fd (as many as tick() calls _remove_tree makes)."""
    return _sum_tree(dir_fd, dev, lambda st: 1)


def _size_tree(dir_fd: int, dev: int) -> int:
    """Space used below dir_fd in bytes (st_blocks, as du does)."""
    return _sum_tree(dir_fd, dev, lambda st: st.st_blocks * 512)


def _store_level(entry: dict, parent: str, real_root: str) -> str | None:
    """Where the folder may lie: None = directly in the games folder, otherwise the name of the fixed store level
    (E99) it lies in. Purely as text via realpath; descriptors are used only afterwards.
    Refuses every other place."""
    real_parent = os.path.realpath(parent)
    if real_parent == real_root:
        return None
    archive = entry.get("archive")
    level = STORE_LEVELS.get(archive) if isinstance(archive, str) else None
    if level is not None and real_parent == real_root + "/" + level:
        return level
    raise Refuse("not-direct-child", "The folder isn't directly in the games folder (%s) and won't be touched." % real_root)


def _guarded(fn: Callable[[], dict], failure: str) -> dict:
    """Runs fn and turns every refusal and every disk error into a result with a reason."""
    try:
        return fn()
    except Refuse as refuse:
        return refuse.result()
    except (OSError, RecursionError, TypeError, ValueError) as exc:
        # disk error, tree too deep, or an entry that cannot be stored as JSON
        detail = exc.strerror if isinstance(exc, OSError) and exc.strerror else type(exc).__name__
        return {"ok": False, "code": "os-error", "message": "%s (%s)" % (failure, detail)}


# ====================================================================== Delete = into the trash

def delete_install(entry: dict, games_root: str, *, mounts: Mounts | None = None,
                   now: Callable[[], float] | None = None) -> dict:
    """Moves an archive install into the trash. Blocking.

    entry: library entry {"id": "local:<uuid>", "install_dir": ..., "marker": <random value>, ...}.
    Returns: {"ok": True, "trash_id", "path", "message"} or {"ok": False, "code", "message"}.
    Nothing is deleted: exactly one rename within the games folder."""
    return _guarded(lambda: _delete_install(entry, games_root, mounts, now or time.time),
                    "The game couldn't be moved to the Trash.")


def _delete_install(entry, games_root, mounts, now) -> dict:
    # 1 The entry: only own archive installs, with random value and folder
    if not isinstance(entry, dict):
        raise Refuse("bad-entry", "The Library entry is invalid.")
    match = ENTRY_ID_RE.match(entry.get("id")) if isinstance(entry.get("id"), str) else None
    if match is None:
        raise Refuse("not-local", "Only games the console installed itself from an archive can be deleted.")
    token = entry.get("marker")
    if not _is_token(token):
        raise Refuse("no-token", "No marker is saved for this game. It won't be touched.")

    # 2 The path, purely as text: not empty, not "/", absolute, without ".."; no hidden name
    parent, name = _split_path(entry.get("install_dir"))
    if name.startswith("."):
        raise Refuse("hidden", "Hidden folders are left untouched.")

    # 3 The games folder (resolved, opened)
    real_root, root_fd, root_st = _open_root(games_root)
    level_fd = None
    try:
        # 4 The folder is not the games folder itself and lies directly in it (or in the fixed
        #   store level of its shop, E99)
        if os.path.realpath(parent + "/" + name) == real_root:
            raise Refuse("is-games-root", "The games folder itself is never deleted.")
        level = _store_level(entry, parent, real_root)

        # 4a The store level itself: real own folder, no symlink, same device, same
        #    mount as the games folder (same check as for every game folder)
        parent_fd, parent_st = root_fd, root_st
        if level is not None:
            level_fd, level_st = _open_child_dir(root_fd, level, root_st)
            parent_fd, parent_st = level_fd, level_st
        rel = (level + "/" + name) if level is not None else name

        # 5 lstat and opening via the descriptor of the parent folder: real own folder,
        #   no symlink, same device, same mount. From here on only (parent_fd, name) applies.
        item_fd, item_st = _open_child_dir(parent_fd, name, parent_st)
        try:
            # 6 The resolved path stays below the games folder (double seam with steps 4 and 5)
            real_item = os.path.realpath(real_root + "/" + rel)
            if real_item != real_root + "/" + rel:
                raise Refuse("escapes-root", "The folder leads outside the games folder and won't be touched.")

            # 7 Marker file in the folder: present, valid, random value equal to the entry's;
            #   in a store level it must also name exactly this entry
            marker = _read_marker_fd(item_fd)
            if marker["token"] != token:
                raise Refuse("marker-mismatch", "The marker file in the folder doesn't belong to this Library "
                                                "entry. The folder won't be touched.")
            if level is not None and marker.get("entry_id") != entry.get("id"):
                raise Refuse("marker-mismatch", "The marker file in the folder names a different game. The folder won't be touched.")

            # 8 Same filesystem as when it was created
            _refuse_other_filesystem(marker, item_fd, item_st)

            # 9 No mount in or below the folder
            _refuse_mounts_below(real_item, mounts)

            # 10 Open the trash (create if needed) and pick a free name
            trash_fd, _trash_st = _open_trash(root_fd, root_st, create=True)
            try:
                stamp = time.strftime("%Y%m%dT%H%M%S", time.localtime(now()))
                trash_id = "%s-%s" % (match.group(1), stamp)
                for suffix in ("", "-2", "-3", "-4", "-5", "-6", "-7", "-8", "-9"):
                    if not _exists(trash_fd, trash_id + suffix) and not _exists(trash_fd, trash_id + suffix + ".json"):
                        trash_id += suffix
                        break
                else:
                    raise Refuse("trash-busy", "There's already an entry with this name in the Trash. Please try again in a moment.")

                # 11 Companion file with everything restore() needs (first, so that no folder ever lies in the trash without it)
                info = {"version": 1, "trash_id": trash_id, "name": name, "token": token,
                        "title": str(entry.get("title") or name), "deleted": now(), "entry": entry}
                if level is not None:
                    info["level"] = level           # restore() puts it back there
                _write_new_file(trash_fd, trash_id + ".json", jsontext.dumps(info, indent=1).encode("utf-8"))

                # 12 The only intervention: rename on the same filesystem, never replaces anything
                try:
                    rename_noreplace(name, trash_id, src_dir_fd=parent_fd, dst_dir_fd=trash_fd)
                except BaseException:
                    _unlink_file(trash_fd, trash_id + ".json")
                    raise

                # 13 Post-check: the trash holds exactly the folder that was checked. Otherwise move it back.
                moved = os.stat(trash_id, dir_fd=trash_fd, follow_symlinks=False)
                if (moved.st_dev, moved.st_ino) != (item_st.st_dev, item_st.st_ino):
                    rename_noreplace(trash_id, name, src_dir_fd=trash_fd, dst_dir_fd=parent_fd)
                    _unlink_file(trash_fd, trash_id + ".json")
                    raise Refuse("changed", "The folder changed while being moved. Nothing was changed.")
            finally:
                os.close(trash_fd)
        finally:
            os.close(item_fd)
    finally:
        if level_fd is not None:
            os.close(level_fd)
        os.close(root_fd)
    return {"ok": True, "trash_id": trash_id, "path": "%s/%s/%s" % (real_root, TRASH_DIR, trash_id),
            "message": "“%s” was moved to the Trash." % info["title"]}


# ====================================================================== Keeping an own game folder open (E132)

def open_own_dir(entry: dict, games_root: str, *, mounts: Mounts | None = None) -> tuple:
    """Opens the game folder of an own entry, checked READ-ONLY, so that another part can put an own
    file in it (E132: trailer in <game folder>/.vorbis-trailer, goes into the trash along with it on uninstall).

    Same checks as delete_install steps 1 to 9: entry local:<uuid> with random value, folder directly in the
    games folder (or in its store level), real own folder, no link, same device and same
    mount, marker with the entry's random value (in a store level also with its entry_id), same
    filesystem as when it was created, no mount inside. Changes nothing.
    → (descriptor of the folder, resolved path); the caller closes the descriptor. Raises Refuse."""
    if not isinstance(entry, dict):
        raise Refuse("bad-entry", "The Library entry is invalid.")
    if ENTRY_ID_RE.match(entry.get("id") if isinstance(entry.get("id"), str) else "") is None:
        raise Refuse("not-local", "Only games the console installed itself.")
    token = entry.get("marker")
    if not _is_token(token):
        raise Refuse("no-token", "No marker is stored for this game.")
    parent, name = _split_path(entry.get("install_dir"))
    if name.startswith("."):
        raise Refuse("hidden", "Hidden folders are left untouched.")
    real_root, root_fd, root_st = _open_root(games_root)
    level_fd = None
    item_fd = None
    try:
        if os.path.realpath(parent + "/" + name) == real_root:
            raise Refuse("is-games-root", "The games folder itself doesn't belong to a game.")
        level = _store_level(entry, parent, real_root)
        parent_fd, parent_st = root_fd, root_st
        if level is not None:
            level_fd, level_st = _open_child_dir(root_fd, level, root_st)
            parent_fd, parent_st = level_fd, level_st
        rel = (level + "/" + name) if level is not None else name
        item_fd, item_st = _open_child_dir(parent_fd, name, parent_st)
        real_item = os.path.realpath(real_root + "/" + rel)
        if real_item != real_root + "/" + rel:
            raise Refuse("escapes-root", "The folder leads out of the games folder.")
        marker = _read_marker_fd(item_fd)
        if marker["token"] != token:
            raise Refuse("marker-mismatch", "The marker file in the folder doesn't belong to this library entry.")
        if level is not None and marker.get("entry_id") != entry.get("id"):
            raise Refuse("marker-mismatch", "The marker file in the folder names a different game.")
        _refuse_other_filesystem(marker, item_fd, item_st)
        _refuse_mounts_below(real_item, mounts)
        fd, item_fd = item_fd, None
        return fd, real_item
    finally:
        if item_fd is not None:
            os.close(item_fd)
        if level_fd is not None:
            os.close(level_fd)
        os.close(root_fd)


def open_own_subdir(dir_fd: int, name: str, create: bool = True) -> int:
    """Subfolder name (own, hidden name) in the checked folder behind dir_fd: create if needed, then open like
    every game folder (no link, own folder, same device, same mount). → descriptor."""
    if not name.startswith(".") or "/" in name or name in (".", ".."):
        raise Refuse("bad-name", "Only own hidden subfolders.")
    st = os.fstat(dir_fd)
    if create and not _exists(dir_fd, name):
        try:
            os.mkdir(name, 0o755, dir_fd=dir_fd)
        except FileExistsError:
            pass
    fd, _st = _open_child_dir(dir_fd, name, st)
    return fd


# ====================================================================== Games added by hand (E91)
# Games from the file explorer have no marker: the console did not create their folder.
# Such a folder is deleted only after the user has confirmed it on screen with the full path.
# Then it gets our marker (adopt_folder), and the same route applies as for own
# installs (delete_install). A folder with a foreign marker is never adopted.

def foreign_folder(install_dir, games_root) -> str:
    """The folder directly in the games folder that contains install_dir (resolved). Read-only.

    Raises Refuse if install_dir is not in the games folder, is the games folder itself
    or the folder is hidden (.couch-trash, staging folder of the extractor …)."""
    _split_path(install_dir)
    real_root, root_fd, _root_st = _open_root(games_root)
    os.close(root_fd)
    real = os.path.realpath(install_dir)
    if real == real_root:
        raise Refuse("is-games-root", "The game is directly in the games folder. That folder is never deleted.")
    if not real.startswith(real_root + "/"):
        raise Refuse("outside-root", "The game isn't in the games folder (%s). Its folder won't be touched." % real_root)
    name = real[len(real_root) + 1:].split("/", 1)[0]
    if name.startswith("."):
        raise Refuse("hidden", "Hidden folders are left untouched.")
    return real_root + "/" + name


def adopt_folder(folder: str, games_root: str, token: str, fields: dict | None = None, *,
                 mounts: Mounts | None = None) -> dict:
    """Puts our marker into a foreign game folder directly in the games folder. Blocking.

    Call only after the user confirmed exactly this path. Checks like delete_install: real
    own folder, no symlink, same filesystem, no mount inside. If a marker file
    is already there, nothing is written.
    → {"ok": True, "marker"} or {"ok": False, "code", "message"}."""
    return _guarded(lambda: _adopt_folder(folder, games_root, token, fields or {}, mounts),
                    "The folder couldn't be prepared.")


def _adopt_folder(folder, games_root, token, fields, mounts) -> dict:
    if not _is_token(token):
        raise Refuse("no-token", "No marker is written without a random token.")
    parent, name = _split_path(folder)
    if name.startswith("."):
        raise Refuse("hidden", "Hidden folders are left untouched.")
    real_root, root_fd, root_st = _open_root(games_root)
    try:
        if os.path.realpath(parent) != real_root or real_root + "/" + name == real_root:
            raise Refuse("not-direct-child", "The folder isn't directly in the games folder (%s) and won't be touched." % real_root)
        item_fd, _item_st = _open_child_dir(root_fd, name, root_st)
        try:
            if os.path.realpath(real_root + "/" + name) != real_root + "/" + name:
                raise Refuse("escapes-root", "The folder leads outside the games folder and won't be touched.")
            if _exists(item_fd, MARKER_NAME):
                raise Refuse("marker-present", "This folder already has a marker file. It won't be touched.")
            _refuse_mounts_below(real_root + "/" + name, mounts)
            st = os.fstat(item_fd)
            marker = dict(fields, token=token, adopted=True, st_dev=st.st_dev, fsid=os.fstatvfs(item_fd).f_fsid)
            _write_new_file(item_fd, MARKER_NAME, jsontext.dumps(marker, indent=1).encode("utf-8"))
        finally:
            os.close(item_fd)
    finally:
        os.close(root_fd)
    return {"ok": True, "marker": marker}


def drop_adopted_marker(folder: str, token: str) -> None:
    """Takes a marker from adopt_folder out again (the move failed afterwards).
    Only ours, with exactly this random value; everything else stays in place."""
    try:
        fd = os.open(folder, _DIR_FLAGS)
    except OSError:
        return
    try:
        marker = _read_marker_fd(fd)
        if marker.get("token") == token and marker.get("adopted") is True:
            _unlink_file(fd, MARKER_NAME)
    except (Refuse, OSError):
        pass
    finally:
        os.close(fd)


# ====================================================================== Trash: view, restore

def list_trash(games_root: str) -> list:
    """Entries of the trash, newest first. Read-only, blocking.

    Per entry: {"trash_id", "title", "name", "deleted", "entry_id", "present", "purging"}."""
    try:
        _real_root, root_fd, root_st = _open_root(games_root)
    except Refuse:
        return []
    try:
        try:
            trash_fd, _trash_st = _open_trash(root_fd, root_st, create=False)
        except (Refuse, OSError):
            return []
        try:
            items = []
            for filename in os.listdir(trash_fd):
                trash_id = filename[:-5] if filename.endswith(".json") else ""
                if not TRASH_ID_RE.match(trash_id):
                    continue
                try:
                    info = _read_sidecar(trash_fd, trash_id)
                except (Refuse, OSError):
                    continue
                entry = info.get("entry") if isinstance(info.get("entry"), dict) else {}
                items.append({"trash_id": trash_id, "title": str(info.get("title") or info["name"]), "name": info["name"],
                              "deleted": info.get("deleted"), "entry_id": entry.get("id"),
                              "present": _exists(trash_fd, trash_id),
                              "purging": _exists(trash_fd, trash_id + ".purging")})
            items.sort(key=lambda item: item["deleted"] if isinstance(item["deleted"], (int, float)) else 0, reverse=True)
            return items
        finally:
            os.close(trash_fd)
    finally:
        os.close(root_fd)


def _read_sidecar(trash_fd: int, trash_id: str) -> dict:
    """Reads the companion file <trash_id>.json. Refuses if it is missing or does not belong to us."""
    try:
        raw = _read_file(trash_fd, trash_id + ".json", MARKER_MAX_BYTES)
        info = json.loads(raw.decode("utf-8"))
    except (OSError, ValueError):
        raise Refuse("not-in-trash", "This entry isn't in the Trash.")
    if (not isinstance(info, dict) or info.get("trash_id") != trash_id or not _is_token(info.get("token"))
            or not isinstance(info.get("name"), str)):
        raise Refuse("sidecar-invalid", "The details of this Trash entry are damaged. It's left in place.")
    return info


def _check_trash_id(trash_id) -> str:
    if not isinstance(trash_id, str) or not TRASH_ID_RE.match(trash_id):
        raise Refuse("bad-trash-id", "That's not a valid Trash entry.")
    return trash_id


def restore(trash_id: str, games_root: str, *, mounts: Mounts | None = None) -> dict:
    """Brings a folder from the trash back to its old place. Blocking.

    Returns: {"ok": True, "entry": <library entry>, "install_dir", "message"} or a refusal."""
    return _guarded(lambda: _restore(trash_id, games_root, mounts),
                    "The game couldn't be restored.")


def _restore(trash_id, games_root, mounts) -> dict:
    # 1 Identifier of the trash entry: fixed pattern, so never a path
    _check_trash_id(trash_id)
    # 2 Open games folder and trash
    real_root, root_fd, root_st = _open_root(games_root)
    try:
        trash_fd, trash_st = _open_trash(root_fd, root_st, create=False)
        try:
            # 3 Companion file: old name and random value
            info = _read_sidecar(trash_fd, trash_id)
            name = info["name"]
            if "/" in name or name in ("", ".", "..") or name.startswith(".") or "\0" in name:
                raise Refuse("sidecar-invalid", "The saved folder name is invalid. The entry stays in the Trash.")
            if _exists(trash_fd, trash_id + ".purging"):
                raise Refuse("purging", "This entry has already been partly deleted permanently and can't be restored.")
            # 4 The folder in the trash: real own folder with matching marker, without a mount
            item_fd, _item_st = _open_child_dir(trash_fd, trash_id, trash_st)
            try:
                if _read_marker_fd(item_fd)["token"] != info["token"]:
                    raise Refuse("marker-mismatch", "The folder in the Trash doesn't match its details. It's left in place.")
            finally:
                os.close(item_fd)
            _refuse_mounts_below("%s/%s/%s" % (real_root, TRASH_DIR, trash_id), mounts)
            # 5 Back to the old place: directly into the games folder or into its store level (E99),
            #   which is opened checked like every folder. Nothing may lie there; rename never replaces anything
            level = info.get("level")
            if level is not None and level not in STORE_LEVELS.values():
                raise Refuse("sidecar-invalid", "The saved location is invalid. The entry stays in the Trash.")
            dest_fd = root_fd
            if level is not None:
                try:
                    dest_fd, _level_st = _open_child_dir(root_fd, level, root_st)
                except Refuse as refuse:
                    raise Refuse("level-missing", "The folder %s in the games folder is missing or isn't a real "
                                                  "folder (%s). The entry stays in the Trash." % (level, refuse.message))
            try:
                rename_noreplace(trash_id, name, src_dir_fd=trash_fd, dst_dir_fd=dest_fd)
            except FileExistsError:
                raise Refuse("target-exists", "There's now a different folder “%s” in the games folder. The entry "
                                              "stays in the Trash." % name)
            finally:
                if dest_fd != root_fd:
                    os.close(dest_fd)
            # 6 Remove the companion file (a single own file)
            _unlink_file(trash_fd, trash_id + ".json")
        finally:
            os.close(trash_fd)
    finally:
        os.close(root_fd)
    entry = info.get("entry") if isinstance(info.get("entry"), dict) else None
    place = real_root + "/" + (level + "/" if level is not None else "") + name
    return {"ok": True, "entry": entry, "install_dir": place,
            "message": "“%s” was restored." % (info.get("title") or name)}


# ====================================================================== Remove for good

def purge(trash_id: str, games_root: str, *, mounts: Mounts | None = None,
          tick: Callable[[], None] | None = None) -> dict:
    """Removes a trash entry for good. Blocking, can take a while for large games.

    Never runs by itself on delete, only on explicit confirmation or via purge_expired().
    Returns: {"ok": True, "message"} or {"ok": False, "code", "message"}; on a refusal
    in the middle of a run the rest stays in the trash.
    tick: is called before each removed entry (progress, see count_item). If it raises
    Refuse, the run stops there; a later purge() continues at that point."""
    return _guarded(lambda: _purge(trash_id, games_root, mounts, tick),
                    "The Trash entry couldn't be removed completely. The rest is left in place.")


def count_item(trash_id: str, games_root: str) -> int | None:
    """Number of entries that purge() will remove for this trash entry (for the
    progress display). Read-only, blocking (one pass through the tree). None if the
    entry cannot be opened beyond doubt as ours (purge() then names the reason)."""
    return _measure_item(trash_id, games_root, lambda fd, st: _count_tree(fd, st.st_dev))


def item_size(trash_id: str, games_root: str) -> int | None:
    """Space in bytes that purge() frees for this trash entry (for the confirmation
    "Delete permanently"). Read-only, blocking (one pass through the tree). None if the
    entry cannot be opened beyond doubt as ours."""
    return _measure_item(trash_id, games_root, lambda fd, st: st.st_blocks * 512 + _size_tree(fd, st.st_dev))


def _measure_item(trash_id, games_root, measure: Callable[[int, os.stat_result], int]) -> int | None:
    """Opens a trash entry like purge() (identifier, games folder, trash, companion file,
    real own folder) and returns measure(descriptor, fstat). Read-only. None on any deviation."""
    try:
        _check_trash_id(trash_id)
        _real_root, root_fd, root_st = _open_root(games_root)
        try:
            trash_fd, trash_st = _open_trash(root_fd, root_st, create=False)
            try:
                _read_sidecar(trash_fd, trash_id)
                item_fd, item_st = _open_child_dir(trash_fd, trash_id, trash_st)
                try:
                    return measure(item_fd, item_st)
                finally:
                    os.close(item_fd)
            finally:
                os.close(trash_fd)
        finally:
            os.close(root_fd)
    except (Refuse, OSError, RecursionError):
        return None


def _purge(trash_id, games_root, mounts, tick=None) -> dict:
    # 1 Identifier: fixed pattern, never a path
    _check_trash_id(trash_id)
    # 2 Games folder and trash (both real own folders on the same device)
    real_root, root_fd, root_st = _open_root(games_root)
    try:
        trash_fd, trash_st = _open_trash(root_fd, root_st, create=False)
        try:
            # 3 Companion file must be there and name the random value
            info = _read_sidecar(trash_fd, trash_id)
            if not _exists(trash_fd, trash_id):
                # The folder is already gone (removed by hand): only clean up the own companion files
                _unlink_file(trash_fd, trash_id + ".purging")
                _unlink_file(trash_fd, trash_id + ".json")
                return {"ok": True, "trash_id": trash_id, "message": "The entry was already deleted."}
            # 4 The folder: directly in the trash, real own folder, no symlink, same mount
            item_fd, item_st = _open_child_dir(trash_fd, trash_id, trash_st)
            try:
                # 5 Marker in the folder belongs to the companion file
                if _read_marker_fd(item_fd)["token"] != info["token"]:
                    raise Refuse("marker-mismatch", "The folder in the Trash doesn't match its details. It's left in place.")
                # 6 No mount in or below the folder
                _refuse_mounts_below("%s/%s/%s" % (real_root, TRASH_DIR, trash_id), mounts)
                # 7 From now on the folder is incomplete: block restore()
                if not _exists(trash_fd, trash_id + ".purging"):
                    _write_new_file(trash_fd, trash_id + ".purging", b"")
                # 8 Remove contents; the marker stays until the very end
                _remove_tree(item_fd, item_st.st_dev, _mount_id(item_fd), keep=MARKER_NAME, tick=tick)
                _unlink_file(item_fd, MARKER_NAME)
            finally:
                os.close(item_fd)
            # 9 Remove the now empty folder and the two companion files
            os.rmdir(trash_id, dir_fd=trash_fd)
            _unlink_file(trash_fd, trash_id + ".purging")
            _unlink_file(trash_fd, trash_id + ".json")
        finally:
            os.close(trash_fd)
    finally:
        os.close(root_fd)
    return {"ok": True, "trash_id": trash_id, "message": "“%s” was permanently deleted." % (info.get("title") or info["name"])}


# Before this point in time (2026-01-01) couch did not exist: such an old deletion time comes from a
# wrongly running clock (empty CMOS battery) and is never removed for good by itself.
EARLIEST_DELETED = 1767225600.0


def expired(deleted, current: float, days: int) -> bool:
    """Is an entry expired by the wall clock? Only for a credible deletion time: not before
    EARLIEST_DELETED and not in the future (the clock ran ahead at deletion or runs behind now)."""
    if not isinstance(deleted, (int, float)) or isinstance(deleted, bool):
        return False
    if deleted < EARLIEST_DELETED or deleted > current:
        return False
    return current - deleted > days * 86400


def purge_expired(games_root: str, days: int, *, mounts: Mounts | None = None,
                  now: Callable[[], float] | None = None, tick: Callable[[], None] | None = None,
                  seen: dict | None = None, min_days_seen: int = 1) -> list:
    """Removes trash entries older than days days. days < 1: nothing. Blocking.

    The wall clock alone is not enough (clock set ahead = instant loss): seen names per
    trash_id the distinct days on which a start saw the entry in the trash
    (kept by the caller, see service.py); it is deleted only if there are at least min_days_seen
    of them. Deletion times before EARLIEST_DELETED or in the future never count as expired.
    Returns: list of the purge() results, each with "trash_id" and "title".
    tick: as in purge() (abort when the console quits); after an abort no
    further entry is started."""
    if not isinstance(days, int) or isinstance(days, bool) or days < 1:
        return []
    current = (now or time.time)()
    results = []
    for item in list_trash(games_root):
        if not expired(item["deleted"], current, days):
            continue
        if seen is not None and len(set(seen.get(item["trash_id"]) or ())) < min_days_seen:
            continue
        result = purge(item["trash_id"], games_root, mounts=mounts, tick=tick)
        result["trash_id"] = item["trash_id"]
        result["title"] = item["title"]
        results.append(result)
        if result.get("code") == "cancelled":
            break
    return results


# ====================================================================== Into the system trash (E102)

XDG_INFO_SUFFIX = ".trashinfo"


def to_xdg_trash(path: str, trash_dir: str, *, mounts: Mounts | None = None,
                 now: Callable[[], float] | None = None) -> dict:
    """Moves a folder into an XDG trash: <trash_dir>/files/<name>, next to it
    info/<name>.trashinfo with old location and time (E102: remove a Proton version from
    compatibilitytools.d). Only a rename on the same filesystem, nothing is copied or deleted; the
    file explorer puts it back from there or empties it (xdgtrash.restore/delete). Blocking.

    Checked like on delete: real folder of the own user (no symlink), not hidden,
    same device and same mount as its parent folder, no mount inside, trash
    on the same filesystem. In test mode folder and trash lie in the sandbox.
    Returns {"ok": True, "path", "info", "message"} or {"ok": False, "code", "message"}."""
    return _guarded(lambda: _to_xdg_trash(path, trash_dir, mounts, now or time.time),
                    "Couldn't move the folder to the Trash.")


def _open_dir_in(parent_fd: int, name: str, parent_st: os.stat_result) -> tuple:
    """Open subfolder, create it if missing (0700). Checks like _open_child_dir."""
    if not _exists(parent_fd, name):
        os.mkdir(name, 0o700, dir_fd=parent_fd)
    return _open_child_dir(parent_fd, name, parent_st)


def _to_xdg_trash(path, trash_dir, mounts, now) -> dict:
    import urllib.parse
    # 1 Paths first as text, then resolved; in test mode only in the sandbox
    parent, name = _split_path(path)
    if name.startswith("."):
        raise Refuse("hidden", "Hidden folders are left untouched.")
    _split_path(trash_dir)
    real_parent = os.path.realpath(parent)
    real_trash = os.path.realpath(trash_dir)
    test_root = os.environ.get("COUCH_TEST_ROOT")
    if test_root:
        cage = os.path.realpath(test_root)
        for p in (real_parent, real_trash):
            if not p.startswith(cage + "/"):
                raise Refuse("test-mode", "Test mode: %s is outside the test folder." % p)
    try:
        parent_fd = os.open(real_parent, _DIR_FLAGS)
    except OSError:
        raise Refuse("missing", "The parent folder doesn't exist or isn't a real folder.")
    fds: list = []
    try:
        parent_st = os.fstat(parent_fd)
        # 2 The folder itself: real, own, same device and same mount, nothing mounted inside
        item_fd, item_st = _open_child_dir(parent_fd, name, parent_st)
        os.close(item_fd)
        _refuse_mounts_below(real_parent + "/" + name, mounts)
        # 3 The trash: files/ and info/ as real folders on the same filesystem
        os.makedirs(real_trash, mode=0o700, exist_ok=True)
        trash_fd = os.open(real_trash, _DIR_FLAGS)
        fds.append(trash_fd)
        trash_st = os.fstat(trash_fd)
        files_fd, files_st = _open_dir_in(trash_fd, "files", trash_st)
        fds.append(files_fd)
        info_fd, _info_st = _open_dir_in(trash_fd, "info", trash_st)
        fds.append(info_fd)
        if files_st.st_dev != item_st.st_dev:
            raise Refuse("other-filesystem", "The Trash is on a different drive than “%s”. Nothing will be copied;"
                                             " the folder stays where it is." % name)
        # 4 Free name (never overwrite), first the description, then the move
        target, n = name, 2
        while _exists(files_fd, target) or _exists(info_fd, target + XDG_INFO_SUFFIX):
            target = "%s.%d" % (name, n)
            n += 1
        info = "[Trash Info]\nPath=%s\nDeletionDate=%s\n" % (
            urllib.parse.quote(os.fsencode(real_parent + "/" + name)),
            time.strftime("%Y-%m-%dT%H:%M:%S", time.localtime(now())))
        _write_new_file(info_fd, target + XDG_INFO_SUFFIX, info.encode("utf-8"))
        try:
            rename_noreplace(name, target, src_dir_fd=parent_fd, dst_dir_fd=files_fd)
        except OSError:
            _unlink_file(info_fd, target + XDG_INFO_SUFFIX)
            raise
        moved = os.stat(target, dir_fd=files_fd, follow_symlinks=False)
        if (moved.st_dev, moved.st_ino) != (item_st.st_dev, item_st.st_ino):
            # swapped between check and move: back to its place
            rename_noreplace(target, name, src_dir_fd=files_fd, dst_dir_fd=parent_fd)
            _unlink_file(info_fd, target + XDG_INFO_SUFFIX)
            raise Refuse("changed", "“%s” changed during the check." % name)
        return {"ok": True, "path": real_trash + "/files/" + target,
                "info": real_trash + "/info/" + target + XDG_INFO_SUFFIX, "message": ""}
    finally:
        for fd in reversed(fds):
            os.close(fd)
        os.close(parent_fd)


# ====================================================================== Staging folder of the extractor

def list_staging(dest_root: str) -> list:
    """Staging folder (.couch-staging-<random>) directly in the games folder. Read-only.

    Returns: [{"path", "token"}]. Whether one may be removed is decided only by remove_staging()."""
    try:
        real_root, root_fd, _root_st = _open_root(dest_root)
    except Refuse:
        return []
    try:
        found = []
        for name in sorted(os.listdir(root_fd)):
            match = STAGING_NAME_RE.match(name)
            if match:
                found.append({"path": real_root + "/" + name, "token": match.group(1)})
        return found
    finally:
        os.close(root_fd)


def remove_staging(staging: str, dest_root: str, token: str, *, mounts: Mounts | None = None) -> None:
    """Removes a staging folder of the extractor including its contents. Blocking.

    Raises Refuse (or OSError) if the folder is not beyond doubt our own; then
    everything stays in place. The caller reports this, it tries nothing else."""
    # 1 Random value and name belong together
    if not _is_token(token):
        raise Refuse("bad-token", "The temporary folder's random value is invalid.")
    parent, name = _split_path(staging)
    if name != STAGING_PREFIX + token:
        raise Refuse("name-mismatch", "The temporary folder's name doesn't match its random value.")
    # 2 It lies directly in the games folder
    real_root, root_fd, root_st = _open_root(dest_root)
    try:
        if os.path.realpath(parent) != real_root:
            raise Refuse("not-direct-child", "The temporary folder isn't directly in the games folder.")
        # 3 Real own folder, no symlink, same device, same mount
        item_fd, item_st = _open_child_dir(root_fd, name, root_st)
        try:
            # 4 Marker file in it names the same random value
            try:
                content = _read_file(item_fd, STAGING_MARKER, 64).decode("ascii", "replace")
            except OSError:
                raise Refuse("marker-missing", "The marker file is missing from the staging folder. The folder is left in place.")
            if content != token:
                raise Refuse("marker-mismatch", "The staging folder's marker file has a different random token. The folder is left in place.")
            # 5 No mount in or below the folder
            _refuse_mounts_below(real_root + "/" + name, mounts)
            # 6 Remove contents (marker last), then the empty folder
            _remove_tree(item_fd, item_st.st_dev, _mount_id(item_fd), keep=STAGING_MARKER)
            _unlink_file(item_fd, STAGING_MARKER)
        finally:
            os.close(item_fd)
        os.rmdir(name, dir_fd=root_fd)
    finally:
        os.close(root_fd)


def remove_own_dir(path: str, *, mounts: Mounts | None = None) -> None:
    """Removes an own folder including contents with the same limits as purge(): real folder
    of the own user (no symlink), same device and same mount as its parent
    folder, no mount inside (also not with an unreadable list), symlinks only as an
    entry. For staging folders of other parts (prefix copy) that have already done their own
    checks; this way there stays this one deletion site in the product. Blocking.

    Raises Refuse or OSError; whatever has not been removed by then stays in place."""
    parent, name = _split_path(path)
    if name.startswith("."):
        raise Refuse("hidden", "Hidden folders are left untouched.")
    try:
        parent_fd = os.open(parent, _DIR_FLAGS)
    except OSError:
        raise Refuse("missing", "The parent folder doesn't exist or isn't a real folder.")
    try:
        parent_st = os.fstat(parent_fd)
        item_fd, item_st = _open_child_dir(parent_fd, name, parent_st)
        try:
            _refuse_mounts_below(os.path.realpath(parent) + "/" + name, mounts)
            # like every subfolder in _remove_tree: a read-only folder (0555, e.g. copied from
            # a DVD) could otherwise not be emptied (E99)
            os.fchmod(item_fd, 0o700)
            _remove_tree(item_fd, item_st.st_dev, _mount_id(item_fd))
        finally:
            os.close(item_fd)
        os.rmdir(name, dir_fd=parent_fd)
    finally:
        os.close(parent_fd)


def remove_escaping_links(payload: str, within: str | None = None) -> list:
    """Removes in the freshly extracted contents of a staging folder all symlinks that are absolute
    or point out of the contents. Only the link is removed, never its target. Blocking.

    payload must be <games folder>/.couch-staging-<random>/<subfolder>; anything else is refused.
    within: the folder below payload that really moves to the destination (the game folder).
    Measuring is then done against it: a link "../neighbor" would otherwise stay valid in the staging folder
    and after the move point to the neighbor game in the games folder.
    Returns: list of the removed links (pathnames relative to payload resp. within)."""
    base = os.path.realpath(payload)
    if not STAGING_NAME_RE.match(os.path.basename(os.path.dirname(base))) or not os.path.isdir(base):
        raise Refuse("not-staging", "Links are only cleaned up in a temporary folder of the extractor.")
    root = base
    if within is not None:
        root = os.path.realpath(within)
        if not (root == base or root.startswith(base + os.sep)) or not os.path.isdir(root) or os.path.islink(within):
            raise Refuse("not-staging", "Links are only cleaned up in a temporary folder of the extractor.")
    removed = []
    for dirpath, dirnames, filenames in os.walk(root, followlinks=False):
        for name in dirnames + filenames:
            path = os.path.join(dirpath, name)
            if not os.path.islink(path):
                continue
            target = os.path.realpath(path)
            if os.path.isabs(os.readlink(path)) or not (target == root or target.startswith(root + os.sep)):
                os.unlink(path)         # removes the link itself
                removed.append(os.path.relpath(path, root))
    return removed
