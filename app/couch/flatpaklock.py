"""Is a Flatpak transfer (download, update, installation) running right now? E141, read-only.

Request 2026-10-30: "When it is closed it should quit; only ask if a download or update is running".
Bazaar (app store, E140) has no interface for this (only GApplication actions on the session bus). But
libflatpak/OSTree holds a lock on <installation>/repo/.lock during every transfer (in a trial run on
2026-10-30: `OFDLCK ADVISORY READ -1 00:39:<inode> 0 EOF` in /proc/locks for the whole duration, nothing before and after;
when idle, even with Bazaar open, nobody holds one). So the check is:

  Lock      a line in /proc/locks whose device:inode belongs to repo/.lock of an installation (plus
            <cache>/flatpak/system-cache/repo/.lock if present: libflatpak prefers it for system installations
            when the user is not root); waiting locks ("->") count too
  Helper    a revokefs-fuse process (system installation via the flatpak-system-helper; only /proc/<pid>/comm is read)

Device: /proc/locks reports the filesystem's device (super_block->s_dev, hexadecimal major:minor). On btrfs
subvolumes (e.g. /var and /var/home), however, stat() reports the subvolume's device (seen 2026-10-30: stat 00:3b,
/proc/locks 00:23 for the same file). So both are counted: st_dev and the device of the mount the
file lives in (field 3 of /proc/self/mountinfo, decimal). The inode must always match.

Bazaar's metadata sync (appstream) also holds the lock briefly; then it simply asks once unnecessarily.

Test mode: never the real /proc. Locks only from COUCH_TEST_PROC_LOCKS (file), processes only from COUCH_TEST_PROC
(folder with <pid>/comm), mounts only from COUCH_TEST_MOUNTINFO; if one is missing, that check is skipped.
"""
from __future__ import annotations

import os
import re
from typing import Iterable

from . import paths

LOCKS = "/proc/locks"
PROC = "/proc"
MOUNTINFO = "/proc/self/mountinfo"
HELPER = "revokefs-fuse"
_DEV_INODE = re.compile(r"^([0-9a-fA-F]+):([0-9a-fA-F]+):(\d+)$")
_OCTAL = re.compile(r"\\([0-7]{3})")


def probe() -> dict:
    """Where to read from: /proc in normal operation, in test mode only what the environment names (otherwise None)."""
    if paths.test_mode():
        return {"locks": os.environ.get("COUCH_TEST_PROC_LOCKS") or None,
                "proc": os.environ.get("COUCH_TEST_PROC") or None,
                "mountinfo": os.environ.get("COUCH_TEST_MOUNTINFO") or None}
    return {"locks": LOCKS, "proc": PROC, "mountinfo": MOUNTINFO}


def lock_files(roots: Iterable[str], cache_home: str | None) -> list[str]:
    """repo/.lock per installation, plus the cache for system installations (only if it exists)."""
    out = [os.path.join(r, "repo", ".lock") for r in roots if r]
    if cache_home:
        out.append(os.path.join(cache_home, "flatpak", "system-cache", "repo", ".lock"))
    return out


def cache_home(home: str) -> str:
    """Where libflatpak looks for the cache (g_get_user_cache_dir). In test mode only under the dummy home."""
    if paths.test_mode():
        return os.path.join(home, ".cache")
    return os.environ.get("XDG_CACHE_HOME") or os.path.join(home, ".cache")


def parse_locks(text: str) -> set[tuple[int, int, int]]:
    """(major, minor, inode) of every line of /proc/locks (device in hexadecimal)."""
    out = set()
    for line in (text or "").splitlines():
        for field in line.split():
            m = _DEV_INODE.match(field)
            if m:
                out.add((int(m.group(1), 16), int(m.group(2), 16), int(m.group(3))))
                break
    return out


def parse_mounts(text: str) -> list[tuple[str, int, int]]:
    """(mount point, major, minor) from /proc/self/mountinfo, in file order."""
    out = []
    for line in (text or "").splitlines():
        parts = line.split(" ")
        if len(parts) < 5 or ":" not in parts[2]:
            continue
        major, _, minor = parts[2].partition(":")
        try:
            out.append((_OCTAL.sub(lambda m: chr(int(m.group(1), 8)), parts[4]), int(major), int(minor)))
        except ValueError:
            continue
    return out


def mount_device(path: str, mounts: list[tuple[str, int, int]]) -> tuple[int, int] | None:
    """Device of the mount that path lies in (longest matching mount point, on a tie the later one)."""
    real = os.path.realpath(path)
    best: tuple[int, tuple[int, int]] | None = None
    for point, major, minor in mounts:
        base = point.rstrip("/") or "/"
        inside = real == base or base == "/" or real.startswith(base + "/")
        if inside and (best is None or len(base) >= best[0]):
            best = (len(base), (major, minor))
    return best[1] if best else None


def held(files: Iterable[str], locks: set, mounts: list) -> list[str]:
    """The files from files that currently have a lock on them."""
    out = []
    for path in files:
        try:
            st = os.stat(path)
        except OSError:
            continue                            # does not exist (yet): then nobody locks there either
        devices = {(os.major(st.st_dev), os.minor(st.st_dev))}
        dev = mount_device(path, mounts)
        if dev is not None:
            devices.add(dev)
        if any((major, minor, st.st_ino) in locks for major, minor in devices):
            out.append(path)
    return out


def helper_running(proc: str) -> bool:
    """Is revokefs-fuse running? Reads only /proc/<pid>/comm (name up to 15 characters)."""
    try:
        names = [n for n in os.listdir(proc) if n.isdigit()]
    except OSError:
        return False
    for pid in names:
        try:
            with open(os.path.join(proc, pid, "comm"), encoding="utf-8", errors="replace") as fh:
                if fh.read(64).strip() == HELPER:
                    return True
        except OSError:
            continue                            # meanwhile exited or not readable
    return False


def _read(path: str | None) -> str:
    if not path:
        return ""
    try:
        with open(path, encoding="utf-8", errors="replace") as fh:
            return fh.read(4 * 1024 * 1024)
    except OSError:
        return ""


def transfer_running(roots: Iterable[str], home: str, where: dict | None = None) -> bool:
    """True while a Flatpak transfer is running (lock on a repo/.lock or revokefs-fuse). Does not raise."""
    where = probe() if where is None else where
    if where.get("locks"):
        locks = parse_locks(_read(where["locks"]))
        if locks:
            mounts = parse_mounts(_read(where.get("mountinfo")))
            if held(lock_files(list(roots), cache_home(home)), locks, mounts):
                return True
    return bool(where.get("proc")) and helper_running(where["proc"])
