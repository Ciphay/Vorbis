"""Process tree of a reaper via /proc: find descendants and send them signals.

Why not cgroups (E5, finding 2): Flatpak programs leave the launcher's cgroup,
but remain descendants of the reaper. Why not by name: SAFETY 13, it may only hit
what demonstrably comes from our own reaper tree.

Protection against reused PIDs: every PID only counts together with its start time
(/proc/<pid>/stat, field 22). Before each signal the PID is pinned as a pidfd, then
start time and parent chain are read once more; the signal goes through the pidfd.
Standard library only: the supervisor may share this module.
"""
from __future__ import annotations

import os
import signal
from typing import NamedTuple

REAPER_COMM = "reaper"
_MAX_DEPTH = 256          # parent chain: protection against loops during races


class ProcInfo(NamedTuple):
    pid: int
    ppid: int
    state: str            # R S D T (stopped) t Z (zombie) ...
    starttime: int        # ticks since boot; unique together with the PID
    comm: str


def read_stat(pid: int) -> ProcInfo | None:
    """One line from /proc/<pid>/stat. None if the process does not (or no longer) exist."""
    try:
        with open("/proc/%d/stat" % pid, "rb") as f:
            raw = f.read()
    except (OSError, ValueError):
        return None
    try:
        # comm may contain spaces and parentheses: from the first "(" to the last ")"
        left, right = raw.index(b"("), raw.rindex(b")")
        rest = raw[right + 2:].split()
        return ProcInfo(pid, int(rest[1]), rest[0].decode("ascii", "replace"), int(rest[19]),
                        raw[left + 1:right].decode("utf-8", "replace"))
    except (ValueError, IndexError):
        return None


def starttime(pid: int) -> int | None:
    info = read_stat(pid)
    return info.starttime if info else None


def alive(pid: int, start: int | None = None) -> bool:
    """Is exactly this process still alive (no zombie, same start time)?"""
    info = read_stat(pid)
    if info is None or info.state in ("Z", "X"):
        return False
    return start is None or info.starttime == start


def cmdline(pid: int) -> list[str]:
    try:
        with open("/proc/%d/cmdline" % pid, "rb") as f:
            raw = f.read()
    except OSError:
        return []
    parts = raw.split(b"\0")
    if parts and parts[-1] == b"":
        parts.pop()
    return [p.decode("utf-8", "surrogateescape") for p in parts]


def snapshot() -> dict[int, ProcInfo]:
    """All processes of the machine in one pass. Whoever vanishes meanwhile is simply missing."""
    out: dict[int, ProcInfo] = {}
    try:
        names = os.listdir("/proc")
    except OSError:
        return out
    for name in names:
        if name.isdigit():
            info = read_stat(int(name))
            if info is not None:
                out[info.pid] = info
    return out


def descendants(root_pid: int, snap: dict[int, ProcInfo] | None = None) -> list[int]:
    """All descendants of root_pid (without root_pid), parents before children."""
    snap = snapshot() if snap is None else snap
    kids: dict[int, list[int]] = {}
    for info in snap.values():
        kids.setdefault(info.ppid, []).append(info.pid)
    out: list[int] = []
    seen = {root_pid}
    todo = [root_pid]
    while todo:
        for kid in sorted(kids.get(todo.pop(0), ())):
            if kid not in seen:
                seen.add(kid)
                out.append(kid)
                todo.append(kid)
    return out


def children(pid: int, snap: dict[int, ProcInfo] | None = None) -> list[ProcInfo]:
    """Direct children, oldest first."""
    snap = snapshot() if snap is None else snap
    return sorted((i for i in snap.values() if i.ppid == pid), key=lambda i: (i.starttime, i.pid))


def has_ancestor(pid: int, ancestor: int) -> bool:
    """Does the parent chain of pid currently run through ancestor? (freshly read)"""
    cur = pid
    for _ in range(_MAX_DEPTH):
        info = read_stat(cur)
        if info is None:
            return False
        if info.ppid == ancestor:
            return True
        if info.ppid <= 1:
            return False
        cur = info.ppid
    return False


def send_checked(pid: int, start: int, root_pid: int, sig: int) -> bool:
    """Send sig to exactly this process (PID with start time), as long as it is still a descendant of root_pid.
    Also for couch-flatpak-stop (E99): SIGTERM to the programs in their own sandbox."""
    try:
        fd = os.pidfd_open(pid)
    except OSError:
        return False
    try:
        # Pin first, then check: if the start time still matches, the pidfd points to
        # exactly this process, even if it ends right afterwards and the PID is reassigned.
        info = read_stat(pid)
        if info is None or info.starttime != start or info.state in ("Z", "X"):
            return False
        if not has_ancestor(pid, root_pid):
            return False
        signal.pidfd_send_signal(fd, sig)
        return True
    except OSError:
        return False
    finally:
        os.close(fd)


def _send_root(root_pid: int, start: int | None, sig: int) -> bool:
    try:
        fd = os.pidfd_open(root_pid)
    except OSError:
        return False
    try:
        info = read_stat(root_pid)
        if info is None or info.state in ("Z", "X") or (start is not None and info.starttime != start):
            return False
        signal.pidfd_send_signal(fd, sig)
        return True
    except OSError:
        return False
    finally:
        os.close(fd)


def signal_tree(root_pid: int, sig: int, include_root: bool = False,
                root_starttime: int | None = None, max_rounds: int = 20) -> set[int]:
    """Send sig to all descendants of root_pid and repeat until no new ones
    show up (a process may still start a child between reading and the signal).

    root_starttime: if the start time of root_pid does not match, the PID has been
    reassigned; then nothing happens. include_root sends the signal to
    root_pid itself at the end too (before that the descendants would have been reparented and no longer provable).
    Returns the PIDs that received the signal.
    """
    done: dict[int, int] = {}                 # pid -> start time, already tried
    sent: set[int] = set()
    if include_root and sig == signal.SIGKILL:
        # Stop first: a reaper that is just starting would otherwise spawn its child between reading
        # the tree and its own end, and that child would be left over.
        _send_root(root_pid, root_starttime, signal.SIGSTOP)
    for _ in range(max_rounds):
        snap = snapshot()
        root = snap.get(root_pid)
        if root is None or (root_starttime is not None and root.starttime != root_starttime):
            return sent
        fresh = [p for p in descendants(root_pid, snap)
                 if done.get(p) != snap[p].starttime and snap[p].state not in ("Z", "X")]
        if not fresh:
            break
        for pid in fresh:
            start = snap[pid].starttime
            done[pid] = start                 # do not repeat endlessly even on failure
            if send_checked(pid, start, root_pid, sig):
                sent.add(pid)
    if include_root and _send_root(root_pid, root_starttime, sig):
        sent.add(root_pid)
    return sent


def open_hidraw(pids: list[int], vendor: str, proc_root: str = "/proc", sys_root: str = "/sys") -> list[str]:
    """Device files /dev/hidrawN of a vendor (HID ID such as "054C") that one of the pids
    holds open, without duplicates. Read-only; whoever vanishes or is foreign does not count."""
    found: list[str] = []
    vendors: dict[str, bool] = {}
    for pid in pids:
        fd_dir = os.path.join(proc_root, str(pid), "fd")
        try:
            fds = os.listdir(fd_dir)
        except OSError:
            continue
        for fd in fds:
            try:
                target = os.readlink(os.path.join(fd_dir, fd))
            except OSError:
                continue
            name = os.path.basename(target)
            if not target.startswith("/dev/hidraw") or name in found:
                continue
            if name not in vendors:
                hid = os.path.basename(os.path.realpath(os.path.join(sys_root, "class/hidraw", name, "device")))
                parts = hid.split(":")              # 0005:054C:0CE6.0013 (bus, vendor, device)
                vendors[name] = len(parts) > 2 and parts[1].upper() == vendor.upper()
            if vendors[name]:
                found.append(name)
    return ["/dev/" + n for n in found]


def states(root_pid: int) -> dict[int, str]:
    """State per descendant ("T" = stopped). For tests and for checking after stopping."""
    snap = snapshot()
    return {p: snap[p].state for p in descendants(root_pid, snap)}


def reaper_app_id(pid: int) -> int | None:
    """Is pid a reaper (`reaper SteamLaunch AppId=<N> -- …`)? Then N, else None.

    Same rule as in Gamescope (src/Utils/Process.cpp): process name exactly "reaper",
    "SteamLaunch" before "--", then "AppId=<N>".
    """
    info = read_stat(pid)
    if info is None or info.comm != REAPER_COMM:
        return None
    launch = False
    for arg in cmdline(pid):
        if arg == "--":
            break
        if arg == "SteamLaunch":
            launch = True
        elif launch and arg.startswith("AppId="):
            try:
                return int(arg[6:], 10)
            except ValueError:
                return None
    return None


def find_reaper(pid: int) -> tuple[int, int] | None:
    """The next reaper in the parent chain of pid: (reaper_pid, app_id) or None."""
    cur = pid
    for _ in range(_MAX_DEPTH):
        info = read_stat(cur)
        if info is None:
            return None
        app_id = reaper_app_id(cur) if info.comm == REAPER_COMM else None
        if app_id is not None and cur != pid:
            return cur, app_id
        if info.ppid <= 1:
            return None
        cur = info.ppid
    return None


# ---------------------------------------------------------------------------------------------------------------------
# Extra roots: a game that a persistent Aurelia daemon started is not a descendant of the app's reaper (the daemon is
# not ours). The helper (bin/couch-aurelia-game) learns the game's process from `aurelia running` and records it
# here, so freezing and ending the app reach the game tree too. Every entry is a PID *with* its start time and is checked
# again at every use (PID reuse), exactly like the reaper itself.

def roots_path(reaper_pid: int, runtime_dir: str | None = None) -> str:
    base = runtime_dir if runtime_dir is not None else os.environ.get("XDG_RUNTIME_DIR", "")
    return os.path.join(base, "couch", "aurelia-roots", str(int(reaper_pid)))


def write_roots(reaper_pid: int, roots: list[tuple[int, int]], runtime_dir: str | None = None) -> None:
    path = roots_path(reaper_pid, runtime_dir)
    os.makedirs(os.path.dirname(path), mode=0o700, exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w") as fh:
        fh.write("".join("%d %d\n" % (pid, start) for pid, start in roots))
    os.replace(tmp, path)


def clear_roots(reaper_pid: int, runtime_dir: str | None = None) -> None:
    try:
        os.unlink(roots_path(reaper_pid, runtime_dir))
    except OSError:
        pass


def read_roots(reaper_pid: int, runtime_dir: str | None = None) -> list[tuple[int, int]]:
    """The recorded game roots that are still the same live process of this user (others are left out)."""
    out: list[tuple[int, int]] = []
    try:
        with open(roots_path(reaper_pid, runtime_dir)) as fh:
            lines = fh.read().split("\n")
    except OSError:
        return out
    for line in lines:
        parts = line.split()
        if len(parts) != 2 or not all(x.isdigit() for x in parts):
            continue
        pid, start = int(parts[0]), int(parts[1])
        if pid <= 1 or pid == reaper_pid:
            continue
        info = read_stat(pid)
        if info is None or info.starttime != start or info.state in ("Z", "X"):
            continue
        try:
            if os.stat("/proc/%d" % pid).st_uid != os.getuid():
                continue
        except OSError:
            continue
        out.append((pid, start))
    return out
