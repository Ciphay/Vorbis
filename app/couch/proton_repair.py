"""Check, repair and install Proton builds (plan E101, E102).

E101 (request 2026-10-23: "If a Proton version is damaged, it should be downloaded and installed again").
Occasion on the same day: in proton-cachyos-11.0-20261015-slr-x86_64_v3, concurrent runs of two Proton
versions on one prefix had overwritten 1214 PE DLLs under
files/lib/wine/{x86_64,i386}-windows with those of 11.0-20260703 (the prefix's system32
consists of links into the Proton folder; when Wine syncs the prefix it writes through them,
and the files get the time of the write). winevulkan.dll (old) no longer matched
winevulkan.so (new): crash in enum_host_instance_extension_properties, games ended after 3 s with
code 3.
E102 (request 2026-10-23: "... under Settings > System > Updates also be able to download Proton versions,
also a selection of the Proton versions that exist and are useful"): CATALOG,
available(), install(), installed(). Removal does not belong here (checked trash, E17).

Flow
  check()        Detect, fast: with a manifest size and time per file (hash only when in doubt), without
                 a manifest timestamps (files under files/lib*/wine/*-windows|*-unix that are clearly
                 newer than the release itself).
  source_for()   Origin from the folder name (GitHub release), without network.
  repair()       download to <cache>/proton-repair/<name>/ (resumes .part) -> verify sha512 or sha256 ->
                 safely unpack into <compat_dir>/.couch-proton-<random>/ (same file system) -> only
                 when no process uses the folder: MOVE the old folder to <backup_dir>/<name>-beschaedigt-
                 <YYYYMMDD-HHMM> (if it was intact: -bisherig-), put the new one in place with rename ->
                 write the manifest. If a process already uses the folder when this is triggered, nothing is
                 downloaded or unpacked at all (E101: otherwise 1.7 GB hits the disk at every game start).
  install()      the same path for a folder that does not exist yet.
  healthy_alternative()  Fall back when repairing is not possible.
  available(), installed()  Lists for the "Proton versions" settings page.

Write protection (request 2026-10-28, "Schreibschutz"): On 28.10. desktop Steam started three Proton versions
at the same time on its prefix compatdata/0; UMU-Proton 10 wrote through the prefix links and overwrote 88 PE DLLs
in GE-Proton11-11 (i386-windows, within 0.6 s). Own versions (repair/install, "own": true in the manifest, older ones
recognized by a backup under backup_dir, is_own) therefore get write protection on all files under files/lib*/wine
(protect: write permission removed, folders stay writable, timestamps stay). Wine then gets
"access denied" instead of replacing foreign files. Verified on 2026-10-28 with copies of GE-Proton11-11 and
UMU-Proton-10.0-4 via umu-run in scratch: new prefix, switching GE -> UMU -> GE and concurrent runs work,
Proton creates no read-only copies in the prefix, a copy onto a linked DLL fails, both folders
stay intact. Foreign versions (ProtonUp, umu) are left untouched.

Deletion: A Proton folder is never deleted here, only moved (SAFETY rule 13). This module removes its own single files
(.part, archive, lock file, marker) itself; the own staging folder is emptied after
an error exclusively by trash.remove_own_dir (the one deletion point of the product).

Everything blocks (network, disk, /proc) and belongs in a worker thread. Measured on 2026-10-23 on
the folders of the development machine (read-only): check() without manifest 8 ms, with manifest 5 ms (intact) or 0.16 s (1214
files recomputed), scan_manifest() 0.44 s (1799 files, 900 MB), users()/in_use() 20 ms. With
an archive packed from the intact 11.0-20261015, in scratch (tmpfs): sha512 0.5 s, unpacking
11.5 s, install() and repair() 12 s each, result identical to the original (diff -r). On the real disk
and when downloading (341 MB) it takes longer.

Limits (unconfirmed, only checked with dummies): a real download from GitHub through these functions, the
heuristic for GE/UMU/EM builds (only measured on CachyOS folders), in_use() for processes in containers
of the Steam runtime (the same paths should be visible there), whether Steam ignores hidden folders
(.couch-proton-*) in compatibilitytools.d as tools. Overwriting with preserved
timestamps (cp -a, rsync -t) is not seen by the heuristic; that is what the manifest is for.
"""
from __future__ import annotations

import errno
import fcntl
import gzip
import hashlib
import json
import lzma
import os
import posixpath
import re
import secrets
import stat
import tarfile
import time
import urllib.error
import urllib.request
import zlib
from typing import Callable

from . import jsontext, log, paths
from .installer import trash

_log = log.get("proton.repair")

USER_AGENT = "VorbisOS (Proton)"
GITHUB_DL = "https://github.com/%s/releases/download/%s/%s"
GITHUB_API = "https://api.github.com/repos/%s/releases?per_page=%d"
CHUNK = 1024 * 1024
CACHE_SUB = "proton-repair"            # under cache_dir: <name>/ (archive, .part, lock) and releases.json
STAGING_PREFIX = ".couch-proton-"      # staging folder directly in compat_dir (hidden: Steam only reads visible ones)
STAGING_MARKER = ".couch-proton-staging"
STAGING_RE = re.compile(r"^" + re.escape(STAGING_PREFIX) + r"([0-9a-f]{32})$")
BACKUP_FALLBACK = ".couch-proton-backup"   # if backup_dir is on another file system: backup goes here
BACKUP_TAG = "-beschaedigt-"
BACKUP_TAG_OK = "-bisherig-"         # "Reload" of an intact version: nothing was damaged (E101)
OWN_KEY = "own"                      # in the manifest: folder comes from repair/install (write protection, 2026-10-28)
READY_MARKER = ".couch-proton-ready"   # in the staging folder: content verified and complete, swapping in begins

SLACK_S = 3600                 # how much newer than the release a file may be (detection without manifest)
MIN_CHANGED = 5                # from this many newer files on, the folder counts as damaged
RESERVE = 1 << 30              # this much stays free on the target when unpacking
DL_RESERVE = 256 << 20         # this much stays free in the cache when downloading
UNPACK_FACTOR = 6              # unpacked / archive (measured: CachyOS 341 MB xz -> 1.69 GB)
MAX_UNPACKED = 16 << 30        # protection against archive bombs
BUSY_WAIT_S = 10.0             # how long repair() waits for a wineserver to end on its own (default 3 s)
TTL_S = 6 * 3600               # cache for the release lists
MAX_JSON = 4 * 1024 * 1024
_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._+-]{0,127}$")
# What belongs to the release and is never written by a prefix: reference for the timestamps
_RELEASE_FILES = ("version", "proton", "toolmanifest.vdf", "compatibilitytool.vdf")
_RELEASE_DIRS = ("files/bin", "files/share/wine")

MSG_STOPPED = "Canceled. Trying again will resume the download."

# ---------------------------------------------------------------- Families (E102)
# Checked on 2026-10-23 via the GitHub API and the first 128 KB of each archive: the folder in the archive
# is named like the archive without extension for all four (EM with a leading "./"). Since 2025 GitHub also lists a
# sha256 ("digest") per file; without a separate checksum file that one is used.
CATALOG = (
    {"family": "proton-cachyos", "label": "Proton-CachyOS", "repo": "CachyOS/proton-cachyos",
     "asset": r"^(proton-cachyos-[0-9A-Za-z.]+-\d{8}-slr-%(arch)s)\.tar\.xz$", "sum": ".sha512sum", "algo": "sha512",
     "listed": True, "default": True,
     # E104: not tied to a specific machine; family_text() inserts the matching build on processors without v3
     "text": "Recommended. Tuned for performance, built for x86-64-v3 processors, can fetch FSR 4. New release "
             "every few weeks.", "arch_text": "x86-64-v3"},
    {"family": "ge-proton", "label": "GE-Proton", "repo": "GloriousEggroll/proton-ge-custom",
     "asset": r"^(GE-Proton\d+-\d+(?:-x86_64)?)\.tar\.gz$", "sum": ".sha512sum", "algo": "sha512",
     "listed": True, "default": False,
     "text": "From GloriousEggroll: many fixes for individual games and codecs for in-game videos. Good when a "
             "game has trouble with CachyOS. Released often."},
    {"family": "umu-proton", "label": "UMU-Proton", "repo": "Open-Wine-Components/umu-proton",
     "asset": r"^(UMU-Proton-[0-9A-Za-z.-]+)\.tar\.gz$", "sum": ".sha512sum", "algo": "sha512",
     "listed": True, "default": False,
     "text": "The umu-run default, close to Valve's Proton. Changes rarely."},
    {"family": "proton-em", "label": "Proton-EM", "repo": "BananaWorks07/Proton",
     "asset": r"^(proton-EM-[0-9A-Za-z.-]+)\.tar\.xz$", "sum": ".sha256sum", "algo": "sha256",
     "listed": False, "default": False,
     "text": "Experimental, focused on FSR 4 and HDR. No new release since April 2026; only if you want it."},
)
_FAMILY = {c["family"]: c for c in CATALOG}

# Folder name -> origin. proton-cachyos-<ver>-<date>[-<kind>]-<arch>  ->  tag cachyos-<ver>-<date>[-<kind>]
_CACHY = re.compile(r"^proton-(cachyos-\d+(?:\.\d+)*-\d{8}(?:-[a-z]+)?)-(x86_64(?:_v[234])?|arm64)$")
_GE = re.compile(r"^(GE-Proton\d+-\d+)(-x86_64|-aarch64)?$")
_UMU = re.compile(r"^UMU-Proton-\d+(?:\.\d+)*-[0-9A-Za-z.]+$")
_EM = re.compile(r"^proton-(EM-\d+(?:\.\d+)*-[0-9A-Za-z.-]+)$")


class ProtonError(Exception):
    """A German sentence for the UI; code is a fixed short identifier."""

    def __init__(self, message: str, code: str = "failed"):
        super().__init__(message)
        self.message, self.code = message, code


def family_of(name: str) -> str:
    """Family of a folder name ("" = unknown)."""
    if _CACHY.match(name or ""):
        return "proton-cachyos"
    if _GE.match(name or ""):
        return "ge-proton"
    if _UMU.match(name or ""):
        return "umu-proton"
    if _EM.match(name or ""):
        return "proton-em"
    return ""


def version_key(name: str) -> tuple:
    return tuple(int(n) for n in re.findall(r"\d+", name or ""))


def valid_name(name) -> bool:
    """Is name usable as the folder name of a Proton version (no path, not hidden)? For the
    wiring, before it accepts a job (E101/E102)."""
    return isinstance(name, str) and bool(_NAME.match(name))


def label(name: str) -> str:
    """Name for the UI: "Proton-CachyOS 11.0-20261015", "GE-Proton 11-11"; unknown = folder name."""
    return _label(name)


# ---------------------------------------------------------------- suggested locations
def manifest_dir() -> str:
    """Manifests: <data>/proton-manifests/<name>.json (small, ~200 KB per build)."""
    return os.path.join(paths.data_dir(), "proton-manifests")


def backup_dir() -> str:
    """Backups of damaged folders (like the manual backup on 2026-10-23); in test mode inside the cage."""
    return paths.user_place(os.path.join("Games", "backups", "proton"))


def cache_root() -> str:
    """Base for downloads (proton-repair/<name>/ below it)."""
    return paths.cache_dir()


# ================================================================ 1 Detect

def _wine_roots(tool_dir: str) -> list[str]:
    files = os.path.join(tool_dir, "files")
    try:
        names = sorted(n for n in os.listdir(files) if n.startswith("lib"))
    except OSError:
        return []
    return [os.path.join(files, n, "wine") for n in names if os.path.isdir(os.path.join(files, n, "wine"))]


def _walk_files(root: str, base: str) -> list[tuple[str, os.stat_result]]:
    """All entries except folders under root (lstat, follows no link), path relative to base."""
    out = []
    for dirpath, dirnames, filenames in os.walk(root, followlinks=False):
        for n in dirnames:                          # links to folders count as an entry
            p = os.path.join(dirpath, n)
            if os.path.islink(p):
                out.append((os.path.relpath(p, base), os.lstat(p)))
        for n in filenames:
            p = os.path.join(dirpath, n)
            try:
                out.append((os.path.relpath(p, base), os.lstat(p)))
            except OSError:
                continue
    return out


def _sha256(path: str) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for block in iter(lambda: fh.read(CHUNK), b""):
            h.update(block)
    return h.hexdigest()


def _when(ts: float) -> str:
    return time.strftime("%d.%m.%Y %H:%M", time.localtime(ts))


def _read_small(path: str, limit: int = 4096) -> str:
    try:
        with open(path, "rb") as fh:
            return fh.read(limit).decode("utf-8", "replace")
    except OSError:
        return ""


def manifest_path(manifest_dir_: str, name: str) -> str:
    return os.path.join(manifest_dir_, name + ".json")


def load_manifest(manifest_dir_: str | None, name: str) -> dict | None:
    """{"name", "version", "made", "own", "files": {rel: [size, sha256, mtime]}} or None (own: from repair/install).
    A plain {rel: [size, sha256]} (without the wrapper) is accepted as well."""
    if not manifest_dir_ or not _NAME.match(name or ""):
        return None
    try:
        with open(manifest_path(manifest_dir_, name), encoding="utf-8") as fh:
            data = json.load(fh)
    except (OSError, ValueError):
        return None
    if not isinstance(data, dict):
        return None
    files = data.get("files") if isinstance(data.get("files"), dict) else data
    files = {k: v for k, v in files.items() if isinstance(k, str) and isinstance(v, list) and len(v) >= 2}
    if not files:
        return None
    return {"name": data.get("name", name), "version": data.get("version"), "made": data.get("made"),
            OWN_KEY: data.get(OWN_KEY) is True, "files": files}


def scan_manifest(tool_dir: str) -> dict:
    """Compute the manifest of a folder (reads all files under files/lib*/wine: ~1-3 s)."""
    files = {}
    for root in _wine_roots(tool_dir):
        for rel, st in _walk_files(root, tool_dir):
            if stat.S_ISLNK(st.st_mode):
                files[rel] = [-1, "link:" + os.readlink(os.path.join(tool_dir, rel)), int(st.st_mtime)]
            elif stat.S_ISREG(st.st_mode):
                files[rel] = [st.st_size, _sha256(os.path.join(tool_dir, rel)), int(st.st_mtime)]
    return {"name": os.path.basename(os.path.normpath(tool_dir)),
            "version": _read_small(os.path.join(tool_dir, "version")).strip(),
            "made": int(time.time()), "files": files}


def _write_json_atomic(path: str, obj) -> None:
    folder = os.path.dirname(path)
    os.makedirs(folder, mode=0o700, exist_ok=True)
    tmp = os.path.join(folder, ".%s.%s.tmp" % (os.path.basename(path), secrets.token_hex(4)))
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600)
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(jsontext.dumps(obj, separators=(",", ":")).encode("utf-8"))
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)                          # own temp file
        except OSError:
            pass
        raise


def make_manifest(tool_dir: str, manifest_dir_: str, manifest: dict | None = None) -> dict:
    """Writes <manifest_dir>/<name>.json atomically. Only call it for a folder that comes fresh from a
    verified archive (repair/install do that themselves); a manifest of an already damaged
    folder would cement the damage. Returns: {path, files}."""
    data = manifest or scan_manifest(tool_dir)
    name = data.get("name") or os.path.basename(os.path.normpath(tool_dir))
    if not _NAME.match(name):
        raise ProtonError("Unexpected folder name: %s" % name, "bad-name")
    path = manifest_path(manifest_dir_, name)
    _write_json_atomic(path, dict(data, name=name))
    return {"path": path, "files": len(data.get("files") or {})}


def protect(tool_dir: str) -> int:
    """Write protection for all files under files/lib*/wine of an own Proton folder (see module header). Only
    regular files, no link is followed; folders stay writable (moving, trash), the time
    of the files stays (manifest, timestamps). Returns: this many files were changed. Raises OSError."""
    count = 0
    for root in _wine_roots(tool_dir):
        for rel, st in _walk_files(root, tool_dir):
            if stat.S_ISREG(st.st_mode) and st.st_mode & 0o222:
                os.chmod(os.path.join(tool_dir, rel), stat.S_IMODE(st.st_mode) & ~0o222)
                count += 1
    return count


def is_own(tool_dir: str, manifest_dir_=None, backup_dir_=None) -> bool:
    """Did Vorbis OS install or repair this Proton folder? Manifest with "own": true (since
    2026-10-28) or a backup <name>-beschaedigt-... or -bisherig-... under backup_dir_ (older repairs)."""
    name = os.path.basename(os.path.normpath(tool_dir))
    man = load_manifest(manifest_dir_, name)
    if man is not None and man.get(OWN_KEY) is True:
        return True
    for folder in (backup_dir_, os.path.join(os.path.dirname(os.path.normpath(tool_dir)), BACKUP_FALLBACK)):
        try:
            if folder and any(n.startswith(name + BACKUP_TAG) or n.startswith(name + BACKUP_TAG_OK)
                              for n in os.listdir(folder)):
                return True
        except OSError:
            continue
    return False


def _result(ok: bool, reason: str, files: int, checked: int, method: str, sample=None, newest=None) -> dict:
    return {"ok": ok, "reason": reason, "files": files, "checked": checked, "method": method,
            "sample": list(sample or [])[:5], "newest": newest}


def _check_manifest(tool_dir: str, man: dict) -> dict:
    files = man["files"]
    bad, missing, hashed = [], [], 0
    for rel, rec in files.items():
        parts = rel.split("/")
        if rel.startswith("/") or ".." in parts:
            continue                                  # a manifest is not blindly trusted
        path = os.path.join(tool_dir, rel)
        try:
            st = os.lstat(path)
        except OSError:
            missing.append(rel)
            continue
        size, digest = rec[0], rec[1]
        mtime = rec[2] if len(rec) > 2 else None
        if size == -1:                                # link
            if not stat.S_ISLNK(st.st_mode) or "link:" + os.readlink(path) != digest:
                bad.append(rel)
            continue
        if not stat.S_ISREG(st.st_mode) or st.st_size != size:
            bad.append(rel)
            continue
        if mtime is not None and int(st.st_mtime) == int(mtime):
            continue
        hashed += 1                                   # same size, different time: only compute here
        try:
            if _sha256(path) != digest:
                bad.append(rel)
        except OSError:
            bad.append(rel)
    if missing or bad:
        parts = []
        if bad:
            parts.append("%d files differ from the shipped state" % len(bad))
        if missing:
            parts.append("%d missing" % len(missing))
        return _result(False, "Proton folder is damaged: %s (e.g. %s)." % (", ".join(parts), (bad + missing)[0]),
                       len(bad) + len(missing), len(files), "manifest", bad + missing)
    extra = " (%d verified by checksum)" % hashed if hashed else ""
    return _result(True, "Proton folder is intact: %d files checked%s." % (len(files), extra),
                   0, len(files), "manifest")


def _release_time(tool_dir: str) -> float | None:
    """Newest time of the files that belong to the release and are never written by a prefix."""
    times = []
    for n in _RELEASE_FILES:
        try:
            times.append(os.lstat(os.path.join(tool_dir, n)).st_mtime)
        except OSError:
            pass
    for d in _RELEASE_DIRS:
        try:
            with os.scandir(os.path.join(tool_dir, d)) as it:
                times += [e.stat(follow_symlinks=False).st_mtime for e in it if e.is_file(follow_symlinks=False)]
        except OSError:
            pass
    return max(times) if times else None


def _check_times(tool_dir: str) -> dict:
    entries = []
    for root in _wine_roots(tool_dir):
        try:
            subs = sorted(n for n in os.listdir(root) if n.endswith("-windows") or n.endswith("-unix"))
        except OSError:
            continue
        for sub in subs:
            folder = os.path.join(root, sub)
            if os.path.islink(folder) or not os.path.isdir(folder):
                continue
            entries += _walk_files(folder, tool_dir)
    if not entries:
        return _result(False, "The Wine libraries (files/lib/wine) are missing from the Proton folder.", 0, 0, "timestamp")
    ref = _release_time(tool_dir)
    if ref is None:                                   # without reference: median of the libraries themselves
        times = sorted(st.st_mtime for _, st in entries)
        ref = times[len(times) // 2]
    young = sorted(((st.st_mtime, rel) for rel, st in entries if st.st_mtime > ref + SLACK_S), reverse=True)
    if len(young) >= MIN_CHANGED:
        newest = young[0][0]
        return _result(False, "Proton folder is damaged: %d files in files/lib/wine were overwritten after "
                              "delivery (most recently on %s), e.g. %s."
                       % (len(young), _when(newest), young[0][1]),
                       len(young), len(entries), "timestamp", [r for _, r in young], newest)
    note = " %d file(s) newer, below the threshold." % len(young) if young else ""
    return _result(True, "No issues found: %d files checked (timestamps only).%s" % (len(entries), note),
                   len(young), len(entries), "timestamp", [r for _, r in young])


def check(tool_dir: str, manifest_dir=None) -> dict:
    """Is the Proton folder intact? Read-only, fast (stat; hash only when in doubt).

    Returns {ok, reason (German sentence), files (flagged files), checked, method
    ("manifest" | "timestamp"), sample (up to 5 relative paths), newest (time of the newest or None)}."""
    real = os.path.realpath(tool_dir)
    name = os.path.basename(real)
    if not os.path.isdir(real):
        return _result(False, "The Proton folder is missing (%s)." % tool_dir, 0, 0, "")
    if not os.path.isfile(os.path.join(real, "proton")):
        return _result(False, "The start script “proton” is missing from the Proton folder.", 0, 0, "")
    if not _wine_roots(real):
        return _result(False, "The Wine libraries (files/lib/wine) are missing from the Proton folder.", 0, 0, "")
    man = load_manifest(manifest_dir, name)
    if man is not None:
        version = _read_small(os.path.join(real, "version")).strip()
        if man.get("version") and version and man["version"] != version:
            res = _check_times(real)              # manifest belongs to a different version
            res["reason"] += " The manifest belongs to a different version and wasn't used."
            return res
        return _check_manifest(real, man)
    return _check_times(real)


# ================================================================ 2 Source

def _src(family: str, tag: str, asset: str, top: str) -> dict:
    fam = _FAMILY[family]
    url = GITHUB_DL % (fam["repo"], tag, asset)
    stem = re.sub(r"\.tar\.(xz|gz)$", "", asset)
    sha_url = GITHUB_DL % (fam["repo"], tag, stem + fam["sum"])
    return {"url": url, "sha512_url": sha_url if fam["algo"] == "sha512" else "", "sha_url": sha_url,
            "sha_algo": fam["algo"], "sha_value": "", "kind": family, "repo": fam["repo"], "tag": tag,
            "asset": asset, "top": top, "size": 0}


def source_for(name: str) -> dict | None:
    """Origin of a Proton folder, from the name only (no network):
    {url, sha512_url, sha_url, sha_algo, kind (family), repo, tag, asset, top (folder in the archive),
    alt: [further candidates]} or None (unknown: then only healthy_alternative remains)."""
    if not _NAME.match(name or ""):
        return None
    m = _CACHY.match(name)
    if m:
        src = _src("proton-cachyos", m.group(1), name + ".tar.xz", name)
        src["alt"] = []
        return src
    m = _GE.match(name)
    if m:
        tag = m.group(1)
        src = _src("ge-proton", tag, name + ".tar.gz", name)
        # Since GE-Proton11-4 the archives carry the build type in the name (and so does the folder inside)
        src["alt"] = [] if m.group(2) else [_src("ge-proton", tag, name + "-x86_64.tar.gz", name + "-x86_64")]
        return src
    if _UMU.match(name):
        src = _src("umu-proton", name, name + ".tar.gz", name)
        src["alt"] = []
        return src
    m = _EM.match(name)
    if m:
        src = _src("proton-em", m.group(1), name + ".tar.xz", name)
        src["alt"] = []
        return src
    return None


# ================================================================ Network

def _open(url: str, start: int = 0):
    headers = {"User-Agent": USER_AGENT}
    if url.startswith("https://api.github.com/"):
        headers["Accept"] = "application/vnd.github+json"
    if start:
        headers["Range"] = "bytes=%d-" % start
    return urllib.request.urlopen(urllib.request.Request(url, headers=headers), timeout=30)   # noqa: S310


def _net_error(e: Exception, what: str = "GitHub") -> ProtonError:
    if isinstance(e, urllib.error.HTTPError):
        try:
            e.close()                               # otherwise keeps the connection open
        except Exception:  # noqa: BLE001
            pass
        if e.code == 404:
            return ProtonError("%s doesn't know this file (HTTP 404)." % what, "not-found")
        if e.code in (403, 429):
            return ProtonError("%s isn't accepting requests right now (too many in a short time). Try again later."
                               % what, "rate-limit")
        return ProtonError("%s didn't deliver the file (HTTP %d)." % (what, e.code), "http")
    return ProtonError("%s can't be reached. Are you connected to the internet?" % what, "network")


def _fetch(url: str, get, limit: int) -> bytes:
    try:
        with get(url) as resp:
            data = resp.read(limit + 1)
    except (urllib.error.URLError, OSError, ValueError) as e:
        raise _net_error(e) from e
    if len(data) > limit:
        raise ProtonError("GitHub returned an unexpectedly large response.", "bad-reply")
    return data


def _parse_sum(text: str, asset: str, algo: str) -> str:
    """Hash from a .sha512sum/.sha256sum ("<hex>  <file>"); "" if none matches the file."""
    width = 128 if algo == "sha512" else 64
    for line in text.splitlines():
        parts = line.strip().split()
        if not parts or len(parts[0]) != width or not re.fullmatch(r"[0-9a-fA-F]+", parts[0]):
            continue
        fname = parts[1].lstrip("*") if len(parts) > 1 else ""
        if not fname or os.path.basename(fname) == asset:
            return parts[0].lower()
    return ""


def _free(path: str) -> int:
    st = os.statvfs(path)
    return st.f_bavail * st.f_frsize


def _size(path: str) -> int:
    try:
        st = os.lstat(path)
    except OSError:
        return 0
    return st.st_size if stat.S_ISREG(st.st_mode) else 0


def _download(url: str, dest: str, get, tick: Callable[[int, int], None], stop) -> None:
    """Downloads to dest; resumes <dest>.part via Range. Only renamed once complete."""
    part = dest + ".part"
    have = _size(part)
    try:
        resp = get(url, have)
    except urllib.error.HTTPError as e:
        if e.code == 416 and have:                  # already complete (the checksum tells whether it is correct)
            _net_error(e)
            os.replace(part, dest)
            return
        raise _net_error(e) from e
    except (urllib.error.URLError, OSError, ValueError) as e:
        raise _net_error(e) from e
    with resp:
        status = getattr(resp, "status", 200)
        headers = getattr(resp, "headers", None) or {}
        length = int(headers.get("Content-Length") or 0)
        resumed = bool(have) and status == 206
        total = ((have if resumed else 0) + length) if length else 0
        if not resumed:
            have = 0
        folder = os.path.dirname(dest)
        if total and _free(folder) < total - have + DL_RESERVE:
            raise ProtonError("Not enough space for the download (%d MB needed)." % ((total - have) >> 20), "space")
        flags = os.O_WRONLY | os.O_CREAT | os.O_NOFOLLOW | os.O_CLOEXEC | (os.O_APPEND if resumed else os.O_TRUNC)
        with os.fdopen(os.open(part, flags, 0o600), "wb") as out:
            tick(have, total)
            while True:
                if stop is not None and stop.is_set():
                    raise ProtonError(MSG_STOPPED, "stopped")
                try:
                    chunk = resp.read(CHUNK)
                except OSError as e:
                    raise ProtonError("The download was interrupted. Trying again resumes it.", "interrupted") from e
                if not chunk:
                    break
                out.write(chunk)
                have += len(chunk)
                tick(have, total)
    if total and _size(part) != total:
        raise ProtonError("The download is incomplete. Trying again will resume it.", "interrupted")
    os.replace(part, dest)


def _hash_file(path: str, algo: str, stop=None) -> str:
    h = hashlib.new(algo)
    with open(path, "rb") as fh:
        for block in iter(lambda: fh.read(CHUNK), b""):
            if stop is not None and stop.is_set():
                raise ProtonError("Canceled.", "stopped")
            h.update(block)
    return h.hexdigest()


# ================================================================ Staging folder and unpacking

def _make_staging(compat_dir: str) -> tuple:
    """<compat_dir>/.couch-proton-<random>/ with marker (content = random value), locked while we work."""
    token = secrets.token_hex(16)
    staging = os.path.join(compat_dir, STAGING_PREFIX + token)
    os.mkdir(staging, 0o700)                      # fails if the name already exists
    fd = os.open(os.path.join(staging, STAGING_MARKER),
                 os.O_RDWR | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600)
    os.write(fd, token.encode("ascii"))
    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    return staging, token, fd


def _drop_staging(staging: str, token: str, lock_fd: int | None) -> str:
    """Clean up the own staging folder: subfolder only via trash.remove_own_dir (the one deletion point),
    then marker and empty folder. Returns "" or a sentence on why something was left behind."""
    left = ""
    try:
        if _read_small(os.path.join(staging, STAGING_MARKER), 64) != token:
            return "The temporary folder %s doesn't belong to this job and is left in place." % staging
        for n in os.listdir(staging):
            if n == STAGING_MARKER:
                continue
            p = os.path.join(staging, n)
            st = os.lstat(p)
            if stat.S_ISDIR(st.st_mode):
                trash.remove_own_dir(p)
            elif n == READY_MARKER and stat.S_ISREG(st.st_mode):
                os.unlink(p)                        # own marker
            else:
                left = "Unexpected content in the intermediate folder %s; it stays." % staging
        if not left:
            os.unlink(os.path.join(staging, STAGING_MARKER))
            os.rmdir(staging)                       # only possible when empty
    except Exception as e:  # noqa: BLE001  (Refuse, OSError: then it stays behind)
        left = "The intermediate folder %s stayed (%s)." % (staging, getattr(e, "message", None) or e)
    finally:
        if lock_fd is not None:
            try:
                os.close(lock_fd)
            except OSError:
                pass
    return left


def _mark_ready(staging: str, name: str) -> None:
    """Before swapping in: the content of staging/<name> is verified and completely unpacked."""
    fd = os.open(os.path.join(staging, READY_MARKER), os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC,
                 0o600)
    try:
        os.write(fd, name.encode("utf-8"))
        os.fsync(fd)
    finally:
        os.close(fd)


def _finish_swap(compat_dir: str, staging: str) -> str:
    """If a run ended between the two renames in _swap (old folder already in the backup, the new one
    still in the staging folder), compatibilitytools.d/<name> is missing: put the verified new folder in place instead of
    removing it. Only with READY_MARKER (completely unpacked), never over something existing. Returns:
    the path put in place or ""."""
    name = _read_small(os.path.join(staging, READY_MARKER), 256).strip()
    if not _NAME.match(name or "") or name.startswith("."):
        return ""
    fresh, target = os.path.join(staging, name), os.path.join(compat_dir, name)
    if os.path.islink(fresh) or not os.path.isdir(fresh) or not os.path.isfile(os.path.join(fresh, "proton")) \
            or os.path.lexists(target):
        return ""
    try:
        _rename(fresh, target)
    except OSError:
        return ""
    return target


def cleanup_staging(compat_dir: str) -> list[str]:
    """Clean up the staging folders of an aborted run (crash, power-off): only .couch-proton-<random>
    with a matching marker that nobody currently locks. If the new folder was already finished and the old one is missing
    from its place, it is put in place first (_finish_swap). Returns: removed paths."""
    gone = []
    try:
        names = sorted(os.listdir(compat_dir))
    except OSError:
        return gone
    for n in names:
        m = STAGING_RE.match(n)
        path = os.path.join(compat_dir, n)
        if not m or os.path.islink(path) or not os.path.isdir(path):
            continue
        try:
            fd = os.open(os.path.join(path, STAGING_MARKER), os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC)
        except OSError:
            continue
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            os.close(fd)
            continue                                # a job is still running
        if _read_small(os.path.join(path, STAGING_MARKER), 64) == m.group(1):
            _finish_swap(compat_dir, path)
        if not _drop_staging(path, m.group(1), fd):
            gone.append(path)
    return gone


def _norm_member(name: str) -> str | None:
    """Name without leading "./"; None for the root entry ".". Absolute paths and ".." raise."""
    if name.startswith("/") or "\0" in name:
        raise ProtonError("The archive contains an absolute path (%s) and won't be extracted." % name[:80],
                          "bad-archive")
    if ".." in name.split("/"):
        raise ProtonError("The archive contains “..” in a path (%s) and won't be extracted." % name[:80], "bad-archive")
    norm = posixpath.normpath(name)
    return None if norm in (".", "") else norm


def _extract(archive: str, staging: str, top: str, tick: Callable[[int, int], None], stop) -> str:
    """Unpacks archive into staging. Exactly one top-level folder named top is allowed; no absolute
    paths, no "..", no devices, links only inside top (tarfile filter "data" plus own
    checks). Returns: path of the unpacked folder."""
    dest = os.path.realpath(staging)
    top_root = os.path.join(dest, top)
    budget = [0]

    def vet(member: tarfile.TarInfo, path: str):
        name = _norm_member(member.name)
        if name is None:
            return None
        first = name.split("/", 1)[0]
        if first != top or (name == top and not member.isdir()):
            raise ProtonError("The archive contains more than the folder “%s” (%s) and won't be extracted."
                              % (top, name[:80]), "bad-archive")
        changes = {"name": name}
        if member.islnk():
            link = _norm_member(member.linkname)
            if link is None or link.split("/", 1)[0] != top:
                raise ProtonError("The archive points outside the folder (%s)." % name[:80], "bad-archive")
            changes["linkname"] = link
        member = member.replace(**changes, deep=False)
        try:
            member = tarfile.data_filter(member, path)
        except tarfile.FilterError as e:
            raise ProtonError("The archive contains something not allowed (%s) and won't be extracted." % e, "bad-archive") from e
        if member.issym():
            target = posixpath.normpath(posixpath.join(posixpath.dirname(os.path.join(dest, name)), member.linkname))
            if target != top_root and not target.startswith(top_root + "/"):
                raise ProtonError("The archive points outside the folder (%s)." % name[:80], "bad-archive")
        if member.isreg():
            budget[0] += member.size
            if budget[0] > MAX_UNPACKED:
                raise ProtonError("The archive would be implausibly large once extracted and won't be extracted.", "bad-archive")
        return member

    size = os.path.getsize(archive)
    with open(archive, "rb") as raw, tarfile.open(fileobj=raw, mode="r:*") as tar:
        def members():
            for i, m in enumerate(tar):
                if stop is not None and stop.is_set():
                    raise ProtonError("Canceled.", "stopped")
                if i % 200 == 0:
                    if _free(dest) < RESERVE:
                        raise ProtonError("Ran out of space while extracting; it was canceled.", "space")
                    tick(raw.tell(), size)
                yield m
        try:
            tar.extractall(dest, members=members(), filter=vet)
        except (tarfile.TarError, EOFError, lzma.LZMAError, zlib.error, gzip.BadGzipFile) as e:
            raise ProtonError("The archive is damaged (%s)." % e, "bad-archive") from e
        except OSError as e:
            if e.errno == errno.ENOSPC:
                raise ProtonError("Ran out of space while extracting; it was canceled.", "space") from e
            raise ProtonError("Extraction failed: %s" % e, "extract") from e
    if os.path.islink(top_root) or not os.path.isfile(os.path.join(top_root, "proton")):
        raise ProtonError("The start script “proton” is missing from the archive.", "bad-archive")
    return top_root


# ================================================================ 3 In use?

def _needles(tool_dir: str) -> list[bytes]:
    """Path in all spellings (/home is a link to /var/home)."""
    forms = {os.path.abspath(tool_dir), os.path.realpath(tool_dir)}
    for f in list(forms):
        if f.startswith("/var/home/"):
            forms.add(f[len("/var"):])
        elif f.startswith("/home/"):
            forms.add("/var" + f)
    return sorted((os.fsencode(f) for f in forms), key=len, reverse=True)


def users(tool_dir: str, proc_root: str = "/proc", limit: int = 16 << 20) -> list[int]:
    """PIDs whose program, working folder, command line, environment, open files or memory map
    (maps) mention the folder. Read-only; foreign processes without read permission do not count."""
    pattern = re.compile(b"(?:" + b"|".join(re.escape(n) for n in _needles(tool_dir)) + b")(?![A-Za-z0-9._+-])")
    found = []
    try:
        pids = sorted((int(n) for n in os.listdir(proc_root) if n.isdigit()))
    except OSError:
        return found
    for pid in pids:
        base = os.path.join(proc_root, str(pid))
        hit = False
        for link in ("exe", "cwd"):
            try:
                if pattern.search(os.fsencode(os.readlink(os.path.join(base, link)))):
                    hit = True
                    break
            except OSError:
                pass
        for fname in ("cmdline", "environ", "maps"):
            if hit:
                break
            try:
                with open(os.path.join(base, fname), "rb") as fh:
                    hit = bool(pattern.search(fh.read(limit)))
            except OSError:
                pass
        if not hit:
            try:
                fds = os.listdir(os.path.join(base, "fd"))[:4096]
            except OSError:
                fds = []
            for fd in fds:
                try:
                    if pattern.search(os.fsencode(os.readlink(os.path.join(base, "fd", fd)))):
                        hit = True
                        break
                except OSError:
                    pass
        if hit:
            found.append(pid)
    return found


def in_use(tool_dir: str, proc_root: str = "/proc") -> bool:
    """Is a process currently using the Proton folder? (wineserver, game, umu-run, pressure-vessel ...)"""
    return bool(users(tool_dir, proc_root))


# ================================================================ 4 Repair and install

class _Progress:
    """progress({"phase", "done", "total", "percent"}) at most four times per second.
    Phasen: download 0–80 %, verify 80–84, extract 84–97, swap 97–100, done."""
    SPANS = {"download": (0, 80), "verify": (80, 84), "extract": (84, 97), "swap": (97, 100), "done": (100, 100)}

    def __init__(self, fn):
        self.fn, self.last = fn, 0.0

    def __call__(self, phase: str, done: int = 0, total: int = 0, force: bool = False) -> None:
        if self.fn is None:
            return
        now = time.monotonic()
        if not force and now - self.last < 0.25:
            return
        self.last = now
        lo, hi = self.SPANS.get(phase, (0, 100))
        frac = min(1.0, done / total) if total else 0.0
        try:
            self.fn({"phase": phase, "done": int(done), "total": int(total), "percent": int(lo + (hi - lo) * frac)})
        except Exception:  # noqa: BLE001  (a UI callback must not topple the job)
            pass


def _guard(*dirs: str) -> None:
    """Test mode: never write outside the cage (SAFETY rule 11)."""
    if paths.test_mode_incomplete():
        raise ProtonError("Test mode without COUCH_TEST_ROOT: nothing will be written.", "test-mode")
    root = paths.test_root()
    if not root:
        return
    real_root = os.path.realpath(root)
    for d in dirs:
        real = os.path.realpath(d)
        if real != real_root and not real.startswith(real_root + "/"):
            raise ProtonError("Test mode: %s is outside the test folder." % real, "test-mode")


def _lock(folder: str) -> int:
    os.makedirs(folder, mode=0o700, exist_ok=True)
    fd = os.open(os.path.join(folder, ".lock"), os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        os.close(fd)
        raise ProtonError("A job is already running for this Proton version.", "running")
    return fd


def _unlink_own(path: str) -> None:
    """Remove an own single file (archive, .part, lock); never a folder."""
    try:
        if stat.S_ISREG(os.lstat(path).st_mode):
            os.unlink(path)
    except OSError:
        pass


def _fetch_archive(src: dict, work: str, get, tick: _Progress, stop) -> tuple:
    """Fetch the checksum, download the archive (resume) and verify it. Returns (archive, source).
    Tries src and src["alt"] in order (only on 404)."""
    candidates = [src] + list(src.get("alt") or [])
    last = None
    for cand in candidates:
        want = (cand.get("sha_value") or "").lower()
        if not want:
            if not cand.get("sha_url"):
                raise ProtonError("There's no checksum for this version; nothing is installed without one.",
                                  "no-sum")
            try:
                text = _fetch(cand["sha_url"], get, 64 * 1024).decode("utf-8", "replace")
            except ProtonError as e:
                last = e
                if e.code == "not-found":
                    continue
                raise
            want = _parse_sum(text, cand["asset"], cand["sha_algo"])
            if not want:
                raise ProtonError("The checksum file from GitHub can't be read; nothing will be installed.", "no-sum")
        archive = os.path.join(work, cand["asset"])
        if not os.path.isfile(archive):
            try:
                _download(cand["url"], archive, get, lambda d, t: tick("download", d, t or cand.get("size") or 0), stop)
            except ProtonError as e:
                last = e
                if e.code == "not-found" and cand is not candidates[-1]:
                    continue
                raise
        tick("verify", 0, 1, force=True)
        if _hash_file(archive, cand["sha_algo"], stop) != want:
            _unlink_own(archive)                    # discarded: a new attempt downloads again
            raise ProtonError("The downloaded file is damaged (checksum mismatch). It was discarded; trying again "
                              "will download it again.", "checksum")
        tick("verify", 1, 1, force=True)
        return archive, cand
    raise last or ProtonError("No source found for this Proton version.", "no-source")


def _backup_target(tool_dir: str, compat_dir: str, backup_dir_: str, now: float, tag: str = BACKUP_TAG) -> str:
    """Target path of the backup on the SAME file system (rename instead of copy). If backup_dir is elsewhere,
    then <compat_dir>/.couch-proton-backup/. tag: BACKUP_TAG (damaged) or BACKUP_TAG_OK (was intact)."""
    name = os.path.basename(tool_dir)
    folder = backup_dir_
    try:
        os.makedirs(folder, mode=0o755, exist_ok=True)
        if os.stat(folder).st_dev != os.stat(compat_dir).st_dev:
            raise OSError(errno.EXDEV, "different file system")
    except OSError:
        folder = os.path.join(compat_dir, BACKUP_FALLBACK)
        os.makedirs(folder, mode=0o700, exist_ok=True)
    base = os.path.join(folder, name + tag + time.strftime("%Y%m%d-%H%M", time.localtime(now)))
    path, n = base, 2
    while os.path.lexists(path):
        path = "%s-%d" % (base, n)
        n += 1
    return path


_rename = trash.rename_noreplace         # ersetzt nie etwas; in Tests austauschbar


def _swap(tool_dir: str, fresh: str, backup: str) -> None:
    """Move the old folder to backup, put the fresh one in place. If swapping in fails: roll back."""
    try:
        _rename(tool_dir, backup)
    except OSError as e:
        raise ProtonError("Couldn't move the damaged folder aside (%s). Nothing was changed."
                          % (e.strerror or e), "swap") from e
    try:
        _rename(fresh, tool_dir)
    except OSError as e:
        try:
            _rename(backup, tool_dir)
        except OSError as e2:
            raise ProtonError("Couldn't put the new folder in place (%s) or restore the old one (%s). It's at %s." % (e.strerror or e, e2.strerror or e2, backup), "swap-stuck") from e2
        raise ProtonError("Couldn't put the new folder in place (%s). The old one is back in its place."
                          % (e.strerror or e), "swap") from e


def _wait_free(tool_dir: str, busy, wait_s: float, stop) -> bool:
    """True as soon as busy(tool_dir) returns False (up to wait_s). Abort: ProtonError "stopped"."""
    deadline = time.monotonic() + wait_s
    while True:
        try:
            if not busy(tool_dir):
                return True
        except Exception:  # noqa: BLE001  (in doubt = busy)
            pass
        if stop is not None and stop.is_set():
            raise ProtonError(MSG_STOPPED, "stopped")
        if time.monotonic() >= deadline:
            return False
        time.sleep(0.5)


def _gb(n: int) -> str:
    return "%.1f GB" % (n / 2 ** 30)


def _backups_note(folder: str, name: str) -> str:
    """How many backups of this version are there and how large are they together (E101: each repair
    leaves about 1.7 GB behind; nothing is deleted here)."""
    total, count = 0, 0
    try:
        names = os.listdir(folder)
    except OSError:
        return ""
    for n in names:
        if n.startswith(name + BACKUP_TAG) or n.startswith(name + BACKUP_TAG_OK):
            path = os.path.join(folder, n)
            if os.path.isdir(path) and not os.path.islink(path):
                count += 1
                try:
                    total += _tree_size(path)
                except OSError:
                    pass
    if count < 2:
        return ""
    return (" There are now %d backups of this version there (%s in total); you can move the ones you no longer "
            "need to the Trash in File Explorer." % (count, _gb(total)))


def _label(name: str) -> str:
    fam = _FAMILY.get(family_of(name))
    return "%s %s" % (fam["label"], _version_of(name)) if fam else name


def _run(name: str, compat_dir: str, cache_dir: str, *, mode: str, backup_dir_: str | None, progress, stop, get,
         busy, manifest_dir_: str | None, source: dict | None, wait_s: float, clock) -> dict:
    tick = _Progress(progress)
    if not _NAME.match(name or "") or name.startswith("."):
        raise ProtonError("Unexpected name: %s" % name, "bad-name")
    compat_dir = os.path.realpath(compat_dir)
    if not os.path.isdir(compat_dir):
        raise ProtonError("The folder for Proton versions is missing (%s)." % compat_dir, "no-compat")
    tool_dir = os.path.join(compat_dir, name)
    mdir = manifest_dir_ or manifest_dir()
    _guard(compat_dir, cache_dir, mdir, *([backup_dir_] if backup_dir_ else []))
    if mode == "repair":
        st = os.lstat(tool_dir) if os.path.lexists(tool_dir) else None
        if st is None:
            raise ProtonError("%s isn't installed; use “Install” for that." % name, "missing")
        if not stat.S_ISDIR(st.st_mode):
            raise ProtonError("%s isn't a real folder (symlink?) and won't be touched." % tool_dir, "not-a-dir")
        if st.st_dev != os.stat(compat_dir).st_dev:
            raise ProtonError("%s is on a different file system and won't be touched." % tool_dir, "other-fs")
    elif os.path.lexists(tool_dir):
        raise ProtonError("%s is already installed; use “Repair” for that." % name, "exists")
    src = source or source_for(name)
    if not src:
        raise ProtonError("No source is known for %s; you can only switch to a different version."
                          % name, "no-source")
    work = os.path.join(cache_dir, CACHE_SUB, name)
    lock_fd = _lock(work)
    staging = token = staging_fd = None
    try:
        if mode == "repair" and not _wait_free(tool_dir, busy, 0.0, stop):
            # E101: do not download and unpack 1.7 GB first only to then not be allowed to swap (the launcher's hook
            # triggers a repair at every start, even while desktop Steam holds the folder)
            raise ProtonError("%s is in use (a game or Wine is still running). Quit it and try again." % _label(name), "busy")
        archive, used = _fetch_archive(src, work, get, tick, stop)
        need = os.path.getsize(archive) * UNPACK_FACTOR + RESERVE
        if _free(compat_dir) < need:
            raise ProtonError("Not enough space to extract (about %.1f GB needed)." % (need / 1e9), "space")
        cleanup_staging(compat_dir)
        staging, token, staging_fd = _make_staging(compat_dir)
        tick("extract", 0, 1, force=True)
        try:
            fresh = _extract(archive, staging, used.get("top") or name, lambda d, t: tick("extract", d, t), stop)
        except ProtonError as e:
            if e.code == "bad-archive":
                _unlink_own(archive)                # do not keep: a new attempt downloads again
            raise
        if os.path.basename(fresh) != name:              # GE without build type in the name: the folder in the archive is named differently
            os.rename(fresh, os.path.join(staging, name))
            fresh = os.path.join(staging, name)
        man = scan_manifest(fresh)
        man["name"] = name
        man[OWN_KEY] = True
        try:
            protect(fresh)                  # already before swapping in: no gap without write protection
        except OSError as e:
            _log.warning("Proton %s: write protection not set (%s)", name, e)
        tick("swap", 0, 1, force=True)
        backup = ""
        was_ok = False
        if mode == "repair":
            if not _wait_free(tool_dir, busy, wait_s, stop):
                raise ProtonError("%s is in use (a game or Wine is still running). Quit it and try again; the "
                                  "archive stays downloaded." % _label(name), "busy")
            # "Reload" of an intact version: then the backup is not called "damaged"
            was_ok = bool(check(tool_dir, mdir).get("ok"))
            backup = _backup_target(tool_dir, compat_dir, backup_dir_ or backup_dir(), clock(),
                                    BACKUP_TAG_OK if was_ok else BACKUP_TAG)
            _mark_ready(staging, name)
            _swap(tool_dir, fresh, backup)
        else:
            _mark_ready(staging, name)
            try:
                _rename(fresh, tool_dir)
            except OSError as e:
                raise ProtonError("Couldn't put the new folder in place (%s)." % (e.strerror or e), "swap") from e
        note = ""
        try:
            make_manifest(tool_dir, mdir, man)
        except (OSError, ProtonError) as e:
            note = " The manifest couldn't be written (%s)." % e
        left = _drop_staging(staging, token, staging_fd)
        staging_fd = None
        staging = None
        _unlink_own(archive)
        tick("done", 1, 1, force=True)
        if mode == "repair":
            msg = "%s was downloaded again and put in place. The %s folder is at %s.%s" % (
                _label(name), "previous" if was_ok else "damaged", backup,
                _backups_note(os.path.dirname(backup), name))
        else:
            msg = "%s is installed." % _label(name)
        return {"ok": True, "message": (msg + note + (" " + left if left else "")).strip(), "path": tool_dir,
                "backup": backup, "code": "ok"}
    finally:
        if staging is not None:
            _drop_staging(staging, token, staging_fd)
        try:
            os.close(lock_fd)
        except OSError:
            pass


def _wrap(fn) -> dict:
    try:
        return fn()
    except ProtonError as e:
        return {"ok": False, "message": e.message, "code": e.code}
    except OSError as e:
        return {"ok": False, "message": "That didn't work: %s" % (e.strerror or e), "code": "os"}


def repair(name: str, compat_dir: str, cache_dir: str, backup_dir: str, progress=None, stop=None, get=_open,
           busy=in_use, *, manifest_dir: str | None = None, source: dict | None = None,
           wait_s: float = BUSY_WAIT_S, clock=time.time) -> dict:
    """Replace a damaged Proton folder <compat_dir>/<name> with a freshly downloaded, verified copy.

    The old folder is moved to <backup_dir>/<name>-beschaedigt-<YYYYMMDD-HHMM> (never deleted; if it was
    intact, "reload": -bisherig-). busy(tool_dir) must return False: already before downloading (otherwise immediately "busy",
    without download) and before the swap (default in_use; waits up to wait_s). manifest_dir None =
    manifest_dir(). Returns {ok, message, code, path, backup}; never an exception."""
    return _wrap(lambda: _run(name, compat_dir, cache_dir, mode="repair", backup_dir_=backup_dir, progress=progress,
                              stop=stop, get=get, busy=busy, manifest_dir_=manifest_dir, source=source,
                              wait_s=wait_s, clock=clock))


def install(name: str, compat_dir: str, cache_dir: str, progress=None, stop=None, get=_open, *,
            manifest_dir: str | None = None, source: dict | None = None, clock=time.time) -> dict:
    """Download and put in place a Proton version <compat_dir>/<name> that does not exist yet (E102). The same safe
    path as repair(). source: an entry from available() (otherwise source_for(name)).
    Returns {ok, message, code, path}; never an exception."""
    return _wrap(lambda: _run(name, compat_dir, cache_dir, mode="install", backup_dir_=None, progress=progress,
                              stop=stop, get=get, busy=lambda d: False, manifest_dir_=manifest_dir, source=source,
                              wait_s=0.0, clock=clock))


# ================================================================ 5 Fall back, installed list

def _display_name(tool_dir: str) -> str:
    text = _read_small(os.path.join(tool_dir, "compatibilitytool.vdf"), 8192)
    m = re.search(r'"display_name"\s+"([^"]{1,120})"', text)
    return m.group(1) if m else ""


def _tree_size(folder: str) -> int:
    dev = os.lstat(folder).st_dev
    total = 0
    for dirpath, dirnames, filenames in os.walk(folder, followlinks=False):
        dirnames[:] = [d for d in dirnames if os.lstat(os.path.join(dirpath, d)).st_dev == dev]
        for n in filenames:
            try:
                total += os.lstat(os.path.join(dirpath, n)).st_blocks * 512
            except OSError:
                pass
    return total


def installed(compat_dir: str, manifest_dir=None, quick: bool = True) -> list[dict]:
    """Proton folders in compat_dir: [{name, family, label, display_name, size_bytes (None when quick),
    ok, reason, method, files, manifest: bool}]. Read-only; quick=False computes the disk usage (~0.1-1 s per build)."""
    out = []
    try:
        names = sorted(os.listdir(compat_dir))
    except OSError:
        return out
    for n in names:
        path = os.path.join(compat_dir, n)
        if n.startswith(".") or n.startswith("vorbis-") or not os.path.isdir(path):
            continue
        fam = family_of(n)
        if not fam and not os.path.isfile(os.path.join(path, "proton")):
            continue                                  # other tool (Boxtron, Luxtorpeda ...)
        res = check(path, manifest_dir)
        out.append({"name": n, "family": fam, "label": _label(n), "display_name": _display_name(path),
                    "size_bytes": None if quick else _tree_size(path), "ok": res["ok"], "reason": res["reason"],
                    "method": res["method"], "files": int(res.get("files") or 0),
                    "manifest": load_manifest(manifest_dir, n) is not None})
    return out


def healthy_alternative(compat_dir: str, broken_name: str, manifest_dir=None, prefer_family: str | None = None) -> str | None:
    """Newest other intact version of the same family (prefer_family, default family_of(broken_name): if a
    game deliberately has GE-Proton selected because it stalls with CachyOS, it stays with GE), otherwise
    proton-cachyos, otherwise GE, otherwise any intact Proton version (folder name)."""
    healthy = [e for e in installed(compat_dir, manifest_dir) if e["name"] != broken_name and e["ok"]]
    prefer = family_of(broken_name) if prefer_family is None else prefer_family
    for fam in ([prefer] if prefer else []) + ["proton-cachyos", "ge-proton"]:
        mine = [e["name"] for e in healthy if e["family"] == fam]
        if mine:
            return max(mine, key=version_key)
    rest = [e["name"] for e in healthy]
    return max(rest, key=version_key) if rest else None


# ================================================================ 6 Available versions (E102)

_ARCH_LABEL = {"x86_64_v3": "x86-64-v3", "x86_64": "x86-64", "arm64": "ARM64"}
_ARCH_SEEN: list = []                   # cpu_arch() once per process (/proc/cpuinfo is slow to read)


def this_arch() -> str:
    """cpu_arch() of this machine, read once per process (E104: Proton build type for updates.py and the texts)."""
    if not _ARCH_SEEN:
        try:
            _ARCH_SEEN.append(cpu_arch())
        except Exception:  # noqa: BLE001 - when in doubt the previous fixed build type
            _ARCH_SEEN.append("x86_64_v3")
    return _ARCH_SEEN[0]


def family_text(family, arch: str | None = None) -> str:
    """Description of a family for this machine (E104): If the text names a build type (arch_text), it shows
    the one that is downloaded here (arch, default this_arch()). family: name or entry from CATALOG."""
    fam = _FAMILY.get(family) if isinstance(family, str) else family
    if not isinstance(fam, dict):
        return ""
    text = str(fam.get("text") or "")
    old = fam.get("arch_text")
    if old:
        label = _ARCH_LABEL.get(arch or this_arch(), str(arch or ""))
        if label and label != old:
            text = text.replace(old, label)
    return text


def cpu_arch(cpuinfo: str = "/proc/cpuinfo") -> str:
    """Build type for Proton-CachyOS: x86_64_v3 if the CPU supports all v3 instructions, otherwise x86_64 (arm64 on ARM)."""
    if os.uname().machine in ("aarch64", "arm64"):
        return "arm64"
    flags = set()
    for line in _read_small(cpuinfo, 256 * 1024).splitlines():
        if line.startswith("flags"):
            flags = set(line.split(":", 1)[-1].split())
            break
    need = {"avx", "avx2", "bmi1", "bmi2", "f16c", "fma", "abm", "movbe", "xsave"}
    return "x86_64_v3" if need <= flags else "x86_64"


def _version_of(name: str) -> str:
    m = _CACHY.match(name)
    if m:
        return re.sub(r"-slr$", "", m.group(1)[len("cachyos-"):])     # slr is the only kind today
    m = _GE.match(name)
    if m:
        return m.group(1)[len("GE-Proton"):]
    if _UMU.match(name):
        return name[len("UMU-Proton-"):]
    m = _EM.match(name)
    if m:
        return m.group(1)[len("EM-"):]
    return name


def parse_releases(family: str, releases, arch: str = "x86_64_v3", limit: int = 5) -> list[dict]:
    """GitHub release list -> entries {name, family, label, version, tag, date, size, url, sha_url,
    sha_algo, sha_value, asset, top, notes, prerelease}. Without a reliable checksum, no entry."""
    fam = _FAMILY[family]
    pattern = re.compile(fam["asset"] % {"arch": re.escape(arch)})
    items = []
    for rel in releases if isinstance(releases, list) else []:
        if not isinstance(rel, dict) or rel.get("draft"):
            continue
        assets = {str(a.get("name") or ""): a for a in rel.get("assets") or [] if isinstance(a, dict)}
        for aname, asset in sorted(assets.items()):
            m = pattern.match(aname)
            if not m:
                continue
            stem = m.group(1)
            sum_asset = assets.get(stem + fam["sum"]) or {}
            digest = str(asset.get("digest") or "")
            algo, sha_url, value = fam["algo"], str(sum_asset.get("browser_download_url") or ""), ""
            if not sha_url:
                if not digest.startswith("sha256:"):
                    continue                          # no checksum: do not offer
                algo, value = "sha256", digest[len("sha256:"):].lower()
            notes = family_text(fam, arch) + (" Vorabfassung." if rel.get("prerelease") else "")
            items.append({"name": stem, "family": family, "label": "%s %s" % (fam["label"], _version_of(stem)),
                          "version": _version_of(stem), "tag": str(rel.get("tag_name") or ""),
                          "date": str(rel.get("published_at") or "")[:10], "size": int(asset.get("size") or 0),
                          "url": str(asset.get("browser_download_url") or ""), "sha_url": sha_url,
                          "sha512_url": sha_url if algo == "sha512" else "", "sha_algo": algo, "sha_value": value,
                          "asset": aname, "top": stem, "kind": family, "repo": fam["repo"], "alt": [],
                          "notes": notes, "prerelease": bool(rel.get("prerelease"))})
            break                                     # one file per release (matching build type)
        if len(items) >= limit:
            break
    return items


def trusted_source(item: dict) -> dict | None:
    """Source of an entry from available() only as it fits the catalog (E102): family known,
    file matches the family's pattern and the name, addresses rebuilt from repo, tag and file
    (GitHub release of the catalog repo), never the addresses from the API reply or the cache.
    None = does not match."""
    if not isinstance(item, dict):
        return None
    fam = _FAMILY.get(str(item.get("family") or item.get("kind") or ""))
    name, tag, asset = str(item.get("name") or ""), str(item.get("tag") or ""), str(item.get("asset") or "")
    if fam is None or not _NAME.match(name) or not re.fullmatch(r"[0-9A-Za-z._+-]{1,128}", tag) or tag.startswith("."):
        return None
    m = re.match(fam["asset"] % {"arch": r"[0-9A-Za-z_]+"}, asset)
    if not m or m.group(1) != name or family_of(name) != fam["family"]:
        return None
    src = _src(fam["family"], tag, asset, str(item.get("top") or name))
    if not _NAME.match(src["top"]):
        return None
    value = str(item.get("sha_value") or "").lower()
    if value:
        # only GitHub's sha256 ("digest") without a separate checksum file, see parse_releases
        if not re.fullmatch(r"[0-9a-f]{64}", value):
            return None
        src.update(sha_value=value, sha_algo="sha256", sha_url="", sha512_url="")
    src.update(size=int(item.get("size") or 0), alt=[])
    return src


def _cache_file(cache_dir: str) -> str:
    return os.path.join(cache_dir, CACHE_SUB, "releases.json")


def available(family=None, limit: int = 5, get=_open, cache_dir: str | None = None, ttl: float = TTL_S,
              compat_dir: str | None = None, *, status: bool = False, arch: str | None = None, now=time.time):
    """Available versions per family via the GitHub releases API, cached (ttl). Without network the
    last known state applies (entries with stale=True). family None = all with listed=True; otherwise a name or a list.
    Returns: list of entries (installed: bool per compat_dir). status=True: {items, error, checked_at};
    without status it raises ProtonError if nothing at all is known."""
    fams = [c["family"] for c in CATALOG if c["listed"]] if family is None else \
        ([family] if isinstance(family, str) else list(family))
    fams = [f for f in fams if f in _FAMILY]
    cdir = cache_dir or cache_root()
    path = _cache_file(cdir)
    try:
        with open(path, encoding="utf-8") as fh:
            cache = json.load(fh)
        if not isinstance(cache, dict):
            cache = {}
    except (OSError, ValueError):
        cache = {}
    arch = arch or this_arch()
    items, errors, changed, checked = [], [], False, 0.0
    for fam in fams:
        entry = cache.get(fam) if isinstance(cache.get(fam), dict) else None
        key_ok = entry is not None and entry.get("arch") == arch and entry.get("limit", 0) >= limit
        fresh = key_ok and now() - float(entry.get("at") or 0) < ttl
        stale = False
        if not fresh:
            try:
                url = GITHUB_API % (_FAMILY[fam]["repo"], min(30, max(limit * 2, 6)))
                data = json.loads(_fetch(url, get, MAX_JSON))
                if not isinstance(data, list):
                    raise ProtonError("GitHub returned an unexpected response.", "bad-reply")
                entry = {"at": now(), "arch": arch, "limit": limit, "items": parse_releases(fam, data, arch, limit)}
                cache[fam] = entry
                changed = True
            except (ProtonError, ValueError) as e:
                why = getattr(e, "message", "GitHub returned an unexpected response.")
                errors.append("%s: %s" % (_FAMILY[fam]["label"], why))
                stale = True
                if not key_ok:
                    entry = None                      # old state for a different build type: do not offer
        if entry:
            checked = max(checked, float(entry.get("at") or 0))
            for it in (entry.get("items") or [])[:limit]:
                name = str(it.get("name") or "")
                inst = bool(compat_dir and name) and os.path.isdir(os.path.join(compat_dir, name))
                items.append(dict(it, installed=inst, stale=stale))
    if changed:
        try:
            _guard(cdir)
            _write_json_atomic(path, cache)
        except (OSError, ProtonError):
            pass                                      # then only without cache
    error = " ".join(errors)
    if status:
        return {"items": items, "error": error, "checked_at": checked}
    if not items and error:
        raise ProtonError(error, "unavailable")
    return items
