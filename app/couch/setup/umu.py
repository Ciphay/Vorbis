"""umu-launcher without a system package (E105, blueprint 8.9): the ZIP app from the GitHub release into the own
folder <data>/tools/umu-<VERSION>/, plus the link <data>/tools/umu to the folder with umu-run.
paths.tool("umu-run") then finds it (<data>/tools/umu/umu-run).

Only if paths.tool("umu-run") finds nothing. Version and checksum are fixed in the code (pattern
store/epic_account.py): address and sha256 from the GitHub API of the reading round. Loading with a partial file
(<archive>.part, resuming via Range), then sha256, then tarfile with filter "data" plus own
checks into an own staging folder and rename to the target place. Layout of the archive unconfirmed:
exactly one file named umu-run is searched for. Needs python3 ≥ 3.10 on the system.

In test mode only from COUCH_SETUP_UMU_URL (127.0.0.1); without it nothing loads.
"""
from __future__ import annotations

import hashlib
import os
import stat
import tarfile
import urllib.error
import urllib.parse
import urllib.request
from typing import Callable

from .. import paths

VERSION = "1.4.4"
ASSET = "umu-launcher-%s-zipapp.tar" % VERSION
URL = "https://github.com/Open-Wine-Components/umu-launcher/releases/download/%s/%s" % (VERSION, ASSET)
SIZE = 430080
SHA256 = "eb590691841f7fad3fc3ad8fd5db4ccb87849fe7948e62b28ece7a4ee48cc851"
CHUNK = 64 * 1024
MAX_MEMBERS = 200
MAX_BYTES = 16 * 1024 * 1024


class UmuError(Exception):
    """A German sentence for the UI."""

    def __init__(self, message: str, code: str = "failed"):
        super().__init__(message)
        self.message, self.code = message, code


def tools_dir() -> str:
    return os.path.join(paths.data_dir(), "tools")


def target_dir() -> str:
    return os.path.join(tools_dir(), "umu-" + VERSION)


def link_path() -> str:
    return os.path.join(tools_dir(), "umu")


def present() -> str | None:
    return paths.tool("umu-run")


def source_url() -> str | None:
    """Where to load from. In test mode only a local address from COUCH_SETUP_UMU_URL."""
    if paths.test_mode():
        url = os.environ.get("COUCH_SETUP_UMU_URL") or ""
        host = urllib.parse.urlsplit(url).hostname if url else None
        return url if host in ("127.0.0.1", "localhost") else None
    return URL


def _open(url: str, start: int = 0):
    headers = {"User-Agent": "VorbisOS"}
    if start:
        headers["Range"] = "bytes=%d-" % start
    return urllib.request.urlopen(urllib.request.Request(url, headers=headers), timeout=30)   # noqa: S310


def _download(url: str, dest: str, get, tick, stop, size: int = SIZE) -> None:
    part = dest + ".part"
    try:
        have = os.lstat(part).st_size if stat.S_ISREG(os.lstat(part).st_mode) else 0
    except OSError:
        have = 0
    if have > size:
        os.unlink(part)
        have = 0
    try:
        resp = get(url, have)
    except urllib.error.HTTPError as e:
        if e.code == 416 and have:
            os.replace(part, dest)
            return
        raise UmuError("GitHub didn't deliver umu-launcher (HTTP %d)." % e.code, "http") from e
    except (urllib.error.URLError, OSError, ValueError) as e:
        raise UmuError("GitHub can't be reached. Are you connected to the internet?", "no-network") from e
    with resp:
        resumed = bool(have) and getattr(resp, "status", 200) == 206
        if not resumed:
            have = 0
        flags = os.O_WRONLY | os.O_CREAT | os.O_NOFOLLOW | os.O_CLOEXEC | (os.O_APPEND if resumed else os.O_TRUNC)
        with os.fdopen(os.open(part, flags, 0o600), "wb") as out:
            while True:
                if stop is not None and stop.is_set():
                    raise UmuError("Canceled.", "cancelled")
                try:
                    chunk = resp.read(CHUNK)
                except OSError as e:
                    raise UmuError("The download was interrupted. Trying again resumes it.", "interrupted") from e
                if not chunk:
                    break
                have += len(chunk)
                if have > size:
                    raise UmuError("umu-launcher arrived larger than expected.", "damaged")
                out.write(chunk)
                if tick:
                    tick(have, size)
    if have < size:
        # connection closed early (urllib does not report this): .part stays, the next attempt resumes
        raise UmuError("The download is incomplete. Trying again will resume it.", "interrupted")
    os.replace(part, dest)


def _sha256(path: str) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(CHUNK), b""):
            h.update(chunk)
    return h.hexdigest()


def _extract(archive: str, staging: str, known: list) -> str:
    """Extract with filter "data" and own checks. known receives the names of all entries (for the
    clean-up file by file). Returns: folder (relative) with umu-run."""
    found = []
    with tarfile.open(archive, "r:*") as tar:
        members = tar.getmembers()
        if len(members) > MAX_MEMBERS or sum(m.size for m in members) > MAX_BYTES:
            raise UmuError("The umu-launcher archive doesn't look as expected.", "damaged")
        for m in members:
            name = os.path.normpath(m.name)
            if name.startswith(("/", "..")) or "/../" in "/" + name + "/" or m.isdev() or m.islnk():
                raise UmuError("The umu-launcher archive contains entries that aren't allowed.", "damaged")
            if m.issym():
                target = os.path.normpath(os.path.join(os.path.dirname(name), m.linkname))
                if os.path.isabs(m.linkname) or target.startswith(".."):
                    raise UmuError("The umu-launcher archive contains entries that aren't allowed.", "damaged")
            if m.isfile() and os.path.basename(name) == "umu-run":
                found.append(name)
        if len(found) != 1:
            raise UmuError("The umu-launcher archive doesn't contain a unique umu-run.", "damaged")
        known.extend(os.path.normpath(m.name) for m in members if os.path.normpath(m.name) != ".")
        tar.extractall(staging, filter="data")
    path = os.path.join(staging, found[0])
    os.chmod(path, 0o755)
    return os.path.dirname(found[0])


def ensure(get: Callable | None = None, tick=None, stop=None, *, sha256: str = SHA256, size: int = SIZE) -> str:
    """Provide umu-run. Blocking (worker thread). Returns the path; otherwise UmuError. sha256 and size
    only differ for tests (archive from the local test server)."""
    have = present()
    if have:
        return have
    url = source_url()
    if not url:
        raise UmuError("In test mode, the wizard doesn't download anything.", "no-network")
    get = get or _open
    tools = tools_dir()
    os.makedirs(tools, mode=0o700, exist_ok=True)
    archive = os.path.join(tools, ASSET)
    staging = os.path.join(tools, ".umu-neu-%d" % os.getpid())
    known: list = []
    keep_part = False
    try:
        _download(url, archive, get, tick, stop, size)
        if _sha256(archive) != sha256:
            raise UmuError("umu-launcher arrived damaged. Try again.", "damaged")
        os.mkdir(staging, 0o700)
        sub = _extract(archive, staging, known)
        target = target_dir()
        if os.path.lexists(target):
            raise UmuError("The folder %s already exists. It stays as it is." % target, "exists")
        os.rename(staging, target)
        staging = ""
        link = link_path()
        if os.path.islink(link):
            os.unlink(link)                     # only an own link, never a folder
        if os.path.lexists(link):
            raise UmuError("%s already exists and isn't a symlink." % link, "exists")
        os.symlink(os.path.join(os.path.basename(target), sub) if sub else os.path.basename(target), link)
    except UmuError as e:
        keep_part = e.code == "interrupted"     # aborted download: .part for resuming via Range
        raise
    except OSError as e:
        raise UmuError("umu-launcher couldn't be saved: %s" % (e.strerror or e), "failed") from e
    finally:
        for leftover in (archive,) if keep_part else (archive, archive + ".part"):
            try:
                if os.path.isfile(leftover) and not os.path.islink(leftover):
                    os.unlink(leftover)
            except OSError:
                pass
        if staging:
            _drop_staging(staging, known)
    found = present()
    if not found:
        raise UmuError("umu-launcher has been saved but can't be found.", "failed")
    return found


def _drop_staging(staging: str, known: list) -> None:
    """Clean up the own staging folder (no recursive deletion, SAFETY 13/E99): only the entries from the
    own archive (known), files and links via unlink, folders via rmdir, deepest first, then the
    empty staging folder. If anything else lies there, the folder stays including its content."""
    if not os.path.basename(staging).startswith(".umu-neu-"):
        return
    for name in sorted(set(known), key=lambda n: n.count(os.sep), reverse=True):
        path = os.path.join(staging, name)
        try:
            st = os.lstat(path)
            if stat.S_ISDIR(st.st_mode):
                os.rmdir(path)
            else:
                os.unlink(path)
        except OSError:
            pass
    try:
        os.rmdir(staging)
    except OSError:
        pass
