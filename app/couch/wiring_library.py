"""Wiring of the library (blueprint E21, E25, E28, E34, E42): sources at the index, art images,
the one background thread for everything that costs art work, and the RPCs lib.setArt, lib.resetArt,
lib.fetchArt, lib.artCandidates, lib.artPreview, lib.artBrowse.

Layout:
  setup(wiring)     called by Wiring._library: create the SourceContext, fetch the art resolver
                    (wiring._make_art), register the sources at the index.
  extend(wiring)    called by Wiring._extend at the end: defaults, observers, RPC, art thread.
  Functions with the app object as first parameter for the other parts: add_local_record,
  get_local_record, remove_local, local_entries, game_dirs, steam_account, emudeck_info, rescan,
  fetch_all_art.

Art: The sources run in the scan thread and get their images there
(ArtResolver.resolve, with the grid images of the matching Steam link). What would first have
to be generated (cold derivation, 0.1 to 0.3 s per entry) does not wait: after a small time
budget the remaining entries go out with their last known image and the art thread fills them
in, most recently played first. The page learns about it as
lib.changed {ids, reason: "art"}: locally resolved art in bursts of about one second, after
fetches from the network collected at most every 2 s. The same thread fetches images from the network:
automatically after the ready signal and immediately for every new entry, throttled, never
while an app is in front, only with library.fetch_art. In test mode never, unless a fake is
plugged in: wiring_art.net_allowed() (COUCH_ART_FAKE_STORE=http://127.0.0.1:<port>
or, for a deliberate run, COUCH_ART_NET=1) or, in tests with a fake resolver,
COUCH_TEST_ART_NET=1.
"""
from __future__ import annotations

import os
import threading
import time
import weakref
from concurrent.futures import Future
from typing import Any, Callable

from . import log, paths
from .rpc import RpcError
from .wiring import read3 as _read3     # run_read of the sources: (rc, stdout, stderr)

_log = log.get("wiring.library")

CFG_FETCH = "library.fetch_art"
CFG_SGDB = "library.sgdb_key"
DEFAULTS = {CFG_FETCH: True, CFG_SGDB: ""}

ART_BUDGET_S = 0.25         # how long a source run may generate cold images itself
ART_WARM_S = 0.02           # faster = was already ready beforehand and does not count against the budget
FETCH_KINDS = ("cover", "hero", "logo")

# Order in the art thread (smaller = earlier)
PRIO_MANUAL, PRIO_RESOLVE, PRIO_NEW, PRIO_BULK, PRIO_AUTO = 0, 10, 20, 30, 40

TEXT_NO_ART = "Library images aren't available right now."
TEXT_NO_ENTRY = "This entry no longer exists."
TEXT_FETCH_OFF = "Downloading images from the internet is turned off (Settings › Games)."
TEXT_TEST_MODE = "No artwork is downloaded in test mode."
TEXT_OFFLINE = "No internet connection."
_STATUS_TEXT = {
    "ok": "New images downloaded.",
    "partial": "New images downloaded.",
    "miss": "No matching image was found for this game.",
    "offline": TEXT_OFFLINE,
    "disabled": TEXT_FETCH_OFF,
    "backoff": "This game was already searched for recently. Try again later.",
    "skip": "There's no artwork online for this entry.",
    "error": "The images couldn't be downloaded.",
    "cancelled": "Canceled.",
    # E99: all responsible art services are resting after failures (nothing asked, nothing noted)
    "resting": "The image services aren't responding right now. Try again later.",
    # E99: hand-picked match without a single loadable image (is not remembered)
    "pick-failed": "Couldn't load an image from this match. The current choice stays.",
}
# Results without a network query: no pause before the next job afterwards
_NO_NET_STATUS = ("skip", "disabled", "backoff", "offline", "resting")

_PARTS: "weakref.WeakValueDictionary[int, LibraryPart]" = weakref.WeakValueDictionary()


def net_allowed() -> bool:
    """May the art thread use the network? In real operation yes. In test mode only if the
    art part allows it (fake store plugged in or COUCH_ART_NET=1) or a test with a
    fake resolver sets COUCH_TEST_ART_NET=1."""
    if not paths.test_mode() or os.environ.get("COUCH_TEST_ART_NET") == "1":
        return True
    try:
        from . import wiring_art
        return bool(wiring_art.net_allowed())
    except Exception:           # part missing or fails to load: in test mode rather no network
        return os.environ.get("COUCH_ART_NET") == "1"


def _plural(n: int, one: str, many: str) -> str:
    return "%d %s" % (n, one if n == 1 else many)


# ====================================================================== Art thread
class _Job:
    __slots__ = ("kind", "entry_id", "entry", "prio", "order", "seq", "force", "kinds", "forget",
                 "candidate", "future", "bulk")

    def __init__(self, kind: str, entry_id: str, prio: int, order: float = 0.0, **kw: Any):
        self.kind = kind                    # "resolve" | "fetch" | "candidate"
        self.entry_id = entry_id
        self.prio = prio
        self.order = order
        self.seq = 0
        self.entry = kw.get("entry")        # source entry with its own name (LibraryPart._titled)
        self.force = bool(kw.get("force"))
        self.kinds = kw.get("kinds")
        # before the fetch, delete the note in artfetch.json (after the rename, E99)
        self.forget = bool(kw.get("forget"))
        self.candidate = kw.get("candidate")
        self.future: Future | None = kw.get("future")
        self.bulk: _Bulk | None = kw.get("bulk")

    def key(self) -> tuple:
        return (self.prio, self.order, self.seq)


class _Bulk:
    """A run of "load covers and backgrounds" over all entries."""

    def __init__(self, total: int):
        self.total = total
        self.done = 0
        self.images = 0
        self.misses = 0
        self.errors = 0
        self.offline = False
        self.cancelled = False
        self.last_progress = 0.0

    def summary(self) -> str:
        if self.offline:
            head = TEXT_OFFLINE
            return head if not self.images else "%s %s." % (
                head, _plural(self.images, "image downloaded", "Images downloaded"))
        parts = [_plural(self.images, "image downloaded", "Images downloaded") if self.images
                 else "No new images found"]
        if self.misses:
            parts.append(_plural(self.misses, "game with no match", "games with no match"))
        if self.errors:
            parts.append(_plural(self.errors, "request failed", "requests failed"))
        return ", ".join(parts)


class ArtWorker:
    """ONE thread with a queue for local derivations and fetching from the network."""

    AUTO_PAUSE_S = 2.0          # pause after an automatic fetch
    BULK_PAUSE_S = 0.3          # pause between games for "load all"
    EMIT_EVERY_S = 2.0          # lib.changed after network fetches at most this often
    COLLECT_S = 1.0             # locally resolved images (first start) in bursts of this length
    PROGRESS_EVERY_S = 0.5      # art.progress at most this often
    OFFLINE_RETRY_S = 300.0     # without network: automatic fetches rest this long
    NICE = 10                   # the thread should slow down neither the UI nor a game

    def __init__(self, part: "LibraryPart"):
        self.part = part
        self._cond = threading.Condition()
        self._jobs: list[_Job] = []
        self._auto: dict[tuple, _Job] = {}      # (art, id) -> waiting job without a requester
        self._seq = 0
        self._thread: threading.Thread | None = None
        self._stop = False
        self._busy = False
        self.auto_open = False                  # only after the ready signal onto the network
        self.quiet = False                      # an app is in front: automatic fetches rest
        self.allow_net = net_allowed()          # in test mode only with a fake plugged in
        self._next_net = 0.0
        self._offline_until = 0.0
        self._changed: dict[str, dict] = {}
        self._changed_since = 0.0
        self._changed_net = False
        self._last_emit = -1e9
        self.bulk: _Bulk | None = None

    # ------------------------------------------------------------ Jobs
    def start(self) -> None:
        """Starts the thread (the first job does so by itself at the latest)."""
        with self._cond:
            if self._thread is not None or self._stop:
                return
            self._thread = threading.Thread(target=self._run, name="couch-art", daemon=True)
            self._thread.start()

    def stop(self) -> None:
        """At the end of Home: start nothing new. Returns immediately."""
        with self._cond:
            self._stop = True
            jobs, self._jobs = self._jobs, []
            self._auto.clear()
            if self.bulk is not None:
                self.bulk.cancelled = True
            self._cond.notify_all()
        for job in jobs:
            job.bulk = None                         # no more notification on shutdown
            self._finish(job, {"ok": False, "status": "cancelled", "message": _STATUS_TEXT["cancelled"]})

    def wake(self) -> None:
        with self._cond:
            self._cond.notify_all()

    def idle(self) -> bool:
        """Nothing in progress and nothing that would run by itself without an outside event (ready signal, switch,
        app no longer in front)."""
        with self._cond:
            if self._busy or self._changed:
                return False
            job, wait = self._pick(time.monotonic())
            return job is None and wait is None

    def pending(self, kind: str | None = None) -> list[str]:
        with self._cond:
            return [j.entry_id for j in sorted(self._jobs, key=_Job.key) if kind in (None, j.kind)]

    def _put(self, job: _Job, auto: bool = False) -> _Job:
        with self._cond:
            if self._stop:
                self._finish(job, {"ok": False, "status": "cancelled",
                                   "message": _STATUS_TEXT["cancelled"]})
                return job
            if auto:
                old = self._auto.get((job.kind, job.entry_id))
                if old is not None:
                    # already queued: at most move it forward, never twice
                    if job.key()[:2] < old.key()[:2]:
                        old.prio, old.order = job.prio, job.order
                    if job.entry is not None:
                        old.entry = job.entry
                    old.forget = old.forget or job.forget
                    self._cond.notify_all()
                    return old
                self._auto[(job.kind, job.entry_id)] = job
            self._seq += 1
            job.seq = self._seq
            self._jobs.append(job)
            self._cond.notify_all()
        self.start()
        return job

    def resolve_later(self, entry: Any, order: float = 0.0) -> None:
        """Resolve this entry's images locally and fill them in."""
        self._put(_Job("resolve", entry.id, PRIO_RESOLVE, order, entry=entry), auto=True)

    def fetch_auto(self, entry_id: str, new: bool = False, order: float = 0.0, forget: bool = False) -> None:
        """Automatic fetch if the resolver considers it worthwhile (wants_fetch). forget: delete beforehand
        the note of the last search (the name has changed)."""
        self._put(_Job("fetch", entry_id, PRIO_NEW if new else PRIO_AUTO, order, forget=forget), auto=True)

    def fetch_now(self, entry_id: str) -> Future:
        """"Reload images" for a game: ahead of all other jobs."""
        fut: Future = Future()
        self._put(_Job("fetch", entry_id, PRIO_MANUAL, force=True, kinds=FETCH_KINDS, future=fut))
        return fut

    def fetch_candidate(self, entry_id: str, candidate: dict) -> Future:
        fut: Future = Future()
        self._put(_Job("candidate", entry_id, PRIO_MANUAL, candidate=candidate, future=fut))
        return fut

    def fetch_all(self, entry_ids: list[str], force: bool = False) -> _Bulk | None:
        """All entries into the queue. None if such a run is already in progress."""
        with self._cond:
            if self.bulk is not None or self._stop:
                return None
            bulk = self.bulk = _Bulk(len(entry_ids))
            for n, entry_id in enumerate(entry_ids):
                old = self._auto.pop(("fetch", entry_id), None)
                forget = False
                if old is not None and old in self._jobs:
                    self._jobs.remove(old)          # the run covers the automatic fetch
                    forget = old.forget             # ... also the note after the rename (E99)
                self._seq += 1
                job = _Job("fetch", entry_id, PRIO_BULK, float(n), force=force, bulk=bulk, forget=forget)
                job.seq = self._seq
                self._jobs.append(job)
            self._cond.notify_all()
        self._progress(bulk, "", force=True)
        return bulk

    # ------------------------------------------------------------ Loop
    def _fetch_enabled(self) -> bool:
        try:
            return bool(self.part.app.config.get(CFG_FETCH, True))
        except Exception:
            return False

    def _pick(self, now: float) -> tuple[_Job | None, float | None]:
        """(next job that may run now; otherwise the wait time until one could)."""
        wait: float | None = None
        enabled = None
        for job in sorted(self._jobs, key=_Job.key):
            if job.kind != "fetch" or job.prio == PRIO_MANUAL:
                return job, None
            if job.prio == PRIO_BULK:
                ready_at = self._next_net
            else:
                if enabled is None:
                    enabled = self._fetch_enabled()
                if not (self.auto_open and self.allow_net and enabled) or self.quiet:
                    continue                        # waits for an event, not for the clock
                ready_at = max(self._next_net, self._offline_until)
            if ready_at <= now:
                return job, None
            wait = ready_at - now if wait is None else min(wait, ready_at - now)
        return None, wait

    def _run(self) -> None:
        try:
            # only this thread (on Linux the value applies per thread)
            os.setpriority(os.PRIO_PROCESS, threading.get_native_id(), self.NICE)
        except (OSError, AttributeError):
            pass
        while True:
            with self._cond:
                while True:
                    if self._stop:
                        return
                    now = time.monotonic()
                    self._flush(now)
                    job, wait = self._pick(now)
                    if job is not None:
                        self._jobs.remove(job)
                        if self._auto.get((job.kind, job.entry_id)) is job:
                            del self._auto[(job.kind, job.entry_id)]
                        self._busy = True
                        break
                    if self._changed:
                        due = max(0.0, self._last_emit + self._gap() - now)
                        wait = due if wait is None else min(wait, due)
                    self._cond.wait(None if wait is None else max(0.01, wait))
            try:
                result = self._execute(job)
            except Exception:
                _log.exception("Art thread: %s for %s", job.kind, job.entry_id)
                result = {"ok": False, "status": "error", "message": _STATUS_TEXT["error"]}
            self._finish(job, result)
            with self._cond:
                self._busy = False
                self._flush(time.monotonic())
                self._cond.notify_all()

    def _entry(self, job: _Job) -> Any:
        library = self.part.app.library
        current = library.get(job.entry_id) if library is not None else None
        return current if current is not None else job.entry

    def _execute(self, job: _Job) -> dict:
        part = self.part
        resolver = part.wiring.art
        if job.kind == "resolve":
            entry = job.entry if job.entry is not None else self._entry(job)
            if entry is None or resolver is None:
                return {"ok": False, "status": "skip"}
            self._patch(entry.id, part.resolve_art(entry), net=False)
            return {"ok": True, "status": "ok"}
        entry = self._entry(job)
        if entry is None:
            return {"ok": False, "status": "skip", "message": TEXT_NO_ENTRY}
        if resolver is None:
            return {"ok": False, "status": "error", "message": TEXT_NO_ART}
        if job.kind == "candidate":
            detailed = getattr(resolver, "fetch_candidate_detail", None)
            fetch = getattr(resolver, "fetch_candidate", None)
            if detailed is not None:
                got = detailed(entry, job.candidate)
                got = got if isinstance(got, dict) else {"ok": bool(got)}
            elif fetch is not None:
                got = {"ok": bool(fetch(entry, job.candidate))}
            else:
                return {"ok": False, "status": "error", "message": TEXT_NO_ART}
            ok = bool(got.get("ok"))
            status = str(got.get("status") or ("ok" if ok else "error"))
            if status not in _NO_NET_STATUS:
                self._next_net = time.monotonic() + self.BULK_PAUSE_S
            if ok:
                self._patch(entry.id, part.resolve_art(entry))
                return {"ok": True, "status": status, "message": "The image was applied."}
            text = _STATUS_TEXT.get(status) if status in ("offline", "disabled", "resting", "pick-failed") else None
            return {"ok": False, "status": status,
                    "message": text or "Couldn't load this image."}
        manual = job.prio == PRIO_MANUAL
        if job.forget:
            forget = getattr(resolver, "forget_fetch", None)
            if forget is not None:
                forget(entry.id)
        if not manual and job.bulk is None:
            # automatic: only if a fetch is worthwhile (fast, without network)
            if not resolver.wants_fetch(entry):
                return {"ok": False, "status": "skip"}
        if job.bulk is not None and (job.bulk.cancelled or job.bulk.offline):
            return {"ok": False, "status": "cancelled"}
        if job.bulk is not None and not job.force and not resolver.wants_fetch(entry):
            return {"ok": False, "status": "skip"}
        detail = self._fetch(resolver, entry, job)
        status = str(detail.get("status") or ("ok" if detail.get("ok") else "miss"))
        now = time.monotonic()
        if status not in _NO_NET_STATUS:
            self._next_net = now + (self.AUTO_PAUSE_S if job.bulk is None and not manual
                                    else self.BULK_PAUSE_S)
        if status == "offline" and not manual:
            self._offline_until = now + self.OFFLINE_RETRY_S
            if job.bulk is None:
                # once more later: the entry should get its image as soon as the network is back
                self.fetch_auto(job.entry_id, new=job.prio == PRIO_NEW, order=job.order)
        if detail.get("ok"):
            self._patch(entry.id, part.resolve_art(entry))
        files = detail.get("files") if isinstance(detail.get("files"), dict) else {}
        return {"ok": bool(detail.get("ok")), "status": status, "images": len(files) or int(bool(detail.get("ok"))),
                "message": _STATUS_TEXT.get(status, _STATUS_TEXT["error"]), "title": entry.title}

    @staticmethod
    def _fetch(resolver: Any, entry: Any, job: _Job) -> dict:
        fetch_detail = getattr(resolver, "fetch_detail", None)
        if fetch_detail is not None:
            detail = fetch_detail(entry, job.kinds, job.force)
            return detail if isinstance(detail, dict) else {"ok": bool(detail)}
        return {"ok": bool(resolver.fetch(entry, job.kinds, job.force))}

    def _finish(self, job: _Job, result: dict) -> None:
        if job.future is not None and not job.future.done():
            job.future.set_result({k: v for k, v in result.items() if k not in ("images", "title")})
        bulk = job.bulk
        if bulk is None or bulk.cancelled:
            return
        status = result.get("status")
        bulk.done += 1
        if result.get("ok"):
            bulk.images += int(result.get("images") or 1)
        elif status in ("miss", "backoff"):
            bulk.misses += 1
        elif status in ("error", "resting"):
            bulk.errors += 1                        # resting services are a failure, not a miss (E99)
        elif status == "offline":
            bulk.offline = True                     # the rest of the run is skipped
        last = bulk.done >= bulk.total
        self._progress(bulk, str(result.get("title") or ""), force=last)
        if last:
            with self._cond:
                if self.bulk is bulk:
                    self.bulk = None
            self.part.bulk_finished(bulk)

    def _progress(self, bulk: _Bulk, title: str, force: bool = False) -> None:
        now = time.monotonic()
        if not force and now - bulk.last_progress < self.PROGRESS_EVERY_S:
            return
        bulk.last_progress = now
        self.part.post(self.part.show_progress, bulk.done, bulk.total, title, bulk.done >= bulk.total)

    # ------------------------------------------------------------ Reporting changes
    def _patch(self, entry_id: str, art: Any, net: bool = True) -> None:
        if not isinstance(art, dict):
            return
        with self._cond:
            if not self._changed:
                self._changed_since = time.monotonic()
                self._changed_net = False
            self._changed[entry_id] = art
            self._changed_net = self._changed_net or net

    def _gap(self) -> float:
        """Minimum gap to the last report: 2 s after fetches, shorter for locally resolved art only."""
        return self.EMIT_EVERY_S if self._changed_net else min(self.COLLECT_S, self.EMIT_EVERY_S)

    def _flush(self, now: float) -> None:
        """With the lock held: collected images to the index, never more often than _gap()."""
        if not self._changed or now - self._last_emit < self._gap():
            return
        if now - self._changed_since < self.COLLECT_S and any(j.kind == "resolve" for j in self._jobs):
            # First start: the tiles should appear in bursts, not one ahead of the rest.
            # Resolutions run through without a pause, so this spot comes up again right away.
            return
        arts, self._changed = self._changed, {}
        self._last_emit = now
        self.part.post(self.part.apply_art, arts)


# ====================================================================== the part
def shown_count(library: Any, records: list, shown: list | None) -> int:
    """E134: How many imported games the library shows: shown (otherwise all), minus those previously
    removed from the list whose game is missing (E91). Otherwise the notification would also count long-deleted games."""
    ids = [r.get("id") for r in records] if shown is None else shown
    available = {r.get("id"): r.get("available") for r in records}
    gone = getattr(library, "is_forgotten", None)
    return sum(1 for i in ids if not (gone is not None and gone(i, available.get(i))))


class LibraryPart:
    def __init__(self, wiring: Any):
        self.wiring = wiring
        self.app = wiring.app
        self.worker = ArtWorker(self)
        self.default_proton = ""
        self._seen: set[str] = set()
        self._ready = False
        self._warned: dict[str, tuple] = {}
        self._budget = ART_BUDGET_S
        self._launch_ctx: Any = None
        self._launch_ctx_failed = False
        self._candidates: dict[str, list] = {}      # id -> matches of the last search
        self._outside_warned = False
        self._art_roots: list[str] | None = None
        self._art_rpc_done = False
        self._first_source = ""
        self._places: dict[str, str] = {}           # resolved places for display (describe_env)

    # ------------------------------------------------------------ Main loop
    def call(self, fn: Callable, *args: Any) -> Any:
        main = getattr(self.wiring, "main", None)
        return main.call(fn, *args) if main is not None else fn(*args)

    def post(self, fn: Callable, *args: Any) -> None:
        main = getattr(self.wiring, "main", None)
        if main is not None:
            main.post(fn, *args)
        else:
            fn(*args)

    def bg(self, fn: Callable, *args: Any) -> Future:
        run = getattr(self.wiring, "_bg", None) or self.app.background
        return run(fn, *args)

    # ------------------------------------------------------------ Sources
    def make_context(self) -> Any:
        from .library import sources as lib_sources
        if paths.test_mode():
            # Test mode: the context points into the fake tree on its own
            # (<COUCH_FIXTURES>/home, /games, /flatpak) and asks the real machine nothing.
            return lib_sources.SourceContext(data_dir=paths.data_dir(), cache_dir=paths.cache_dir(),
                                             state_dir=paths.state_dir(), keep_imported=self.keep_imported)
        return lib_sources.SourceContext(games_disk=paths.games_disk(), data_dir=paths.data_dir(),
                                         cache_dir=paths.cache_dir(), run_read=_read3,
                                         state_dir=paths.state_dir(), keep_imported=self.keep_imported)

    def keep_imported(self, name: str, records: list, finish: Callable[[bool], bool] | None = None,
                      shown: list | None = None) -> None:
        """E134, from the scan thread (library/imported.py): the snapshot of the Lutris import handed to
        the index (which writes library.json, in the main loop). finish(written) then records the
        import; only the first time (True) and with games does the notification appear, once per machine. shown: the
        IDs the library shows of it (without needs-steam entries that exist as a Steam game)."""
        library = getattr(self.app, "library", None)
        keep = getattr(library, "keep_imported", None)
        if keep is None:
            return                          # without an index the import stays open (next start)
        then = None
        if finish is not None:
            def then(flushed: bool) -> None:
                if finish(flushed) and records:
                    self.announce_import(shown_count(library, records, shown))
        self.post(keep, name, records, then)

    def announce_import(self, count: int) -> None:
        """A notification after the Lutris import (E134). From any thread (notify.push forwards it)."""
        notify = getattr(self.app, "notify", None)
        if notify is None or count <= 0:
            return
        title = "1 game imported from Lutris" if count == 1 else "%d games imported from Lutris" % count
        try:
            notify.push(title, "The games now start without Lutris; Lutris is no longer needed.",
                        icon="info")
        except Exception:
            _log.exception("Notification about the Lutris import")

    def allow_steam_art(self) -> None:
        """If Steam is not under ~/.local/share/Steam (other location, Flatpak Steam), ui/host.py
        would not serve the images from its cache and the grid folder: the
        library root is therefore added to the allow list (before the
        windows start). In test mode COUCH_FIXTURES already covers the fake tree."""
        root = getattr(self.wiring.sources, "steam_root", None)
        if not root or paths.test_mode():
            return
        try:
            if os.path.isdir(root) and not paths.is_under(root, paths.art_roots()):
                if paths.add_art_root(root):
                    _log.info("Steam is under %s: registered as root for images", root)
                else:
                    _log.warning("Steam is under %s: images from there will not be served", root)
        except OSError:
            _log.exception("Steam root for images")

    def register_sources(self) -> None:
        from .library import register_source
        from .library import sources as lib_sources
        ctx = self.wiring.sources
        bound = dict(lib_sources.bound_sources(ctx))
        bound.update(lib_sources.bound_derived(ctx))    # links (E25), after the others
        self._first_source = next(iter(bound), "")
        for name, fn in bound.items():
            register_source(name, self.wrap(fn, name))
        library = getattr(self.app, "library", None)
        add_volume = getattr(library, "add_volume", None)
        if add_volume is not None and getattr(ctx, "games_disk", None):
            # in the fake tree the "disk" is an ordinary folder. A real games folder must be a mount point only when it looks like one
            # (/run/media/<user>/<name>, /media, /mnt): ~/Games is a plain folder, and requiring a mount there made it always "missing",
            # so a game that was uninstalled stayed on the Home as "not available"
            add_volume(ctx.games_disk, mount=None if getattr(ctx, "is_real", False) else False)

    def inactive_sources(self) -> set:
        """For the index (seen_sources, E108): sources that are currently switched off. Their empty result
        does not count as seen; otherwise their contents would flood Home when switched on (ROM folder)."""
        from .library import roms
        ctx = self.wiring.sources
        return set() if ctx is None or roms.enabled(ctx) else {"roms"}

    def wrap(self, fn: Callable[[], list], name: str = "") -> Callable[[], list]:
        """A source for the index: read it, warnings to the log, add images."""
        def load() -> list:
            if name and name == self._first_source:
                # One budget per run across all sources. Very first start (no entry yet):
                # none at all, tiles first, the art thread fills in the images right away.
                pending = getattr(getattr(self.app, "library", None), "first_scan_pending", None)
                cold = pending is not None and pending() is not None
                self._budget = 0.0 if cold else ART_BUDGET_S
            entries = fn()
            ctx = self.wiring.sources
            if name and ctx is not None:
                if name == self._first_source:
                    self._note_places(ctx)
                self._log_warnings(ctx, name)
                if name in getattr(ctx, "failed", ()):
                    from .library.index import SourceSkipped
                    raise SourceSkipped("%s couldn't be read right now" % name)
            self.dress(entries)
            self._dress_absent(entries)
            return entries
        return load

    def _dress_absent(self, entries: list) -> None:
        """Entries that the source no longer reports (absent disk) skip dress; those that lost
        their image (e.g. change of the cover source) go into the art thread's queue."""
        library = getattr(self.app, "library", None)
        if self.wiring.art is None or library is None:
            return
        fresh = {e.id for e in entries}
        try:
            for entry in library.entries():
                if entry.kind == "game" and entry.id not in fresh and not entry.art and not entry.available:
                    self.worker.resolve_later(self._titled(entry), order=-float(entry.last_played or 0))
        except Exception:
            _log.exception("Art for absent entries")

    def _note_places(self, ctx: Any) -> None:
        """Games disk and home in resolved spelling (in the scan thread: realpath
        touches the disk). lib.get uses it to shorten paths to "Games disk/..." and "~/..."."""
        places = {}
        for key in ("games_disk", "home"):
            value = getattr(ctx, key, None)
            if isinstance(value, str) and value:
                try:
                    places[key] = os.path.realpath(value)
                except OSError:
                    places[key] = value
        self._places = places

    def _log_warnings(self, ctx: Any, name: str) -> None:
        mine = tuple(w for w in list(getattr(ctx, "warnings", ())) if w.startswith(name + ": "))
        if mine == self._warned.get(name, ()):
            return                                  # same as in the last run: do not repeat
        self._warned[name] = mine
        for text in mine:
            _log.warning("Library: %s", text)
        if not mine:
            _log.info("Library: source %s no longer reports warnings", name)

    def dress(self, entries: list) -> None:
        """In the scan thread: images and location of the saves for each entry. Resolution uses
        the own name (_titled), the image ends up on the source's entry."""
        library = getattr(self.app, "library", None)
        for entry in entries:
            self._saves(entry)
            if self.wiring.art is None:
                continue
            known = library.get(entry.id) if library is not None else None
            if self._budget <= 0:
                # Budget used up: show the last known image, the art thread fills in later
                if known is not None and isinstance(known.art, dict):
                    entry.art = dict(known.art)
                stamp = (known.last_played if known is not None else entry.last_played) or 0
                self.worker.resolve_later(self._titled(entry), order=-float(stamp))
                continue
            started = time.monotonic()
            try:
                entry.art = self.resolve_art(self._titled(entry))
            except Exception:
                _log.exception("Art for %s", entry.id)
            spent = time.monotonic() - started
            if spent > ART_WARM_S:
                self._budget -= spent

    def dress_one(self, entry: Any) -> None:
        """A single new entry (archive install): immediately with images, without budget."""
        self._saves(entry)
        if self.wiring.art is None:
            return
        try:
            entry.art = self.resolve_art(self._titled(entry))
        except Exception:
            _log.exception("Art for %s", entry.id)

    def _titled(self, entry: Any) -> Any:
        """The entry of a source with the own name (E90), as the art thread gets it from the
        index: placeholders and the images' memo hang on the title. With the source's name
        the tile showed the old name, and every switch between scan and art thread
        regenerated the images and deleted those of the other variant (E99)."""
        titled = getattr(getattr(self.app, "library", None), "with_own_title", None)
        if titled is None:
            return entry
        try:
            return titled(entry)
        except Exception:
            _log.exception("own name for %s", getattr(entry, "id", "?"))
            return entry

    def renamed(self, entry: Any) -> None:
        """After lib.rename (main loop, hook LibraryIndex.on_rename): resolve the images with the new
        name (placeholders carry it) and, if the game can be fetched, search the network with the
        new name. The note of the last search (after "no match" a 7-day block) applied
        to the old name; the art thread deletes it before the fetch, a remembered match choice stays
        (E90/E99)."""
        if self.wiring.art is None:
            return
        self.worker.resolve_later(entry, order=float("-inf"))
        from .library import describe
        if describe.fetchable(entry):
            self.worker.fetch_auto(entry.id, new=True, order=float("-inf"), forget=True)

    def resolve_art(self, entry: Any) -> dict:
        """Images of an entry from local sources. Blocking (cold 0.1 to 0.3 s)."""
        resolver = self.wiring.art
        grid = self._grid(entry)
        art = resolver.resolve(entry) if grid is None else resolver.resolve(entry, grid)
        self._check_roots(art)
        return _stamped(art)

    def _grid(self, entry: Any) -> dict | None:
        """Images from Steam's grid folder for this entry (None = the resolver searches itself)."""
        if entry.kind == "app":
            return None
        if entry.source == "steam":
            if entry.detail.get("shortcut"):
                art = entry.detail.get("steam_art")
                return dict(art) if isinstance(art, dict) else {}
            return None
        return None                                 # no images from the Steam client's shortcuts.vdf and grid folder

    def _check_roots(self, art: Any) -> None:
        """What the page is to load must lie under paths.art_roots() (ui/host.py does not
        serve it otherwise). Once to the log, so it stands out when merging."""
        if self._outside_warned or not isinstance(art, dict):
            return
        if self._art_roots is None:
            self._art_roots = [r.rstrip(os.sep) + os.sep for r in paths.art_roots()]
        for url in art.values():
            path = _art_path(url)
            if not path or path.startswith(tuple(self._art_roots)):
                continue                            # the resolver returns resolved paths
            if not paths.is_under(path, paths.art_roots()):
                self._outside_warned = True
                _log.warning("Image outside the allow list paths.art_roots(): %s", path)
                return

    def _saves(self, entry: Any) -> None:
        """Where are the saves (the prefix)? A few stat calls via the launchers."""
        if entry.source not in ("proton", "local") or self._launch_ctx_failed:
            return
        try:
            from .launch import builders
            # The launchers' context (wiring.launch), so the same folder comes out here
            # as at launch; if it does not (yet) exist, an own one with the same places
            launch_ctx = getattr(self.wiring, "launch", None)
            if launch_ctx is None:
                if self._launch_ctx is None:
                    ctx = self.wiring.sources
                    self._launch_ctx = builders.LaunchContext(
                        config=getattr(self.wiring, "config", None) or self.app.config,
                        data_dir=paths.data_dir(), state_dir=paths.state_dir(), app_dir=paths.app_dir(),
                        home=ctx.home if ctx is not None else paths.home(), run_read=_read3)
                launch_ctx = self._launch_ctx
            info = builders.prefix_info(entry, launch_ctx)
        except Exception:
            self._launch_ctx_failed = True          # no second attempt per entry
            _log.exception("Location of the saves cannot be determined")
            return
        if isinstance(info, dict) and info.get("path"):
            entry.detail["saves"] = {"path": str(info["path"]), "mode": str(info.get("mode") or ""),
                                     "pending": bool(info.get("adopt"))}

    # ------------------------------------------------------------ Main loop: changes
    def apply_art(self, arts: dict) -> None:
        library = self.app.library
        try:
            changed = library.update_art(arts)
        except Exception:
            _log.exception("Adding images")
            return
        if changed:
            self.app.rpc.emit("lib.changed", {"ids": changed, "reason": "art"})

    def show_progress(self, done: int, total: int, title: str, finished: bool) -> None:
        self.app.rpc.emit("art.progress", {"done": done, "total": total, "title": title,
                                           "finished": finished})
        self.app.state.update(art_job=None if finished else {"done": done, "total": total})

    def bulk_finished(self, bulk: _Bulk) -> None:
        text = bulk.summary()
        _log.info("Loading images: %s (%d entries)", text, bulk.total)
        self.post(lambda: self.app.notify.push("Images downloaded" if not bulk.offline
                                               else "Images not downloaded", text, icon="info"))

    def library_changed(self) -> None:
        """Index observer (main loop): every new entry straight into the queue."""
        try:
            entries = self.app.library.entries()
        except Exception:
            _log.exception("Reading the library")
            return
        for entry in entries:
            if entry.id in self._seen:
                continue
            self._seen.add(entry.id)
            if entry.kind == "game":
                # entries created after the start first (E34: without waiting for the next start)
                self.worker.fetch_auto(entry.id, new=self._ready, order=-float(entry.last_played or 0))

    def front_changed(self) -> None:
        try:
            quiet = self.app.focus.foreground is not None
        except Exception:
            quiet = False
        if quiet != self.worker.quiet:
            self.worker.quiet = quiet
            self.worker.wake()

    def proc_changed(self, running: Any, what: str) -> None:
        if what == "exited":
            # prefix import, play time: re-read what changes with a launch
            try:
                self.app.library.rescan()
            except Exception:
                _log.exception("Rescan after the game ended")

    def ready(self) -> None:
        """After the ready signal (main loop): now the art thread may use the network."""
        self._ready = True
        self.worker.auto_open = True
        self.worker.wake()
        self.bg(self._read_default_proton)

    def stop(self) -> None:
        """Hook for wiring.stop(): returns immediately."""
        self.worker.stop()
        cancel = getattr(self.wiring.art, "cancel", None)
        if cancel is not None:
            try:
                cancel()                            # a fetch that is currently hanging on the network aborts
            except Exception:
                _log.exception("Aborting the image fetch")

    def _read_default_proton(self, *_args: Any) -> None:
        try:
            from . import wiring_settings
            value = str(wiring_settings.resolve_proton(self.app) or "")
        except Exception:
            return                                  # part missing or cannot do it (yet)
        self.default_proton = value

    def describe_env(self) -> dict:
        """For lib.get (library/describe.py). Only values from memory."""
        cfg = self.app.config
        ctx = self.wiring.sources
        has_art = self.wiring.art is not None
        return {
            "games_disk": self._places.get("games_disk") or getattr(ctx, "games_disk", "") or "",
            "home": self._places.get("home") or getattr(ctx, "home", "") or "",
            "default_proton": self.default_proton,
            "globals": {"fsr4": bool(cfg.get("games.fsr4", True)), "hdr": bool(cfg.get("games.hdr", True)),
                        "pad_auto": bool(cfg.get("games.pad_auto", True)),
                        "freeze": bool(cfg.get("games.freeze", True))},
            "art": has_art,
            "fetch": has_art and self.worker.allow_net and bool(cfg.get(CFG_FETCH, True)),
            "delete": getattr(self.wiring, "installer", None) is not None,
            "games_root": self._games_root(),
        }

    def _games_root(self) -> str:
        """Games folder of the installer, only from the setting (E99, describe.deletable); "" = unknown."""
        try:
            from . import wiring_install
            return str(wiring_install.games_root(self.app) or "")
        except Exception:
            return ""

    # ------------------------------------------------------------ RPC
    def need(self, params: dict, art: bool = True) -> Any:
        entry = self.app.library.get(str(params.get("id", "")))
        if entry is None:
            raise RpcError(TEXT_NO_ENTRY, "NotFound")
        if art and self.wiring.art is None:
            raise RpcError(TEXT_NO_ART, "NoArt")
        return entry

    def refresh_art(self, entry: Any) -> None:
        """After a custom image choice: resolve again immediately (called in the worker thread)."""
        if entry.source == "fixture":
            # Test entries bring their images from their file: re-read
            self.post(lambda: self.app.library.rescan())
            return
        try:
            art = self.resolve_art(entry)
        except Exception:
            _log.exception("Art for %s", entry.id)
            return
        self.post(self.apply_art, {entry.id: art})

    def register_art_rpc(self) -> None:
        """lib.setArt {id, kind, path} and lib.resetArt {id} (E27)."""
        app = self.app
        if self._art_rpc_done:
            return
        self._art_rpc_done = True

        def set_art(params: dict) -> dict:
            from .library import art as art_mod
            entry = self.need(params)
            path = str(params.get("path") or "")
            # only files from where the file picker can also reach (and already known images)
            if not path or not os.path.isabs(path) or not os.path.isfile(path) \
                    or not paths.is_under(path, paths.browse_roots() + paths.art_roots()):
                raise RpcError("This image isn't in an allowed location.", "BadPath")
            try:
                self.wiring.art.set_user_art(entry.id, str(params.get("kind") or ""), path)
            except art_mod.ArtError as e:
                raise RpcError(str(e), "ArtFailed") from None
            self.refresh_art(entry)
            return {"ok": True}

        def reset_art(params: dict) -> dict:
            entry = self.need(params)
            resolver = self.wiring.art
            removed = int(resolver.clear_user_art(entry.id))
            forget = getattr(resolver, "clear_choice", None)
            if forget is not None:
                forget(entry.id)                    # also the hand-picked match
            cleared = int(resolver.clear_cache(entry.id))
            self.refresh_art(entry)
            # then fetch fresh from the network if that is allowed (result arrives as lib.changed)
            fetching = self.fetch_possible() is None and entry.kind == "game"
            if fetching:
                self.worker.fetch_now(entry.id)
            return {"ok": True, "removed": removed, "cleared": cleared, "fetching": fetching}

        app.rpc.register("lib.setArt", lambda p: self.bg(set_art, p))
        app.rpc.register("lib.resetArt", lambda p: self.bg(reset_art, p))

    def fetch_possible(self) -> str | None:
        """None if images may be loaded from the network; otherwise the reason as a sentence."""
        if self.wiring.art is None:
            return TEXT_NO_ART
        if not self.worker.allow_net:
            return TEXT_TEST_MODE
        if not bool(self.app.config.get(CFG_FETCH, True)):
            return TEXT_FETCH_OFF
        return None

    def register_fetch_rpc(self) -> None:
        """lib.fetchArt, lib.artCandidates, lib.artPreview, lib.artBrowse (E34)."""
        app = self.app

        def fetch_art(params: dict) -> Any:
            if not params.get("id"):
                return fetch_all_art(app, force=bool(params.get("force")))
            entry = self.need(params)
            why = self.fetch_possible()
            if why is not None:
                return {"ok": False, "status": "disabled", "message": why}
            candidate = params.get("candidate")
            if candidate is None:
                return self.worker.fetch_now(entry.id)
            if not isinstance(candidate, dict):
                raise RpcError("This result is invalid.", "BadCandidate")
            # Only what the last search returned for this entry, and namely its
            # own object: the page only states which match is meant.
            known = next((c for c in self._candidates.get(entry.id, [])
                          if isinstance(c, dict) and c.get("source") == candidate.get("source")
                          and c.get("ref") == candidate.get("ref")), None)
            if known is None:
                raise RpcError("This result is no longer valid. Please search again.",
                               "BadCandidate")
            return self.worker.fetch_candidate(entry.id, known)

        def candidates(params: dict) -> dict:
            entry = self.need(params)
            why = self.fetch_possible()
            if why is not None:
                raise RpcError(why, "NoNet")
            search = getattr(self.wiring.art, "candidates", None)
            if search is None:
                raise RpcError(TEXT_NO_ART, "NoArt")
            query = str(params.get("query") or "").strip() or None
            found = search(entry, query=query)
            found = [c for c in (found or []) if isinstance(c, dict)]
            self._candidates[entry.id] = found
            for cand in found:
                self._check_roots({"thumb": cand.get("thumb")})
            return {"candidates": found}

        def preview(params: dict) -> dict:
            from .library import artbrowse
            if self.wiring.art is None:
                raise RpcError(TEXT_NO_ART, "NoArt")
            path = str(params.get("path") or "")
            if not artbrowse.allowed_image(path, paths.browse_roots()):
                raise RpcError("This image isn't in an allowed location.", "BadPath")
            make = getattr(self.wiring.art, "preview", None)
            url = make(path) if make is not None else None
            if not url:
                raise RpcError("The file isn't a readable image.", "ArtFailed")
            self._check_roots({"preview": url})
            return {"url": url}

        def browse(params: dict) -> dict:
            from .library import artbrowse
            roots = paths.browse_roots()
            if params.get("roots") or ("path" in params and not params.get("path")):
                return artbrowse.list_images(None, roots)
            path = params.get("path") or artbrowse.start_dir(roots)
            return artbrowse.list_images(path, roots)

        app.rpc.register("lib.fetchArt", fetch_art)
        app.rpc.register("lib.artCandidates", lambda p: self.bg(candidates, p))
        app.rpc.register("lib.artPreview", lambda p: self.bg(preview, p))
        app.rpc.register("lib.artBrowse", lambda p: self.bg(browse, p))


# Custom and downloaded images keep their file name when they are replaced
_SAME_NAME = ("user-", "fetch-")


def _stamped(art: Any) -> Any:
    """Images that are replaced under an unchanged name (user-<art>, fetch-<art>) and that
    the resolver passes through unchanged get their timestamp appended as ?v=: the
    WebView would otherwise keep the old image in its cache for up to ten minutes (ui/host.py
    strips the query when serving)."""
    if not isinstance(art, dict):
        return art
    for key, url in list(art.items()):
        path = _art_path(url)
        if not path or "?" in url or not os.path.basename(path).startswith(_SAME_NAME):
            continue
        try:
            art[key] = "%s?v=%x" % (url, os.stat(path).st_mtime_ns)
        except OSError:
            pass
    return art


def _art_path(url: Any) -> str | None:
    """Path behind a couch://art/ address (like library/art.art_path), otherwise None."""
    prefix = "couch://art/"
    if not isinstance(url, str) or not url.startswith(prefix):
        return None
    from urllib.parse import unquote
    path = unquote(url[len(prefix):].split("?", 1)[0].split("#", 1)[0])
    return path if path.startswith("/") else None


# ====================================================================== Hooking in
def _part(app: Any) -> LibraryPart | None:
    wiring = getattr(app, "wiring", None)
    part = getattr(wiring, "library_part", None)
    return part if part is not None else _PARTS.get(id(app))


def setup(wiring: Any) -> LibraryPart:
    """From Wiring._library: context, art resolver, sources. Raises if the sources cannot
    be registered (Wiring.run notes that and lets the rest start)."""
    part = LibraryPart(wiring)
    wiring.library_part = part
    _PARTS[id(wiring.app)] = part
    wiring.sources = part.make_context()
    part.allow_steam_art()
    try:
        wiring._make_art()
    except Exception:
        _log.exception("Library art: resolver does not start, tiles stay without images")
    part.register_sources()
    return part


def register_art_rpc(wiring: Any) -> None:
    """For Wiring._art_rpc: lib.setArt and lib.resetArt."""
    part = getattr(wiring, "library_part", None)
    if part is not None:
        part.register_art_rpc()


def with_art(wiring: Any, fn: Callable[[], list]) -> Callable[[], list]:
    """A source function that gives its entries their images (LibraryPart.wrap); without the
    library part, fn itself."""
    part = getattr(wiring, "library_part", None)
    if part is None:
        return fn
    return part.wrap(fn)


def extend(wiring: Any) -> None:
    """Hooks in everything that goes beyond registering the sources. Each step on its own:
    an error here must prevent neither Home nor the other parts from starting."""
    app = wiring.app
    part = getattr(wiring, "library_part", None)
    if part is None:
        # Wiring._library failed or did not run: catch up as much as possible
        try:
            part = setup(wiring)
        except Exception:
            _log.exception("Library: sources cannot be registered")
            part = getattr(wiring, "library_part", None)
            if part is None:
                try:
                    part = LibraryPart(wiring)
                    wiring.library_part = part
                    _PARTS[id(app)] = part
                except Exception:
                    _log.exception("Library: part cannot be created")
                    return

    def step(name: str, fn: Callable[[], Any]) -> None:
        try:
            fn()
        except Exception:
            _log.exception("Library: %s", name)

    library = getattr(app, "library", None)
    step("Defaults", lambda: app.config.add_defaults(dict(DEFAULTS)))
    step("Details for lib.get", lambda: setattr(library, "describe_env", part.describe_env))
    step("switched-off sources", lambda: setattr(library, "inactive_sources", part.inactive_sources))
    step("RPC lib.setArt", part.register_art_rpc)
    step("RPC lib.fetchArt", part.register_fetch_rpc)
    step("Library observer", lambda: library.on_change(part.library_changed))
    step("Rename observer", lambda: library.on_rename(part.renamed))
    step("Foreground observer", lambda: app.focus.on_change(part.front_changed))
    step("Apps observer", lambda: app.procs.on_change(part.proc_changed))
    step("Settings watcher", lambda: (
        app.config.on_change(CFG_FETCH, lambda key, value: part.worker.wake()),
        app.config.on_change("games.proton", lambda key, value: part.bg(part._read_default_proton))))
    step("Status", lambda: app.state.update(art_job=None))
    step("known entries", part.library_changed)
    step("Haken", lambda: (wiring.after_ready.append(part.ready),
                           wiring.shutdown_hooks.append(part.stop)))
    step("Images thread", part.worker.start)

    def account_online() -> None:
        from .library import aurelia as aurelia_lib
        aurelia_lib._CACHE.clear()          # account and libraries remembered while the account was offline
        library.rescan()
    hooks = getattr(wiring, "account_online_hooks", None)
    step("Account observer", lambda: hooks.append(account_online) if isinstance(hooks, list) else None)


# ====================================================================== for the other parts
def _need_part(app: Any) -> LibraryPart:
    part = _part(app)
    if part is None:
        raise RuntimeError("The library isn't hooked up")
    return part


def add_local_record(app: Any, record: dict) -> str | None:
    """Insert OR replace a record of the archive installer (same id). Returns the
    entry ID; None for ROM installs and unusable records (then only a rescan happens:
    the game shows up via the emulator source). Blocking (FSR scan, images):
    call in the worker thread. library.json is written only by the index (E28)."""
    from .library import local as local_mod
    part = _need_part(app)
    ctx = part.wiring.sources
    entry = local_mod.record_to_entry(ctx, record) if ctx is not None and isinstance(record, dict) else None
    if entry is None:
        _log.info("Install without own entry (%s), re-reading the library",
                  record.get("platform") if isinstance(record, dict) else "?")
        part.post(lambda: app.library.rescan())
        return None
    part.dress_one(entry)
    part.call(app.library.add_local, entry)
    return entry.id


def get_local_record(app: Any, entry_id: str) -> dict | None:
    """The record (library/local.py) of an own archive game, or None."""
    from .library import local as local_mod
    entry = app.library.get(entry_id) if isinstance(entry_id, str) else None
    if entry is None or entry.source != "local":
        return None
    return local_mod.entry_to_record(entry)


def remove_local(app: Any, entry_id: str) -> bool:
    """Remove an own entry from the library (files stay; only the installer deletes them)."""
    part = _part(app)
    if part is None:
        return bool(app.library.remove_local(entry_id))
    return bool(part.call(app.library.remove_local, entry_id))


def local_entries(app: Any) -> list[dict]:
    """[{id, title, install_dir, exe, path}] of the archive games (path = install_dir, as the
    storage page expects it)."""
    out = []
    for entry in app.library.entries():
        if entry.source != "local" or not entry.id.startswith("local:"):
            continue
        folder = str(entry.detail.get("install_dir") or "")
        out.append({"id": entry.id, "title": entry.title, "install_dir": folder,
                    "exe": str(entry.detail.get("exe") or ""), "path": folder})
    return out


def game_dirs(app: Any) -> list[dict]:
    """[{id, title, path, source}] of all games with a known folder (emulator games without an
    own folder with their file). Purely from memory."""
    from .library import describe
    out = []
    for entry in app.library.entries():
        if entry.kind != "game":
            continue
        path = describe.location(entry)
        if not path or not os.path.isabs(path):
            continue
        out.append({"id": entry.id, "title": entry.title, "path": path, "source": entry.source})
    return out


def steam_account(app: Any) -> dict:
    """{name, logged_in, logged_in_hint, offline_mode, account_id, last_login}. Blockierend."""
    from .library import steam
    part = _part(app)
    ctx = part.wiring.sources if part is not None else None
    return steam.steam_account(ctx) if ctx is not None else {}


def emudeck_info(app: Any) -> dict:
    """{installed, path, emulation_dir, roms_dir, available, systems: [{id, label, count, …}]}.
    Blockierend."""
    from .library import emulators
    part = _part(app)
    ctx = part.wiring.sources if part is not None else None
    return emulators.emudeck_info(ctx) if ctx is not None else {}


def rescan(app: Any) -> Future:
    """Re-read the library. From any thread; the Future completes in the main loop."""
    part = _part(app)
    if part is None:
        return app.library.rescan()
    return part.call(app.library.rescan)


def fetch_all_art(app: Any, force: bool = False) -> dict:
    """Load covers and backgrounds for all games in the background (E34).
    -> {started, total, message}. Progress: event art.progress {done, total, title,
    finished} and sys.state art_job {done, total} | None; a notification at the end."""
    part = _part(app)
    if part is None:
        return {"started": False, "total": 0, "message": "The Library isn't ready yet."}
    why = part.fetch_possible()
    if why is not None:
        return {"started": False, "total": 0, "message": why}
    from .library import describe
    entries = [e for e in app.library.entries() if describe.fetchable(e)]
    entries.sort(key=lambda e: -(e.last_played or 0))
    if not entries:
        return {"started": False, "total": 0, "message": "There are no games to download artwork for."}
    part.worker.start()
    bulk = part.worker.fetch_all([e.id for e in entries], force=bool(force))
    if bulk is None:
        running = part.worker.bulk
        return {"started": False, "total": running.total if running else 0,
                "message": "Images are already downloading."}
    return {"started": True, "total": bulk.total,
            "message": "Downloading images for %s." % _plural(bulk.total, "game", "Games")}
