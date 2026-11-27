"""Updates in one place (request 2026-10-21: "I also want the system update to be reported,
or the updates of installed apps such as YouTube, Proton etc. to be shown when
available").

Searching happens shortly after startup and then every CHECK_AGAIN_S (UpdateWatch, worker thread):
  System software   the daily updater (settings/backends/osupdate.py, E32); here only its state
  Apps              Flatpak (YouTube = VacuumTube, Kodi, emulators …), settings/backends/flatpak.py; E104: the
                    system installation and the user's (flatpak remote-ls --updates --system/--user)
  Proton            Proton-CachyOS: newest build on GitHub against the folders in compatibilitytools.d, in
                    the flavor of this processor (E104: proton_repair.this_arch, otherwise x86_64_v3)
  Games             Epic games installed via the Store (legendary list-installed --check-updates)
Steam games (through Aurelia, "steam"): `aurelia update` lists the installed ones with an update; each is reported once by a notification
("Game update available") and the Gate (store/steam_updates.py) learns it, so that opening the game offers the update at once.
For GOG games there is no search yet.

What is new is reported by one notification, once per version (remembered in updates-seen.json). The
state is in sys.state.updates and also switches the dot on the gear (update_available).
If a source fails (no network, GitHub limit), its last known state keeps applying, and
its notifications stay remembered (E99: otherwise they came twice after the next search).

The timers run on the monotonic clock, which stands still in suspend. After waking up,
resumed() therefore asks the wall clock whether the search is due, and then searches RESUME_DELAY_S later
(by then the network is back). Otherwise, on a console that mostly sleeps, the search came only every
few days (E99). The cadence then follows this search. If a search reaches no source
on the network, it stays due.

Proton is placed next to the previous build (install_proton). Since E101/E102 there is only
one way for it, proton_repair.install: download (with resume), checksum (sha512 from GitHub),
safe extraction into a marked, locked intermediate folder, put in place by rename without
replacing, manifest. With "Default Proton: Automatic" the launch then picks the newest one itself;
games with a fixed build keep theirs. cleanup_proton only removes leftovers of the
earlier own build (vorbis-* partial file and extraction folder).
"""
from __future__ import annotations

import json
import os
import re
import threading
import time
from typing import Any, Callable

from . import jsontext, log, paths, system

_log = log.get("updates")

CHECK_FIRST_S = 180.0
CHECK_AGAIN_S = 12 * 3600.0
RESUME_DELAY_S = 60.0           # after waking up: wait this long for the network
DUE_SLACK_S = 600.0             # a search is already due this long before CHECK_AGAIN_S (timer tolerance)
PROTON_API = "https://api.github.com/repos/CachyOS/proton-cachyos/releases/latest"
PROTON_FLAVOR = "x86_64_v3"             # fixed until E104; now only the fallback of proton_flavor()
_PROTON = re.compile(r"^proton-cachyos-")
_ASSET = re.compile(r"^(proton-cachyos-[A-Za-z0-9._-]+)\.tar\.xz$")
# Intermediate states of the earlier own build of install_proton (before E101: partial file, extraction folder);
# cleanup_proton removes exactly these, the folder only with the marker inside (SAFETY 13)
_LEFT_PART = re.compile(r"^vorbis-proton-cachyos-[A-Za-z0-9._-]+\.tar\.xz\.part$")
_LEFT_DIR = re.compile(r"^vorbis-entpacken-proton-cachyos-[A-Za-z0-9._-]+$")
STAGING_MARK = ".couch-proton-staging"
# Keys in updates-seen.json -> source (keys_of)
_KEY_SOURCE = {"app": "apps", "proton": "proton", "game": "games", "steamgame": "steam"}


# ---------------------------------------------------------------- Proton
def proton_installed(compat_dir: str) -> list[str]:
    try:
        return sorted(n for n in os.listdir(compat_dir) if _PROTON.match(n)
                      and os.path.isfile(os.path.join(compat_dir, n, "proton")))
    except OSError:
        return []


def proton_flavor() -> str:
    """Flavor for Proton-CachyOS on this machine (E104): the detection from proton_repair (x86_64_v3 if
    the CPU supports all v3 instructions, otherwise x86_64; arm64 on ARM), read once per process."""
    try:
        from . import proton_repair
        return proton_repair.this_arch() or PROTON_FLAVOR
    except Exception:  # noqa: BLE001
        return PROTON_FLAVOR


def proton_release(fetch_json: Callable[[str], Any], flavor: str | None = None) -> dict | None:
    """Newest build on GitHub: {tag, name, url, sha_url, size} for the flavor (default proton_flavor())."""
    flavor = flavor or proton_flavor()
    data = fetch_json(PROTON_API)
    if not isinstance(data, dict):
        return None
    assets = {str(a.get("name") or ""): a for a in data.get("assets") or [] if isinstance(a, dict)}
    for name, asset in assets.items():
        m = _ASSET.match(name)
        if m and m.group(1).endswith("-" + flavor):
            sha = assets.get(m.group(1) + ".sha512sum") or {}
            return {"tag": str(data.get("tag_name") or ""), "name": m.group(1),
                    "url": str(asset.get("browser_download_url") or ""),
                    "sha_url": str(sha.get("browser_download_url") or ""), "size": int(asset.get("size") or 0)}
    return None


def proton_update(compat_dir: str, fetch_json: Callable[[str], Any]) -> dict | None:
    """The newest build if it is not installed yet (otherwise None)."""
    rel = proton_release(fetch_json)
    if rel is None or not rel["url"]:
        return None
    installed = proton_installed(compat_dir)
    if rel["name"] in installed:
        return None
    rel["installed"] = installed[-1] if installed else ""
    return rel


def _safe_remove(path: str) -> None:
    """Clean up own intermediate states: file via unlink, folder via the one deletion place (E17)."""
    try:
        if os.path.isdir(path) and not os.path.islink(path):
            from .installer import trash
            trash.remove_own_dir(path)
        elif os.path.lexists(path):
            os.unlink(path)
    except Exception as e:  # noqa: BLE001
        _log.warning("Proton: intermediate state %s stays in place: %s", path, e)


def install_proton(rel: dict, compat_dir: str, on_progress: Callable[[int], None] = lambda p: None, *,
                   get: Callable | None = None, stop: Any = None, cache_dir: str | None = None,
                   manifest_dir: str | None = None) -> str:
    """Downloads rel (Proton-CachyOS, from proton_release) to compat_dir/<name>, via the one safe
    way proton_repair.install (E101/E102). proton_repair derives the source from the name
    (GitHub release), never from an address in rel. get/stop/cache_dir/manifest_dir: for tests and
    the queue (wiring_proton). Returns the folder; raises ValueError with a German sentence."""
    from . import proton_repair
    name = str(rel.get("name") or "")
    if not _PROTON.match(name) or "/" in name or name.startswith("."):
        raise ValueError("Unexpected name: %s" % name)
    target = os.path.join(compat_dir, name)
    if os.path.lexists(target):
        return target
    source = proton_repair.source_for(name)
    if source is None:
        raise ValueError("No source is known for %s." % name)
    source["size"] = int(rel.get("size") or 0)          # progress, in case GitHub names no length
    root = paths.test_root()
    if not paths.test_mode() or (root and paths.is_under(compat_dir, [root])):
        os.makedirs(compat_dir, exist_ok=True)          # in test mode never create outside the cage
    result = proton_repair.install(
        name, compat_dir, cache_dir or proton_repair.cache_root(),
        progress=lambda p: on_progress(int(p.get("percent") or 0)), stop=stop,
        manifest_dir=manifest_dir, source=source, **({"get": get} if get is not None else {}))
    if result.get("ok") or result.get("code") == "exists":
        return target
    raise ValueError(str(result.get("message") or "Proton-CachyOS couldn't be installed."))


def cleanup_proton(compat_dir: str) -> list[str]:
    """Worker thread after startup: remove intermediate states of an aborted download. If
    the Home ends in the middle of the download (power off, handover, SIGKILL), the finally of
    install_proton does not run; partial file and extraction folder would otherwise stay forever (E99).
    Call only while no download is running. Returns the removed names."""
    try:
        names = sorted(os.listdir(compat_dir))
    except OSError:
        return []
    gone = []
    for name in names:
        path = os.path.join(compat_dir, name)
        if _LEFT_PART.match(name) and os.path.isfile(path) and not os.path.islink(path):
            _safe_remove(path)
        elif _LEFT_DIR.match(name) and os.path.isdir(path) and not os.path.islink(path):
            if not os.path.isfile(os.path.join(path, STAGING_MARK)):
                _log.info("Proton: %s without marker, stays in place", path)
                continue
            _safe_remove(path)
        else:
            continue
        if not os.path.lexists(path):
            gone.append(name)
    if gone:
        _log.info("Proton: leftovers of an aborted download removed: %s", ", ".join(gone))
    return gone


# ---------------------------------------------------------------- remembered notifications
def seen_file() -> str:
    return os.path.join(paths.state_dir(), "updates-seen.json")


def load_seen() -> set[str]:
    try:
        with open(seen_file(), encoding="utf-8") as f:
            data = json.load(f)
        return {str(x) for x in data} if isinstance(data, list) else set()
    except (OSError, ValueError):
        return set()


def save_seen(keys: set[str]) -> None:
    try:
        system.write_atomic(seen_file(), jsontext.dumps(sorted(keys)))
    except OSError as e:
        _log.warning("updates-seen.json not writable: %s", e)


def keys_of(found: dict) -> dict[str, str]:
    """Key per found update (for "already reported") -> name for the notification."""
    out = {}
    # The system software is reported by its own daily updater (wiring_settings.update_check)
    for a in found.get("apps") or []:
        if not a.get("runtime"):
            out["app:%s@%s" % (a["id"], a.get("version") or a.get("branch") or "")] = a["name"]
    if found.get("proton"):
        out["proton:%s" % found["proton"]["name"]] = "Proton-CachyOS"
    for g in found.get("games") or []:
        out["game:%s@%s" % (g["app"], g["latest"])] = g["title"]
    # Steam games (through Aurelia): once per update, while it is pending (the key goes away when the game is updated, so the next one is
    # reported again)
    for g in found.get("steam") or []:
        out["steamgame:%s" % g["app"]] = g["title"] or "App %s" % g["app"]
    return out


def summary(names: list[str]) -> str:
    if len(names) <= 3:
        return ", ".join(names)
    return "%s and %d more" % (", ".join(names[:2]), len(names) - 2)


# ---------------------------------------------------------------- Suche
class UpdateWatch:
    """sources: {"os": fn() -> (available, version), "apps": fn() -> [...], "proton": fn() -> dict|None,
    "games": fn() -> [...]}; each source may fail, the others still count.
    publish(found) into the main loop; notify(title, body)."""

    def __init__(self, sources: dict, publish: Callable[[dict], None], notify: Callable[[str, str], None],
                 later: Callable[[float, Callable[[], None]], Any], background: Callable[..., Any],
                 proton_installer: Callable[[dict, Callable[[int], None]], str] | None = None,
                 changed: Callable[[], None] = lambda: None, clock: Callable[[], float] = time.monotonic,
                 wall: Callable[[], float] = time.time):
        self.sources, self.publish, self.notify = sources, publish, notify
        self.later, self.background = later, background
        self.proton_installer, self.changed, self.clock = proton_installer, changed, clock
        self.wall = wall
        self.found: dict = {}
        self.lock = threading.Lock()
        self.checking = False
        self.proton_job = {"phase": "idle", "percent": 0, "error": ""}
        self._shown_at = 0.0
        self._resume_pending = False

    def busy_text(self) -> str | None:
        """For busy_checks and idle: an ongoing download would break off at power off (E99)."""
        return "Downloading Proton-CachyOS." if self.proton_job.get("phase") == "loading" else None

    def proton_installed(self, name: str) -> None:
        """A Proton version arrived by another route (Settings › Proton versions, E102). If it is
        the reported new build, Proton-CachyOS counts as up to date (row and dot on the gear)."""
        rel = (self.found or {}).get("proton")
        if not rel or rel.get("name") != name:
            return
        self.found = {**self.found, "proton": None}
        self.publish(self.found)
        self.changed()

    # ------------------------------------------------------------ install Proton
    def start_proton(self) -> str:
        """Downloads the found Proton build in the background. Returns the sentence for the page."""
        rel = (self.found or {}).get("proton")
        if not rel:
            raise ValueError("Proton-CachyOS is already up to date.")
        if self.proton_installer is None:
            raise ValueError("That's not available right now.")
        with self.lock:
            if self.proton_job["phase"] == "loading":
                raise ValueError("Proton-CachyOS is already downloading.")
            self.proton_job = {"phase": "loading", "percent": 0, "error": ""}
        self.background(self._proton_run, rel)
        return "Downloading Proton-CachyOS (%d MB)." % max(1, rel.get("size", 0) // 1048576)

    def _proton_progress(self, percent: int) -> None:
        self.proton_job = {**self.proton_job, "percent": int(percent)}
        now = self.clock()
        if now - self._shown_at >= 1.0 or percent >= 100:
            self._shown_at = now
            self.changed()

    def _proton_run(self, rel: dict) -> None:
        try:
            path = self.proton_installer(rel, self._proton_progress)
            _log.info("Proton-CachyOS installed: %s", path)
            self.proton_job = {"phase": "idle", "percent": 100, "error": ""}
            self.found = {**self.found, "proton": None}
            self.publish(self.found)
            self.notify("Proton-CachyOS updated", "%s · Games with “Default Proton: Automatic” will use it "
                                                       "from their next launch." % rel["name"].replace("proton-cachyos-", ""))
        except Exception as e:  # noqa: BLE001
            _log.warning("Proton-CachyOS: %s", e)
            self.proton_job = {"phase": "failed", "percent": 0, "error": str(e)}
            self.notify("Proton-CachyOS: that didn't work", str(e))
        finally:
            self.changed()

    def start(self) -> None:
        self.later(CHECK_FIRST_S, self._due)

    def due(self) -> bool:
        """Is a search due, by the wall clock? The timers alone do not count suspend.
        If the clock went far back (before the last search), it counts as due, otherwise none would come for a long
        time; small clock corrections do not count."""
        at = (self.found or {}).get("at")
        if not isinstance(at, (int, float)):
            return True
        passed = self.wall() - at
        return passed < -DUE_SLACK_S or passed >= CHECK_AGAIN_S - DUE_SLACK_S

    def _due(self) -> None:
        if self.due():
            self.background(self.check)
            wait = CHECK_AGAIN_S
        else:
            # A search happened in between (on waking up): the cadence follows this search,
            # otherwise up to 24 h would pass between two searches (E99)
            at = (self.found or {}).get("at")
            passed = self.wall() - at if isinstance(at, (int, float)) else CHECK_AGAIN_S
            wait = max(RESUME_DELAY_S, CHECK_AGAIN_S - passed)
        self.later(wait, self._due)

    def resumed(self) -> None:
        """Main loop, after waking up (ResumeWatch): if the search is due by the wall clock,
        it comes RESUME_DELAY_S later (E99)."""
        if self._resume_pending or not self.found or not self.due():
            return                      # never searched: the first timer takes care of that
        self._resume_pending = True
        self.later(RESUME_DELAY_S, self._resume_due)

    def _resume_due(self) -> None:
        self._resume_pending = False
        if self.due():
            self.background(self.check)

    def check(self) -> dict:
        """Worker thread: ask all sources, publish the state, report anything new."""
        with self.lock:
            if self.checking:
                return self.found
            self.checking = True
        try:
            before = self.found or {}
            found: dict = {"at": self.wall()}
            failed: set[str] = set()
            # "os" only reads the state of the own updater, which also works without a network
            for key, fn in self.sources.items():
                try:
                    value = fn()
                except Exception as e:  # noqa: BLE001
                    _log.warning("Update search %s: %s", key, e)
                    failed.add(key)
                if key in failed:
                    # Failed means "unknown", not "nothing there": the last state keeps applying
                    if key == "os":
                        found["os"], found["os_version"] = before.get("os", False), before.get("os_version", "")
                    else:
                        found[key] = before.get(key, [] if key in ("apps", "games", "steam") else None)
                elif key == "os":
                    found["os"], found["os_version"] = (value or (False, ""))
                else:
                    found[key] = value or ([] if key in ("apps", "games", "steam") else None)
            searched = set(self.sources) - {"os"}
            if searched and searched <= failed:
                # Nothing reached (network not there yet shortly after waking up): the search stays
                # due, instead of being up again only in 12 h (E99)
                found.pop("at")
                if isinstance(before.get("at"), (int, float)):
                    found["at"] = before["at"]
            self.found = found
            self.publish(found)
            self._announce(found, failed)
            return found
        finally:
            with self.lock:
                self.checking = False

    def _announce(self, found: dict, failed: set[str] = frozenset()) -> None:
        keys = keys_of(found)
        seen = load_seen()
        # remember only what is valid: what no longer exists may be reported again later. What a
        # failed source had reported stays remembered (also right after a restart of the
        # Home, when its last state is still missing)
        keep = {key for key in seen if _KEY_SOURCE.get(key.split(":", 1)[0]) in failed}
        save_seen(set(keys) | keep)
        # Steam games are reported on their own: they are not on the Updates page, the game itself offers the update when it is opened
        steam_new = [name for key, name in keys.items() if key not in seen and key.startswith("steamgame:")]
        new = [name for key, name in keys.items() if key not in seen and not key.startswith("steamgame:")]
        if new:
            _log.info("Updates available: %s", ", ".join(new))
            self.notify("Updates available", summary(new) + " · Settings › Updates")
        if steam_new:
            _log.info("Game updates available: %s", ", ".join(steam_new))
            self.notify("Game update available" if len(steam_new) == 1 else "Game updates available",
                        summary(steam_new) + " · You can update when you open it")
