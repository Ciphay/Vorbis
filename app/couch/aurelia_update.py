"""Update of the Aurelia program from the GitHub releases of Aurelia Plus (Settings > Modules).

The release carries ONE file, `aurelia`: the binary with the steamclient shim, its DLLs and the minimal Steam.exe inside it (the program
writes them into ~/.config/Aurelia/plus by itself the next time a game starts), so replacing the binary replaces all of it.

Flow (everything that blocks runs in a thread of its own):
  check()     GET the releases (no login: the repository is public) and takes the newest published one that carries the program: an asset
              named "aurelia" or "aurelia-<version>" with its sha256 digest. Being marked "Latest" on GitHub does not matter, the newest
              release wins. Whether there is an update is decided by the sha256 of the installed binary against that digest: no version
              number is needed.
  install()   only without a game running. Downloads the asset to a file next to the installed one (same disk: the swap is one rename),
              checks size and sha256, runs it once (`play --help` must know --plus), keeps the old binary as `aurelia.previous`, puts
              the new one in place, renews the systemd service (`service install`) and restarts the daemon. If the new binary does not
              answer afterwards, the old one comes back.
The URL of the download is built from REPO, the tag and the asset name (both checked against strict patterns), never taken from the
API answer; https only, redirects only to github.com and *.githubusercontent.com.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import subprocess
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from typing import Any, Callable

from . import log

_log = log.get("aurelia_update")

REPO = "Ciphay/Aurelia-Plus"
API_URL = "https://api.github.com/repos/%s/releases?per_page=20" % REPO
DOWNLOAD_URL = "https://github.com/%s/releases/download/%%s/%%s" % REPO
_ASSET = re.compile(r"^aurelia(-[A-Za-z0-9._]+)?$")          # "aurelia" or "aurelia-1.1"; never the source archives or other files
_TAG = re.compile(r"^[A-Za-z0-9._-]{1,100}$")
CHECK_EVERY_S = 6 * 3600.0
HTTP_TIMEOUT_S = 20.0
MAX_BYTES = 200 * 1024 * 1024
CHUNK = 256 * 1024
CMD_TIMEOUT_S = 30.0

MSG_NO_AURELIA = "Aurelia wasn't found on this computer."
MSG_GAME = "Close the running game first: the update restarts the Aurelia service."
MSG_BUSY = "An update is already running."
MSG_NO_RELEASE = "No release with the Aurelia program was found."
MSG_NOT_WRITABLE = "The Aurelia program can't be replaced here (no permission for its folder)."
MSG_BAD_FILE = "The downloaded file doesn't match its checksum."
MSG_BAD_PROGRAM = "The downloaded program doesn't work here. The current one stays."
MSG_RESTORED = "The new program didn't start. The previous one was put back."


class _GitHubOnly(urllib.request.HTTPRedirectHandler):
    """Redirects (GitHub sends assets to its CDN) only inside GitHub's own hosts, always https."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        host = urllib.parse.urlparse(newurl)
        if host.scheme != "https" or not (host.hostname == "github.com" or (host.hostname or "").endswith(".githubusercontent.com")):
            raise urllib.error.URLError("redirect to %s refused" % newurl)
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def _open(url: str):
    opener = urllib.request.build_opener(_GitHubOnly())
    req = urllib.request.Request(url, headers={"User-Agent": "VorbisOS-aurelia-update", "Accept": "application/vnd.github+json"})
    return opener.open(req, timeout=HTTP_TIMEOUT_S)


def file_sha256(path: str) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for block in iter(lambda: fh.read(CHUNK), b""):
            h.update(block)
    return h.hexdigest()


def pick_asset(release: dict) -> dict | None:
    """{"tag", "asset", "size", "sha256"} of the release's program asset, or None (draft, pre-release, no asset, no usable digest)."""
    if not isinstance(release, dict) or release.get("draft") or release.get("prerelease"):
        return None
    tag = str(release.get("tag_name") or "")
    if not _TAG.match(tag):
        return None
    for a in release.get("assets") or []:
        name = str(a.get("name") or "") if isinstance(a, dict) else ""
        if not _ASSET.match(name):
            continue
        digest = str(a.get("digest") or "")
        sha = digest.split(":", 1)[1].lower() if digest.startswith("sha256:") else ""
        if len(sha) == 64 and all(c in "0123456789abcdef" for c in sha):
            return {"tag": tag, "asset": name, "size": int(a.get("size") or 0), "sha256": sha}
    return None


def newest_asset(releases: Any) -> dict | None:
    """The program asset of the newest published release (by publication date), whatever GitHub marks as "Latest"."""
    found = []
    for release in releases if isinstance(releases, list) else [releases]:
        asset = pick_asset(release)
        if asset is not None:
            found.append((str(release.get("published_at") or release.get("created_at") or ""), asset))
    return max(found, key=lambda f: f[0])[1] if found else None


class AureliaUpdate:
    def __init__(self, exe: Callable[[], str], games_running: Callable[[], bool], state_file: str,
                 open_url: Callable[[str], Any] = _open, run: Callable = subprocess.run,
                 clock: Callable[[], float] = time.time, target: str = ""):
        self._exe, self._games, self._file = exe, games_running, state_file
        self._target = target or os.path.join(os.path.expanduser("~"), ".local", "bin", "aurelia")   # where a first install goes
        self._open, self._run, self._clock = open_url, run, clock
        self._lock = threading.Lock()
        self._listeners: list[Callable[[], None]] = []
        self._state = self._load()
        self.phase = "idle"             # idle | checking | available | current | downloading | installing | installed | failed
        self.percent = 0
        self.error = ""
        self._thread: threading.Thread | None = None

    # ------------------------------------------------------------ state
    def _load(self) -> dict:
        try:
            with open(self._file, encoding="utf-8") as fh:
                data = json.load(fh)
            return data if isinstance(data, dict) else {}
        except (OSError, ValueError):
            return {}

    def _save(self) -> None:
        try:
            os.makedirs(os.path.dirname(self._file), exist_ok=True)
            tmp = self._file + ".new"
            with open(tmp, "w", encoding="utf-8") as fh:
                json.dump(self._state, fh)
            os.replace(tmp, self._file)
        except OSError:
            _log.warning("Aurelia update state not saved", exc_info=True)

    def on_change(self, fn: Callable[[], None]) -> None:
        self._listeners.append(fn)

    def _notify(self) -> None:
        for fn in list(self._listeners):
            try:
                fn()
            except Exception:  # noqa: BLE001
                _log.exception("listener")

    def _set(self, phase: str, error: str = "", percent: int = 0) -> None:
        with self._lock:
            self.phase, self.error, self.percent = phase, error, percent
        self._notify()

    def status(self) -> dict:
        exe = self._exe()
        with self._lock:
            s = dict(self._state)
            return {"phase": self.phase, "percent": self.percent, "error": self.error, "installed": bool(exe),
                    "release": s.get("release") or None, "checked_at": float(s.get("checked_at") or 0),
                    "tag": str(s.get("installed_tag") or ""), "previous": bool(exe and os.path.exists(exe + ".previous"))}

    def busy(self) -> bool:
        return self.phase in ("checking", "downloading", "installing")

    def games_running(self) -> bool:
        try:
            return bool(self._games())
        except Exception:  # noqa: BLE001
            return False

    # ------------------------------------------------------------ check
    def check(self, force: bool = True) -> bool:
        """Start a check in a thread. False when one is already running, or (force=False) the last one is recent."""
        with self._lock:
            if self.busy() or (self._thread is not None and self._thread.is_alive()):
                return False
            if not force and self._clock() - float(self._state.get("checked_at") or 0) < CHECK_EVERY_S:
                return False
            self.phase, self.error = "checking", ""
        self._notify()
        self._thread = threading.Thread(target=self._check, name="aurelia-update-check", daemon=True)
        self._thread.start()
        return True

    def _check(self) -> None:
        exe = self._exe()
        try:
            with self._open(API_URL) as resp:
                releases = json.loads(resp.read(1 << 22).decode("utf-8", "replace"))
            asset = newest_asset(releases)
            if asset is None:
                self._set("failed", MSG_NO_RELEASE)
                return
            here = file_sha256(os.path.realpath(exe)) if exe else ""
        except (OSError, ValueError, urllib.error.URLError):
            _log.info("Aurelia update check failed", exc_info=True)
            self._set("failed", "Couldn't reach GitHub. Check the connection and try again.")
            return
        with self._lock:
            self._state.update(checked_at=self._clock(), release=asset)
            if here == asset["sha256"]:
                self._state["installed_tag"] = asset["tag"]
        self._save()
        self._set("current" if here == asset["sha256"] else "available")

    # ------------------------------------------------------------ install
    def install(self) -> str | None:
        """Start the update in a thread. Returns None, or the sentence why it can't start."""
        exe = self._exe() or self._target               # nothing installed: the first install goes to the default place
        with self._lock:
            release = self._state.get("release")
            if self.busy() or (self._thread is not None and self._thread.is_alive()):
                return MSG_BUSY
            if not release:
                return MSG_NO_RELEASE
        if self.games_running():
            return MSG_GAME
        folder = os.path.dirname(os.path.realpath(exe))
        while folder and not os.path.isdir(folder) and os.path.dirname(folder) != folder:
            folder = os.path.dirname(folder)
        if not os.access(folder, os.W_OK):
            return MSG_NOT_WRITABLE
        self._set("downloading", percent=0)
        self._thread = threading.Thread(target=self._install, args=(exe, dict(release)), name="aurelia-update-install", daemon=True)
        self._thread.start()
        return None

    def _program_ok(self, path: str) -> bool:
        try:
            done = self._run([path, "play", "--help"], stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=CMD_TIMEOUT_S,
                             env={**os.environ, "AURELIA_NO_DAEMON": "1"})
            return done.returncode == 0 and "--plus" in (done.stdout or "") + (done.stderr or "")
        except (OSError, subprocess.SubprocessError):
            return False

    def _daemon_answers(self, path: str) -> bool:
        try:
            done = self._run([path, "--json", "running"], stdin=subprocess.DEVNULL, capture_output=True, text=True,
                             timeout=CMD_TIMEOUT_S)
            return done.returncode == 0
        except (OSError, subprocess.SubprocessError):
            return False

    def _restart_daemon(self) -> None:
        try:
            self._run(["systemctl", "--user", "restart", "aurelia-daemon.socket", "aurelia-daemon.service"], stdin=subprocess.DEVNULL,
                      capture_output=True, timeout=CMD_TIMEOUT_S)
        except (OSError, subprocess.SubprocessError):
            _log.info("The Aurelia daemon couldn't be restarted through systemd", exc_info=True)

    def _install(self, exe: str, release: dict) -> None:
        real = os.path.realpath(exe)
        tmp = "%s.new.%d" % (real, os.getpid())
        previous = real + ".previous"
        try:
            os.makedirs(os.path.dirname(real), exist_ok=True)
            self._download(release, tmp)
            if file_sha256(tmp) != release["sha256"]:
                self._fail(tmp, MSG_BAD_FILE)
                return
            os.chmod(tmp, 0o755)
            if not self._program_ok(tmp):
                self._fail(tmp, MSG_BAD_PROGRAM)
                return
            if self.games_running():                    # a game was opened while it downloaded
                self._fail(tmp, MSG_GAME)
                return
            self._set("installing", percent=100)
            try:
                os.replace(real, previous)
            except OSError:
                previous = ""
            os.replace(tmp, real)
            try:
                self._run([real, "service", "install"], stdin=subprocess.DEVNULL, capture_output=True, timeout=CMD_TIMEOUT_S)
            except (OSError, subprocess.SubprocessError):
                _log.info("service install after the update did not run", exc_info=True)
            self._restart_daemon()
            time.sleep(1.0)
            if not self._daemon_answers(real):
                if previous and os.path.exists(previous):
                    os.replace(previous, real)
                    self._restart_daemon()
                elif not previous:                  # a first install that doesn't answer: leave nothing half there
                    os.remove(real)
                self._set("failed", MSG_RESTORED)
                return
        except (OSError, ValueError, urllib.error.URLError) as e:
            _log.warning("Aurelia update failed", exc_info=True)
            self._fail(tmp, "The update didn't work: %s" % (getattr(e, "reason", None) or e))
            return
        with self._lock:
            self._state["installed_tag"] = release["tag"]
        self._save()
        self._set("installed")

    def _fail(self, tmp: str, message: str) -> None:
        try:
            os.remove(tmp)
        except OSError:
            pass
        self._set("failed", message)

    def _download(self, release: dict, target: str) -> None:
        total = int(release.get("size") or 0)
        if total <= 0 or total > MAX_BYTES:
            raise ValueError("unexpected size %s" % total)
        done, last = 0, 0
        name = str(release.get("asset") or "aurelia")
        if not _ASSET.match(name) or not _TAG.match(str(release.get("tag") or "")):
            raise ValueError("unexpected release asset %r" % name)
        with self._open(DOWNLOAD_URL % (release["tag"], name)) as resp, open(target, "wb") as out:
            for block in iter(lambda: resp.read(CHUNK), b""):
                done += len(block)
                if done > MAX_BYTES:
                    raise ValueError("download too large")
                out.write(block)
                pct = min(99, int(done * 100 / total))
                if pct != last:
                    last = pct
                    with self._lock:
                        self.percent = pct
                    self._notify()
        if done != total:
            raise ValueError("incomplete download (%d of %d bytes)" % (done, total))
