"""The console's file explorer (blueprint E62): locations, reading folders, copying, moving files,
renaming, new folders, moving to the trash.

Request 2026-10-18: "I also want a file explorer that works
optimized for controllers." The page (screens/files.js) operates everything with the pad; this is what touches
the disk. Rules:
- Only under the locations (roots): home folder, games disk, mounted drives under
  /run/media/<user>. Paths are checked after resolving (realpath), links do not lead outside.
- Deleting only goes to the trash (Gio.File.trash, each drive has its own).
  Moving across drive boundaries = copy, then the original to the trash. Permanent deletion
  only inside the trash itself (restore/purge/empty, xdgtrash.py), always after the page asks for confirmation.
- Copying does not follow links (links are copied as links), does not skip errors
  silently and, on a name clash, creates "Name (2)" instead of overwriting. Permissions (like cp,
  the owner may always write) and timestamps are carried over. Copying only happens if the space
  including reserve is sufficient: to another drive always, on the same one without reflink (ext4) (E99).
- Long work runs as a job in its own thread; progress and end go as events
  files.progress / files.done to the page (emit), cancellable with cancel.

Standard library only, except Gio for the trash (loaded inside the job).
"""
from __future__ import annotations

import errno
import os
import shutil
import stat
import threading
import time
import uuid
from typing import Any, Callable

from . import log, paths, xdgtrash
from .browser.downloads import split_ext

_log = log.get("files")

MAX_ENTRIES = 3000
TEXT_LIMIT = 64 * 1024
CHUNK = 8 * 1024 * 1024
PROGRESS_GAP = 0.25
# This much stays free on the target when the explorer copies there (E99): Without the check the
# disk filled up to 0 bytes, and home, Steam and the game failed when writing. Copying
# on the same drive only checks where no reflink cloning happens (ext4: the games disk).
SPACE_RESERVE = 1 << 30
REFLINK_FSTYPES = ("btrfs", "xfs")


def _read_umask() -> int:
    """Process umask from /proc (os.umask for reading briefly changed it for all threads)."""
    try:
        with open("/proc/self/status", encoding="ascii", errors="replace") as f:
            for line in f:
                if line.startswith("Umask:"):
                    return int(line.split()[1], 8) & 0o777
    except (OSError, ValueError, IndexError):
        pass
    return 0o022


_UMASK = _read_umask()

KINDS = {
    "image": (".png", ".jpg", ".jpeg", ".webp", ".gif", ".bmp", ".avif", ".svg"),
    "video": (".mkv", ".mp4", ".avi", ".mov", ".webm", ".m4v", ".ts", ".wmv"),
    "audio": (".mp3", ".flac", ".ogg", ".opus", ".wav", ".m4a", ".aac"),
    "archive": (".zip", ".7z", ".rar", ".tar", ".gz", ".tgz", ".xz", ".txz", ".bz2", ".zst", ".iso"),
    "text": (".txt", ".md", ".log", ".ini", ".cfg", ".conf", ".json", ".xml", ".yml", ".yaml", ".nfo", ".csv"),
    "pdf": (".pdf",),
    "windows": (".exe", ".bat", ".msi"),
    "linux": (".sh", ".x86_64", ".appimage"),
    "rom": (".xci", ".nsp", ".wua", ".rpx", ".wud", ".iso.wbfs", ".nds", ".3ds", ".gba"),
}

TEXT_OUTSIDE = "This location is outside the console."
TEXT_GONE = "This no longer exists."
TEXT_BAD_NAME = "This name isn't allowed."
TEXT_EXISTS = "Something with this name already exists here."
TEXT_NO_TRASH = "This drive has no Trash. Nothing will be deleted."
TEXT_INTO_ITSELF = "A folder can't be copied into itself."
TEXT_NO_SPACE = "Not enough space at the destination (%s missing)."


def kind_of(name: str, is_dir: bool = False) -> str:
    if is_dir:
        return "dir"
    low = name.lower()
    for kind, exts in KINDS.items():
        if low.endswith(exts):
            return kind
    return "file"


def roots() -> list[dict]:
    """The locations: [{name, path, kind}] in fixed order, only existing ones."""
    out: list[dict] = []
    seen: set[str] = set()

    def add(name: str, path: str, kind: str) -> None:
        real = os.path.realpath(path)
        if real in seen or not os.path.isdir(real):
            return
        seen.add(real)
        out.append({"name": name, "path": path, "kind": kind})

    if paths.test_mode():
        for p in [p for p in os.environ.get("COUCH_FILES_ROOTS", "").split(":") if p]:
            add(os.path.basename(p.rstrip("/")) or p, p, "folder")
        return out
    home = paths.home()
    # E104: folders per XDG (user-dirs.dirs, otherwise German or English names); their labels stay German
    from . import capture
    for name, path, kind in (("Downloads", paths.user_dir("DOWNLOAD"), "folder"), ("Home folder", home, "home"),
                             ("Screenshots", capture.folder(), "folder"), ("Pictures", paths.user_dir("PICTURES"), "folder"),
                             ("Videos", paths.user_dir("VIDEOS"), "folder"), ("Music", paths.user_dir("MUSIC"), "folder"),
                             ("Documents", paths.user_dir("DOCUMENTS"), "folder")):
        add(name, path, kind)
    disk = paths.games_disk()
    # Games location: a mounted disk as before; an ordinary folder outside ~ (E104) too
    if os.path.ismount(disk) or (os.path.isdir(disk) and not paths.is_under(disk, [home])):
        add("Games location", disk, "storage")
    for p in paths.media_roots():          # /run/media/<nutzer>/…, /run/media/…, /media/<nutzer>/… (E104)
        add(os.path.basename(p), p, "storage")
    return out


def allowed(path: str, places: list[dict] | None = None) -> bool:
    return bool(path) and os.path.isabs(path) and paths.is_under(path, [r["path"] for r in (places or roots())])


def entry_of(path: str, name: str | None = None) -> dict | None:
    try:
        st = os.lstat(path)
    except OSError:
        return None
    link = stat.S_ISLNK(st.st_mode)
    is_dir = stat.S_ISDIR(st.st_mode) or (link and os.path.isdir(path))
    name = name or os.path.basename(path)
    return {"name": name, "path": path, "type": "dir" if is_dir else "file", "kind": kind_of(name, is_dir),
            "size": 0 if is_dir else st.st_size, "mtime": int(st.st_mtime), "link": link,
            "hidden": name.startswith(".")}


def _setup_budget(path: str):
    """How many .exe of this list may have their file header inspected (setupexe.Budget); None on slow
    disks (NTFS, FUSE, network: there only the name decides, as in the installer's file picker)."""
    try:
        from .installer import browse, setupexe
        return None if browse._slow_filesystem(os.path.realpath(path)) else setupexe.Budget()
    except Exception:  # noqa: BLE001
        return None


def _is_setup(e: dict, budget) -> bool:
    try:
        from .installer import setupexe
        return setupexe.listing_flag(e["path"], e["name"], int(e.get("size") or 0), budget)
    except Exception:  # noqa: BLE001  (without detection it stays an ordinary start file)
        return False


def listing(path: str | None, hidden: bool = False) -> dict:
    """Contents of a folder. Without path: the locations."""
    places = roots()
    if not path:
        found = [(r, entry_of(r["path"], r["name"])) for r in places]
        return {"ok": True, "path": None, "parent": None, "name": "",
                "entries": [dict(e, kind=r["kind"]) for r, e in found if e is not None]}
    if not allowed(path, places):
        return {"ok": False, "code": "outside", "message": TEXT_OUTSIDE, "path": path, "entries": []}
    try:
        names = os.listdir(path)
    except FileNotFoundError:
        return {"ok": False, "code": "gone", "message": TEXT_GONE, "path": path, "entries": []}
    except OSError as e:
        return {"ok": False, "code": "error", "message": "Folder can't be read: %s" % e.strerror, "path": path, "entries": []}
    entries = []
    budget = _setup_budget(path)
    for name in names:
        if not hidden and name.startswith("."):
            continue
        e = entry_of(os.path.join(path, name), name)
        if e is not None:
            if e["kind"] == "windows" and e["type"] == "file":
                # E114: installer program (Inno Setup, NSIS, MSI): Cross means "Install", not “Launch”
                e["installer"] = _is_setup(e, budget)
            entries.append(e)
    entries.sort(key=lambda e: (e["type"] != "dir", e["name"].casefold()))
    total = len(entries)
    top = next((r for r in sorted(places, key=lambda r: -len(r["path"])) if paths.is_under(path, [r["path"]])), None)
    at_root = top is not None and os.path.realpath(top["path"]) == os.path.realpath(path)
    return {"ok": True, "path": path, "parent": None if at_root else os.path.dirname(path.rstrip("/")) or "/",
            "name": top["name"] if at_root and top else os.path.basename(path.rstrip("/")),
            "entries": entries[:MAX_ENTRIES], "truncated": total > MAX_ENTRIES, "total": total}


PROPS_SCAN_S = 3.0          # a folder's size is counted for at most this long; past it the number is "at least"


def properties(path: str) -> dict:
    """Properties of a file or folder (explorer menu): {"ok", "name", "path", "type", "size", "complete", "items", "mtime", "mode",
    "owner", "executable", "can_exec"}. A folder's size is counted by walking it, within PROPS_SCAN_S."""
    if not allowed(path):
        return {"ok": False, "message": TEXT_OUTSIDE}
    try:
        st = os.stat(path)
    except FileNotFoundError:
        return {"ok": False, "message": TEXT_GONE}
    except OSError as e:
        return {"ok": False, "message": "That can't be read: %s" % e.strerror}
    is_dir = stat.S_ISDIR(st.st_mode)
    size, items, complete = st.st_size, 0, True
    if is_dir:
        size, items = 0, 0
        end = time.monotonic() + PROPS_SCAN_S
        stack = [path]
        while stack and complete:
            try:
                with os.scandir(stack.pop()) as it:
                    for e in it:
                        if time.monotonic() > end:
                            complete = False
                            break
                        items += 1
                        try:
                            if e.is_dir(follow_symlinks=False):
                                stack.append(e.path)
                            elif e.is_file(follow_symlinks=False):
                                size += e.stat(follow_symlinks=False).st_size
                        except OSError:
                            continue
            except OSError:
                continue
    try:
        import pwd
        owner = pwd.getpwuid(st.st_uid).pw_name
    except (ImportError, KeyError):
        owner = str(st.st_uid)
    return {"ok": True, "name": os.path.basename(path.rstrip("/")) or path, "path": path, "type": "dir" if is_dir else "file",
            "size": size, "complete": complete, "items": items, "mtime": int(st.st_mtime), "mode": stat.filemode(st.st_mode),
            "owner": owner, "executable": bool(st.st_mode & stat.S_IXUSR), "can_exec": not is_dir}


def set_executable(path: str, on: bool) -> dict:
    """"Run as a program" of a file: the execute bits follow the read bits (rw-r--r-- ↔ rwxr-xr-x)."""
    if not allowed(path):
        return {"ok": False, "message": TEXT_OUTSIDE}
    try:
        st = os.stat(path)
        if stat.S_ISDIR(st.st_mode):
            return {"ok": False, "message": "A folder can't be run."}
        mode = stat.S_IMODE(st.st_mode)
        bits = (stat.S_IXUSR if mode & stat.S_IRUSR else 0) | (stat.S_IXGRP if mode & stat.S_IRGRP else 0) \
            | (stat.S_IXOTH if mode & stat.S_IROTH else 0)
        os.chmod(path, (mode | bits) if on else (mode & ~(stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)))
        return {"ok": True, "executable": bool(os.stat(path).st_mode & stat.S_IXUSR)}
    except OSError as e:
        return {"ok": False, "message": "That didn't work: %s" % (e.strerror or e)}


def read_text(path: str) -> dict:
    if not allowed(path):
        return {"ok": False, "message": TEXT_OUTSIDE}
    try:
        with open(path, "rb") as f:
            raw = f.read(TEXT_LIMIT + 1)
    except OSError as e:
        return {"ok": False, "message": "File not readable: %s" % e.strerror}
    return {"ok": True, "text": raw[:TEXT_LIMIT].decode("utf-8", "replace"), "truncated": len(raw) > TEXT_LIMIT}


def check_name(name: str) -> str:
    name = (name or "").strip()
    if not name or name in (".", "..") or "/" in name or "\0" in name or len(name.encode()) > 255:
        raise ValueError(TEXT_BAD_NAME)
    return name


def free_target(folder: str, name: str) -> str:
    """"name", otherwise "name (2)", "name (3)" … in the folder (nothing is overwritten)."""
    path = os.path.join(folder, name)
    if not os.path.lexists(path):
        return path
    stem, ext = split_ext(name) if not os.path.isdir(path) else (name, "")
    n = 2
    while True:
        path = os.path.join(folder, "%s (%d)%s" % (stem, n, ext))
        if not os.path.lexists(path):
            return path
        n += 1


def rename_free(src: str, folder: str, name: str) -> str:
    """rename from src to free_target(folder, name), never over anything existing (installer/trash.rename_noreplace,
    renameat2 with RENAME_NOREPLACE): an os.rename would replace a file (or an empty folder) that appeared between
    the search for the free name and the rename. Then the next free name applies. Returns the target; only
    within one drive (otherwise OSError EXDEV)."""
    from .installer import trash
    for _ in range(100):
        target = free_target(folder, name)
        try:
            trash.rename_noreplace(src, target)
            return target
        except FileExistsError:
            continue                            # just appeared: the next free name
    raise FileExistsError(errno.EEXIST, TEXT_EXISTS, os.path.join(folder, name))


class SizeTimeout(Exception):
    """walk_size: the deadline has passed."""


def walk_size(path: str, deadline: float | None = None) -> tuple[int, int]:
    """(bytes, count) without following links. With deadline (time.monotonic) it raises
    SizeTimeout as soon as the deadline has passed, even in the middle of a large tree (E99)."""
    try:
        st = os.lstat(path)
    except OSError:
        return 0, 0
    if not stat.S_ISDIR(st.st_mode):
        return (st.st_size if stat.S_ISREG(st.st_mode) else 0), 1
    size, count = 0, 1
    for base, dirs, files in os.walk(path, followlinks=False):
        if deadline is not None and time.monotonic() > deadline:
            raise SizeTimeout()
        for i, name in enumerate(files + [d for d in dirs if os.path.islink(os.path.join(base, d))]):
            if deadline is not None and i % 512 == 511 and time.monotonic() > deadline:
                raise SizeTimeout()
            try:
                s = os.lstat(os.path.join(base, name))
            except OSError:
                continue
            size += s.st_size if stat.S_ISREG(s.st_mode) else 0
            count += 1
        count += sum(1 for d in dirs if not os.path.islink(os.path.join(base, d)))
    return size, count


class Cancelled(Exception):
    pass


class Job:
    def __init__(self, op: str, sources: list[str], dest: str = "", name: str = ""):
        self.id = uuid.uuid4().hex[:10]
        self.op, self.sources, self.dest, self.name = op, sources, dest, name
        self.total = 0
        self.done = 0
        self.current = ""
        self.cancel = threading.Event()
        self.result: dict | None = None


class FileOps:
    """Jobs with progress. emit(event, payload) goes to the page (from the worker thread
    via post into the main loop)."""

    def __init__(self, emit: Callable[[str, dict], None], post: Callable[..., None] = lambda fn, *a: fn(*a),
                 notify: Any = None, trash: Callable[[str], None] | None = None):
        self.emit = emit
        self.post = post
        self.notify = notify
        self.trash_fn = trash or gio_trash
        self.jobs: dict[str, Job] = {}
        self.lock = threading.Lock()

    # ------------------------------------------------------------ Annahme
    def start(self, op: str, sources: Any, dest: str = "", name: str = "") -> dict:
        places = roots()
        sources = [str(s) for s in (sources or []) if isinstance(s, str)]
        if op in ("restore", "purge", "empty"):
            return self._start_trash(op, sources, places)
        if op not in ("copy", "move", "trash", "rename", "mkdir"):
            return {"ok": False, "message": "Unknown action."}
        if op in ("copy", "move", "trash", "rename") and not sources:
            return {"ok": False, "message": "Nothing selected."}
        for p in sources:
            if not allowed(p, places) or os.path.realpath(p) in [os.path.realpath(r["path"]) for r in places]:
                return {"ok": False, "message": TEXT_OUTSIDE if not allowed(p, places) else "A location itself can't be changed."}
            if not os.path.lexists(p):
                return {"ok": False, "message": TEXT_GONE}
        if op in ("copy", "move", "mkdir"):
            if not allowed(dest, places) or not os.path.isdir(dest):
                return {"ok": False, "message": TEXT_OUTSIDE}
        if op in ("copy", "move"):
            for p in sources:
                if os.path.isdir(p) and not os.path.islink(p) and paths.is_under(dest, [p]):
                    return {"ok": False, "message": TEXT_INTO_ITSELF}
        if op in ("rename", "mkdir"):
            try:
                name = check_name(name)
            except ValueError as e:
                return {"ok": False, "message": str(e)}
        job = Job(op, sources, dest, name)
        with self.lock:
            self.jobs[job.id] = job
        threading.Thread(target=self._run, args=(job,), name="couch-files", daemon=True).start()
        return {"ok": True, "jobId": job.id}

    def _start_trash(self, op: str, sources: list[str], places: list[dict]) -> dict:
        """Jobs in the trash: restore, delete permanently, empty everything."""
        dirs = xdgtrash.trash_dirs(places)
        if op == "empty":
            sources = [i["id"] for i in xdgtrash.list_items(dirs, sizes=False)]
            if not sources:
                return {"ok": False, "message": "The Trash is already empty."}
        elif not sources:
            return {"ok": False, "message": "Nothing selected."}
        elif any(xdgtrash.locate(p, dirs) is None for p in sources):
            return {"ok": False, "message": xdgtrash.TEXT_GONE}
        job = Job(op, sources)
        job.dirs = dirs
        with self.lock:
            self.jobs[job.id] = job
        threading.Thread(target=self._run, args=(job,), name="couch-files", daemon=True).start()
        return {"ok": True, "jobId": job.id}

    def cancel(self, job_id: str) -> dict:
        with self.lock:
            job = self.jobs.get(job_id)
        if job is None:
            return {"ok": False}
        job.cancel.set()
        return {"ok": True}

    # ------------------------------------------------------------ Arbeit
    def _run(self, job: Job) -> None:
        started = time.monotonic()
        try:
            result = getattr(self, "_" + job.op)(job)
            result.setdefault("ok", True)
        except Cancelled:
            result = {"ok": False, "cancelled": True, "message": "Canceled."}
        except ValueError as e:
            result = {"ok": False, "message": str(e)}
        except OSError as e:
            if e.errno == errno.ENOSPC:
                msg = "Not enough space on the destination."
            else:
                msg = "%s: %s" % (os.path.basename(e.filename or "") or "File", e.strerror or e)
            result = {"ok": False, "message": msg}
        except Exception as e:  # noqa: BLE001
            _log.exception("File job %s", job.op)
            result = {"ok": False, "message": "That didn't work: %s" % e}
        job.result = result
        with self.lock:
            self.jobs.pop(job.id, None)
        payload = dict(result, jobId=job.id, op=job.op)
        _log.info("File job %s: %s", job.op, payload.get("message") or "fertig")
        self.post(self.emit, "files.done", payload)
        # Long jobs also report when the explorer is already closed: success like failure
        # (before, one learned nothing about "not enough space" after leaving)
        if self.notify is not None and time.monotonic() - started > 10 and not result.get("cancelled"):
            if result.get("ok"):
                self.post(self.notify.push, "Files: done", result.get("message") or "", "folder")
            else:
                self.post(self.notify.push, "Files: that didn't work", result.get("message") or "", "warn")

    def _progress(self, job: Job, force: bool = False) -> None:
        now = time.monotonic()
        if not force and now - getattr(job, "_shown", 0) < PROGRESS_GAP:
            return
        job._shown = now
        self.post(self.emit, "files.progress", {"jobId": job.id, "op": job.op, "done": job.done,
                                                "total": job.total, "current": job.current})

    def _copy(self, job: Job) -> dict:
        sizes = {p: walk_size(p)[0] for p in job.sources}
        job.total = sum(sizes.values())
        # On the same drive only a copy without reflink takes up new space (ext4)
        clones = reflinks(job.dest)
        self._check_space(job.dest, [p for p in job.sources if not (clones and same_device(p, job.dest))], sizes)
        made = []
        for src in job.sources:
            target = free_target(job.dest, os.path.basename(src.rstrip("/")))
            self._copy_whole(job, src, target)
            made.append(target)
        self._progress(job, force=True)
        return {"message": "%d copied." % len(made) if len(made) != 1 else "Copied: %s" % os.path.basename(made[0]),
                "paths": made}

    @staticmethod
    def _check_space(dest: str, far: list[str], sizes: dict[str, int]) -> None:
        """Before copying the sources far: does the space including SPACE_RESERVE suffice? Otherwise reject
        right away, not after minutes with ENOSPC (E99)."""
        need = sum(sizes.get(p, 0) for p in far)
        if need <= 0:
            return
        try:
            free = shutil.disk_usage(dest).free
        except OSError:
            return
        if free < need + SPACE_RESERVE:
            from .installer import human_size
            raise ValueError(TEXT_NO_SPACE % human_size(need + SPACE_RESERVE - free))

    def _copy_whole(self, job: Job, src: str, target: str) -> None:
        """Copies src to target (freely chosen, did not exist before). On abort or error
        the half copy is removed again: a half-empty folder under the original name looked
        finished and tempted one to delete the original."""
        try:
            self._copy_any(job, src, target)
        except BaseException as e:
            if isinstance(e, FileExistsError) and target in (e.filename, getattr(e, "filename2", None)):
                raise                           # target just appeared elsewhere: not ours, stays untouched
            try:
                st = os.lstat(target)
            except OSError:
                st = None                       # nichts angelegt
            if st is None:
                raise
            try:
                if stat.S_ISDIR(st.st_mode):
                    from .installer import trash
                    trash.remove_own_dir(target)    # the one deletion point of the product (E17)
                else:
                    os.unlink(target)
                _log.info("file job %s: half copy %s removed", job.op, target)
            except Exception as err:  # noqa: BLE001
                _log.warning("file job %s: half copy %s stays: %s", job.op, target, err)
            raise

    def _copy_any(self, job: Job, src: str, dst: str) -> None:
        if job.cancel.is_set():
            raise Cancelled()
        st = os.lstat(src)
        if stat.S_ISLNK(st.st_mode):
            os.symlink(os.readlink(src), dst)
        elif stat.S_ISDIR(st.st_mode):
            os.mkdir(dst)
            for name in sorted(os.listdir(src)):
                self._copy_any(job, os.path.join(src, name), os.path.join(dst, name))
            _copystat(src, dst)
        elif stat.S_ISREG(st.st_mode):
            self._copy_file(job, src, dst)
        # Devices, pipes, sockets: do not copy

    def _copy_file(self, job: Job, src: str, dst: str) -> None:
        job.current = os.path.basename(src)
        created = ok = False
        try:
            with open(src, "rb") as fin, open(dst, "xb") as fout:
                created = True                  # only now is dst our file (if it had existed, open would have raised)
                while True:
                    if job.cancel.is_set():
                        raise Cancelled()
                    try:
                        n = os.copy_file_range(fin.fileno(), fout.fileno(), CHUNK)
                    except OSError as e:
                        if e.errno not in (errno.EXDEV, errno.ENOSYS, errno.EINVAL, errno.EOPNOTSUPP):
                            raise
                        data = fin.read(CHUNK)
                        n = len(data)
                        fout.write(data)
                    if n == 0:
                        break
                    job.done += n
                    self._progress(job)
            _copystat(src, dst)
            ok = True
        finally:
            if created and not ok:
                try:
                    os.unlink(dst)              # eigene halbe Kopie
                except OSError:
                    pass

    def _move(self, job: Job) -> dict:
        moved, via_copy = [], 0
        # If something goes to another drive, progress counts that drive's bytes (otherwise at 50 GB
        # only "Verschieben …" stood there for minutes), otherwise the entries
        far = [src for src in job.sources if not same_device(src, job.dest)]
        sizes = {src: walk_size(src)[0] for src in far}
        self._check_space(job.dest, far, sizes)
        job.total = sum(sizes.values()) if far else len(job.sources)
        for src in job.sources:
            if job.cancel.is_set():
                raise Cancelled()
            name = os.path.basename(src.rstrip("/"))
            if src not in far:
                target = rename_free(src, job.dest, name)
                if not far:
                    job.done += 1
            else:
                # other drive: copy, then the original to the trash (recoverable)
                target = free_target(job.dest, name)
                self._copy_whole(job, src, target)
                self.trash_fn(src)
                via_copy += 1
            moved.append(target)
            self._progress(job, force=True)
        msg = "%d moved." % len(moved) if len(moved) != 1 else "Moved: %s" % os.path.basename(moved[0])
        if via_copy:
            msg += " The originals on the other drive are in the Trash."
        return {"message": msg, "paths": moved}

    def _trash(self, job: Job) -> dict:
        job.total = len(job.sources)
        for src in job.sources:
            if job.cancel.is_set():
                raise Cancelled()
            self.trash_fn(src)
            job.done += 1
            self._progress(job)
        return {"message": "%d moved to the Trash." % job.total if job.total != 1
                else "Moved to Trash: %s" % os.path.basename(job.sources[0].rstrip("/"))}

    def _restore(self, job: Job) -> dict:
        job.total = len(job.sources)
        made = []
        for src in job.sources:
            if job.cancel.is_set():
                raise Cancelled()
            job.current = os.path.basename(src)
            made.append(xdgtrash.restore(src, job.dirs))
            job.done += 1
            self._progress(job)
        return {"message": "%d restored." % len(made) if len(made) != 1 else "Restored to %s" % os.path.dirname(made[0]),
                "paths": made}

    def _purge(self, job: Job) -> dict:
        """Continue per entry, even if one does not go away (E99): Before, the first
        undeletable entry (always the newest) stopped every "empty", everything after stayed behind."""
        job.total = len(job.sources)
        gone, left = 0, []
        for src in job.sources:
            if job.cancel.is_set():
                raise Cancelled()
            job.current = os.path.basename(src)
            try:
                xdgtrash.delete(src, job.dirs)
                gone += 1
            except (ValueError, OSError) as e:
                _log.warning("Trash: %s stays: %s", src, e)
                left.append("%s: %s" % (job.current, _reason(e)))
            job.done += 1
            self._progress(job)
        if left:
            if not gone and len(left) == 1:
                return {"ok": False, "message": left[0]}
            shown = "; ".join(left[:3]) + (" …" if len(left) > 3 else "")
            return {"ok": False, "message": "%d deleted, %d %s left: %s" % (
                gone, len(left), "remains" if len(left) == 1 else "remain", shown)}
        return {"message": "%d permanently deleted." % job.total if job.total != 1 else "Permanently deleted."}

    def _empty(self, job: Job) -> dict:
        result = self._purge(job)
        if result.get("ok") is False:
            return result
        return {"message": "The Trash is empty."}

    def _rename(self, job: Job) -> dict:
        src = job.sources[0]
        target = os.path.join(os.path.dirname(src.rstrip("/")), job.name)
        if os.path.lexists(target):
            raise ValueError(TEXT_EXISTS)
        from .installer import trash
        try:
            trash.rename_noreplace(src, target)     # an os.rename would replace what appeared after the check
        except FileExistsError:
            raise ValueError(TEXT_EXISTS) from None
        return {"message": "Renamed.", "paths": [target]}

    def _mkdir(self, job: Job) -> dict:
        target = free_target(job.dest, job.name)
        os.mkdir(target)
        return {"message": "Folder created: %s" % os.path.basename(target), "paths": [target]}


def same_device(src: str, dest_dir: str) -> bool:
    return os.lstat(src).st_dev == os.stat(dest_dir).st_dev


def fs_type(path: str, mountinfo: str = "/proc/self/mountinfo") -> str:
    """File system on which path lives (longest matching mount point), "" if unknown."""
    real = os.path.realpath(path)
    best, kind = "", ""
    try:
        with open(mountinfo, encoding="utf-8", errors="surrogateescape") as f:
            for line in f:
                left, _, right = line.partition(" - ")
                fields = left.split(" ")
                if len(fields) < 5 or not right:
                    continue
                point = fields[4].replace("\\040", " ").replace("\\011", "\t").replace("\\134", "\\")
                if (real == point or real.startswith(point.rstrip("/") + "/")) and len(point) >= len(best):
                    best, kind = point, right.split(" ")[0].lower()
    except OSError:
        return ""
    return kind


def reflinks(dest_dir: str) -> bool:
    """Does copy_file_range clone on this drive (btrfs, xfs) instead of writing data? Unknown:
    no, then the space is simply checked."""
    return fs_type(dest_dir) in REFLINK_FSTYPES


def _reason(e: Exception) -> str:
    if isinstance(e, OSError):
        if e.errno == errno.ENOSPC:
            return "Not enough space."
        name = os.path.basename(e.filename or "")
        return "%s: %s" % (name, e.strerror or e) if name else str(e.strerror or e)
    return str(e)


def copy_mode(mode: int, is_dir: bool) -> int:
    """Permissions of the copy like cp: bits of the source without setuid/setgid, through the umask, and the
    owner may always write (folders: also read and enter). From an ISO/DVD (0555/0444)
    a copy would otherwise result that could be neither moved nor put in the trash, and
    from NTFS/exFAT (0777) one that anyone could write to."""
    mode = stat.S_IMODE(mode) & 0o777 & ~_UMASK | stat.S_IWUSR
    return mode | stat.S_IRWXU if is_dir else mode


def _copystat(src: str, dst: str) -> None:
    """Timestamps and permissions (E99: without permissions start.sh 0755 became a 0644, and a
    moved Linux game no longer started); permissions via copy_mode. Not on vfat/NTFS, silently."""
    try:
        st = os.lstat(src)
    except OSError:
        return
    if not stat.S_ISLNK(st.st_mode):
        try:
            os.chmod(dst, copy_mode(st.st_mode, stat.S_ISDIR(st.st_mode)))
        except (OSError, NotImplementedError):
            pass
    try:
        os.utime(dst, ns=(st.st_atime_ns, st.st_mtime_ns), follow_symlinks=False)
    except (OSError, NotImplementedError):
        pass


def gio_trash(path: str) -> None:
    """To the trash of the respective drive. Without trash: error, nothing deleted."""
    import gi
    gi.require_version("Gio", "2.0")
    from gi.repository import Gio, GLib
    try:
        Gio.File.new_for_path(path).trash(None)
    except GLib.Error as e:
        if e.matches(Gio.io_error_quark(), Gio.IOErrorEnum.NOT_SUPPORTED):
            raise ValueError(TEXT_NO_TRASH) from e
        raise ValueError("Couldn't move to Trash: %s" % e.message) from e
