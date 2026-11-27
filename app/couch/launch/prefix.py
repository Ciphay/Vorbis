"""Prefix choice per E10 and adoption of foreign prefixes as a reflink copy.

Rules (blueprint E10, critique finding 18):
- pure Proton prefix from Lutris, used by only one game: use in place;
- wine-staging, mixed or shared prefix: copy once to <prefix_root>/<slug>
  and from then on use only the copy (Lutris' prefix is never touched);
- empty, missing, archive game: own prefix <prefix_root>/<name>, Proton creates it.

decide() and needs_adoption() only compute (a few stat calls). adopt_prefix() copies and
is BLOCKING (seconds to minutes): call it in a thread, progress arrives via progress_cb.

This module deletes exactly one kind of folder: the own unfinished intermediate folder of an
aborted copy, and only via remove_unfinished().
"""
from __future__ import annotations

import ctypes
import errno
import hashlib
import json
import os
import re
import secrets
import select
import shutil
import stat
import subprocess
import tempfile
import time
from dataclasses import dataclass

from .. import jsontext
from .spec import LaunchError

MARKER = "couch-prefix.json"              # present in every finished copy
PARTIAL = MARKER + ".partial"             # present in the intermediate folder while copying
ROOT_MARKER = ".couch-prefixes"           # marks the folder as our prefix folder
TMP_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*\.tmp-[0-9a-f]{16}$")
RESERVE_BYTES = 2 * 1024 ** 3             # at least this much should stay free when actually copying

TEXT_WINESERVER = ("A Wine process from an earlier start is still running in the prefix. Please wait a moment or "
                   "close the game in the overview.")
TEXT_ADOPT_NEEDED = ("This game's saves need to be imported once before it can start here.")
TEXT_ADOPT_FAILED = "Couldn't import the saves."
TEXT_ADOPT_CANCELLED = "Importing the saves was canceled."
TEXT_ADOPT_HINT = ("The saves are imported once. After that, the save here continues separately from Lutris.")

# States in which an own prefix is created; all others except pure Proton are copied (decide)
OWN_STATES = ("empty", "missing")


class AdoptionRequired(LaunchError):
    """adopt_prefix(src, dst) must run before launch. The UI shows TEXT_ADOPT_HINT."""

    def __init__(self, src: str, dst: str):
        super().__init__(TEXT_ADOPT_NEEDED, "%s -> %s" % (src, dst), reason="adoption-required")
        self.src = src
        self.dst = dst
        self.info: dict | None = None     # copy_estimate(), if the caller already has it


class AdoptCancelled(LaunchError):
    def __init__(self):
        super().__init__(TEXT_ADOPT_CANCELLED, reason="cancelled")


@dataclass
class PrefixPlan:
    path: str                 # the WINEPREFIX for the launch
    mode: str                 # "in-place" | "copy" | "own"
    state: str                # prefix_state from the library, or "local"
    source: str = ""          # Lutris prefix that is (copied) from; empty for an own prefix
    adopt: tuple | None = None  # (src, dst), while the copy is still pending
    note: str = ""            # one German sentence for plan and log


# ---------------------------------------------------------------------------------------------
# Choice

def prefix_name(entry) -> str:
    """Folder name of the own prefix: Lutris slug or "local-<id>"; harmless characters only."""
    ident = str(entry.id).split(":", 1)[-1]
    if entry.source == "local":
        raw = "local-" + ident
    else:
        raw = str(entry.detail.get("slug") or ident)
    name = re.sub(r"[^A-Za-z0-9._-]+", "-", raw).strip("-.")
    name = name.replace(".tmp-", "-tmp-")        # never confusable with an intermediate folder
    if not name:
        name = "x" + hashlib.sha1(str(entry.id).encode()).hexdigest()[:12]
    return name


def read_marker(prefix: str) -> dict | None:
    """Content of couch-prefix.json of a copy, otherwise None.

    If only the .partial file is in a folder with its final name, the copy is nevertheless
    complete (renaming happens only after a successful cp); only the last step was missing.
    """
    for name in (MARKER, PARTIAL):
        try:
            with open(os.path.join(prefix, name), encoding="utf-8") as fh:
                data = json.load(fh)
            if isinstance(data, dict):
                return data
        except (OSError, ValueError):
            continue
    return None


def _has_content(folder: str) -> bool:
    try:
        with os.scandir(folder) as it:
            return any(True for _ in it)
    except OSError:
        return False


def decide(entry, ctx) -> PrefixPlan:
    """Which prefix applies to this entry? Only computes (stat), copies nothing."""
    d = entry.detail
    own = os.path.join(ctx.prefix_root_dir(), prefix_name(entry))
    launcher_prefix = str(d.get("launcher_prefix") or "") if isinstance(d, dict) else ""
    if entry.source == "local" and launcher_prefix:
        # Games via a publisher's launcher (E94): the launcher's prefix, in which they are installed
        return PrefixPlan(launcher_prefix, "own", "local", note="Prefix of the %s launcher." % (d.get("launcher") or ""))
    if entry.source == "local":
        note = "Own prefix; Proton creates it on first start."
        if os.path.isdir(own):
            note = "Own prefix."
        return PrefixPlan(own, "own", "local", note=note)

    state = str(d.get("prefix_state") or "missing")
    src = str(d.get("prefix") or "")
    shared = bool(d.get("shared_prefix"))

    # If our folder already exists, it always applies: after the adoption the saved games continue
    # there, no matter what Lutris has done to its prefix since.
    if os.path.isdir(own):
        marker = read_marker(own)
        if marker:
            return PrefixPlan(own, "copy", state, source=str(marker.get("source") or src),
                              note="Copy of the Lutris prefix (imported on %s)."
                                   % str(marker.get("adopted") or "?")[:10])
        return PrefixPlan(own, "own", state, note="Own prefix.")

    src_ok = bool(src) and os.path.isdir(src)
    if state == "proton" and not shared and src_ok:
        return PrefixPlan(src, "in-place", state, source=src,
                          note="Plain Proton prefix from Lutris, used in place.")
    # Copy for wine/mixed, for every shared prefix and for an unknown state
    # (copying is the safe side: Lutris stays untouched, nothing gets mixed)
    copy = state not in OWN_STATES and (state != "proton" or shared)
    if copy and src_ok and _has_content(src):
        why = ("Lutris prefix shared by several games" if shared
               else "Lutris prefix in state “%s”" % state)
        return PrefixPlan(own, "copy", state, source=src, adopt=(src, own),
                          note="%s: will be copied once on first launch." % why)
    return PrefixPlan(own, "own", state,
                      note="Own prefix; Proton creates it on first start.")


def needs_adoption(entry, ctx) -> tuple | None:
    """(src, dst) if copying is still required before launch, otherwise None."""
    if entry.source not in ("proton", "local"):
        return None
    return decide(entry, ctx).adopt


# ---------------------------------------------------------------------------------------------
# Running wineserver

def _strip_pfx(path: str) -> str:
    path = path.rstrip("/")
    return path[:-4] if path.endswith("/pfx") else path


def wineserver_pids(prefix: str, proc_root: str = "/proc") -> list:
    """PIDs of running wineservers of this prefix.

    Proton sets WINEPREFIX=<resolved path>/pfx/, Lutris Wine the path from the YAML.
    So compare both sides with realpath and without the trailing /pfx (03 section 1.6;
    lutris-steam-launch fails exactly at this comparison). Reads /proc, briefly blocking.
    """
    if not prefix:
        return []
    want = {os.path.realpath(prefix), os.path.realpath(_strip_pfx(prefix))}
    found = []
    try:
        names = os.listdir(proc_root)
    except OSError:
        return []
    for name in names:
        if not name.isdigit():
            continue
        base = os.path.join(proc_root, name)
        try:
            with open(os.path.join(base, "comm"), "rb") as fh:
                comm = fh.read().strip()
            if not comm.startswith(b"wineserver"):
                continue
            with open(os.path.join(base, "environ"), "rb") as fh:
                environ = fh.read().split(b"\0")
        except OSError:
            continue                      # other user or process already gone
        for item in environ:
            if item.startswith(b"WINEPREFIX="):
                value = os.fsdecode(item[len(b"WINEPREFIX="):])
                if value and {os.path.realpath(value), os.path.realpath(_strip_pfx(value))} & want:
                    found.append(int(name))
                break
    return sorted(found)


# Wine processes in the prefix (E101). Occasion 2026-10-23: two Proton builds ran at the same time on one
# prefix, and Wine's prefix update (wineboot) of one wrote its DLLs through the absolute
# system32 links into the folder of the other (1214 files). So every process counts whose
# environment names the prefix, not just the wineserver, and foreign ones too (Steam, Lutris on the desktop).
_PREFIX_KEYS = (b"WINEPREFIX=", b"STEAM_COMPAT_DATA_PATH=")
_OWN_REAPER = os.sep + os.path.join("couch", "proc", "reaper")    # our reaper (proc/manager), any build
_ENV_LIMIT = 1 << 20


def _read_proc(path: str, limit: int = _ENV_LIMIT) -> bytes | None:
    try:
        with open(path, "rb") as fh:
            return fh.read(limit)
    except OSError:
        return None


def _env_value(environ: list, key: bytes) -> str:
    for item in environ:
        if item.startswith(key):
            return os.fsdecode(item[len(key):])
    return ""


def _proton_build(base: str, environ: list) -> str:
    """Proton folder a process comes from ("" = not recognizable): program under
    <build>/files/bin (wineserver, wine), Proton's script in the command line, PROTONPATH (umu-run)
    or WINEDLLPATH (set by Proton for Wine)."""
    try:
        exe = os.readlink(os.path.join(base, "exe"))
    except OSError:
        exe = ""
    exe = exe[:-len(" (deleted)")] if exe.endswith(" (deleted)") else exe
    if "/files/bin/" in exe:
        return exe.split("/files/bin/", 1)[0]
    for arg in (_read_proc(os.path.join(base, "cmdline"), 65536) or b"").split(b"\0")[:8]:
        text = os.fsdecode(arg)
        if os.path.isabs(text) and os.path.basename(text) == "proton":
            return os.path.dirname(text)
    value = _env_value(environ, b"PROTONPATH=")
    if os.path.isabs(value):
        return value.rstrip("/")
    for part in _env_value(environ, b"WINEDLLPATH=").split(":"):
        if "/files/lib" in part:
            return part.split("/files/lib", 1)[0]
    return ""


def _from_home(proc_root: str, pid: int, own_pid: int, limit: int = 64) -> bool | None:
    """Does the process descend from us (Home or our reaper, including one from the time before a
    restart of the Home)? None = cannot be determined (entry missing or unreadable)."""
    current = pid
    for _ in range(limit):
        if current == own_pid:
            return True
        if current <= 1:
            return False
        base = os.path.join(proc_root, str(current))
        cmdline = _read_proc(os.path.join(base, "cmdline"), 65536)
        if cmdline and any(os.fsdecode(a).endswith(_OWN_REAPER) for a in cmdline.split(b"\0")[:4]):
            return True
        status = _read_proc(os.path.join(base, "status"), 65536)
        found = re.search(rb"^PPid:\s*(\d+)", status or b"", re.M)
        if not found:
            return None
        current = int(found.group(1))
    return None


def wine_processes(prefix: str, proc_root: str = "/proc", own_pid: int | None = None) -> list:
    """Processes working in this prefix (E101): wineserver and everything whose environment names the
    prefix as WINEPREFIX or STEAM_COMPAT_DATA_PATH (umu-run, Proton's script, Wine, the
    game), also outside our own tree. Comparison as in wineserver_pids (realpath, without /pfx).

    Returns one entry per process, by PID: {"pid", "comm", "wineserver": bool, "build": Proton folder or
    "", "own": True (descends from the Home) | False (foreign) | None (unknown)}. Other users' and
    processes that are just ending do not count. Reads /proc (all environments), briefly blocking."""
    if not prefix:
        return []
    own_pid = os.getpid() if own_pid is None else own_pid
    want = {os.path.realpath(prefix), os.path.realpath(_strip_pfx(prefix))}
    try:
        names = os.listdir(proc_root)
    except OSError:
        return []
    found = []
    for name in names:
        if not name.isdigit() or int(name) == own_pid:
            continue
        base = os.path.join(proc_root, name)
        raw = _read_proc(os.path.join(base, "environ"))
        if not raw:
            continue                      # other user, kernel thread or already gone
        environ = raw.split(b"\0")
        hit = False
        for key in _PREFIX_KEYS:
            value = _env_value(environ, key)
            if value and {os.path.realpath(value), os.path.realpath(_strip_pfx(value))} & want:
                hit = True
                break
        if not hit:
            continue
        comm = (_read_proc(os.path.join(base, "comm"), 64) or b"").strip()
        found.append({"pid": int(name), "comm": os.fsdecode(comm),
                      "wineserver": comm.startswith(b"wineserver"),
                      "build": _proton_build(base, environ),
                      "own": _from_home(proc_root, int(name), own_pid)})
    return sorted(found, key=lambda item: item["pid"])


# ---------------------------------------------------------------------------------------------
# Checked deletion of the own intermediate folder

def _mount_points() -> list | None:
    """All mount points; None if the list is not readable (then nothing is deleted)."""
    points = []
    try:
        with open("/proc/self/mountinfo", encoding="utf-8", errors="surrogateescape") as fh:
            for line in fh:
                fields = line.split(" ")
                if len(fields) > 4:
                    # spaces etc. appear there as \040
                    points.append(re.sub(r"\\([0-7]{3})", lambda m: chr(int(m.group(1), 8)),
                                         fields[4]))
    except OSError:
        return None
    return points


def removal_refusal(path: str) -> str | None:
    """Reason why path must NOT be deleted; None = all checks passed."""
    path = os.path.abspath(path)
    parent, name = os.path.dirname(path), os.path.basename(path)
    if not TMP_RE.match(name):
        return "Name isn't a staging folder of an import"
    try:
        if not stat.S_ISREG(os.lstat(os.path.join(parent, ROOT_MARKER)).st_mode):
            raise OSError("not a file")
    except OSError:
        return "Parent folder isn't marked as a couch prefix folder"
    try:
        st = os.lstat(path)
        parent_st = os.stat(parent)
    except OSError as err:
        return "can't be checked: %s" % err
    if not stat.S_ISDIR(st.st_mode):
        return "not a folder (symlink or file)"
    if os.path.realpath(path) != os.path.join(os.path.realpath(parent), name):
        return "is not directly in the couch prefix folder"
    if st.st_dev != parent_st.st_dev:
        return "is itself a mount point"
    try:
        partial = os.lstat(os.path.join(path, PARTIAL))
    except OSError:
        return "Marker of the incomplete copy is missing"
    if not stat.S_ISREG(partial.st_mode):
        return "Marker of the incomplete copy isn't a file"
    real = os.path.realpath(path)
    points = _mount_points()
    if points is None:
        return "Can't check mounts (list unreadable)"
    for point in points:
        if point == real or point.startswith(real + os.sep):
            return "contains a mount point: %s" % point
    return None


def remove_unfinished(path: str) -> bool:
    """Remove the own unfinished intermediate folder. The module's only place that deletes.

    Conditions: name <slug>.tmp-<16 hex>, directly in the marked couch prefix folder, real
    folder (lstat), no mount inside it, marker of the unfinished copy present. Deletion goes
    through the product's one deletion place (installer/trash.remove_own_dir): via
    directory descriptors, symlinks only as an entry, it stops at every device or mount boundary
    (including bind mounts of the same file system). Blocking.
    """
    if removal_refusal(path) is not None:
        return False
    from ..installer import trash
    try:
        trash.remove_own_dir(os.path.abspath(path))
    except (trash.Refuse, OSError, RecursionError):
        return False
    return not os.path.lexists(path)


def unfinished(root: str) -> list:
    """Left-over intermediate folders (e.g. after a crash in the middle of the copy)."""
    try:
        names = sorted(os.listdir(root))
    except OSError:
        return []
    return [os.path.join(root, n) for n in names if TMP_RE.match(n)]


def cleanup_unfinished(root: str, max_age: float = 3600.0) -> list:
    """Remove old intermediate folders (at Home start). Returns the removed paths.

    max_age protects a copy that is currently running in another process. Blocking.
    """
    removed = []
    now = time.time()
    for path in unfinished(root):
        try:
            age = now - os.lstat(os.path.join(path, PARTIAL)).st_mtime
        except OSError:
            continue
        if age >= max_age and remove_unfinished(path):
            removed.append(path)
    return removed


# ---------------------------------------------------------------------------------------------
# Adoption

def ensure_root(root: str) -> None:
    """Create and mark the couch prefix folder."""
    os.makedirs(root, mode=0o755, exist_ok=True)
    marker = os.path.join(root, ROOT_MARKER)
    if not os.path.lexists(marker):
        with open(marker, "w", encoding="utf-8") as fh:
            fh.write("Prefixes of the couch console mode. Do not move by hand.\n")


def _count_entries(folder: str, cancel) -> tuple:
    """(entries, bytes) without following symlinks and without leaving the file system."""
    try:
        dev = os.lstat(folder).st_dev
    except OSError:
        return 1, 0
    count, size = 1, 0
    stack = [folder]
    while stack:
        if cancel is not None and cancel.is_set():
            break
        try:
            with os.scandir(stack.pop()) as it:
                for item in it:
                    try:
                        st = item.stat(follow_symlinks=False)
                    except OSError:
                        continue
                    count += 1
                    if stat.S_ISDIR(st.st_mode):
                        if st.st_dev == dev:
                            stack.append(item.path)
                    elif stat.S_ISREG(st.st_mode):
                        size += st.st_size
        except OSError:
            continue
    return count, size


def _same_filesystem(a: str, b: str) -> bool:
    return os.stat(a).st_dev == os.stat(b).st_dev


class _Deadline:
    """Abort marker after a time (like threading.Event, but with is_set only)."""

    def __init__(self, seconds: float):
        self.end = time.monotonic() + max(0.0, seconds)
        self.hit = False

    def is_set(self) -> bool:
        if not self.hit and time.monotonic() >= self.end:
            self.hit = True
        return self.hit


def copy_estimate(src: str, dst: str, budget: float = 1.0) -> dict:
    """How big will the copy of src be? For the confirmation before the adoption (E24).

    BLOCKING, but at most about budget seconds: if the time is not enough (sleeping disk,
    very large prefix), "complete" is False and the numbers are only a lower bound; the
    confirmation then names no size. Reads only.

    Returns: {"entries": int, "bytes": int, "complete": bool, "same_filesystem": bool}
    same_filesystem: source and target folder are on the same file system (then cp can create
    reflinks, if the file system supports them)."""
    limit = _Deadline(budget)
    entries, size = _count_entries(os.path.realpath(src), limit)
    probe = os.path.abspath(os.path.dirname(dst) or ".")
    while not os.path.isdir(probe) and os.path.dirname(probe) != probe:
        probe = os.path.dirname(probe)
    try:
        same = _same_filesystem(os.path.realpath(src), probe)
    except OSError:
        same = False
    return {"entries": entries, "bytes": size, "complete": not limit.hit, "same_filesystem": same}


def size_text(size: int) -> str:
    """Size for a German sentence: "687 MB", "1,1 GB"."""
    size = max(0, int(size))
    if size >= 1000 ** 3:
        return "%.1f GB" % (size / 1000 ** 3)
    if size >= 1000 ** 2:
        return "%d MB" % round(size / 1000 ** 2)
    return "less than 1 MB"


def _rename_noreplace(src: str, dst: str) -> bool:
    """Rename without ever replacing anything existing. False if dst already exists."""
    try:
        libc = ctypes.CDLL(None, use_errno=True)
        fn = libc.renameat2
        fn.argtypes = [ctypes.c_int, ctypes.c_char_p, ctypes.c_int, ctypes.c_char_p, ctypes.c_uint]
        if fn(-100, os.fsencode(src), -100, os.fsencode(dst), 1) == 0:   # AT_FDCWD, RENAME_NOREPLACE
            return True
        code = ctypes.get_errno()
        if code == errno.EEXIST:
            return False
        if code not in (errno.ENOSYS, errno.EINVAL):
            raise OSError(code, os.strerror(code), dst)
    except AttributeError:
        pass
    # File system without RENAME_NOREPLACE: check and rename (a small time window remains)
    if os.path.lexists(dst):
        return False
    os.rename(src, dst)
    return True


def _write_json(path: str, data: dict) -> None:
    """Writes the marker without ever following a link: new file (O_EXCL, O_NOFOLLOW)
    next to it, then rename. If cp -a brings along a link of the same name from the source, the
    rename replaces only the entry; its target (any file outside) stays untouched."""
    tmp = "%s.new-%s" % (path, secrets.token_hex(4))
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(jsontext.dumps(data, indent=1))
            fh.write("\n")
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def _stop_child(proc) -> None:
    # Only our own child process, via its PID
    if proc.poll() is None:
        proc.terminate()
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait()


def adopt_prefix(src: str, dst: str, progress_cb=None, *, cancel=None, state: str = "",
                 entry_id: str = "", proc_root: str = "/proc", copy_argv=None) -> dict:
    """Copy a Lutris prefix once to dst (cp -a --reflink=auto). BLOCKING.

    src           Source; only read, never changed.
    dst           Target <prefix_root>/<slug>. If it already exists, NOTHING is copied.
    progress_cb   fn(done, total) in entries; called from the calling thread.
    cancel        Object with is_set() (threading.Event): aborts and cleans up.
    state         original prefix_state, ends up in couch-prefix.json.
    copy_argv     tests only: fn(src, tmp) -> argv instead of the real cp.

    Returns: {"copied": bool, "dst": str, "src": str, "entries": int, "seconds": float,
               "marker": dict | None}
    Errors: LaunchError (German sentence), AdoptCancelled on abort. In both cases no
    half-finished target folder is left behind.

    Copying goes into an intermediate folder dst.tmp-<random> and only the finished folder
    is renamed. Symlinks in the prefix (dosdevices, user folder, pfx) stay symlinks.
    """
    src_real = os.path.realpath(src)
    dst = os.path.abspath(dst)
    root = os.path.dirname(dst)
    if os.path.lexists(dst):
        return {"copied": False, "dst": dst, "src": src_real, "entries": 0, "seconds": 0.0,
                "marker": read_marker(dst)}
    if not os.path.isdir(src_real):
        raise LaunchError(TEXT_ADOPT_FAILED, "Source missing: %s" % src, reason="adoption-failed")
    dst_real = os.path.join(os.path.realpath(root), os.path.basename(dst))
    if (dst_real == src_real or dst_real.startswith(src_real + os.sep)
            or src_real.startswith(dst_real + os.sep)):
        raise LaunchError(TEXT_ADOPT_FAILED, "Source and target overlap: %s / %s"
                          % (src_real, dst_real), reason="adoption-failed")
    if wineserver_pids(src_real, proc_root):
        # Copying a running registry would produce a half state
        raise LaunchError(TEXT_WINESERVER, "Wineserver in %s" % src_real, reason="wineserver")

    ensure_root(root)
    started = time.monotonic()
    total, size = _count_entries(src_real, cancel)
    if not _same_filesystem(src_real, root):
        # Different file system: no reflink, the copy costs the full space
        free = shutil.disk_usage(root).free
        if free < size + RESERVE_BYTES:
            raise LaunchError("There isn't enough storage space to import the saves.",
                              "need %d MiB, %d MiB free in %s" % (size >> 20, free >> 20, root),
                              reason="no-space")

    while True:
        tmp = "%s.tmp-%s" % (dst, secrets.token_hex(8))
        try:
            os.mkdir(tmp, 0o700)          # fails if the name already exists
            break
        except FileExistsError:
            continue
    info = {
        "version": 1,
        "source": src_real,
        "source_given": src,
        "original_state": state or "unknown",
        "entry": entry_id,
        "started": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
        "adopted": None,
    }
    _write_json(os.path.join(tmp, PARTIAL), info)

    def give_up(error):
        # The intermediate folder is our own; everything else stays as it is
        remove_unfinished(tmp)
        raise error

    argv = copy_argv(src_real, tmp) if copy_argv else [
        "cp", "-a", "-x", "--reflink=auto", "-v", "-T", "--", src_real, tmp]
    done = 0
    last_report = 0.0
    last_touch = time.monotonic()
    with tempfile.TemporaryFile() as errors:
        try:
            proc = subprocess.Popen(argv, stdout=subprocess.PIPE, stderr=errors,
                                    stdin=subprocess.DEVNULL, env=dict(os.environ, LC_ALL="C"))
        except OSError as err:
            give_up(LaunchError(TEXT_ADOPT_FAILED, str(err), reason="adoption-failed"))
        fd = proc.stdout.fileno()
        try:
            while True:
                if cancel is not None and cancel.is_set():
                    _stop_child(proc)
                    give_up(AdoptCancelled())
                if time.monotonic() - last_touch > 15:
                    # Sign of life, so that cleanup_unfinished leaves a running copy alone
                    last_touch = time.monotonic()
                    try:
                        os.utime(os.path.join(tmp, PARTIAL))
                    except OSError:
                        pass
                ready, _, _ = select.select([fd], [], [], 0.2)
                if not ready:
                    if proc.poll() is not None:
                        break
                    continue
                chunk = os.read(fd, 65536)
                if not chunk:
                    break
                done += chunk.count(b"\n")
                now = time.monotonic()
                if progress_cb and now - last_report >= 0.1:
                    last_report = now
                    progress_cb(min(done, total), total)
            code = proc.wait()
        except BaseException:
            _stop_child(proc)
            remove_unfinished(tmp)
            raise
        finally:
            proc.stdout.close()
        if code != 0:
            errors.seek(0)
            tail = errors.read()[-2000:].decode("utf-8", "replace").strip()
            give_up(LaunchError(TEXT_ADOPT_FAILED, "cp exited with %d: %s" % (code, tail),
                                reason="adoption-failed"))

    info["adopted"] = time.strftime("%Y-%m-%dT%H:%M:%S%z")
    info["entries"] = total
    _write_json(os.path.join(tmp, PARTIAL), info)
    try:
        renamed = _rename_noreplace(tmp, dst)
    except OSError as err:
        give_up(LaunchError(TEXT_ADOPT_FAILED, "Rename: %s" % err, reason="adoption-failed"))
    if not renamed:
        # Someone was faster (second call): their folder applies, ours disappears
        remove_unfinished(tmp)
        return {"copied": False, "dst": dst, "src": src_real, "entries": 0,
                "seconds": time.monotonic() - started, "marker": read_marker(dst)}
    os.replace(os.path.join(dst, PARTIAL), os.path.join(dst, MARKER))
    if progress_cb:
        progress_cb(total, total)
    return {"copied": True, "dst": dst, "src": src_real, "entries": total,
            "seconds": time.monotonic() - started, "marker": info}
