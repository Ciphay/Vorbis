"""Extractor: unpack an archive into a fresh staging folder, then move it to the target with rename.

From docs/research/prototypes/apps/archive_extract.py. Flow of run():

  1. Rebuild the plan (probe); the plan coming from the UI is not trusted.
  2. Create the staging folder <games-folder>/.couch-staging-<random>/ (mkdir fails if it already
     exists), put the marker file with the random value into it and lock it (flock = "job running").
  3. 7z or unrar inside bubblewrap: everything read-only, only <staging>/inhalt writable,
     no network. Meanwhile statvfs every 3 s: below the reserve the job is aborted (finding 21).
  4. Remove symlinks that point outside; resolve a single top-level folder; write the marker file
     .couch-install.json into the game folder; rename to the target (never replaces anything).
  5. Remove the staging folder via trash.remove_staging(). If anything fails, do the same.

Nothing is ever extracted into an existing folder. The archive is only read and stays where it is.
Writing happens exclusively below the games folder.
E114: If the archive contains an installer program (Inno Setup, NSIS, MSI), the staging folder
with the extracted setup files is kept, and instead of the contents an empty game folder with a marker
goes to the target (make_game_folder). The JobManager runs the silent install into it; afterwards
it removes the staging folder via trash.remove_staging(), as with any other job.
Only exception (E100): unpack_into() extracts the archive of a store (itch.io) into the store's own,
freshly created and marked game folder, which contains nothing but the download folder besides the marker;
with the same protection rules (cage, staging folder inside the game folder, links, rename without replacing).

As a program (this is how the JobManager starts it, in its own process group):
    python3 -I -B extract.py < job.json        progress as JSON lines on stdout
The job arrives via stdin so the password is neither on a command line of this program nor
on disk. SIGTERM aborts and cleans up. If the parent process disappears, the same happens.

run() and main() block until the job is finished.
"""
from __future__ import annotations

if __name__ == "__main__" and not __package__:
    # Started as a script (python3 -I does not know the package path): add the package root and load as a module
    import os as _os
    import sys as _sys
    _sys.path.insert(0, _os.path.dirname(_os.path.dirname(_os.path.dirname(_os.path.realpath(__file__)))))
    from couch.installer.extract import main as _main
    _sys.exit(_main())

import fcntl
import json
import os
import re
import secrets
import selectors
import signal
import stat
import subprocess
import sys
import threading
import time
from typing import Callable

from .. import jsontext
from . import human_size, test_mode_violation, thread_limit
from . import probe, trash

PAYLOAD_DIR = "inhalt"          # subfolder of the staging folder that is extracted into
WATCH_INTERVAL = 3.0            # seconds between two looks at the free space
STOP_GRACE = 5.0                # how long the extractor may take after SIGTERM, then SIGKILL
START_FILE_SCAN_LIMIT = 50
WORKER_NICE = 10                # E30: priority of the worker and therefore of 7z/unrar

MSG_CANCELLED = "The installation was canceled."


class _Abort(Exception):
    def __init__(self, code: str, message: str, detail: str = ""):
        super().__init__(message)
        self.code, self.message, self.detail = code, message, detail


# ---------------------------------------------------------------- Staging folder

def make_staging(dest_root: str) -> tuple:
    """Creates <dest_root>/.couch-staging-<random>/ including marker and subfolder.

    Returns: (staging, contents, random value, lock). The lock (flock on the marker file) is
    held by the caller while it works; staging_in_use() uses it to detect a running job."""
    token = secrets.token_hex(16)
    staging = os.path.join(dest_root, trash.STAGING_PREFIX + token)
    os.mkdir(staging, 0o700)                 # fails if the name already exists
    lock_fd = os.open(os.path.join(staging, trash.STAGING_MARKER),
                      os.O_RDWR | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600)
    try:
        os.write(lock_fd, token.encode("ascii"))
        fcntl.flock(lock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        payload = os.path.join(staging, PAYLOAD_DIR)
        os.mkdir(payload, 0o755)
    except BaseException:
        os.close(lock_fd)       # the folder with the marker stays: the cleanup of orphaned staging folders removes it
        raise
    return staging, payload, token, lock_fd


def staging_in_use(staging: str) -> bool:
    """Is an extractor currently working in this staging folder? (It holds a lock on the marker.)"""
    try:
        fd = os.open(os.path.join(staging, trash.STAGING_MARKER), os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC)
    except OSError:
        return False
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        return False                         # got the lock: nobody is working (close releases it again)
    except OSError:
        return True
    finally:
        os.close(fd)


def make_game_folder(final_dir: str, fields: dict) -> dict:
    """Empty game folder with our marker (E114: target of an installer program). mkdir never replaces
    anything (FileExistsError). If the marker fails, the empty folder just created is removed again."""
    os.mkdir(final_dir, 0o755)
    try:
        return write_marker(final_dir, fields)
    except BaseException:
        try:
            os.rmdir(final_dir)              # only our own, just created and still empty folder
        except OSError:
            pass
        raise


def write_marker(folder: str, fields: dict) -> dict:
    """Writes .couch-install.json into a freshly extracted game folder (still in the staging folder)
    or into a freshly created game folder of the store (GOG/<title>, E99).

    Adds st_dev and the filesystem identifier. A file of the same name from the archive is
    replaced: the marker of an archive is never trusted."""
    dir_fd = os.open(folder, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC)
    try:
        st = os.fstat(dir_fd)
        marker = dict(fields, st_dev=st.st_dev, fsid=os.fstatvfs(dir_fd).f_fsid)
        tmp = "%s.%s.tmp" % (trash.MARKER_NAME, secrets.token_hex(4))
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC, 0o644, dir_fd=dir_fd)
        with os.fdopen(fd, "wb") as fh:
            fh.write(jsontext.dumps(marker, indent=1).encode("utf-8"))
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, trash.MARKER_NAME, src_dir_fd=dir_fd, dst_dir_fd=dir_fd)
        return marker
    finally:
        os.close(dir_fd)


# ---------------------------------------------------------------- Extracting

def extractor_argv(fmt: str, first: str, payload: str, password: str | None, tools: dict | None) -> list:
    """Extractor command inside the cage. May contain the password: never log it."""
    if fmt == "rar":
        # -ol-: do not create symlinks from the archive; -o+: overwrite (folder is fresh); -p-: never prompt
        argv = probe.tool_argv(tools, "unrar") + ["x", "-cfg-", "-y", "-o+", "-ol-", "-p" + (password or "-"),
                                                  "--", first, payload + "/"]
    else:
        # -bsp1: progress on stdout, -bso0: nothing else on stdout, -bse2: errors on stderr
        # -snld: create relative symlinks with ".." as long as they stay inside the extracted tree (common for Linux games).
        #        7z omits whatever points outside; the cage and remove_escaping_links() protect additionally.
        # -mmt:  at most MAX_THREADS threads (E30); without the switch 7z uses all cores.
        argv = probe.tool_argv(tools, "7z") + ["x", "-bsp1", "-bso0", "-bse2", "-y", "-snld", "-sccUTF-8",
                                               "-mmt=%d" % thread_limit(), "-o" + payload,
                                               "-p" + (password or probe.DUMMY_PW), "--", first]
    return probe.sandbox_argv(argv, read_only=[os.path.dirname(first)], writable=payload, tools=tools)


class ProgressParser:
    """Reads the progress from the output of 7z (-bsp1) or unrar.

    Both separate their messages with backspace characters instead of newlines. Fast archives
    deliver only one or two values; nobody may expect every percentage to appear."""

    def __init__(self, fmt: str, payload: str):
        self.rar = fmt == "rar"
        self.prefix = payload.rstrip("/") + "/"
        self.buf = b""
        self.percent = 0
        self.file: str | None = None

    def feed(self, chunk: bytes) -> bool:
        """Processes a piece of output. True if the percentage or the file changed."""
        self.buf += chunk
        pieces = re.split(rb"[\x08\r\n]+", self.buf)
        self.buf = pieces.pop()[-8192:]        # incomplete piece for the next round
        changed = False
        for piece in pieces:
            text = piece.decode("utf-8", "replace").strip()
            if not text:
                continue
            if self.rar:
                m = re.match(r"^(?:Extracting|Creating)\s+(.*?)(?:\s+OK)?$", text)
                if m and not text.startswith("Extracting from "):
                    name = m.group(1).strip()
                    self.file = name[len(self.prefix):] if name.startswith(self.prefix) else name
                    changed = True
                    continue
            m = re.match(r"^(\d{1,3})%(?:\s+\d+)?(?:\s+\S\s+(.*))?$", text)
            if m:
                percent = min(100, int(m.group(1)))
                if m.group(2):
                    self.file = m.group(2).strip()
                changed = changed or percent != self.percent or bool(m.group(2))
                self.percent = percent
        return changed


class _ErrorLines:
    """Sees every error line of the extractor (not just the end) and remembers whether any of them
    reports something other than an omitted dangerous symlink."""

    IGNORED_LINK = b"ERROR: Dangerous link path was ignored"

    def __init__(self):
        self.buf = b""
        self.links = 0
        self.other = 0

    def feed(self, chunk: bytes) -> None:
        *lines, self.buf = (self.buf + chunk).split(b"\n")
        self.buf = self.buf[-8192:]
        for line in lines:
            self._count(line)

    def _count(self, line: bytes) -> None:
        if not line.strip():
            return
        if line.startswith(self.IGNORED_LINK):
            self.links += 1
        else:
            self.other += 1

    def only_ignored_links(self) -> bool:
        self._count(self.buf)
        self.buf = b""
        return self.links > 0 and self.other == 0


def _signal_extractor(proc: subprocess.Popen, own_group: bool, sig: int) -> None:
    """Signal only to the extractor we started ourselves. Never by name, never to foreign groups."""
    if proc.poll() is not None:
        return                               # already exited and reaped: the PID no longer belongs to us
    try:
        if own_group:
            os.killpg(proc.pid, sig)         # the extractor's own session: group = its PID
        else:
            proc.send_signal(sig)            # shares the group with us: only the child itself (bwrap takes the rest down)
    except ProcessLookupError:
        pass


def _extract(argv: list, parser: ProgressParser, emit: Callable[[dict], None], *, free: Callable[[], int],
             reserve: int, watch_interval: float, cancel: threading.Event, own_group: bool, warnings_ok: bool,
             parent_alive: Callable[[], bool] | None, clock: Callable[[], float]) -> tuple:
    """Runs the extractor and watches space, cancellation and the parent process.

    Returns: (state, exit code, stderr tail) with state in "ok" | "cancelled" | "no-space" |
    "disk-gone" | "orphaned" | "failed" | "no-tool".
    warnings_ok (7z only): return code 1 counts as success. 7z also reports omitted dangerous
    symlinks as errors (return code 2); if those are the only error lines, the run counts as success
    and the links are simply missing."""
    try:
        proc = subprocess.Popen(argv, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                start_new_session=own_group, env=probe.TOOL_ENV, cwd="/")
    except OSError as exc:
        return "no-tool", -1, str(exc.strerror or exc)
    selector = selectors.DefaultSelector()
    selector.register(proc.stdout, selectors.EVENT_READ, "out")
    selector.register(proc.stderr, selectors.EVENT_READ, "err")
    open_streams = 2
    errors = b""
    error_lines = _ErrorLines()
    reason = None
    kill_at = None
    next_watch = clock() + watch_interval
    last_emit = 0.0
    try:
        while open_streams:
            for key, _events in selector.select(0.2):
                chunk = os.read(key.fileobj.fileno(), 65536)
                if not chunk:
                    selector.unregister(key.fileobj)
                    open_streams -= 1
                elif key.data == "err":
                    errors = (errors + chunk)[-8192:]
                    error_lines.feed(chunk)
                elif parser.feed(chunk) and reason is None and clock() - last_emit >= 0.2:
                    last_emit = clock()
                    emit({"event": "progress", "percent": min(parser.percent, 99), "file": parser.file})
            now = clock()
            if reason is None:
                if cancel.is_set():
                    reason = "cancelled"
                elif now >= next_watch:
                    next_watch = now + watch_interval
                    try:
                        low = free() < reserve
                    except OSError:
                        reason = "disk-gone"      # disk pulled out: statvfs fails
                    else:
                        if low:
                            reason = "no-space"
                        elif parent_alive is not None and not parent_alive():
                            reason = "orphaned"
                if reason is not None:
                    _signal_extractor(proc, own_group, signal.SIGTERM)
                    kill_at = now + STOP_GRACE
            elif kill_at is not None and now >= kill_at:
                _signal_extractor(proc, own_group, signal.SIGKILL)
                kill_at = None
        code = proc.wait()
    finally:
        selector.close()
        if proc.poll() is None:              # only after an exception above: leave nothing behind
            _signal_extractor(proc, own_group, signal.SIGKILL)
            proc.wait()
        proc.stdout.close()
        proc.stderr.close()
    tail = errors.decode("utf-8", "replace").strip()
    if reason is None and code < 0:
        time.sleep(0.05)                     # signal to the whole group: give our own handler a moment
        if cancel.is_set():
            reason = "cancelled"
    if reason is not None:
        return reason, code, tail
    if code == 0 or (code == 1 and warnings_ok and "bwrap:" not in tail):
        return "ok", code, tail              # 7z: 1 = warning (e.g. data after the end of the archive)
    if code == 2 and warnings_ok and error_lines.only_ignored_links():
        return "ok", code, tail              # 7z: only omitted symlinks
    return "failed", code, tail


def _failure(fmt: str, code: int, tail: str) -> tuple:
    """Extractor error -> (short code, German sentence)."""
    low = tail.lower()
    if "bwrap:" in low:
        return "no-sandbox", "The sandboxed extractor (bubblewrap) couldn't start."
    if "wrong password" in low or "incorrect password" in low or (fmt == "rar" and code == 11):
        return "password-wrong", "Incorrect password."
    if "no space left" in low or "errno=28" in low:
        return "no-space", "Ran out of space while extracting."
    if "cannot find volume" in low or "unexpected end" in low or "missing volume" in low or (fmt == "rar" and code == 6):
        return "incomplete", "Parts of the archive are missing or it's incomplete."
    if "crc failed" in low or "data error" in low or "checksum error" in low or (fmt == "rar" and code == 3):
        return "damaged", "The archive is damaged."
    return "extract-failed", "The archive couldn't be extracted."


# ---------------------------------------------------------------- Post-processing

def _is_real_dir(path: str) -> bool:
    try:
        return stat.S_ISDIR(os.lstat(path).st_mode)
    except OSError:
        return False


def _is_real_file(path: str) -> bool:
    try:
        return stat.S_ISREG(os.lstat(path).st_mode)
    except OSError:
        return False


def _single_top(payload: str, names: list) -> tuple:
    """A single real top-level folder, next to it only extras (readme, shortcut, probe.only_strays)?
    Returns: (name of the top-level folder or None, the remaining names). Decided on the extracted content."""
    dirs = [n for n in names if _is_real_dir(os.path.join(payload, n))]
    others = [n for n in names if n not in dirs]
    if len(dirs) == 1 and all(_is_real_file(os.path.join(payload, n)) for n in others) and \
            probe.only_strays([(n, os.path.getsize(os.path.join(payload, n))) for n in others]):
        return dirs[0], others
    return None, others


def verify_start_file(install_dir: str, rel: str) -> str | None:
    """Checks a start file: relative path without "..", ordinary file inside the game folder.

    Returns: the cleaned relative path or None. Read-only."""
    if not isinstance(rel, str) or not rel or "\0" in rel or rel.startswith("/"):
        return None
    parts = [p for p in rel.replace("\\", "/").split("/") if p not in ("", ".")]
    if not parts or ".." in parts:
        return None
    clean = "/".join(parts)
    root = os.path.realpath(install_dir)
    full = os.path.join(root, clean)
    if not _is_real_file(full) or not os.path.realpath(full).startswith(root + os.sep):
        return None
    return clean


def scan_start_files(install_dir: str, platform: str, limit: int = START_FILE_SCAN_LIMIT) -> list:
    """Fallback list of possible start files when none of the scored candidates exists on disk.

    Read-only, at most four levels deep. Returns: [{"path", "score": 0, "why": []}]."""
    root = os.path.realpath(install_dir)
    found = []
    for dirpath, dirnames, filenames in os.walk(root, followlinks=False):
        depth = dirpath[len(root):].count(os.sep)
        if depth >= 4:
            dirnames[:] = []
        for name in sorted(filenames, key=str.casefold):
            low = name.lower()
            wanted = low.endswith(".exe") if platform == "windows" else \
                low.endswith((".sh", ".x86_64", ".x64", ".x86", ".appimage"))
            if wanted and _is_real_file(os.path.join(dirpath, name)):
                found.append({"path": os.path.relpath(os.path.join(dirpath, name), root), "score": 0, "why": []})
                if len(found) >= limit:
                    return found
    return found


def _verified_candidates(plan: dict, top: str | None, source: str) -> list:
    """Check candidates from the listing against the extracted folder (path in the finished game folder)."""
    verified = []
    for cand in plan.get("candidates", []):
        archive_path = cand.get("archive_path") or ""
        if top is not None:
            if not archive_path.startswith(top + "/"):
                continue
            rel = archive_path[len(top) + 1:]
        else:
            rel = archive_path
        clean = verify_start_file(source, rel)
        if clean:
            verified.append({"path": clean, "score": cand.get("score", 0), "why": cand.get("why", [])})
    return verified or scan_start_files(source, plan.get("platform") or "windows")


def _move(source: str, final: str) -> None:
    """The single step to the target: rename within the same filesystem, never replaces anything."""
    try:
        trash.rename_noreplace(source, final)
    except FileExistsError:
        raise _Abort("target-exists", "“%s” now already exists at the destination." % os.path.basename(final))
    except OSError as exc:
        raise _Abort("move-failed", "The game couldn't be moved into place.", str(exc.strerror or exc))
    try:                                     # flush the directory entry to disk
        fd = os.open(os.path.dirname(final), os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)
    except OSError:
        pass


def marker_fields(spec: dict, plan: dict, real_root: str) -> dict:
    """Content of the marker file of a game folder created by the archive installer."""
    return {"version": 1, "token": spec["token"], "entry_id": spec.get("entry_id"),
            "title": spec.get("title") or plan["title"], "archive": os.path.basename(plan["archive"]),
            "games_root": real_root, "folder": plan["target"]["name"], "created": time.time(),
            "created_iso": time.strftime("%Y-%m-%dT%H:%M:%S%z"), "couch_version": str(spec.get("version") or "")}


def _place_setup(plan: dict, spec: dict, payload: str, real_root: str, may_continue: Callable[[], bool]) -> dict:
    """E114: The archive contains an installer program. It stays in the staging folder (it runs there,
    the JobManager removes it afterwards); an empty game folder with a marker goes to the target.
    Raises _Abort; then nothing is left at the target."""
    from . import setupexe
    rel = str(plan.get("exe") or "")
    if plan.get("layout") == "single-folder" and plan.get("top_folder"):
        rel = plan["top_folder"] + "/" + rel
    clean = verify_start_file(payload, rel)
    if clean is None:
        raise _Abort("bad-content", "The installer is missing from the unpacked archive.")
    installer = os.path.join(os.path.realpath(payload), clean)
    kind = setupexe.installer_type(installer)
    if not kind:
        # only visible here (the listing only gives names); the staging folder goes away as with any error
        raise _Abort("unknown-installer", setupexe.MSG_UNKNOWN)
    if not may_continue():
        raise _Abort("cancelled", MSG_CANCELLED)
    final = plan["target"]["dir"]
    try:
        make_game_folder(final, marker_fields(spec, plan, real_root))
    except FileExistsError:
        raise _Abort("target-exists", "“%s” now already exists at the destination." % os.path.basename(final))
    except OSError as exc:
        raise _Abort("move-failed", "The game folder couldn't be created.", str(exc.strerror or exc))
    return {"path": final, "installer": installer, "installer_type": kind, "keep_staging": True,
            "candidates": [], "needs_choice": False}


def _install(plan: dict, spec: dict, payload: str, real_root: str, may_continue: Callable[[], bool]) -> dict:
    """Turns the extracted content into the finished game and moves it to the target.

    Raises _Abort; then nothing is left at the target (for ROM files at most the files already moved,
    which the message names)."""
    removed_links = trash.remove_escaping_links(payload)
    target = plan["target"]
    names = sorted(os.listdir(payload))
    if not names:
        raise _Abort("empty", "The archive contains no files.")
    result = {"mode": target["mode"], "removed_links": removed_links}

    if target["mode"] == "game" and plan.get("kind") == "windows-installer":
        return dict(result, **_place_setup(plan, spec, payload, real_root, may_continue))

    if target["mode"] == "game":
        # A single real top-level folder becomes the game folder (extras next to it such as a readme or a
        # shortcut stay behind in the staging folder and vanish with it), otherwise the whole content.
        # Decided on the extracted content, not on the listing.
        top, others = _single_top(payload, names)
        if top:
            result["dropped"] = others
        source = os.path.join(payload, top) if top else payload
        if top:
            # Only the top-level folder moves to the target: check links against it, otherwise
            # "Game/neighbour -> ../Other Game" would afterwards point to a neighbouring game in the games folder
            result["removed_links"] = removed_links + [
                top + "/" + r for r in trash.remove_escaping_links(payload, within=source)]
        if not os.listdir(source):
            raise _Abort("empty", "The archive contains no files.")
        os.chmod(source, 0o755)              # a write-protected top-level folder could not be moved
        candidates = _verified_candidates(plan, top, source)
        try:
            write_marker(source, marker_fields(spec, plan, real_root))
        except OSError as exc:
            raise _Abort("bad-content", "Couldn't write the marker file.", str(exc.strerror or exc))
        if not may_continue():
            raise _Abort("cancelled", MSG_CANCELLED)
        _move(source, target["dir"])
        result.update(path=target["dir"], candidates=candidates, needs_choice=probe.needs_choice(candidates))
        return result

    if target["mode"] == "rom-folder":
        # Wii U: the folder with code/*.rpx and meta/meta.xml, searched on disk (the listing is not trusted)
        source = None
        for dirpath, dirnames, _filenames in os.walk(payload, followlinks=False):
            dirnames.sort()
            code, meta = os.path.join(dirpath, "code"), os.path.join(dirpath, "meta", "meta.xml")
            if _is_real_dir(code) and _is_real_file(meta) and any(n.lower().endswith(".rpx") for n in os.listdir(code)):
                source = dirpath
                break
        if source is None:
            raise _Abort("bad-content", "No Wii U game folder was found in the archive.")
        if source != payload:
            result["removed_links"] = removed_links + [
                os.path.relpath(source, payload) + "/" + r
                for r in trash.remove_escaping_links(payload, within=source)]
        os.chmod(source, 0o755)
        if not may_continue():
            raise _Abort("cancelled", MSG_CANCELLED)
        _move(source, target["dir"])
        result.update(path=target["dir"], files=[target["name"]])
        return result

    # rom-files: each ROM file individually into the ROM folder; existing files are never replaced
    system = plan["system"]
    found = {}
    for dirpath, dirnames, filenames in os.walk(payload, followlinks=False):
        dirnames.sort()
        for name in sorted(filenames):
            if probe.ROM_EXT.get(name.rsplit(".", 1)[-1].lower()) == system and _is_real_file(os.path.join(dirpath, name)):
                safe = probe.safe_folder_name(name)
                if safe in found:
                    raise _Abort("bad-content", "The archive contains several ROM files with the same name.")
                found[safe] = os.path.join(dirpath, name)
    if not found:
        raise _Abort("bad-content", "No ROM file was found in the archive.")
    existing = [name for name in found if os.path.lexists(os.path.join(target["dir"], name))]
    if existing:
        raise _Abort("target-exists", "There's already a file with this name in the ROM folder: %s." % ", ".join(existing))
    if not may_continue():
        raise _Abort("cancelled", MSG_CANCELLED)
    moved = []
    for name, source in found.items():
        try:
            _move(source, os.path.join(target["dir"], name))
        except _Abort as abort:
            if moved:
                abort.message += " Already moved: %s." % ", ".join(moved)
            raise
        moved.append(name)
    result.update(path=target["dir"], files=moved)
    return result


# ---------------------------------------------------------------- Flow

def run(spec: dict, emit: Callable[[dict], None], *, statvfs=os.statvfs, watch_interval: float = WATCH_INTERVAL,
        cancel: threading.Event | None = None, own_group: bool = True,
        parent_alive: Callable[[], bool] | None = None, clock: Callable[[], float] = time.monotonic) -> dict:
    """Executes an install job. Blocks until the end. Returns the last event.

    spec: {"archive", "password"?, "games_root", "reserve_bytes", "folder"?, "title"?, "final_dir"?,
           "token" (32 hex characters, goes into the marker), "entry_id"?, "rom_dirs"?, "tools"?, "version"?,
           "parent_pid"? (only for main(): PID of the requester)}
    emit(event): receives dicts with "event" in
        "plan"      {kind, platform, system, title, files, bytes, target, warnings}
        "staging"   {path, token}
        "progress"  {percent 0…99, file}
        "state"     {state: "finishing"}
        "cleanup" / "cleanup-refused" {path, reason?}
        at the end exactly one of:
        "done"      {mode, path, title, kind, platform, system, candidates, needs_choice, files, removed_links, warnings, seconds}
                    E114 with installer program additionally: installer (absolute path in the staging folder),
                    installer_type, keep_staging (the staging folder is still there)
        "cancelled" {message}
        "failed"    {code, message, detail}
    statvfs, watch_interval, clock: pluggable for tests (space watcher).
    cancel: event that triggers cancellation. own_group=True starts the extractor in its own
    process group (default for calls within the same process); the worker subprocess uses False,
    because the whole worker already has its own group there.
    parent_alive: returns False as soon as the requester has disappeared (then abort)."""
    cancel = cancel or threading.Event()
    started = clock()

    def finish(event: str, **data) -> dict:
        data["event"] = event
        emit(data)
        return data

    def fail(code: str, message: str, detail: str = "") -> dict:
        password = spec.get("password")
        if password and detail:
            detail = detail.replace(password, "***")    # should never happen; better safe than sorry
        return finish("failed", code=code, message=message, detail=detail[-400:])

    # 1 Check the job and rebuild the plan ourselves
    token = spec.get("token")
    games_root = spec.get("games_root")
    if not isinstance(token, str) or not trash.TOKEN_RE.match(token) or not isinstance(spec.get("archive"), str) \
            or not isinstance(games_root, str):
        return fail("bad-spec", "The install job is incomplete.")
    reserve = int(spec.get("reserve_bytes") or 0)
    tools = spec.get("tools") or None
    password = spec.get("password") or None
    plan = probe.probe(spec["archive"], password, games_root=games_root, reserve_bytes=reserve,
                       rom_dirs=spec.get("rom_dirs") or {}, folder=spec.get("folder") or None,
                       verify_password=False, tools=tools, statvfs=statvfs)
    if not plan["ready"]:
        return fail(plan["status"], plan["message"])
    if plan.get("format") not in probe.SUPPORTED_FORMATS:
        # E114: An installer program as a file is not extracted; the JobManager does that itself
        return fail("plan-changed", "This file isn't an archive. Please check it again.")
    target = plan["target"]
    if spec.get("final_dir") and os.path.realpath(spec["final_dir"]) != os.path.realpath(target["dir"]):
        return fail("plan-changed", "The archive has changed since it was checked. Please check it again.")
    emit({"event": "plan", "kind": plan["kind"], "platform": plan["platform"], "system": plan["system"],
          "title": spec.get("title") or plan["title"], "files": plan["files"], "bytes": plan["unpacked_bytes"],
          "target": target["dir"], "warnings": plan["issues"]})
    real_root = os.path.realpath(games_root)

    # 2 Staging folder in the games folder (same filesystem as the target)
    try:
        staging, payload, staging_token, lock_fd = make_staging(real_root)
    except OSError as exc:
        return fail("no-staging", "Couldn't create a temporary folder in the games location.", str(exc.strerror or exc))
    emit({"event": "staging", "path": staging, "token": staging_token})

    def cleanup() -> None:
        try:
            trash.remove_staging(staging, real_root, staging_token)
            emit({"event": "cleanup", "path": staging})
        except (trash.Refuse, OSError, RecursionError) as exc:
            # Better to leave leftovers than touch something foreign; the JobManager tries again at the next start
            emit({"event": "cleanup-refused", "path": staging, "reason": str(exc)})

    def may_continue() -> bool:
        return not cancel.is_set() and (parent_alive is None or parent_alive())

    try:
        # 3 Extract in the cage, with space watcher
        argv = extractor_argv(plan["format"], plan["archive"], payload, password, tools)
        state, code, tail = _extract(
            argv, ProgressParser(plan["format"], payload), emit,
            free=lambda: probe.free_bytes(real_root, statvfs), reserve=reserve, watch_interval=watch_interval,
            cancel=cancel, own_group=own_group, warnings_ok=plan["format"] != "rar",   # unrar: only 0 is good
            parent_alive=parent_alive, clock=clock)
        if state == "ok" and not may_continue():
            state = "cancelled"
        if state == "ok":
            # 4 Post-processing and the step to the target
            emit({"event": "state", "state": "finishing"})
            try:
                result = _install(plan, spec, payload, real_root, may_continue)
            except _Abort as abort:
                cleanup()
                if abort.code == "cancelled":
                    return finish("cancelled", message=MSG_CANCELLED)
                return fail(abort.code, abort.message, abort.detail)
            except (trash.Refuse, OSError) as exc:
                cleanup()
                return fail("install-failed", "The game couldn't be set up after extracting.", str(exc))
            # 5 Remove the staging folder (the content is already at the target). E114: With an installer program
            #   it stays; the JobManager runs it from there and removes it afterwards
            if not result.get("keep_staging"):
                cleanup()
            return finish("done", title=spec.get("title") or plan["title"], kind=plan["kind"],
                          platform=plan["platform"], system=plan["system"], warnings=plan["issues"],
                          seconds=round(clock() - started, 1), **result)
        cleanup()
        if state in ("cancelled", "orphaned"):
            return finish("cancelled", message=MSG_CANCELLED)
        if state == "no-space":
            return fail("no-space", "The games location is running out of space (less than %s free). The "
                                    "installation was cancelled." % human_size(reserve))
        if state == "disk-gone":
            return fail("no-target", "The games location became unreachable during the installation.")
        if state == "no-tool":
            return fail("no-sandbox", "The sandboxed extractor (bubblewrap) is missing on this system.", tail)
        code_name, message = _failure(plan["format"], code, tail)
        return fail(code_name, message, tail)
    except BaseException:
        cleanup()                            # unexpected error: leave nothing half-extracted behind
        raise
    finally:
        os.close(lock_fd)


# ---------------------------------------------------------------- Store folder (E100)
# itch.io games often come as an archive. Unlike run(), the game folder already exists here: the
# store's queue creates <games-folder>/itch.io/<title> with our marker and downloads into a
# subfolder of it (keep). unpack_into() extracts exactly there, with the same protection rules as run():
# tool in the cage (only the staging folder writable, no network), staging folder inside the game folder
# (same filesystem), space watcher, links pointing outside removed, single top-level folder resolved,
# moved only via rename without replacing. probe() and check_games_root() do not run here: the folder
# is one level deeper than the games folder and demonstrably ours (marker with random value).

STORE_RESERVE = 1 << 30          # this much stays free at least when extracting a store game
TAR_FORMATS = ("tar", "gz", "xz", "bz2", "zst")
LISTING_LIMIT = 200_000          # at most this many entries are evaluated by the start-file search


def tar_argv(archive: str, payload: str, tools: dict | None) -> list:
    """tar in the cage (E100). GNU tar detects the compression itself; owners are not preserved.
    What pointed out of the content is prevented by the cage (only payload writable) and afterwards
    remove_escaping_links()."""
    argv = probe.tool_argv(tools, "tar") + ["-x", "--no-same-owner", "--no-overwrite-dir", "-f", archive, "-C", payload]
    return probe.sandbox_argv(argv, read_only=[os.path.dirname(archive)], writable=payload, tools=tools)


def _listing(source: str, names: list) -> list:
    """Entries (like list_7z) of the names in source, recursive, without following links. Read-only."""
    out = []
    for name in names:
        full = os.path.join(source, name)
        if _is_real_dir(full):
            out.append({"path": name, "size": 0, "dir": True, "encrypted": False, "link": False})
            for dirpath, dirnames, filenames in os.walk(full, followlinks=False):
                dirnames.sort()
                rel_dir = os.path.relpath(dirpath, source)
                for d in dirnames:
                    out.append({"path": rel_dir + "/" + d, "size": 0, "dir": True, "encrypted": False, "link": False})
                for f in sorted(filenames):
                    path = os.path.join(dirpath, f)
                    try:
                        st = os.lstat(path)
                    except OSError:
                        continue
                    out.append({"path": rel_dir + "/" + f, "size": st.st_size if stat.S_ISREG(st.st_mode) else 0,
                                "dir": False, "encrypted": False, "link": stat.S_ISLNK(st.st_mode)})
                if len(out) > LISTING_LIMIT:
                    return out
        else:
            try:
                st = os.lstat(full)
            except OSError:
                continue
            out.append({"path": name, "size": st.st_size if stat.S_ISREG(st.st_mode) else 0, "dir": False,
                        "encrypted": False, "link": stat.S_ISLNK(st.st_mode)})
    return out


def _into(payload: str, real: str, title: str, skip: set, platform: str, may_continue: Callable[[], bool]) -> dict:
    """Move the extracted content into the real game folder (unpack_into). Raises _Abort; whatever
    has already been moved stays in the (own) game folder, which the caller then removes as a whole."""
    removed = trash.remove_escaping_links(payload)
    names = sorted(os.listdir(payload))
    if not names:
        raise _Abort("empty", "The archive contains no files.")
    # A single real top-level folder is resolved (as in run()); extras next to it stay behind
    top, _others = _single_top(payload, names)
    source = os.path.join(payload, top) if top else payload
    if top:
        # Measured against what actually moves (otherwise "../Neighbour" would afterwards point to a neighbouring game)
        removed = removed + [top + "/" + r for r in trash.remove_escaping_links(payload, within=source)]
        os.chmod(source, 0o755)                  # a write-protected top-level folder would yield nothing
    # Our marker and the download folder are never taken over from the archive
    moving = [n for n in sorted(os.listdir(source)) if n not in skip and not n.startswith(trash.STAGING_PREFIX)]
    if not moving:
        raise _Abort("empty", "The archive contains no files.")
    if not may_continue():
        raise _Abort("cancelled", MSG_CANCELLED)
    moved = []
    for name in moving:
        full = os.path.join(source, name)
        if _is_real_dir(full):
            # rename of a folder to another place needs write permission on it (entry "..")
            os.chmod(full, stat.S_IMODE(os.lstat(full).st_mode) | 0o700)
        _move(full, os.path.join(real, name))
        moved.append(name)
    found = start_candidates(real, title, skip=tuple(skip), platform=platform)
    return dict(found, moved=moved, removed_links=removed, top=top)


def start_candidates(folder: str, title: str, skip: tuple = (), platform: str = "") -> dict:
    """Rate the start files of a finished game folder, as in the archive installer (probe.classify),
    without the names in skip (marker, download folder) and without staging folders (E100: after extraction
    or an installer of a store). Read-only.
    Returns: {"kind", "platform", "candidates" [{path, score, why}], "needs_choice", "installer"}."""
    real = os.path.realpath(folder)
    skip = set(skip) | {trash.MARKER_NAME}
    try:
        names = [n for n in sorted(os.listdir(real)) if n not in skip and not n.startswith(trash.STAGING_PREFIX)]
    except OSError:
        names = []
    content = probe.classify(_listing(real, names), title or os.path.basename(real)) if names else {}
    kind = content.get("kind") or "unknown"
    plat = "linux" if kind == "linux-game" else "windows" if kind == "windows-game" else platform or "windows"
    # archive_path is here the path in the game folder (path without a single top-level folder)
    candidates = []
    for cand in content.get("candidates") or []:
        clean = verify_start_file(real, cand.get("archive_path") or "")
        if clean:
            candidates.append({"path": clean, "score": cand.get("score", 0), "why": cand.get("why", [])})
    if not candidates:
        candidates = [c for c in scan_start_files(real, plat)
                      if c["path"].split("/")[0] not in skip and not c["path"].startswith(trash.STAGING_PREFIX)]
    installer = ""
    if kind == "windows-installer" and content.get("exe"):
        rel = content["exe"]
        if content.get("layout") == "single-folder" and content.get("top_folder"):
            rel = content["top_folder"] + "/" + rel
        installer = verify_start_file(real, rel) or ""
    return {"kind": kind, "platform": plat, "candidates": candidates[:12], "needs_choice": probe.needs_choice(candidates),
            "installer": installer}


def unpack_into(archive: str, target: str, token: str, *, title: str = "", platform: str = "", keep: tuple = (),
                reserve: int = STORE_RESERVE, cancel: threading.Event | None = None, tools: dict | None = None,
                statvfs=os.statvfs, watch_interval: float = WATCH_INTERVAL,
                clock: Callable[[], float] = time.monotonic, emit: Callable[[dict], None] | None = None) -> dict:
    """Extract the archive of a store into its own, freshly created game folder (E100). Blocks.

    target: real folder (not a link) with our marker (random value token), which otherwise contains only the
    names in keep (the download folder, with the archive in it). Old staging folders of an
    aborted run in it are removed via trash.remove_staging(). zip/7z/rar with 7z or unrar,
    tar (also .gz/.xz/.bz2/.zst) with tar, each in the cage.
    Returns: {"ok": True, "kind" (probe.classify), "platform", "candidates" [{path, score, why}],
    "needs_choice", "installer" (installer in the archive, path in the game folder, otherwise ""), "moved", "removed_links"}
    or {"ok": False, "code", "message", "detail"}; abort via cancel: code "cancelled".
    emit receives {"event": "progress", "percent", "file"} as in run()."""
    cancel = cancel or threading.Event()
    emit = emit or (lambda event: None)

    def fail(code: str, message: str, detail: str = "") -> dict:
        return {"ok": False, "code": code, "message": message, "detail": str(detail or "")[-400:]}

    # 1 The game folder: real, our marker with this random value, otherwise only keep
    if not isinstance(token, str) or not trash.TOKEN_RE.match(token) or not isinstance(archive, str):
        return fail("bad-spec", "The install job is incomplete.")
    if not isinstance(target, str) or not os.path.isabs(target) or os.path.islink(target) or not _is_real_dir(target):
        return fail("no-target", "The game folder is missing or isn't a real folder.")
    real = os.path.realpath(target)
    violation = test_mode_violation(real)
    if violation:
        return fail("test-mode", violation)
    try:
        marker = trash.read_marker(real)
    except trash.Refuse:
        return fail("marker-missing", "Our marker is missing from the game folder. It won't be touched.")
    if marker.get("token") != token:
        return fail("marker-mismatch", "The marker in the game folder belongs to a different job. It won't be touched.")
    for item in trash.list_staging(real):        # leftover of a run that a restart interrupted
        if staging_in_use(item["path"]):
            return fail("busy", "This game folder is already being unpacked.")
        try:
            trash.remove_staging(item["path"], real, item["token"])
        except (trash.Refuse, OSError) as exc:
            return fail("staging-left", "There's an old staging folder in the game folder that can't be removed.",
                        str(exc))
    skip = {trash.MARKER_NAME} | {str(k) for k in keep}
    if [n for n in os.listdir(real) if n not in skip]:
        return fail("target-not-empty", "There's already something else in the game folder. Nothing will be overwritten.")
    if not _is_real_file(archive):
        return fail("no-archive", "The downloaded file is missing.")
    fmt = probe.sniff(archive)
    if fmt not in ("zip", "7z", "rar") + TAR_FORMATS:
        return fail("unsupported", "The Vorbis OS doesn't know this type of archive.")

    # 2 Staging folder in the game folder (same filesystem as the target)
    try:
        staging, payload, staging_token, lock_fd = make_staging(real)
    except OSError as exc:
        return fail("no-staging", "Couldn't create a staging folder in the game folder.", str(exc.strerror or exc))

    def may_continue() -> bool:
        return not cancel.is_set()

    try:
        # 3 Extract in the cage, with space watcher
        tar = fmt in TAR_FORMATS
        argv = tar_argv(archive, payload, tools) if tar else extractor_argv(fmt, archive, payload, None, tools)
        state, code, tail = _extract(
            argv, ProgressParser("tar" if tar else fmt, payload), emit,
            free=lambda: probe.free_bytes(real, statvfs), reserve=int(reserve), watch_interval=watch_interval,
            cancel=cancel, own_group=True, warnings_ok=fmt in ("zip", "7z"), parent_alive=None, clock=clock)
        if state == "ok" and not may_continue():
            state = "cancelled"
        if state in ("cancelled", "orphaned"):
            return fail("cancelled", MSG_CANCELLED)
        if state == "no-space":
            return fail("no-space", "Space is running low (less than %s free). The installation was canceled." % human_size(reserve))
        if state == "disk-gone":
            return fail("no-target", "The games location became unreachable during the installation.")
        if state == "no-tool":
            return fail("no-sandbox", "The sandboxed extractor (bubblewrap) is missing on this system.", tail)
        if state != "ok":
            code_name, message = _failure("tar" if tar else fmt, code, tail)
            return fail(code_name, message, tail)
        # 4 Post-processing and the steps into the game folder
        try:
            result = _into(payload, real, title, skip, platform, may_continue)
        except _Abort as abort:
            return fail(abort.code, abort.message, abort.detail)
        except (trash.Refuse, OSError) as exc:
            return fail("install-failed", "The game couldn't be set up after extracting.", str(exc))
        return dict(result, ok=True)
    finally:
        try:
            trash.remove_staging(staging, real, staging_token)
        except (trash.Refuse, OSError, RecursionError) as exc:
            # better to leave it than touch something foreign; the next run tries again
            emit({"event": "cleanup-refused", "path": staging, "reason": str(exc)})
        os.close(lock_fd)


def main(argv: list | None = None, *, statvfs=os.statvfs, watch_interval: float = WATCH_INTERVAL) -> int:
    """Worker subprocess: job as JSON from stdin, events as JSON lines to stdout.

    Return value: 0 done, 130 cancelled, 1 failed, 2 no readable job."""
    try:
        spec = json.loads(sys.stdin.read())
        if not isinstance(spec, dict):
            raise ValueError("not an object")
    except ValueError:
        sys.stdout.write(json.dumps({"event": "failed", "code": "bad-spec",
                                     "message": "The install job can't be read.", "detail": ""}) + "\n")
        return 2
    cancel = threading.Event()
    for sig in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP):
        signal.signal(sig, lambda *_args: cancel.set())
    try:
        # A running game should not notice the extraction (E30). The value is inherited by
        # bubblewrap and 7z/unrar; the disk priority (ionice -c3) is set by the caller beforehand.
        os.nice(WORKER_NICE)
    except OSError:
        pass
    # The requester gives its PID: this way it is also noticed if it vanished before this point
    parent = spec.get("parent_pid") if isinstance(spec.get("parent_pid"), int) else os.getppid()

    def emit(event: dict) -> None:
        try:
            sys.stdout.write(jsontext.dumps(event) + "\n")
            sys.stdout.flush()
        except (OSError, ValueError):
            cancel.set()                     # nobody is listening any more: abort and clean up

    result = run(spec, emit, statvfs=statvfs, watch_interval=watch_interval, cancel=cancel, own_group=False,
                 parent_alive=lambda: os.getppid() == parent)
    try:
        sys.stdout.flush()
    except (OSError, ValueError):
        os.dup2(os.open(os.devnull, os.O_WRONLY), 1)     # broken pipe: do not stumble again on exit
    return {"done": 0, "cancelled": 130}.get(result.get("event"), 1)
