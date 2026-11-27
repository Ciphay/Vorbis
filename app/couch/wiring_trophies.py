"""Steam trophies (E124): wiring, hooked in via wiring.PARTS (after "gameinfo").

RPC (everything in the own worker thread "couch-trophies": disk and network, never the main loop, never the pool):
    trophies.summary {}          -> {ok, totals: {platinum, gold, silver, bronze, unknown, unlocked, total, games},
                                     games: [{id, appid, title, total, unlocked, percent, tiers, platinum, last, entry?}]}
                                    only games with progress, most recently unlocked first
    trophies.game {id}           -> {ok, id, appid, progress: {total, unlocked, percent, tiers, platinum, last},
                                     steam: {title, items: [{key, unlocked, time, hidden, name, desc, rarity, tier, icon}]}}
    trophies.icons {id, keys}    -> {icons: {key: "couch://art/…" | null}} (loads missing icons, at most 24)
    without trophies {ok: false, reason: "no-steam" (no steam:<appid>, silently omit non-Steam games) | "none"}
    Event trophies.changed {id, appid} to the Home page as soon as new trophies are reported; {id: "", appid: 0}
    when the rarities of the overview were re-fetched in the background (summary answers from the cache).
    What Steam writes (names, descriptions) is under "steam": The translation at the bridge does not touch it.

Notification on unlock: If the console starts a Steam game (procs "started", steam:<appid>), its state is
remembered (silent baseline, trophies.Trophies.check with start=True) and the user file is only watched via
stat every WATCH_S seconds; if it changes, the worker thread reads it and reports new bits (tier, name, tone of the notification,
also in game per notify.in_game). Whether Steam writes the file immediately on unlock is unconfirmed: After the
end of the game it is checked once more AFTER_S later. Each trophy is reported only once (<state>/
trophies-seen.json); what counts as new is what was unlocked since the start of this session (time from Steam) or, without a
time, appeared only after the baseline.

Test mode: Steam files only from the sandbox (wiring.sources.steam_root points into the dummy world), network only via
COUCH_STEAMINFO_FAKE (wiring_gameinfo.fake_base) or plugged in (wiring.trophies_get), otherwise none at all.
"""
from __future__ import annotations

import os
import re
import time
from typing import Any

from . import i18n, log, paths, trophies

_log = log.get("wiring.trophies")

WATCH_S = 20.0                  # stat of the user file while a Steam game is running
AFTER_S = (5.0, 30.0, 90.0)     # check this many more times after the end
CACHE_SUB = "trophies"
REFRESH_GAP_S = 600.0           # catch up the rarities of the overview in the background at most this often
WARM_GAP_S = 600.0              # ask Aurelia about the games it was not asked about yet at most this often
_STEAM = re.compile(r"steam:(\d{1,10})")
MSG_NONE = "This game has no trophies."
MSG_NO_STEAM = "Trophies are only available for Steam games."


def appid_of(entry_id: Any) -> int | None:
    m = _STEAM.fullmatch(str(entry_id or ""))
    return int(m.group(1)) if m and int(m.group(1)) > 0 else None


def steam_root(wiring: Any) -> str | None:
    root = getattr(getattr(wiring, "sources", None), "steam_root", None)
    if root:
        return root
    return None if paths.test_mode() else os.path.join(paths.home(), ".local", "share", "Steam")


def make_service(wiring: Any) -> trophies.Trophies:
    """The one service. Network: plugged in (tests), the dummy (test runs) or Steam; in test mode otherwise none."""
    folder = os.path.join(paths.cache_dir(), CACHE_SUB)
    injected = getattr(wiring, "trophies_get", None)
    kw: dict = {}
    if injected is not None:
        kw["get"] = injected
    else:
        from .wiring_gameinfo import fake_base
        fake = fake_base()
        if fake is not None:
            kw.update(api=fake, cdn=fake)
        elif paths.test_mode():
            kw["get"] = None
    for key in ("api", "cdn"):
        given = getattr(wiring, "trophies_" + key, None)
        if given:
            kw[key] = given
    if not paths.test_mode():
        from .store import aurelia_trophies
        ext = aurelia_trophies.AureliaTrophies()
        if ext.available():
            kw["external"] = ext
    return trophies.Trophies(lambda: steam_root(wiring), folder, paths.state_dir(), **kw)


class TrophyPart:
    def __init__(self, wiring: Any, service: trophies.Trophies, lane: Any):
        self.wiring = wiring
        self.app = wiring.app
        self.service = service
        self.lane = lane
        self.sched = getattr(getattr(self.app, "shell", None), "sched", None) or getattr(wiring, "sched", None)
        self.watching: dict[int, dict] = {}     # appid -> {"since", "path", "sig"} (main loop)
        self.timer: Any = None
        self.closed = False
        self._refresh_at = -1e9

    # ------------------------------------------------------------ shared
    def _lang(self) -> str:
        return i18n.language(self.wiring.config)

    def _entry(self, appid: int) -> Any:
        try:
            return self.app.library.get("steam:%d" % appid)
        except Exception:  # noqa: BLE001 (library failed: then without title and image)
            return None

    def _title(self, appid: int) -> str:
        entry = self._entry(appid)
        return str(getattr(entry, "title", "") or "")

    # ------------------------------------------------------------ RPC (worker thread)
    def summary(self, params: dict | None = None) -> dict:
        if not self.service.usable():
            return {"ok": False, "reason": "no-steam", "message": MSG_NO_STEAM}
        # Rarity only from the cache: fetching it for each game in turn took seconds in the RPC
        # (on first opening and when all go stale at once); _refresh fetches it afterwards
        out = self.service.summary(self._title, fetch=False)
        self._warm_later()
        self._refresh_later([g["appid"] for g in out["games"]])
        for game in out["games"]:
            game["id"] = "steam:%d" % game["appid"]
            entry = self._entry(game["appid"])
            if entry is not None and callable(getattr(entry, "view", None)):
                game["entry"] = entry.view(False)
        return {"ok": True, **out}

    def _warm_later(self) -> None:
        """The overview counts only the games Aurelia has already been asked about: the others are asked in the background (one lane, one at a
        time), and the page is told when they are in."""
        ext = getattr(self.service, "_external", None)
        now = time.monotonic()
        if ext is None or now - getattr(self, "_warm_at", -1e9) < WARM_GAP_S:
            return
        self._warm_at = now
        self.lane.submit(self._warm, ext)

    def _warm(self, ext: Any) -> None:
        added = False
        for appid in ext.appids():
            if self.closed:
                return
            if ext.peek(appid) is None:
                ext.fetch(appid)
                added = True
        if added:
            try:
                self.app.rpc.emit("trophies.changed", {"id": "", "appid": 0}, "home")
            except Exception:  # noqa: BLE001
                _log.exception("trophies.changed")

    def _refresh_later(self, appids: list[int]) -> None:
        now = time.monotonic()
        if not appids or now - self._refresh_at < REFRESH_GAP_S:
            return
        self._refresh_at = now
        self.lane.submit(self._refresh, appids)         # runs after this answer (one lane, in order)

    def _refresh(self, appids: list[int]) -> None:
        """Worker thread: fetch stale or missing rarities (fresh ones come from the cache)."""
        changed = False
        for appid in appids:
            if self.closed:
                return
            try:
                before = self.service.rarity(appid, fetch=False)
                changed = self.service.rarity(appid) != before or changed
            except Exception:  # noqa: BLE001
                _log.exception("Rarity of %d", appid)
        if changed and not self.closed:
            try:
                self.app.rpc.emit("trophies.changed", {"id": "", "appid": 0}, "home")
            except Exception:  # noqa: BLE001
                _log.exception("trophies.changed")

    def game(self, params: dict | None = None) -> dict:
        entry_id = str((params or {}).get("id") or "")
        appid = appid_of(entry_id)
        if appid is None:
            return {"ok": False, "reason": "no-steam", "message": MSG_NO_STEAM}
        data = self.service.game(appid, self._lang())
        if data is None:
            return {"ok": False, "reason": "none", "appid": appid, "message": MSG_NONE}
        return {"ok": True, "id": entry_id, "appid": appid, "progress": data["progress"],
                "steam": {"title": self._title(appid) or data["name"], "items": data["items"]}}

    def icons(self, params: dict | None = None) -> dict:
        params = params or {}
        appid = appid_of(params.get("id"))
        keys = params.get("keys")
        if appid is None or not isinstance(keys, list):
            return {"icons": {}}
        return {"icons": self.service.icons(appid, keys)}

    # ------------------------------------------------------------ An unlock the game reported (Aurelia's shim)
    def unlocked_now(self, appid: int) -> None:
        """The game stored a new achievement (shim -> bridge -> overlay event): fetch the game's list again, now and not after the
        120 s the answers are kept, and tell the page. Steam may take a moment to show the unlock, so it asks up to 4 times, 3 s apart,
        until the number of unlocked achievements grows."""
        ext = getattr(self.service, "_external", None)
        if ext is None or not isinstance(appid, int) or appid <= 0:
            return
        self.lane.submit(self._refetch, appid, ext)

    def _refetch(self, appid: int, ext: Any) -> None:
        before = ext.unlocked(appid)
        for attempt in range(4):
            if self.closed:
                return
            ext.fetch(appid, fresh=True)
            after = ext.unlocked(appid)
            if before is None or after is None or after > before:
                break
            time.sleep(3.0)
        try:
            self.app.rpc.emit("trophies.changed", {"id": "steam:%d" % appid, "appid": appid}, "home")
        except Exception:  # noqa: BLE001
            _log.exception("trophies.changed")

    # ------------------------------------------------------------ Notifications (worker thread)
    def _check(self, appid: int, since: float, start: bool = False) -> None:
        try:
            found = self.service.check(appid, self._lang(), since=since, start=start)
        except Exception:  # noqa: BLE001 (a broken file must not end the watching)
            _log.exception("Check trophies of %d", appid)
            return
        if not found:
            return
        title = self._title(appid) or "Steam game %d" % appid
        _log.info("Trophies: %d new in %s", len(found), title)
        for head, body, icon in trophies.messages(title, found):
            self.app.notify.push(head, body, icon=icon)
        try:
            self.app.rpc.emit("trophies.changed", {"id": "steam:%d" % appid, "appid": appid}, "home")
        except Exception:  # noqa: BLE001
            _log.exception("trophies.changed")

    def _baseline(self, appid: int, since: float) -> None:
        """Worker thread: baseline and path of the user file for watching."""
        self._check(appid, since, start=True)
        path = self.service.user_file(appid)
        sig = _sig(path)
        self.wiring.main.post(lambda: self._watched(appid, path, sig))

    # ------------------------------------------------------------ Watching (main loop)
    def on_proc(self, running: Any, what: str) -> None:
        appid = appid_of(getattr(running, "entry_id", ""))
        if appid is None or self.closed:
            return
        since = float(getattr(running, "started", 0.0) or 0.0)
        if what == "started" and appid not in self.watching:
            self.watching[appid] = {"since": since, "path": None, "sig": None}
            self.lane.submit(self._baseline, appid, since)
            self._arm()
        elif what == "exited":
            self.watching.pop(appid, None)
            self.lane.submit(self._check, appid, since)
            for delay in AFTER_S:
                self._later(delay, lambda: self.closed or self.lane.submit(self._check, appid, since))

    def _watched(self, appid: int, path: str | None, sig: Any) -> None:
        w = self.watching.get(appid)
        if w is not None:
            w["path"], w["sig"] = path, sig

    def _later(self, seconds: float, fn: Any) -> Any:
        if self.sched is None:
            return None
        return self.sched.later(seconds * 1000, fn)

    def _arm(self) -> None:
        if self.timer is None and self.watching and not self.closed:
            self.timer = self._later(WATCH_S, self._tick)

    def _tick(self) -> None:
        self.timer = None
        for appid, w in list(self.watching.items()):
            if w["path"] is None:
                continue                        # the baseline is not finished yet
            sig = _sig(w["path"])
            if sig != w["sig"]:
                w["sig"] = sig
                self.lane.submit(self._check, appid, w["since"])
        self._arm()

    def close(self) -> None:
        self.closed = True
        timer, self.timer = self.timer, None
        if timer is not None and self.sched is not None:
            try:
                self.sched.cancel(timer)
            except Exception:  # noqa: BLE001
                _log.exception("Trophy timer")


def _sig(path: str | None) -> Any:
    """Identifier of a file for watching: (mtime_ns, size) or None (missing). Only stat, no reading."""
    if not path:
        return None
    try:
        st = os.stat(path)
    except OSError:
        return None
    return st.st_mtime_ns, st.st_size


def extend(wiring: Any) -> None:
    app = wiring.app
    service = make_service(wiring)
    # Icons via couch://art: register before the first window (ui/host.py reads the list once)
    if service.ensure_cache() and not paths.add_art_root(service.cache_dir):
        _log.warning("Trophies: %s cannot be registered as an image root", service.cache_dir)
    from .wiring_settings import Lane
    lane = (getattr(wiring, "lane_factory", None) or Lane)("couch-trophies")
    part = TrophyPart(wiring, service, lane)
    wiring.trophies = part

    def route(fn):
        return lambda params: lane.submit(fn, dict(params or {}))

    app.rpc.register("trophies.summary", route(part.summary))
    app.rpc.register("trophies.game", route(part.game))
    app.rpc.register("trophies.icons", route(part.icons))
    procs_on = getattr(getattr(app, "procs", None), "on_change", None)
    if callable(procs_on):
        procs_on(part.on_proc)
    wiring.shutdown_hooks.append(part.close)
    wiring.shutdown_hooks.append(lane.close)

    def account_online() -> None:
        ext = getattr(service, "_external", None)
        if ext is not None and callable(getattr(ext, "forget", None)):
            ext.forget()
        part._warm_at = -1e9
        try:
            app.rpc.emit("trophies.changed", {"id": "", "appid": 0}, "home")
        except Exception:  # noqa: BLE001
            _log.exception("trophies.changed")
    hooks = getattr(wiring, "account_online_hooks", None)
    if isinstance(hooks, list):
        hooks.append(account_online)
