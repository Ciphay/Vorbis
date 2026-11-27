"""Boot and suspend videos from steamdeckrepo.com (E130): wiring, attached via wiring.PARTS.

RPC (network and disk in the worker thread, never in the main loop):
    video.list {kind: "boot"|"suspend", sort: "popular"|"new", page}
                        -> {ok, kind, sort, page, more, posts: [{id, title, author, duration, downloads, likes, thumb,
                           preview, created, page}], chosen, stale?}; without network {ok: false, reason, message}
    video.choose {kind, id} -> downloads this video (address from our own list, bootvideos.Repo.download) and sets
                           the setting to "Video": {ok, title, message} or {ok: false, message}. While downloading,
                           event video.progress {kind, id, done, total} to Home (at most every PROGRESS_S).
    video.remove {kind}  -> removes the video of this kind (only our own two files), setting back to
                           "Own" or "Off": {ok, message}
    video.played {}      -> the page reports: suspend video finished (or skipped, or did not work)
sys.state.videos     {style: "own"|"video"|"off", boot: {url, id, title, author, duration} | null, suspend: … | null,
                      suspendOn: bool}. url is couch://art/… on <data>/videos/<kind>.webm (the folder is registered as a root;
                      ui/host.py has to serve .webm for that, see ARCHITECTURE E130).
Event video.suspend {url, maxMs} to the page that chose sleep (power.do from the power menu):
                      it plays the video and reports video.played; the core waits at most maxMs + SUSPEND_GRACE_MS.

Settings (Home screen, settings/home.py): ui.intro (on/off as before), ui.intro_style ("own" | "video"),
ui.suspend_video ("off" | "video"). Test mode: no real network (bootvideos.FAKE_ENV for a dummy).
"""
from __future__ import annotations

import os
import threading
import time
import urllib.parse
from concurrent.futures import Future
from typing import Any

from . import bootvideos, log, paths

_log = log.get("wiring.videos")

DEFAULTS = {"ui.intro_style": "own", "ui.suspend_video": "off"}
STYLES = ("own", "video")
SUSPEND = ("off", "video")
PROGRESS_S = 0.25
SUSPEND_MAX_MS = int(bootvideos.MAX_SECONDS["suspend"] * 1000)
SUSPEND_GRACE_MS = 1500             # loading and first frame; after that it continues without feedback from the page
MSG_BUSY = "A video is already downloading."
MSG_SAVED = {"boot": "“%s” is now your start animation.", "suspend": "“%s” now plays before sleep mode."}
MSG_REMOVED = {"boot": "The boot video was removed. The built-in start animation is back.",
               "suspend": "The sleep video was removed."}
MSG_NONE = "No video is saved."


def folder() -> str:
    """Storage of the chosen videos in Vorbis OS's data folder."""
    return os.path.join(paths.data_dir(), "videos")


def make_repo(wiring: Any) -> bootvideos.Repo | None:
    """The single fetcher; None in test mode without a dummy (then there is no network)."""
    given = getattr(wiring, "bootvideo_repo", None)
    if given is not None:
        return given
    cache = os.path.join(paths.cache_dir(), "bootvideos")
    fake = bootvideos.fake_base()
    if fake is not None:
        return bootvideos.Repo(folder(), cache, base=fake)
    if paths.test_mode():
        return None
    return bootvideos.Repo(folder(), cache)


def art_url(path: str, mtime: int) -> str:
    """couch://art/<path> with the file's state (a replaced file does not come from the cache)."""
    return "couch://art" + urllib.parse.quote(os.path.abspath(path)) + "?v=%d" % int(mtime)


class VideoPart:
    def __init__(self, wiring: Any, repo: bootvideos.Repo | None):
        self.wiring = wiring
        self.app = wiring.app
        self.repo = repo
        # Reading and removing the storage also work without network (test mode): own repo for the disk only, same folder
        self.store = bootvideos.Repo(folder(), os.path.join(paths.cache_dir(), "bootvideos"), base=None)
        self._lock = threading.Lock()
        self._busy = ""                 # kind that is currently loading
        self._suspend: Future | None = None
        self._suspend_timer: Any = None

    # ------------------------------------------------------------ Zustand
    def _cfg(self, key: str) -> Any:
        return self.wiring.config.get(key, DEFAULTS.get(key))

    def style(self) -> str:
        if self.wiring.config.get("ui.intro", True) is False:
            return "off"
        value = self._cfg("ui.intro_style")
        return value if value in STYLES else "own"

    def suspend_on(self) -> bool:
        return self._cfg("ui.suspend_video") == "video"

    def _view(self, kind: str) -> dict | None:
        meta = self.store.meta(kind)
        if meta is None:
            return None
        return {"url": art_url(self.store.path(kind), meta["mtime"]), "id": meta["id"], "title": meta["title"],
                "author": meta["author"], "duration": meta["duration"]}

    def state(self) -> dict:
        return {"style": self.style(), "boot": self._view("boot"), "suspend": self._view("suspend"),
                "suspendOn": self.suspend_on()}

    def push(self) -> None:
        self.app.state.update(videos=self.state())

    # ------------------------------------------------------------ RPC (worker thread)
    def video_list(self, params: dict) -> dict:
        kind = str(params.get("kind") or "")
        if kind not in bootvideos.KINDS:
            return {"ok": False, "reason": "bad-request", "message": "This choice doesn't exist."}
        if self.repo is None:
            return {"ok": False, "reason": "test-mode", "message": bootvideos.MSG_TEST}
        page = params.get("page", 1)
        try:
            out = self.repo.list(kind, str(params.get("sort") or "popular"), page if isinstance(page, int) else 0)
        except bootvideos.VideoError as e:
            return {"ok": False, "reason": e.code, "message": e.message}
        meta = self.store.meta(kind)
        out["chosen"] = meta["id"] if meta else ""
        return out

    def video_choose(self, params: dict) -> dict:
        kind, post_id = str(params.get("kind") or ""), str(params.get("id") or "")
        if kind not in bootvideos.KINDS:
            return {"ok": False, "message": "This choice doesn't exist."}
        if self.repo is None:
            return {"ok": False, "message": bootvideos.MSG_TEST}
        with self._lock:
            if self._busy:
                return {"ok": False, "message": MSG_BUSY}
            self._busy = kind
        last = [0.0]

        def progress(done: int, total: int) -> None:
            now = time.monotonic()
            if now - last[0] >= PROGRESS_S or (total and done >= total):
                last[0] = now
                self.app.rpc.emit("video.progress", {"kind": kind, "id": post_id, "done": done, "total": total}, "home")
        try:
            meta = self.repo.download(kind, post_id, progress)
        except bootvideos.VideoError as e:
            return {"ok": False, "message": e.message}
        finally:
            with self._lock:
                self._busy = ""
        if kind == "boot":
            self.wiring.config.set("ui.intro", True)
            self.wiring.config.set("ui.intro_style", "video")
        else:
            self.wiring.config.set("ui.suspend_video", "video")
        self.wiring.main.post(self.push)
        title = meta.get("title") or post_id
        return {"ok": True, "title": title, "message": MSG_SAVED[kind] % title}

    def video_remove(self, params: dict) -> dict:
        kind = str(params.get("kind") or "")
        if kind not in bootvideos.KINDS:
            return {"ok": False, "message": "This choice doesn't exist."}
        gone = self.store.remove(kind)
        if kind == "boot" and self.style() == "video":
            self.wiring.config.set("ui.intro_style", "own")
        elif kind == "suspend" and self.suspend_on():
            self.wiring.config.set("ui.suspend_video", "off")
        self.wiring.main.post(self.push)
        return {"ok": True, "message": MSG_REMOVED[kind] if gone else MSG_NONE}

    # ------------------------------------------------------------ Suspend video (main loop)
    def suspend_video(self, role: str) -> Future | None:
        """For power.Power.suspend_video: plays the suspend video in page role and returns a Future that is fulfilled after
        the video (message video.played) or at the latest after SUSPEND_MAX_MS + SUSPEND_GRACE_MS; None if
        there is none (off, file missing, unknown page)."""
        if role not in ("home", "overlay") or not self.suspend_on():
            return None
        view = self._view("suspend")
        if view is None:
            return None
        self._finish_suspend()
        fut: Future = Future()
        self._suspend = fut
        sched = self.app.shell.sched
        self._suspend_timer = sched.later(SUSPEND_MAX_MS + SUSPEND_GRACE_MS, self._finish_suspend)
        self.app.rpc.emit("video.suspend", {"url": view["url"], "maxMs": SUSPEND_MAX_MS, "title": view["title"]}, role)
        _log.info("Ruhemodus-Video in %s: %s", role, view["id"])
        return fut

    def _finish_suspend(self) -> None:
        fut, self._suspend = self._suspend, None
        if self._suspend_timer is not None:
            try:
                self.app.shell.sched.cancel(self._suspend_timer)
            except Exception:  # noqa: BLE001
                pass
            self._suspend_timer = None
        if fut is not None and not fut.done():
            fut.set_result(True)

    def video_played(self, params: dict) -> dict:
        self._finish_suspend()
        return {"ok": True}


def extend(wiring: Any) -> None:
    app = wiring.app
    add = getattr(app.config, "add_defaults", None)
    if add is not None:
        add(dict(DEFAULTS))
    repo = make_repo(wiring)
    if repo is None:
        _log.info("Test mode: videos are not downloaded from the network (%s for a dummy)", bootvideos.FAKE_ENV)
    part = VideoPart(wiring, repo)
    wiring.videos = part
    # The page fetches the videos via couch://art: create the folder and register it as a root (before the windows)
    try:
        part.store.ensure_folder()
        if not paths.add_art_root(folder()):
            _log.warning("Videos folder not registered as an image root: %s", folder())
    except bootvideos.VideoError as e:
        _log.warning("%s (%s)", e.message, folder())

    def bg(fn):
        def call(params: dict) -> Future:
            return wiring._bg(fn, dict(params or {}))
        return call

    app.rpc.register("video.list", bg(part.video_list))
    app.rpc.register("video.choose", bg(part.video_choose))
    app.rpc.register("video.remove", bg(part.video_remove))
    app.rpc.register("video.played", lambda params: part.video_played(dict(params or {})))
    power = getattr(app, "power", None)
    if power is not None and hasattr(power, "suspend_video"):
        power.suspend_video = part.suspend_video
    part.push()
    on_change = getattr(wiring.config, "on_change", None)
    if callable(on_change):
        for key in ("ui.intro", "ui.suspend_video"):         # prefix: ui.intro covers ui.intro_style
            on_change(key, lambda key, value: wiring.main.post(part.push))
    wiring.after_ready.append(lambda: wiring._bg(part.store.cleanup_parts))
