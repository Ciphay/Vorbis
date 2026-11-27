"""Self-update from GitHub (E116, release 0.3.1; requested: "an update function that installs the release from
GitHub and reports a notification when there is a new version").

Flow (everything that blocks belongs in a worker thread):
  check()     GET API_URL at most every CHECK_EVERY_S by wall clock, with If-None-Match (ETag) and
              its own User-Agent: without authentication GitHub allows 60 requests per hour and address. The
              releases are pre-releases (prerelease), /releases/latest returns nothing for them: hence the
              list, drafts skipped, highest tag vX.Y.Z with package and .sha256 (pick_release).
              Errors (no network, 403/429, nonsense) go only to the log and, as a sentence, to the row.
  download()  Vorbis-X.Y.tar.gz (Vorbis-1.0.tar.gz for 1.0.0) and .sha256 to <cache>/selfupdate/X.Y.Z/ (first .part, then
              rename). The code builds the URLs from REPO, tag and file name, never from the API response.
              https only, redirects only to github.com or *.githubusercontent.com (_GitHubOnly), at most
              MAX_PACKAGE, sha256 from the .sha256 file; if the API names a digest, it must match.
  extract()   into a marked intermediate folder unpack-<random>: tarfile filter "data" plus our own check
              (folders and files only; no absolute path, no "..", no links, devices, FIFOs), exactly
              one top folder Vorbis-X.Y/ (package_stem) whose VERSION says X.Y.Z.
  install()   <python> -I <folder>/installer/vorbis_install.py install --yes with a time limit, output to
              <state>/selfupdate-install.log. vorbis_install checks MANIFEST.sha256 itself, places the release
              under <data>/releases, switches current/previous, keeps the session hook and leaves
              releases in use alone; it never calls sudo. The new release applies after "restart Vorbis OS".
              Afterwards cleanup() removes the folder file by file, the unpacked tree only through
              trash.remove_own_dir (the one deletion point, SAFETY 13).

Only a package installation updates itself (install.sh creates <data>/install-manifest.json, and the
home runs from <data>/releases). Without a manifest (tools/install-release, development machine) or with a "-dirty"
release it only reports: otherwise the public package would replace the private, newer state.

Test mode: without an injected network function there is no network; the installer runs only as a mock
(proc.manager.test_mode_allows) and with HOME and the XDG locations in the cage.

State <state>/selfupdate.json: checked_at, etag, release {version, size, digest, name}, announced (release
already reported), installed (placed, waiting for the restart), installed_from, error, error_at; since E133 notes
(release texts for "What's new", changelog.release_notes), started (last started release) and whatsnew
({version, since}: show once in the home after an update, until the page sends update.seen).
"""
from __future__ import annotations

import gzip
import hashlib
import json
import os
import posixpath
import re
import secrets
import shutil
import signal
import stat
import subprocess
import sys
import tarfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import zlib
from typing import Any, Callable

from . import changelog, jsontext, log, paths

_log = log.get("selfupdate")

REPO = "Ciphay/Vorbis"
API_URL = "https://api.github.com/repos/%s/releases?per_page=10" % REPO
DOWNLOAD_URL = "https://github.com/%s/releases/download/%s/%s"
USER_AGENT = "VorbisOS (Selbst-Update)"
CHECK_EVERY_S = 24 * 3600.0
DUE_SLACK_S = 600.0             # the check counts as due this much earlier (timer tick)
RETRY_AFTER_S = 3 * 3600.0      # after an error (no network, GitHub limit) only then try again by itself
FORCE_GAP_S = 30.0              # "Check now" in quick succession asks GitHub only once
TIMEOUT_S = 20.0
MAX_JSON = 2 << 20              # ten releases with their texts are about 30 KB
MAX_SUM = 4096
# 0.3.0: 3.0 MB packed, 7.8 MB unpacked, 364 entries. The limits leave room for fonts and sounds,
# but stop an archive bomb or a wrong file before it fills the cache.
MAX_PACKAGE = 100 << 20
MAX_UNPACKED = 400 << 20
MAX_MEMBERS = 20000
# vorbis_install: copy, bash -n, compile (up to 300 s), supervisor self-test, couch-home --check (up to 180 s)
INSTALL_TIMEOUT_S = 900.0
LEFTOVER_AGE_S = 2 * 3600.0     # only clean up unpacked leftovers this old: an installer from the last home may still be running
CHUNK = 256 * 1024
UNPACK_PREFIX = "unpack-"
UNPACK_RE = re.compile(r"^unpack-([0-9a-f]{32})$")
MARKER = ".couch-selfupdate"
STATE_NAME = "selfupdate.json"
LOG_NAME = "selfupdate-install.log"
_TAG = re.compile(r"^v(\d{1,4})\.(\d{1,4})\.(\d{1,4})$")
_PLAIN = re.compile(r"^\d{1,4}\.\d{1,4}\.\d{1,4}$")
_VERSION = re.compile(r"^v?(\d{1,4})\.(\d{1,4})\.(\d{1,4})(?:[-+~]([0-9A-Za-z.+~-]{1,40}))?$")
_HEX64 = re.compile(r"^[0-9a-f]{64}$")
_HOSTS = ("github.com", "api.github.com")
_HOST_SUFFIX = ".githubusercontent.com"     # object storage of the release files (release-assets.…)

MSG_NET = "GitHub can't be reached. Are you connected to the internet?"
MSG_RATE = "GitHub isn't accepting requests right now (too many in a short time). Try again later."
MSG_BAD = "GitHub returned an unexpected response."
MSG_STOPPED = "Canceled."
MSG_DEV = ("This installation doesn't come from the GitHub package, so the Vorbis OS doesn't update it itself.")
MSG_BUSY = "The Vorbis OS is being updated."


class UpdateError(Exception):
    """Error with a German sentence for the UI; code is for tests and the log."""

    def __init__(self, message: str, code: str = "error"):
        super().__init__(message)
        self.message = message
        self.code = code


# ================================================================ Versions and releases

def parse_version(text: Any) -> tuple[int, int, int] | None:
    """(X, Y, Z) from "X.Y.Z", "vX.Y.Z" or "X.Y.Z-suffix"; None for anything else."""
    m = _VERSION.match(str(text or "").strip())
    return (int(m.group(1)), int(m.group(2)), int(m.group(3))) if m else None


def is_plain(text: Any) -> bool:
    """Exactly X.Y.Z, without suffix (a published release; "0.3.1-dirty" is not one)."""
    return bool(_PLAIN.match(str(text or "")))


def newer(candidate: Any, own: Any) -> bool:
    """Is candidate a higher release than own? Only X.Y.Z counts: "0.3.1-dirty" stands at 0.3.1,
    so a published 0.3.1 is not newer. Unreadable input is never newer."""
    a, b = parse_version(candidate), parse_version(own)
    return a is not None and b is not None and is_plain(candidate) and a > b


def package_stem(version: str) -> str:
    """File and folder name of a package: Vorbis-1.0 for 1.0.0, Vorbis-1.2 for 1.2.0, Vorbis-1.2.3 for the rest (tools/make-dist names the same way)."""
    m = re.match(r"^(\d+)\.(\d+)\.0$", str(version))
    return "Vorbis-%s" % ("%s.%s" % m.groups() if m else version)


def asset_name(version: str) -> str:
    return package_stem(version) + ".tar.gz"


def download_url(version: str, name: str) -> str:
    """URL of a release file, built from REPO, tag and file name (never from the API response)."""
    return DOWNLOAD_URL % (REPO, "v" + version, name)


def pick_release(data: Any) -> dict | None:
    """Highest usable release from GET /releases: not a draft, tag vX.Y.Z, package and .sha256 present
    (uploaded), package not larger than MAX_PACKAGE. Pre-releases count (they all are)."""
    best = None
    for rel in data if isinstance(data, list) else []:
        if not isinstance(rel, dict) or rel.get("draft") is not False:
            continue
        m = _TAG.match(str(rel.get("tag_name") or ""))
        if not m:
            continue
        version = "%d.%d.%d" % tuple(int(x) for x in m.groups())
        if "v" + version != rel.get("tag_name"):
            continue                    # "v0.03.1" or similar: not reachable by a rebuild
        assets = {str(a.get("name") or ""): a for a in rel.get("assets") or [] if isinstance(a, dict)
                  and a.get("state", "uploaded") == "uploaded"}
        pkg, summ = assets.get(asset_name(version)), assets.get(asset_name(version) + ".sha256")
        if pkg is None or summ is None:
            continue
        size = pkg.get("size")
        if isinstance(size, bool) or not isinstance(size, int) or not 0 < size <= MAX_PACKAGE:
            _log.warning("Release %s: package size %r outside the limit, skipped", version, size)
            continue
        digest = str(pkg.get("digest") or "").lower()
        if not (digest.startswith("sha256:") and _HEX64.match(digest[7:])):
            digest = ""
        item = {"version": version, "size": size, "digest": digest, "name": str(rel.get("name") or "")[:120]}
        if best is None or parse_version(version) > parse_version(best["version"]):
            best = item
    return best


def parse_sum(text: str, asset: str) -> str:
    """sha256 from the line "<hex>  <file>" for exactly this file; "" otherwise."""
    for line in str(text or "").splitlines():
        parts = line.strip().split()
        if len(parts) == 2 and _HEX64.match(parts[0].lower()) and parts[1].lstrip("*") == asset:
            return parts[0].lower()
    return ""


# ================================================================ Network

def allowed_url(url: Any) -> bool:
    """Only https without credentials to github.com, api.github.com or *.githubusercontent.com."""
    try:
        p = urllib.parse.urlsplit(str(url or ""))
        port = p.port
    except ValueError:
        return False
    if p.scheme != "https" or p.username or p.password or port not in (None, 443):
        return False
    host = (p.hostname or "").lower().rstrip(".")
    return host in _HOSTS or (host.endswith(_HOST_SUFFIX) and len(host) > len(_HOST_SUFFIX))


class _GitHubOnly(urllib.request.HTTPRedirectHandler):
    """Redirects only to GitHub and its object storage, https only: the package gets installed afterwards,
    a redirect to http:// or a foreign location would let it be swapped on the way (as in E100)."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        if not allowed_url(newurl):
            raise UpdateError("GitHub redirected to an unknown or insecure address; nothing will be downloaded.",
                              "redirect")
        return super().redirect_request(req, fp, code, msg, headers, newurl)


_OPENER = urllib.request.build_opener(_GitHubOnly)


def default_open(url: str, headers: dict) -> Any:
    return _OPENER.open(urllib.request.Request(url, headers=headers), timeout=TIMEOUT_S)   # noqa: S310


def _no_net(url: str, headers: dict) -> Any:
    """In test mode without an injected network function: never touch the real network (SAFETY rule 11)."""
    raise urllib.error.URLError("Test mode: no network")


def _net_error(e: BaseException) -> UpdateError:
    if isinstance(e, UpdateError):
        return e
    if isinstance(e, urllib.error.HTTPError):
        try:
            e.close()
        except Exception:  # noqa: BLE001
            pass
        if e.code in (403, 429):
            return UpdateError(MSG_RATE, "rate-limit")
        if e.code == 404:
            return UpdateError("GitHub doesn't know this file (HTTP 404).", "not-found")
        return UpdateError("GitHub responded with an error (HTTP %d)." % e.code, "http")
    return UpdateError(MSG_NET, "network")


# ================================================================ Detect the installation

def read_small(path: str, limit: int = 256) -> str:
    """Read a short text file of our own, never through a symlink; "" if it does not exist or a read error occurs
    (changelog.read_own; previously a read error propagated as OSError up to status() and the page)."""
    return changelog.read_own(path, limit)


def install_kind(own: str, data_dir: str, release_dir: str) -> tuple[str, str]:
    """("package", "") for an installation from the package, otherwise ("dev", reason). Package means: release X.Y.Z
    without suffix, <data>/install-manifest.json readable (vorbis_install, format 1) and the home runs from
    <data>/releases. When in doubt "dev": then it only reports."""
    if not is_plain(own):
        return "dev", "This version (%s) is a custom build and isn't updated automatically." % own
    text = read_small(os.path.join(data_dir, "install-manifest.json"), 1 << 20)
    try:
        data = json.loads(text) if text else None
    except ValueError:
        data = None
    if not isinstance(data, dict) or data.get("format") != 1:
        return "dev", MSG_DEV
    if not paths.is_under(release_dir, [os.path.join(data_dir, "releases")]):
        return "dev", "This Vorbis OS isn't running from an installed version and isn't updated automatically."
    return "package", ""


def current_version(data_dir: str) -> str:
    """VERSION of the release that <data>/current points to ("" if none)."""
    cur = os.path.join(data_dir, "current")
    real = os.path.realpath(cur)
    if not os.path.lexists(cur) or not paths.is_under(real, [os.path.join(data_dir, "releases")]):
        return ""
    return read_small(os.path.join(real, "VERSION"), 64).strip()


def python_for_installer() -> str:
    """The home's Python (couch-home takes COUCH_PYTHON or /usr/bin/python3, sys.executable is the same):
    vorbis_install compiles and checks the new release with it, and it runs with it afterwards."""
    exe = sys.executable
    if exe and os.path.isabs(exe) and os.access(exe, os.X_OK):
        return exe
    if os.access("/usr/bin/python3", os.X_OK):
        return "/usr/bin/python3"
    return shutil.which("python3") or "python3"


def installer_env() -> dict:
    """Environment of the installer: the home's without PYTHON* variables (-I ignores them, couch-home --check
    does not). In test mode HOME, the XDG locations and the system command log are in the cage, and
    vorbis_install only pretends to run system commands (VORBIS_DRY_SYSTEM)."""
    env = {k: v for k, v in os.environ.items() if not k.startswith("PYTHON")}
    root = paths.test_root()
    if paths.test_mode() and root:
        home = os.path.join(root, "installer-home")
        env.update(HOME=home, XDG_CONFIG_HOME=os.path.join(home, ".config"),
                   XDG_DATA_HOME=os.path.join(home, ".local", "share"),
                   XDG_RUNTIME_DIR=os.path.join(root, "installer-run"), VORBIS_DRY_SYSTEM="1",
                   VORBIS_DRY_LOG=os.path.join(root, "installer-dry.log"))
    return env


# ================================================================ Unpacking

def _hash_file(path: str) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for block in iter(lambda: fh.read(CHUNK), b""):
            h.update(block)
    return h.hexdigest()


def safe_extract(archive: str, dest: str, version: str) -> str:
    """Unpacks the package to dest (its own, fresh folder). Allowed: exactly one top folder
    Vorbis-<version> (package_stem), inside only folders and files, nothing absolute, no "..", no more than
    MAX_MEMBERS entries and MAX_UNPACKED bytes (tarfile filter "data" plus these checks). VERSION in the
    top folder must say version, installer/vorbis_install.py must be present. Returns: path of the top folder."""
    top = package_stem(version)
    real = os.path.realpath(dest)
    seen = {"n": 0, "bytes": 0}

    def vet(member: tarfile.TarInfo, path: str):
        seen["n"] += 1
        if seen["n"] > MAX_MEMBERS:
            raise UpdateError("The package has an implausible number of entries and won't be unpacked.", "bad-archive")
        name = member.name
        if not name or name.startswith("/") or "\0" in name or "\\" in name:
            raise UpdateError("The package contains an absolute or invalid path and won't be unpacked.",
                              "bad-archive")
        if ".." in name.split("/"):
            raise UpdateError("The package contains “..” in a path and won't be unpacked.", "bad-archive")
        norm = posixpath.normpath(name)
        if norm in (".", ""):
            return None                             # root entry "./"
        if norm.split("/", 1)[0] != top or (norm == top and not member.isdir()):
            raise UpdateError("The package contains more than the folder “%s” and won't be unpacked." % top, "bad-archive")
        if not (member.isdir() or member.isreg()):
            # the package has no links (0.3.0: only folders and files); no devices or FIFOs either
            raise UpdateError("The package contains links or special files and won't be unpacked.", "bad-archive")
        if member.isreg():
            seen["bytes"] += member.size
            if seen["bytes"] > MAX_UNPACKED:
                raise UpdateError("The package would be implausibly large once unpacked and won't be unpacked.", "bad-archive")
        member = member.replace(name=norm, deep=False)
        try:
            return tarfile.data_filter(member, path)
        except tarfile.FilterError as e:
            raise UpdateError("The package contains something not allowed and won't be unpacked (%s)." % e, "bad-archive") from e

    try:
        with tarfile.open(archive, mode="r:gz") as tar:
            tar.extractall(real, filter=vet)
    except UpdateError:
        raise
    except (tarfile.TarError, EOFError, zlib.error, gzip.BadGzipFile, OSError) as e:
        raise UpdateError("The package is damaged and won't be installed (%s)." % e, "bad-archive") from e
    root = os.path.join(real, top)
    if os.path.islink(root) or not os.path.isdir(root):
        raise UpdateError("The folder “%s” is missing from the package." % top, "bad-archive")
    said = read_small(os.path.join(root, "VERSION"), 64).strip()
    if said != version:
        raise UpdateError("The package names a different version (%s instead of %s) and won't be installed."
                          % (said or "keine", version), "bad-version")
    script = os.path.join(root, "installer", "vorbis_install.py")
    if os.path.islink(os.path.join(root, "installer")) or os.path.islink(script) or not os.path.isfile(script):
        raise UpdateError("The installer is missing from the package.", "bad-archive")
    return root


# ================================================================ Service

# What check() writes to the state; everything else (whatsnew, started, installed …) belongs to other writers
CHECK_KEYS = ("release", "notes", "etag", "checked_at", "error", "error_at", "announced")


class SelfUpdate:
    """Checking, downloading and installing (see the module header). check(), download(), install() block; status()
    and busy_text() are quick and may be called from any thread. start_update() downloads in the background.

    notify(title, body): notification for a new release (once per release). changed(): redraw pages
    (throttled). background(fn, *args): worker thread. Tests inject everything else."""

    def __init__(self, *, own: str | None = None, open_url: Callable | None = None,
                 notify: Callable[[str, str], None] | None = None, background: Callable | None = None,
                 changed: Callable[[], None] | None = None, wall: Callable[[], float] = time.time,
                 clock: Callable[[], float] = time.monotonic, runner: Callable | None = None,
                 python: str | None = None, data_dir: str | None = None, state_dir: str | None = None,
                 cache_dir: str | None = None, release_dir: str | None = None, timeout_s: float = INSTALL_TIMEOUT_S):
        if own is None:
            from . import VERSION as own
        self.own = str(own)
        self.open_url = open_url or (_no_net if paths.test_mode() else default_open)
        self.notify = notify
        self.background = background
        self.changed = changed or (lambda: None)
        self.wall, self.clock = wall, clock
        self.runner = runner
        self.python = python or python_for_installer()
        self.data_dir = data_dir or paths.data_dir()
        self.state_dir = state_dir or paths.state_dir()
        self.cache_dir = cache_dir or paths.cache_dir()
        self.release_dir = release_dir or paths.release_dir()
        self.timeout_s = float(timeout_s)
        self.lock = threading.RLock()
        self.checking = False
        self.job: dict = {"phase": "idle", "percent": 0, "error": "", "version": ""}
        self.stop = threading.Event()
        self._shown_at = -1e9

    # ------------------------------------------------------------ Locations and state
    @property
    def state_file(self) -> str:
        return os.path.join(self.state_dir, STATE_NAME)

    @property
    def log_file(self) -> str:
        return os.path.join(self.state_dir, LOG_NAME)

    def _load(self) -> dict:
        text = read_small(self.state_file, 1 << 20)
        try:
            data = json.loads(text) if text else {}
        except ValueError:
            _log.warning("%s unreadable, starting over", self.state_file)
            data = {}
        return data if isinstance(data, dict) else {}

    def _save(self, data: dict) -> None:
        try:
            from . import system
            system.write_atomic(self.state_file, jsontext.dumps(data, indent=1, sort_keys=True) + "\n")
        except OSError as e:
            _log.warning("%s not writable: %s", self.state_file, e)

    def kind(self) -> tuple[str, str]:
        return install_kind(self.own, self.data_dir, self.release_dir)

    def _release(self, st: dict) -> dict | None:
        rel = st.get("release")
        if isinstance(rel, dict) and is_plain(rel.get("version")):
            return rel
        return None

    def available(self, st: dict | None = None) -> str:
        """Higher release found ("" if none)."""
        rel = self._release(self._load() if st is None else st)
        return rel["version"] if rel and newer(rel["version"], self.own) else ""

    def pending(self, st: dict | None = None) -> str:
        """Placed release waiting for the restart: installed through this path, higher than the running one,
        and current still points to it (otherwise someone rolled back or installed another way)."""
        st = self._load() if st is None else st
        version = str(st.get("installed") or "")
        if not newer(version, self.own) or current_version(self.data_dir) != version:
            return ""
        return version

    def status(self) -> dict:
        """{own, kind, why, phase, available, pending, percent, error, checked_at, checking, size, name}. phase:
        unknown | current | available | downloading | installing | installed | failed."""
        st = self._load()
        kind, why = self.kind()
        job = dict(self.job)
        avail, pending = self.available(st), self.pending(st)
        rel = self._release(st) or {}
        if job["phase"] in ("downloading", "installing"):
            phase = job["phase"]
        elif pending:
            phase = "installed"
        elif job["phase"] == "failed":
            phase = "failed"
        elif avail:
            phase = "available"
        elif isinstance(st.get("checked_at"), (int, float)) and not st.get("error"):
            phase = "current"
        elif rel:
            phase = "current"           # last known state; the error of the last check is in error
        else:
            phase = "unknown"
        return {"own": self.own, "kind": kind, "why": why, "phase": phase, "available": avail, "pending": pending,
                "percent": int(job.get("percent") or 0), "job_error": str(job.get("error") or ""),
                "error": str(st.get("error") or ""), "checked_at": st.get("checked_at"),
                "checking": bool(self.checking), "size": int(rel.get("size") or 0) if avail else 0,
                "version": job.get("version") or avail}

    def busy(self) -> bool:
        return self.job["phase"] in ("downloading", "installing")

    def busy_text(self) -> str | None:
        """For wiring.busy_checks: power off and restart ask for confirmation while downloading or installing."""
        return MSG_BUSY if self.busy() else None

    # ------------------------------------------------------------ Checking
    def _due(self, st: dict, now: float, force: bool) -> bool:
        last = st.get("checked_at")
        last = last if isinstance(last, (int, float)) and not isinstance(last, bool) else None
        err = st.get("error_at")
        err = err if isinstance(err, (int, float)) and not isinstance(err, bool) else None
        if force:
            recent = max([t for t in (last, err) if t is not None], default=None)
            return recent is None or not 0 <= now - recent < FORCE_GAP_S
        if err is not None and 0 <= now - err < RETRY_AFTER_S:
            return False
        if last is None:
            return True
        passed = now - last
        # If the clock went far back (before the last check), the check counts as due; otherwise none would come for a long time
        return passed < -DUE_SLACK_S or passed >= CHECK_EVERY_S - DUE_SLACK_S

    def check(self, force: bool = False, quiet: bool = False) -> dict:
        """Worker thread: ask GitHub when due (force: "Check now"). New release: one notification,
        once per release (quiet: only remember it, the page shows it itself). Never raises; returns status()."""
        with self.lock:
            if self.checking:
                return self.status()
            st = self._load()
            now = self.wall()
            if not self._due(st, now, force):
                return self.status()
            self.checking = True
        try:
            try:
                self._ask_github(st)
                st["checked_at"] = now
                st.pop("error", None)
                st.pop("error_at", None)
            except Exception as e:  # noqa: BLE001  (never crash: anything unexpected counts as a failure)
                err = e if isinstance(e, UpdateError) else UpdateError(MSG_BAD, "bad-reply")
                if not isinstance(e, UpdateError):
                    _log.exception("Check for a new release")
                _log.warning("Check for a new release: %s (%s)", err.message, err.code)
                st["error"], st["error_at"] = err.message, now
            with self.lock:
                # Reload and take over only our own keys: during the request, update.seen
                # (whatsnew), first_start (started) or install() (installed) may have written
                fresh = self._load()
                for key in CHECK_KEYS:
                    if key in st:
                        fresh[key] = st[key]
                    else:
                        fresh.pop(key, None)
                tell = self._announce(fresh, quiet)
                self._save(fresh)
            if tell:
                self._tell(tell)
        finally:
            with self.lock:
                self.checking = False
        self.changed()
        return self.status()

    def _ask_github(self, st: dict) -> None:
        headers = {"User-Agent": USER_AGENT, "Accept": "application/vnd.github+json",
                   "X-GitHub-Api-Version": "2022-11-28"}
        etag = str(st.get("etag") or "")
        # 304 does not count against the limit of 60 per hour. Without remembered texts (state from before E133) ask
        # in full once, otherwise they would stay empty until the next release
        if etag and "release" in st and isinstance(st.get("notes"), dict):
            headers["If-None-Match"] = etag
        try:
            resp = self.open_url(API_URL, headers)
            with resp:
                where = getattr(resp, "geturl", lambda: API_URL)()
                if not allowed_url(where):
                    raise UpdateError(MSG_BAD, "redirect")
                body = resp.read(MAX_JSON + 1)
                new_tag = str((getattr(resp, "headers", None) or {}).get("ETag") or "")
        except urllib.error.HTTPError as e:
            if e.code == 304 and "release" in st:
                _net_error(e)                           # closes the response
                _log.info("Self-update: unchanged (ETag)")
                return
            raise _net_error(e) from e
        except (urllib.error.URLError, OSError, ValueError) as e:
            raise _net_error(e) from e
        if len(body) > MAX_JSON:
            raise UpdateError("GitHub returned an unexpectedly large response.", "bad-reply")
        try:
            data = json.loads(body.decode("utf-8"))
        except ValueError as e:
            raise UpdateError(MSG_BAD, "bad-reply") from e
        if not isinstance(data, list):
            raise UpdateError(MSG_BAD, "bad-reply")
        rel = pick_release(data)
        st["release"] = rel
        st["notes"] = changelog.release_notes(data)     # E133: "What's new", also before updating
        st["etag"] = new_tag[:200]
        _log.info("Self-update: newest release on GitHub %s, running %s", rel["version"] if rel else "none", self.own)

    def _announce(self, st: dict, quiet: bool) -> str:
        """Marks a new release as announced; returns: the release that _tell should report ("" otherwise)."""
        avail = self.available(st)
        if not avail or st.get("announced") == avail:
            return ""
        st["announced"] = avail
        return "" if quiet or self.notify is None else avail

    def _tell(self, avail: str) -> None:
        kind, _why = self.kind()
        body = ("Update in Settings › Updates." if kind == "package" else
                "This installation doesn't come from the package and isn't updated automatically.")
        try:
            self.notify("Vorbis OS %s is available" % avail, body)
        except Exception:  # noqa: BLE001
            _log.exception("Notification about the new release")

    # ------------------------------------------------------------ Downloading
    def _version_dir(self, version: str) -> str:
        """<cache>/selfupdate/<version>, real folders (no symlink), created with 0700."""
        if not is_plain(version):
            raise UpdateError("Unexpected version number.", "bad-version")
        if paths.test_mode_incomplete():
            raise UpdateError("Test mode without COUCH_TEST_ROOT: nothing will be written.", "test-mode")
        base = os.path.join(self.cache_dir, "selfupdate")
        folder = os.path.join(base, version)
        for d in (self.cache_dir, base, folder):
            try:
                os.mkdir(d, 0o700)
            except FileExistsError:
                pass
            if os.path.islink(d) or not os.path.isdir(d):
                raise UpdateError("The temporary folder for the update isn't a real folder.", "bad-dir")
        return folder

    def _open(self, url: str) -> Any:
        if not allowed_url(url):
            raise UpdateError("Unexpected address; nothing will be downloaded.", "redirect")
        try:
            resp = self.open_url(url, {"User-Agent": USER_AGENT})
        except (urllib.error.URLError, OSError, ValueError) as e:
            raise _net_error(e) from e
        where = getattr(resp, "geturl", lambda: url)()
        if not allowed_url(where):
            resp.close()
            raise UpdateError("GitHub redirected to an unknown or insecure address; nothing will be downloaded.",
                              "redirect")
        return resp

    def _write_new(self, path: str):
        """Create our own file fresh, never through a symlink."""
        flags = os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW | os.O_CLOEXEC
        return os.fdopen(os.open(path, flags, 0o600), "wb")

    @staticmethod
    def _unlink_own(path: str) -> None:
        try:
            if stat.S_ISREG(os.lstat(path).st_mode):
                os.unlink(path)
        except OSError:
            pass

    def download(self, version: str, progress: Callable[[int, int], None] | None = None,
                 stop: threading.Event | None = None) -> str:
        """Downloads package and checksum to <cache>/selfupdate/<version>/ and verifies sha256. Returns: path of the
        package. UpdateError with a German sentence on every error; a discarded partial file is not left behind."""
        folder = self._version_dir(version)
        name = asset_name(version)
        try:
            with self._open(download_url(version, name + ".sha256")) as resp:
                raw = resp.read(MAX_SUM + 1)
        except UpdateError:
            raise
        except (urllib.error.URLError, OSError, ValueError) as e:
            raise _net_error(e) from e
        want = parse_sum(raw[:MAX_SUM].decode("utf-8", "replace"), name) if len(raw) <= MAX_SUM else ""
        if not want:
            raise UpdateError("The checksum file from GitHub can't be read; nothing will be installed.", "no-sum")
        rel = self._release(self._load()) or {}
        digest = rel.get("digest") if rel.get("version") == version else ""
        if digest and digest != "sha256:" + want:
            raise UpdateError("The checksums from GitHub don't match each other; nothing will be installed.", "checksum")
        with self._write_new(os.path.join(folder, name + ".sha256")) as fh:
            fh.write(raw)
        archive = os.path.join(folder, name)
        part = archive + ".part"
        self._unlink_own(archive)               # never accept an old package unchecked
        h = hashlib.sha256()
        done = 0
        try:
            with self._open(download_url(version, name)) as resp, self._write_new(part) as out:
                headers = getattr(resp, "headers", None) or {}
                try:
                    total = int(headers.get("Content-Length") or 0)
                except ValueError:
                    total = 0
                if total > MAX_PACKAGE:
                    raise UpdateError("The package is unexpectedly large and won't be downloaded.", "too-big")
                total = total or int(rel.get("size") or 0)
                if progress:
                    progress(0, total)
                while True:
                    if stop is not None and stop.is_set():
                        raise UpdateError(MSG_STOPPED, "stopped")
                    try:
                        chunk = resp.read(CHUNK)
                    except OSError as e:
                        raise UpdateError("The download was interrupted. Please try again.", "interrupted") from e
                    if not chunk:
                        break
                    done += len(chunk)
                    if done > MAX_PACKAGE:
                        raise UpdateError("The package is unexpectedly large and won't be downloaded.", "too-big")
                    h.update(chunk)
                    out.write(chunk)
                    if progress:
                        progress(done, total)
            if h.hexdigest() != want:
                raise UpdateError("The downloaded file is damaged (checksum mismatch). It was discarded.",
                                  "checksum")
            os.replace(part, archive)
        except BaseException:
            self._unlink_own(part)
            raise
        _log.info("Self-update: package %s downloaded and verified (%d bytes)", version, done)
        return archive

    def extract(self, archive: str, version: str) -> tuple[str, str]:
        """Unpacks into <cache>/selfupdate/<version>/unpack-<random>/ (marker with the random value). Returns
        (intermediate folder, top folder of the package)."""
        folder = self._version_dir(version)
        token = secrets.token_hex(16)
        unpack = os.path.join(folder, UNPACK_PREFIX + token)
        os.mkdir(unpack, 0o700)
        with self._write_new(os.path.join(unpack, MARKER)) as fh:
            fh.write(token.encode("ascii"))
        return unpack, safe_extract(archive, unpack, version)

    # ------------------------------------------------------------ Installing
    def run_installer(self, top: str) -> int:
        """vorbis_install.py install --yes from the unpacked package; output to our own log. In test mode
        only a mock in the cage. Returns: return value of the installer."""
        script = os.path.join(top, "installer", "vorbis_install.py")
        argv = [self.python, "-I", script, "install", "--yes"]
        env = installer_env()
        if self.runner is not None:
            return int(self.runner(argv, env, self.log_file, self.timeout_s))
        if paths.test_mode():
            from .proc.manager import test_mode_allows
            if paths.test_mode_incomplete() or not test_mode_allows(script):
                raise UpdateError("Test mode: a real installer doesn't start here.", "test-mode")
        os.makedirs(self.state_dir, mode=0o700, exist_ok=True)
        with self._write_new(self.log_file) as out:
            out.write(("%s %s\n" % (time.strftime("%Y-%m-%d %H:%M:%S"), " ".join(argv))).encode("utf-8"))
            out.flush()
            # own session: on a timeout, the termination hits only the installer and its children.
            # Without pdeathsig: if the home ends midway, the installer may finish (it switches current
            # only at the very end); cleanup_leftovers removes unpacked leftovers only after LEFTOVER_AGE_S.
            proc = subprocess.Popen(argv, stdin=subprocess.DEVNULL, stdout=out, stderr=subprocess.STDOUT,
                                    cwd=os.path.dirname(top), env=env, start_new_session=True, close_fds=True)
            try:
                return proc.wait(timeout=self.timeout_s)
            except subprocess.TimeoutExpired:
                _log.error("Self-update: installer not finished after %.0f s, terminating it", self.timeout_s)
                for sig, wait in ((signal.SIGTERM, 10.0), (signal.SIGKILL, 5.0)):
                    try:
                        os.killpg(proc.pid, sig)        # group of our own child (start_new_session)
                    except ProcessLookupError:
                        break
                    try:
                        proc.wait(timeout=wait)
                        break
                    except subprocess.TimeoutExpired:
                        continue
                raise UpdateError("The installation took too long and was stopped.", "timeout") from None

    def _log_tail(self, limit: int = 600) -> str:
        try:
            with open(self.log_file, "rb") as fh:
                fh.seek(0, os.SEEK_END)
                fh.seek(max(0, fh.tell() - limit))
                return fh.read().decode("utf-8", "replace").strip()
        except OSError:
            return ""

    def install(self, version: str, progress: Callable[[int, int], None] | None = None,
                stop: threading.Event | None = None, on_phase: Callable[[str], None] | None = None) -> str:
        """Download, verify, unpack, run vorbis_install, clean up. Only for a package installation and
        only a higher release. Returns: sentence for the UI; UpdateError otherwise."""
        kind, why = self.kind()
        if kind != "package":
            raise UpdateError(why or MSG_DEV, "dev")
        if not newer(version, self.own):
            raise UpdateError("This version isn't newer than the one running.", "not-newer")
        try:
            archive = self.download(version, progress, stop)
            if stop is not None and stop.is_set():
                raise UpdateError(MSG_STOPPED, "stopped")
            if on_phase:
                on_phase("installing")
            _unpack, top = self.extract(archive, version)
            rc = self.run_installer(top)
            if rc != 0:
                _log.warning("Self-update: installer ended with %s: %s", rc, self._log_tail())
                if rc == 3:
                    raise UpdateError("The installer didn't change anything: this setup doesn't come from the package.",
                                      "foreign")
                raise UpdateError("The installation failed (exit code %d). Details are in %s."
                                  % (rc, self.log_file), "installer")
            placed = current_version(self.data_dir)
            if placed != version:
                _log.warning("Self-update: current points to %r instead of %s", placed, version)
                raise UpdateError("The installer reported success, but the new version isn't active. Details are "
                                  "in %s." % self.log_file, "not-placed")
            with self.lock:
                st = self._load()
                st["installed"] = version
                st["installed_from"] = self.own         # E133: "What's new" after the restart, starting from this release
                self._save(st)
            _log.info("Self-update: %s placed, applies after the restart", version)
            return "Vorbis OS %s is installed. It takes effect after the Vorbis OS restarts." % version
        finally:
            self.cleanup(version)

    # ------------------------------------------------------------ In the background (settings)
    def start_update(self) -> str:
        """Downloads and installs the found release in the background. Sentence for the page; UpdateError otherwise."""
        kind, why = self.kind()
        if kind != "package":
            raise UpdateError(why or MSG_DEV, "dev")
        version = self.available()
        if not version:
            raise UpdateError("The Vorbis OS is already up to date.", "current")
        if self.pending():
            raise UpdateError("A new version is already installed. Restart the Vorbis OS.", "pending")
        if self.background is None:
            raise UpdateError("That's not available right now.", "unavailable")
        with self.lock:
            if self.busy():
                raise UpdateError(MSG_BUSY, "busy")
            self.stop = threading.Event()
            self.job = {"phase": "downloading", "percent": 0, "error": "", "version": version}
        self.background(self._update_job, version, self.stop)
        self.changed()
        return "Downloading Vorbis OS %s." % version

    def cancel(self) -> str:
        if self.job["phase"] != "downloading":
            raise UpdateError("Nothing is downloading right now." if not self.busy() else
                              "The installation is already running and can no longer be cancelled.", "not-loading")
        self.stop.set()
        return "Cancelling …"

    def _progress(self, done: int, total: int) -> None:
        pct = int(done * 100 / total) if total > 0 else 0
        self.job = {**self.job, "percent": max(0, min(100, pct))}
        now = self.clock()
        if now - self._shown_at >= 1.0:
            self._shown_at = now
            self.changed()

    def _phase(self, phase: str) -> None:
        self.job = {**self.job, "phase": phase, "percent": 100}
        self.changed()

    def _update_job(self, version: str, stop: threading.Event) -> None:
        try:
            text = self.install(version, self._progress, stop, on_phase=self._phase)
            self.job = {"phase": "idle", "percent": 100, "error": "", "version": version}
            if self.notify is not None:
                self.notify("Vorbis OS %s installed" % version,
                            "Takes effect after a restart: Settings › Updates › Vorbis OS.")
            _log.info("%s", text)
        except Exception as e:  # noqa: BLE001
            err = e if isinstance(e, UpdateError) else UpdateError("The update didn't work.", "error")
            if not isinstance(e, UpdateError):
                _log.exception("Self-update")
            _log.warning("Self-update %s: %s (%s)", version, err.message, err.code)
            stopped = err.code == "stopped"
            self.job = {"phase": "idle" if stopped else "failed", "percent": 0,
                        "error": "" if stopped else err.message, "version": version}
            if not stopped and self.notify is not None:
                self.notify("Vorbis OS: the update didn't work", err.message)
        finally:
            self.changed()

    # ------------------------------------------------------------ What's new (E133)
    def notes(self, lang: str = "de", which: str = "all", since: str = "") -> dict:
        """Content for "What's new" (changelog.payload): CHANGELOG.md of the running release and the remembered texts of the
        GitHub releases. Read-only; may be called from any worker thread."""
        st = self._load()
        kind, _why = self.kind()
        return changelog.payload(own=self.own, kind=kind, lang=lang, changelog_text=changelog.read_text(self.release_dir),
                                 notes=st.get("notes") if isinstance(st.get("notes"), dict) else {},
                                 available=self.available(st), pending=self.pending(st), which=which, since=since)

    def first_start(self) -> str:
        """Once after the ready signal (worker thread): if this is the first start of a higher release than the
        last one started, it remembers whatsnew {version, since} for the home and returns the release (the
        wiring reports it), otherwise "". Without a remembered start (state from before E133) only an update through this
        path (installed) counts; a lower release (fallback to previous) reports nothing."""
        own = parse_version(self.own)
        if own is None:
            return ""
        with self.lock:
            st = self._load()
            last = str(st.get("started") or "")
            since = None
            if last:
                before = parse_version(last)
                if before is not None and own > before:
                    since = last
            elif parse_version(st.get("installed")) == own:
                since = str(st.get("installed_from") or "")
            changed = last != self.own
            st["started"] = self.own
            if since is not None:
                st["whatsnew"] = {"version": self.own, "since": since}
                changed = True
            if changed:
                self._save(st)
        if since is not None:
            _log.info("Self-update: first start of %s (before: %s)", self.own, since or "unknown")
            return self.own
        return ""

    def whats_new(self) -> dict | None:
        """{version, since} while the home should still show "Vorbis OS X is installed"; otherwise None."""
        item = self._load().get("whatsnew")
        if isinstance(item, dict) and item.get("version") == self.own:
            return {"version": self.own, "since": str(item.get("since") or "")}
        return None

    def seen_notes(self, version: str) -> bool:
        """The page has shown the notice (whichever button): not again."""
        with self.lock:
            st = self._load()
            item = st.get("whatsnew")
            if not isinstance(item, dict) or (version and item.get("version") != version):
                return False
            st.pop("whatsnew", None)
            self._save(st)
        return True

    # ------------------------------------------------------------ Cleaning up
    def cleanup(self, version: str, min_age: float = 0.0) -> list[str]:
        """Cleans up <cache>/selfupdate/<version>/: only our own files (package, partial file, checksum) and
        intermediate folders unpack-<random> with a matching marker (via trash.remove_own_dir, never through links or
        mounts). Unknown things stay, and then so does the folder. min_age: intermediate folders only from this
        age on (leftovers of a run whose installer may still be working). Returns: removed names."""
        if not is_plain(version):
            return []
        folder = os.path.join(self.cache_dir, "selfupdate", version)
        if os.path.islink(folder) or not os.path.isdir(folder):
            return []
        name = asset_name(version)
        own_files = {name, name + ".part", name + ".sha256"}
        gone = []
        for entry in sorted(os.listdir(folder)):
            path = os.path.join(folder, entry)
            try:
                st = os.lstat(path)
            except OSError:
                continue
            if entry in own_files and stat.S_ISREG(st.st_mode):
                self._unlink_own(path)
            elif UNPACK_RE.match(entry) and stat.S_ISDIR(st.st_mode):
                mark = os.path.join(path, MARKER)
                if read_small(mark, 64) != UNPACK_RE.match(entry).group(1):
                    _log.info("Self-update: %s has no matching marker, left in place", path)
                    continue
                try:
                    age = self.wall() - os.lstat(mark).st_mtime
                except OSError:
                    continue
                if age < min_age:
                    continue
                try:
                    from .installer import trash
                    trash.remove_own_dir(path)
                except Exception as e:  # noqa: BLE001  (Refuse, OSError: then it stays in place)
                    _log.warning("Self-update: %s left in place: %s", path, getattr(e, "message", None) or e)
                    continue
            else:
                _log.info("Self-update: unknown item in %s left in place: %s", folder, entry)
                continue
            if not os.path.lexists(path):
                gone.append(entry)
        try:
            os.rmdir(folder)                    # only possible when empty
        except OSError:
            pass
        return gone

    def cleanup_leftovers(self) -> list[str]:
        """After startup (worker thread): clean up leftovers of aborted runs (crash, power-off), never
        during a job of our own."""
        if self.busy():
            return []
        base = os.path.join(self.cache_dir, "selfupdate")
        try:
            names = sorted(os.listdir(base)) if not os.path.islink(base) else []
        except OSError:
            return []
        gone = []
        for version in names:
            if is_plain(version):
                gone += ["%s/%s" % (version, n) for n in self.cleanup(version, min_age=LEFTOVER_AGE_S)]
        if gone:
            _log.info("Self-update: leftovers removed: %s", ", ".join(gone))
        return gone
