"""Game info, news and trailers in the game view (E123): wiring, attached through wiring.PARTS.

RPC (the work runs in the worker thread, never in the main loop):
    game.info {id}      -> {ok, appid, steam: {title, short, about, genres, developers, publishers, release,
                           coming_soon, metacritic, screenshots: [{thumb, full}], url}}
    game.news {id}      -> {ok, appid, steam: {news: [{gid, title, date, label, patch, text, url}]}}
    game.trailer {id | appid, movie?, full?}
                        -> {ok, appid, trailer: {movie, name, poster, width, height, seconds, video, av, audio, saved}
                           | null}: video/av/audio are addresses of the trailer service (trailerfeed.py, E132) on
                           127.0.0.1, a data stream without a file; av = picture with sound, audio = sound only (null without sound).
                           full: up to 1080p (large in the store), otherwise up to 720p. saved: already in the game's own folder.
                           without Steam data: {ok: false, reason: "no-steam" | "not-listed" | "offline" | "test-mode"
                           | "blocked", message?}
    game.trailers {id | appid} -> {ok, appid, trailers: [{movie, name, poster, highlight}]} (store, E132)
                        What Steam writes (description, announcements) always stands under "steam": the translation at the
                        bridge (i18n.translate_tree) must not touch it (it turned "1,000 players" into "1.000 players").
    game.openNews {id, gid, closeOther?} -> like store.buy: announcement in the console browser (needsConfirm "close-other")
sys.state.trailers      setting games.trailers (Settings › Games › "Trailer in the background"); whether the
                        trailer really runs is decided by the page (components/trailer.js)
sys.state.game_music    setting games.music ("Game music in Home", default off): the sound of the same trailer, quiet

Steam app id: steam:<appid> directly. Other entries only with a safe match of the image search (artfetch): chosen by
hand (artchoices.json, source steam) or automatically with source steam from SURE_SCORE (levels "strict" and
"edition", library/artsources/match.py; "subtitle" and "insert" do not count, there a series name is easily
a different game).

Language of the data follows the UI (i18n.language: german | english). Steam news have no
language; they come the way the publisher writes them.

Trailer (E132): the service fetches the pieces itself and passes them on as a stream. Only for own games (entry
local:…, folder with marker, installer/trash.open_own_dir) it also writes a file to <game folder>/.vorbis-trailer
(afterwards the file plays); Steam, Lutris and all other folders it never touches. Hang protection: if the Home
page reloads because it no longer beat or crashed while a trailer was running or could still be running (start of the stream until
length + 30 s, trailerfeed.Feed.active; ui.on_page_reset), there is no trailer for this
game any more in this session; after HANGS_OFF such cases for none at all (reason "blocked").

Test mode: no real network. COUCH_STEAMINFO_FAKE=http://127.0.0.1:<port> redirects store, API and videos to a
fake (tests/features/steaminfo/fake_steam.py); tests also plug in wiring.steaminfo themselves. Otherwise
the methods answer with reason "test-mode".
"""
from __future__ import annotations

import os
import re
import threading
from concurrent.futures import Future
from typing import Any

from . import i18n, log, paths, trailerfeed
from .store import steam_info
from .store.cache import StoreError
from .store.steam import NotListed

_log = log.get("wiring.gameinfo")

SURE_SCORE = 0.88               # match.SCORE_EDITION: the same edition or stricter
DEFAULTS = {"games.trailers": False, "games.music": False}
FAKE_ENV = "COUCH_STEAMINFO_FAKE"
MSG_TEST = "Not available in test mode."
MSG_NO_STEAM = "The Vorbis OS doesn't know a Steam page for this game."
MSG_BLOCKED = "The trailer was skipped because the interface got stuck last time."
HANGS_OFF = 2                   # this many hangs with a trailer, then none any more in this session


def fake_base() -> str | None:
    """Address of a fake for test runs: only in test mode and only on this machine."""
    from .library.artsources.base import host_of, is_loopback
    base = os.environ.get(FAKE_ENV) or ""
    if not paths.test_mode() or not base.startswith("http://") or not is_loopback(host_of(base)):
        return None
    return base.rstrip("/")


def make_info(wiring: Any) -> steam_info.SteamInfo | None:
    """The one fetcher; None in test mode without a fake (then there is no network)."""
    given = getattr(wiring, "steaminfo", None)
    if given is not None:
        return given
    folder = os.path.join(paths.cache_dir(), "steaminfo")
    fake = fake_base()
    if fake is not None:
        return steam_info.SteamInfo(folder, shop=fake, api=fake, loopback=True)
    if paths.test_mode():
        return None
    return steam_info.SteamInfo(folder)


_RECOVERED: set = set()


def _recover(wiring: Any, entry: Any) -> None:
    """A game without a record in the image search (artfetch.json) never finds the Steam page, and the info (synopsis, sheet,
        news) does not appear. One search by name per game and per run creates the record; the info comes at the next opening."""
    if entry.id in _RECOVERED:
        return
    _RECOVERED.add(entry.id)

    def run() -> None:
        try:
            from . import wiring_library
            wiring_library._need_part(wiring.app).worker.fetch_now(entry.id)
        except Exception:  # noqa: BLE001
            _log.exception("search by name of %s", entry.id)
    import threading
    threading.Thread(target=run, name="couch-info-recover", daemon=True).start()


def steam_appid(wiring: Any, entry: Any) -> int | None:
    """Steam app id of an entry or None. Reads at most the small memo files of the image search
        (artfetch.json, artchoices.json): call in the worker thread."""
    m = re.fullmatch(r"steam:(\d+)", str(getattr(entry, "id", "")))
    if m and int(m.group(1)) < 2 ** 31:             # id >= 2**31 = Aurelia shortcut: no store number, the search by name applies
        return int(m.group(1))
    if getattr(entry, "kind", "game") != "game":
        return None
    resolver = getattr(wiring, "art", None)
    get_fetcher = getattr(resolver, "_get_fetcher", None)
    if not callable(get_fetcher):
        return None
    try:
        fetcher = get_fetcher()
        choice = fetcher.choice(entry.id)
        if choice:
            # Chosen by hand ("Change image" › match): safe, but only if it was a Steam match
            ref = str(choice.get("ref") or "")
            return int(ref) if choice.get("source") == "steam" and ref.isdigit() and 0 < int(ref) < 2**31 else None
        rec = fetcher.status(entry.id) or {}
        if not rec:
            _recover(wiring, entry)     # no record (vanished, or the game has a cover and was therefore never searched): search once
    except Exception:  # noqa: BLE001 (memo file broken: then no data)
        _log.exception("Steam number of %s", getattr(entry, "Steam number of %s", "Steam number of %s"))
        return None
    appid, score = rec.get("appid"), rec.get("score")
    if rec.get("source") != "steam" or rec.get("status") not in ("ok", "partial"):
        return None
    if isinstance(appid, bool) or not isinstance(appid, int) or not 0 < appid < 2**31:
        return None
    return appid if isinstance(score, (int, float)) and score >= SURE_SCORE else None


class GameInfoPart:
    def __init__(self, wiring: Any, info: steam_info.SteamInfo | None):
        self.wiring = wiring
        self.app = wiring.app
        self.info = info
        self.lock = threading.Lock()
        self.appids: dict[str, int] = {}            # entry -> app id (for game.openNews in the main loop)
        self.feed = trailerfeed.Feed(allowed=lambda url: steam_info.allowed(url, steam_info.VIDEO_HOSTS,
                                                                            bool(info is not None and info.loopback)))
        self.keys: dict[str, int] = {}              # key of a trailer -> app id (hang protection)
        self.blocked: set[int] = set()              # app ids whose trailer made the page hang
        self.hangs = 0
        self.links: dict[tuple[int, str], str] = {}  # (app id, gid) -> address from the last answer of game.news

    # ------------------------------------------------------------ gemeinsam
    def _lang(self) -> str:
        return i18n.language(self.wiring.config)

    def _resolve(self, entry_id: str, appid: Any = None) -> tuple[int | None, dict | None]:
        """Worker thread: (app id, None) or (None, answer without data). appid: store page (Steam app id directly)."""
        if self.info is None:
            return None, {"ok": False, "reason": "test-mode", "message": MSG_TEST}
        if not entry_id and appid is not None:
            text = str(appid)
            if text.isdigit() and 0 < int(text) < 2**31:
                return int(text), None
            return None, {"ok": False, "reason": "no-steam", "message": MSG_NO_STEAM}
        entry = self.app.library.get(entry_id) if entry_id else None
        appid = steam_appid(self.wiring, entry) if entry is not None else None
        if appid is None:
            return None, {"ok": False, "reason": "no-steam", "message": MSG_NO_STEAM}
        with self.lock:
            self.appids[entry_id] = appid
        return appid, None

    def _fail(self, appid: int, e: BaseException) -> dict:
        if isinstance(e, NotListed):
            return {"ok": False, "appid": appid, "reason": "not-listed", "message": str(e)}
        return {"ok": False, "appid": appid, "reason": "offline", "message": str(e) or steam_info.MSG_OFFLINE}

    # ------------------------------------------------------------ RPC (Arbeits-Thread)
    def _prewarm(self, entry_id: str) -> None:
        """Selecting a game: have Aurelia's bridge ready (DLC, cloud quota) so opening it is quicker."""
        part = getattr(self.wiring, "bridge_part", None)
        if part is not None and entry_id.startswith("steam:"):
            threading.Thread(target=part.prewarm, args=(entry_id,), daemon=True).start()
        gate = getattr(self.wiring, "steam_update_gate", None)
        if gate is not None and entry_id.startswith("steam:"):
            try:
                gate.prefetch(int(entry_id.split(":", 1)[1]))      # is there an update? answered before the person presses Start
            except ValueError:
                pass

    def game_info(self, params: dict) -> dict:
        appid, out = self._resolve(str(params.get("id") or ""))
        if appid is None:
            return out
        self._prewarm(str(params.get("id") or ""))
        try:
            return {"ok": True, "appid": appid, "steam": self.info.details(appid, self._lang())}
        except StoreError as e:
            return self._fail(appid, e)

    def game_news(self, params: dict) -> dict:
        appid, out = self._resolve(str(params.get("id") or ""))
        if appid is None:
            return out
        try:
            items = self.info.news(appid)
        except StoreError as e:
            return self._fail(appid, e)
        with self.lock:
            for it in items:
                self.links[(appid, it["gid"])] = it["url"]
        return {"ok": True, "appid": appid, "steam": {"news": items}}

    def game_trailer(self, params: dict) -> dict:
        entry_id = str(params.get("id") or "")
        appid, out = self._resolve(entry_id, params.get("appid"))
        if appid is None:
            return out
        with self.lock:
            blocked = self.hangs >= HANGS_OFF or appid in self.blocked
        if blocked:
            return {"ok": False, "appid": appid, "reason": "blocked", "message": MSG_BLOCKED}
        full = bool(params.get("full"))
        movie = params.get("movie")
        try:
            t = self.info.trailer(appid, self._lang(), str(movie) if movie is not None else None,
                                  steam_info.TRAILER_FULL_H if full else steam_info.TRAILER_MAX_H)
        except StoreError as e:
            return self._fail(appid, e)
        if t is None:
            return {"ok": True, "appid": appid, "trailer": None}
        # Own game (folder with marker): at the same time as a file in the game folder; large (store) never
        own = None if full or not entry_id else self._own_dir(entry_id)
        spec = {"key": t["key"], "seconds": t["seconds"], "video": t["video"], "audio": t["audio"], "own": own,
                "estimate": int(t.get("bandwidth") or 0) * float(t["seconds"]) / 8.0}
        try:
            token = self.feed.register(spec)
        except trailerfeed.FeedError as e:
            _log.warning("trailer %s not playable: %s", t["key"], e)
            return {"ok": True, "appid": appid, "trailer": None}
        with self.lock:
            self.keys[t["key"]] = appid
        saved = self._saved(own, t["key"]) if own is not None else {"video": False, "audio": False}
        audio = t["audio"] is not None
        return {"ok": True, "appid": appid, "trailer": {
            "movie": t["movie"], "name": t["name"], "poster": t["poster"], "width": t["width"], "height": t["height"],
            "seconds": t["seconds"], "video": self.feed.url(token, "video"),
            "av": self.feed.url(token, "av") if audio else None, "audio": self.feed.url(token, "audio") if audio else None,
            "saved": bool(saved["video"])}}

    def game_trailers(self, params: dict) -> dict:
        appid, out = self._resolve(str(params.get("id") or ""), params.get("appid"))
        if appid is None:
            return out
        try:
            return {"ok": True, "appid": appid, "trailers": self.info.movies(appid, self._lang())}
        except StoreError as e:
            return self._fail(appid, e)

    # ------------------------------------------------------------ Trailer: own game folder, hang protection
    def _own_dir(self, entry_id: str) -> trailerfeed.OwnDir | None:
        """Only an entry local:… with marker whose folder trash.open_own_dir exists (checked on every stream)."""
        if not entry_id.startswith("local:"):
            return None
        try:
            from . import wiring_install, wiring_library
            from .installer import trash
            from .installer.service import _flat_entry
            record = _flat_entry(wiring_library.get_local_record(self.app, entry_id))
            root = wiring_install.games_root(self.app)
        except Exception:  # noqa: BLE001 (without installer no own folder: stream only)
            _log.exception("game folder of %s", entry_id)
            return None
        if not record or not record.get("marker") or not record.get("install_dir"):
            return None
        try:
            fd, _real = trash.open_own_dir(record, root)
            os.close(fd)
        except (trash.Refuse, OSError) as e:
            _log.info("trailer of %s only streamed: %s", entry_id, e)
            return None
        return trailerfeed.OwnDir(lambda: trash.open_own_dir(record, root)[0], label=entry_id)

    def _saved(self, own: trailerfeed.OwnDir, key: str) -> dict:
        try:
            fd = own.open()
        except Exception:  # noqa: BLE001
            return {"video": False, "audio": False}
        try:
            trailerfeed.prune(fd, key)                  # remove older versions of this game one by one
            return trailerfeed.own_files(fd, key)
        finally:
            os.close(fd)

    def page_reset(self, role: str, reason: str) -> None:
        """The Home page was reloaded (no heartbeat, crash): if a trailer was running, discard it."""
        if role != "home" or reason not in ("no-beat", "crashed", "exceeded-memory-limit", "exceeded-cpu-limit"):
            return
        keys = self.feed.active()
        if not keys:
            return
        with self.lock:
            appids = {self.keys[k] for k in keys if k in self.keys}
            self.blocked |= appids
            self.hangs += 1
            hangs = self.hangs
        _log.warning("page reloaded (%s) while a trailer was running: trailer of %s skipped%s", reason,
                     ", ".join(str(a) for a in sorted(appids)) or "?",
                     "; no more trailers from now on in this session" if hangs >= HANGS_OFF else "")

    # ------------------------------------------------------------ RPC (Hauptschleife)
    def open_news(self, params: dict) -> Any:
        """The announcement in the console browser. The address comes from the last answer of game.news (main loop,
                memory only, no network), never from the page; otherwise the fixed page of the announcement in the Steam store."""
        entry_id, gid = str(params.get("id") or ""), str(params.get("gid") or "")
        m = re.fullmatch(r"steam:(\d+)", entry_id)
        with self.lock:
            appid = int(m.group(1)) if m else self.appids.get(entry_id)
            url = self.links.get((appid, gid)) if appid is not None else None
        if appid is None or not gid.isdigit() or len(gid) > 24:
            return {"ok": False, "message": "This post doesn't exist."}
        url = url or "%s/news/app/%d/view/%s" % (steam_info.SHOP, appid, gid)
        opener = getattr(self.wiring, "store_open_url", None)
        if not callable(opener):
            return {"ok": False, "message": "The browser isn't available right now."}
        return opener(url, bool(params.get("closeOther")))

    # ------------------------------------------------------------ Zustand
    def push_trailers(self) -> None:
        cfg = self.wiring.config
        self.app.state.update(trailers=bool(cfg.get("games.trailers", False)), game_music=bool(cfg.get("games.music", False)))


def extend(wiring: Any) -> None:
    app = wiring.app
    add = getattr(app.config, "add_defaults", None)
    if add is not None:
        add(dict(DEFAULTS))
    info = make_info(wiring)
    if info is None:
        _log.info("test mode: game info is not loaded from the network (%s for a fake)", FAKE_ENV)
    part = GameInfoPart(wiring, info)
    wiring.gameinfo = part

    def bg(fn):
        def call(params: dict) -> Future:
            return wiring._bg(fn, dict(params or {}))
        return call

    app.rpc.register("game.info", bg(part.game_info))
    app.rpc.register("game.news", bg(part.game_news))
    app.rpc.register("game.trailer", bg(part.game_trailer))
    app.rpc.register("game.trailers", bg(part.game_trailers))
    app.rpc.register("game.openNews", lambda params: part.open_news(dict(params or {})))
    part.push_trailers()
    ui = getattr(app, "ui", None)
    hooks = getattr(ui, "on_page_reset", None)
    if isinstance(hooks, list):
        hooks.append(part.page_reset)
    shutdown = getattr(wiring, "shutdown_hooks", None)
    if isinstance(shutdown, list):
        shutdown.append(part.feed.stop)
    on_change = getattr(wiring.config, "on_change", None)
    if callable(on_change):
        for key in DEFAULTS:
            on_change(key, lambda key, value: wiring.main.post(part.push_trailers))
