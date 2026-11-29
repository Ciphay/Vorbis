"""Wiring, part "settings": settings, sound, performance, display, network, system update and
everything of it that appears in sys.state (blueprint E21, E22, E23, E32, E42).

wiring.py calls the functions here from its methods (_ui_settings, _perf, _audio, _settings,
_state, started …; each one guarded individually) and extend(wiring) at the end. Other parts call
resolve_proton(app).

What applies here:
- Nothing blocking in the main loop. Sound and performance each have their own
  worker thread (lane): their jobs run in order and never wait behind long
  jobs of the shared pool (loading images, searching for updates). That way the
  volume keys respond immediately, and "app in front / Home in front" reaches Gamescope in the right
  order.
- Code of the settings areas NEVER runs in the main loop, not even from timers
  (OffMainScheduler). The areas hold locks while they wait on the main loop via the proxies
  (wiring.gs, wiring.config); if the same code ran there too,
  both would stall until the supervisor considers the Home dead.
- Other parts (wiring_library, wiring_install, wiring_launch) are accessed only at call time.
  If they are missing, there is a substitute or a German sentence, never a crash.
- Everything that writes goes through system.run_write (wiring.write3); in test mode nothing runs
  against the real system, not even the search for updates.
"""
from __future__ import annotations

import importlib
import os
import queue
import re
import subprocess
import threading
import time
from concurrent.futures import Future
from types import SimpleNamespace
from typing import Any, Callable

from . import log, paths, sinknote
from . import wiring as wiring_mod
from .rpc import RpcError

_log = log.get("wiring.settings")

STATE_TICK_S = 60.0             # re-read HDR state; sound and network only if their observer is missing
SIZE_SETTLE_S = 3.0             # the root size must stay this long (like gs/focus.py, finding 19)
NET_DEBOUNCE_S = 1.0            # nmcli monitor reports a change in several lines
UPDATE_FIRST_S = 45.0           # daily update search: only once startup is over
UPDATE_AGAIN_S = 6 * 3600.0     # afterwards check every few hours whether another day has passed
UPDATE_RESUME_S = 60.0          # after waking up: the network is back by then (E99)
LOGIND_FRESH_S = 30.0           # locks at logind: the read state may be this old, then re-read
LOGIND_STALE_S = 120.0          # older: unknown, sleep mode waits one beat for the new state
PROTON_CACHE_S = 30.0
GENERIC_ERROR = "That didn't work."
UNAVAILABLE = "That's not available right now."
_MAC = re.compile(r"^[0-9A-Fa-f]{2}(:[0-9A-Fa-f]{2}){5}$")

read3 = wiring_mod.read3
write3 = wiring_mod.write3


# ================================================================ Tools
class Lane:
    """A worker thread of its own that handles its jobs in order. submit() returns
    a Future (like app.background); the thread is created at the first job and rests otherwise."""

    def __init__(self, name: str):
        self.name = name
        self._queue: queue.SimpleQueue = queue.SimpleQueue()
        self._lock = threading.Lock()
        self._thread: threading.Thread | None = None
        self._closed = False

    def submit(self, fn: Callable, *args: Any, **kwargs: Any) -> Future:
        fut: Future = Future()
        with self._lock:
            if self._closed:
                fut.set_exception(RuntimeError("Home is closing"))
                return fut
            self._queue.put((fut, fn, args, kwargs))
            if self._thread is None:
                self._thread = threading.Thread(target=self._run, name=self.name, daemon=True)
                self._thread.start()
        return fut

    def _run(self) -> None:
        while True:
            item = self._queue.get()
            if item is None:
                return
            fut, fn, args, kwargs = item
            if fut.set_running_or_notify_cancel():
                try:
                    fut.set_result(fn(*args, **kwargs))
                except BaseException as e:      # goes to whoever waits on the Future
                    fut.set_exception(e)
            # The resting thread would otherwise hold job and Future along with callbacks until the next
            # job stuck (like system.Pool, crash analysis H1, E99)
            item = fut = fn = args = kwargs = None

    def close(self) -> None:
        with self._lock:
            if self._closed:
                return
            self._closed = True
            self._queue.put(None)


class OffMainScheduler:
    """Scheduler for the sound service and settings areas: the clock belongs to the base scheduler (GLib in the
    Home, a fake clock in tests), but the callback always runs in a worker thread
    (see module header). Errors of a callback are in the log."""

    def __init__(self, base: Any):
        self.base = base
        self.closed = False             # the Home ends: expired timers do nothing any more

    def later(self, seconds: float, fn: Callable[[], None]) -> Any:
        return self.base.later(seconds, lambda: None if self.closed else self.background(fn))

    def cancel(self, handle: Any) -> None:
        if handle is not None:
            self.base.cancel(handle)

    def background(self, fn: Callable[[], None]) -> None:
        def run() -> None:
            try:
                fn()
            except Exception:
                _log.exception("Background work %r", fn)
        self.base.background(run)


class NetWatch:
    """`nmcli monitor` as a child of its own (read only): every line means something changed on
    the network. The wiring then re-reads the state (debounced)."""

    ARGV = ["env", "LC_ALL=C", "nmcli", "monitor"]

    def __init__(self, on_event: Callable[[], None], popen: Callable = subprocess.Popen):
        self._on_event = on_event
        self._popen = popen
        self._proc: Any = None
        self._thread: threading.Thread | None = None
        self._stopped = False

    def start(self) -> bool:
        if self._proc is not None or self._stopped:
            return self._proc is not None
        try:
            self._proc = self._popen(list(self.ARGV), stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                                     stdin=subprocess.DEVNULL, text=True)
        except OSError as e:
            _log.warning("nmcli monitor does not start (%s): network is polled regularly", e)
            return False
        self._thread = threading.Thread(target=self._loop, args=(self._proc,), name="couch-net", daemon=True)
        self._thread.start()
        return True

    def alive(self) -> bool:
        proc = self._proc
        return proc is not None and proc.poll() is None

    def stop(self) -> None:
        self._stopped = True
        proc, self._proc = self._proc, None
        if proc is not None:
            try:
                proc.terminate()                # only our own child, via its Popen object
            except OSError:
                pass

    def _loop(self, proc: Any) -> None:
        try:
            for line in proc.stdout:
                if line.strip() and not self._stopped:
                    self._on_event()
        except Exception:
            _log.exception("nmcli monitor")


# ================================================================ State of this part
class Part:
    """What this part holds over the runtime; hangs on the Wiring as wiring.settings_part.

    For tests the following can be plugged into the Wiring object beforehand: _scheduler (base scheduler),
    lane_factory (instead of Lane), popen (instead of wiring._popen_bound), extra_overrides (dict that
    supplements deps.extra of the settings areas)."""

    def __init__(self, wiring: Any):
        self.wiring = wiring
        base = getattr(wiring, "_scheduler", None)
        if isinstance(base, OffMainScheduler):
            self.scheduler = base
        else:
            if base is None:
                from .settings import tree as settings_tree
                base = settings_tree.GLibScheduler()
            self.scheduler = OffMainScheduler(base)
        wiring._scheduler = self.scheduler       # one scheduler for everything in this part
        make_lane = getattr(wiring, "lane_factory", None) or Lane
        self.audio_lane = make_lane("couch-audio")
        self.perf_lane = make_lane("couch-perf")
        self.popen: Callable = getattr(wiring, "popen", None) or wiring_mod._popen_bound
        self.volume = {"level": 0, "muted": False, "sink": ""}
        self.volume_pending = False
        self.res_apps: set[int] = set()         # apps for which a game resolution of their own applies
        self.muted: dict[int, list[str]] = {}   # app -> audio streams muted by us (sound thread only)
        self.bg_muted: dict[int, list[str]] = {}    # app -> streams muted because the app is not in front (sound thread only)
        self.bg_pending = False                 # a pass of mute_background is already queued
        self.bg_last = None                     # last "no stream found" line, so the log does not repeat it
        self.net: NetWatch | None = None
        self.net_timer: Any = None
        self.size_timer: Any = None
        self.tick_timer: Any = None
        self.update_timer: Any = None
        self.update_armed = False               # daily system search is running (update_arm after the ready signal)
        self.resume_timer: Any = None
        self.lock = threading.Lock()
        self.closed = False
        self.proton_cache: tuple | None = None
        self.proton_builds: list[dict] = []     # choice per game (lib.get.choices.proton)
        self.proton_builds_at = -1e9
        self.proton_builds_pending = False

    def close(self) -> None:
        """At the end of the Home: release timers, observers and our own threads."""
        self.closed = True
        for name in ("net_timer", "size_timer", "tick_timer", "update_timer", "resume_timer"):
            handle = getattr(self, name)
            setattr(self, name, None)
            try:
                self.scheduler.cancel(handle)
            except Exception:
                _log.exception("Timer %s", name)
        # A running HDR/VRR trial period can no longer be confirmed by anyone: revert it right away,
        # before the timers fall silent (otherwise it would stay on until the next start)
        tree = getattr(self.wiring, "tree", None)
        display = tree.area("display") if tree is not None else None
        if display is not None and hasattr(display, "cancel_trials"):
            try:
                display.cancel_trials()
            except Exception:
                _log.exception("Ending trial periods")
        # Likewise "Bluetooth off": otherwise a Bluetooth pad would stay dead (marker stays on failure)
        accessories = tree.area("accessories") if tree is not None else None
        if accessories is not None and hasattr(accessories, "end_trial"):
            try:
                accessories.end_trial()
            except Exception:
                _log.exception("Ending Bluetooth trial period")
        self.scheduler.closed = True
        if self.net is not None:
            self.net.stop()
        self.audio_lane.close()
        self.perf_lane.close()


def part(wiring: Any) -> Part:
    p = getattr(wiring, "settings_part", None)
    if p is None:
        p = Part(wiring)
        wiring.settings_part = p
    return p


def _late(module: str, name: str) -> Callable | None:
    """Function of another part (wiring_<module>.<name>), fetched only at call time.
    None if the part or the function does not (yet) exist."""
    full = "%s.wiring_%s" % (__package__, module)
    try:
        mod = importlib.import_module(full)
    except ModuleNotFoundError as e:
        if e.name == full:
            return None
        _log.exception("Part %s cannot be loaded", module)
        return None
    except Exception:
        _log.exception("Part %s cannot be loaded", module)
        return None
    fn = getattr(mod, name, None)
    return fn if callable(fn) else None


def _settings_error(text: str) -> Exception:
    from .settings.rows import SettingsError
    return SettingsError(text)


# ================================================================ Settings for the page
def ui_percent(raw: Any) -> int:
    """audio.ui_volume is stored as a fraction 0..1; tolerate older percent values."""
    if isinstance(raw, bool) or not isinstance(raw, (int, float)):
        return 60
    return int(round(max(0.0, min(100.0, raw * 100 if raw <= 1 else raw))))


def ui_state(config: Any) -> dict:
    """sys.state.ui: what the page evaluates itself (sounds, motion, text size, clock, background,
    display area, design)."""
    from .settings.accessibility import nearest_scale
    from .settings.display import area_percent
    from .settings.audio import ui_pack
    from . import themes
    return {"sounds": bool(config.get("audio.ui_sounds", True)),
            "soundVolume": ui_percent(config.get("audio.ui_volume", 0.6)),
            "soundPack": ui_pack(config),
            "reduceMotion": bool(config.get("ui.reduce_motion", False)),
            "scale": nearest_scale(config.get("ui.scale", 1.0)),
            "clock24h": bool(config.get("ui.clock_24h", True)),
            "liveBackground": bool(config.get("ui.live_background", True)),
            "intro": bool(config.get("ui.intro", True)),
            "theme": str(config.get("ui.theme", "") or ""),
            "themeCss": themes.css_for(config.get("ui.theme", "")),
            "areaScale": area_percent(config.get("display.area_scale", 100))}


def push_ui(wiring: Any) -> None:
    app = wiring.app
    wiring.main.post(lambda: app.state.update(ui=ui_state(app.config)))


def ui_settings(wiring: Any) -> None:
    """Each of these settings has exactly one key (E22); on every change
    sys.state.ui is sent out again."""
    cfg = wiring.app.config
    for prefix in ("audio.ui_", "ui.", "display.area_scale"):
        cfg.on_change(prefix, lambda key, value: push_ui(wiring))


# ================================================================ Performance
def setup_perf(wiring: Any) -> None:
    from .perf import PerfService
    app, p = wiring.app, part(wiring)
    test = paths.test_mode()
    # The performance overlay's file belongs to the session. In test mode never touch the real one:
    # only a file in the own runtime folder applies there (if a test creates it).
    mango = os.path.join(paths.run_dir(), "mangoapp.conf") if test else None
    perf = PerfService(wiring.config, wiring.gs, mango_config_path=mango, run_write=write3,
                       apply_display=lambda: wiring.main.call(app.focus.apply_session_defaults),
                       environ={} if test else None)
    wiring.perf = perf

    def perf_set(params: dict) -> dict:
        wanted = {k: params[k] for k in ("overlay", "fpsLimit", "resolution", "fontScale")
                  if params.get(k) is not None}
        try:
            return perf.set(**wanted)
        except ValueError as e:
            raise RpcError(str(e), "BadValue") from None

    # both via the performance thread: gamescopectl is a subprocess, and the order
    # relative to the focus changes must be right
    app.rpc.register("perf.get", lambda params: p.perf_lane.submit(perf.get))
    app.rpc.register("perf.set", lambda params: p.perf_lane.submit(perf_set, params))

    def check_fps(value: int) -> int:
        # per game the same list applies as in the Control Center: only divisors of the refresh rate (E23)
        if value and value not in perf.fps_choices():
            raise ValueError("This frame rate limit doesn't work with %d Hz." % perf.refresh_rate())
        return value
    validators = getattr(app.library, "option_validators", None)
    if isinstance(validators, dict):
        validators["fps_limit"] = check_fps
    app.focus.on_change(getattr(wiring, "_front_changed", None) or (lambda: front_changed(wiring)))
    app.procs.on_change(getattr(wiring, "_proc_changed", None)
                        or (lambda running, what: proc_changed(wiring, running, what)))
    wiring.after_ready.append(lambda: perf_start(wiring))


def _perf_job(wiring: Any, fn: Callable, *args: Any) -> Future:
    def run() -> None:
        try:
            fn(*args)
        except Exception:
            _log.exception("Applying performance values")
    return part(wiring).perf_lane.submit(run)


def perf_start(wiring: Any) -> None:
    """After the ready signal: write the saved display level, limit off (the Home is
    in front); after that, whatever is currently in front applies (an adopted app after a Home restart)."""
    perf = wiring.perf
    if perf is None:
        return
    app = wiring.app
    _perf_job(wiring, perf.apply_on_start)
    wiring._front = None
    front_changed(wiring)
    for running in list(app.procs.running() or []):
        _app_resolution(wiring, running)


# Apps that are meant to be heard while another screen is in front (a voice chat)
NEVER_MUTED = {"app:discord"}


FOREIGN = 0                      # key in bg_muted for the streams that belong to no app the console started (a Flatpak under its sandbox, a stray process)


def windowed() -> bool:
    """Running as a window on a desktop session (tools/run-window sets COUCH_WINDOWED=1), not as the game mode session. Then the sound of
    the desktop's own apps (browser, music player) is not ours: only the apps the console started are ever silenced."""
    return os.environ.get("COUCH_WINDOWED") == "1"


def _mute_foreign(wiring: Any, audio: Any, p: Any, app: Any, front: set, live: set) -> None:
    """Sound that comes from no app the console knows is silent as well while something else is in front: nothing is heard from a window
    that is not visible. Which stream is whose is known by the process number; a Flatpak app under its sandbox does not match any, so such
    streams only go silent while the app in front has a stream of its own that was recognised (otherwise the front app could be taken for
    a stranger), or while the Home is in front. Not at all in a window on a desktop (windowed()): there a stranger is the desktop's own app."""
    if windowed():
        return
    try:
        streams = list(audio.state(fresh=True).get("app_streams") or [])
    except Exception:  # noqa: BLE001
        return
    known: set = set()
    keep: set = set()
    known_text = keep_text = ""
    for running in list(app.procs.running()):
        if getattr(running, "exited", False):
            continue
        pids = set(app.procs.pids_of(running))
        text = _app_text(app, running, pids)
        known |= pids
        known_text += "\n" + text
        if running.app_id in front or running.entry_id in NEVER_MUTED:
            keep |= pids
            keep_text += "\n" + text

    def pids_of(stream: dict) -> set:
        return {x for x in (stream.get("pids") or [stream.get("pid")]) if isinstance(x, int)}

    def named_in(stream: dict, text: str) -> bool:
        return bool(stream.get("flatpak") and stream["flatpak"] in text)

    front_streams = [s for s in streams if (pids_of(s) & keep) or named_in(s, keep_text)]
    foreign = [s for s in streams if str(s.get("serial") or "").isdigit() and not (pids_of(s) & known) and not named_in(s, known_text)]
    if not front or front_streams:
        todo = [str(s["serial"]) for s in foreign if not s.get("mute")]
        mine = [x for x in todo if x not in p.bg_muted.get(FOREIGN, [])]
        if mine:
            done = []
            for serial in mine:
                if audio.mute_streams_by_serial([serial]):
                    done.append(serial)
            if done:
                p.bg_muted[FOREIGN] = p.bg_muted.get(FOREIGN, []) + done
                _log.info("Silenced streams %s that belong to no known app (front=%s)", done, sorted(front))
    else:
        # The front app has no stream we recognise (a Flatpak under its sandbox): its sound is among the unknown ones. PipeWire remembers
        # "muted" by application name (module-stream-restore), so a stream we silenced earlier makes the next one of that app start muted:
        # every muted unknown stream is switched on, not only those of this run.
        serials = p.bg_muted.pop(FOREIGN, [])
        for s in foreign:
            serial = str(s.get("serial") or "")
            quiet = float(s["volume"] if s.get("volume") is not None else 1.0) < 0.995
            if (s.get("mute") or quiet) and serial not in serials:
                serials.append(serial)
        if serials:
            audio.restore_streams(serials)
            _log.info("Sound back for streams %s of an unrecognised app in front", serials)


def _app_text(app: Any, running: Any, pids: set) -> str:
    """The command lines of an app (and how it was started): what names a Flatpak app's id, which is how its sound streams are told
    apart (the sandbox hides its process numbers)."""
    from .proc import tree
    parts = [" ".join(str(a) for a in (getattr(getattr(running, "spec", None), "argv", None) or []))]
    for pid in list(pids)[:80]:
        try:
            parts.append(" ".join(tree.cmdline(pid)))
        except Exception:  # noqa: BLE001
            continue
    return "\n".join(parts)


def mute_background(wiring: Any) -> None:
    """An app that is not in front is silent: otherwise its sound goes on under another screen (a game under the Home, a game under the
    desktop). The app in front gets its sound back. New streams of a background app are caught when the audio observer reports them.
    From any thread; the work runs in the sound thread. Off with COUCH_BG_MUTE=0."""
    if os.environ.get("COUCH_BG_MUTE") == "0":
        return
    audio = getattr(wiring, "audio", None)
    if audio is None:
        return
    p = part(wiring)
    if p.bg_pending:
        return
    p.bg_pending = True
    app = wiring.app

    def job() -> None:
        p.bg_pending = False
        try:
            front = {app.focus.foreground, getattr(app.focus, "requested", None)} - {None}
            live = set()
            for running in list(app.procs.running()):
                if getattr(running, "exited", False):
                    continue
                live.add(running.app_id)
                if running.entry_id in NEVER_MUTED:
                    continue
                if running.app_id in front:
                    serials = p.bg_muted.pop(running.app_id, [])
                    if serials:
                        audio.restore_streams(serials)
                        _log.info("Sound back for %s (streams %s)", running.entry_id, serials)
                    # Whatever muted or turned down its streams before (the desktop session, PipeWire's memory by application name): the app
                    # in front is always open and at full volume
                    pids = set(app.procs.pids_of(running))
                    fixed = audio.restore_streams_of(pids, _app_text(app, running, pids))
                    if fixed:
                        _log.info("Sound of %s opened at full volume (streams %s)", running.entry_id, fixed)
                else:
                    pids = set(app.procs.pids_of(running))
                    got = audio.mute_streams_of(pids, _app_text(app, running, pids))
                    if got:
                        p.bg_muted[running.app_id] = p.bg_muted.get(running.app_id, []) + got
                        _log.info("Silenced streams %s of %s (not in front; front=%s)", got, running.entry_id, sorted(front))
                    elif not p.bg_muted.get(running.app_id):
                        # Nothing of this app was found: say what there is, to see whether the process numbers match
                        try:
                            streams = [(s.get("serial"), s.get("pid"), s.get("mute")) for s in (audio.state().get("app_streams") or [])]
                        except Exception:  # noqa: BLE001
                            streams = "unknown"
                        sig = (running.app_id, tuple(sorted(front)), str(streams))
                        if p.bg_last != sig:
                            p.bg_last = sig
                            _log.info("No stream of %s to silence (front=%s): app processes %d (%s...), streams (serial, pid, muted): %s",
                                      running.entry_id, sorted(front), len(pids), sorted(pids)[:6], streams)
            _mute_foreign(wiring, audio, p, app, front, live)
            for gone in [a for a in p.bg_muted if a not in live and a != FOREIGN]:
                p.bg_muted.pop(gone, None)
        except Exception:  # noqa: BLE001
            _log.exception("Muting the apps that are not in front")
    p.audio_lane.submit(job)


def front_changed(wiring: Any) -> None:
    """Frame-rate limit and performance overlay per game apply only while it is in front; if the
    Home is in front, the global level applies and no limit. Runs in the main loop and hands
    the work to the performance thread."""
    mute_background(wiring)
    perf = wiring.perf
    if perf is None:
        return
    app = wiring.app
    front = app.focus.foreground
    if front == getattr(wiring, "_front", None):
        return
    wiring._front = front
    running = app.procs.by_app_id(front) if front is not None else None
    if running is None:
        _perf_job(wiring, perf.restore_global)
    else:
        _perf_job(wiring, perf.apply_for_app, app.library.get(running.entry_id))


def _app_resolution(wiring: Any, running: Any) -> None:
    """Game resolution per game (option "resolution"): the one way is focus.set_app_options.
    The FocusManager applies it as soon as the app comes to the front; everything else follows the
    setting display.game_resolution."""
    app = wiring.app
    entry = app.library.get(running.entry_id)
    resolution = entry.option("resolution") if entry is not None else None
    set_options = getattr(app.focus, "set_app_options", None)
    if resolution and resolution != "native" and set_options is not None:
        set_options(running.app_id, resolution=str(resolution))
        part(wiring).res_apps.add(running.app_id)     # only afterwards: only what has been set is reset


def proc_changed(wiring: Any, running: Any, what: str) -> None:
    if what in ("started", "exited"):
        mute_background(wiring)
    if what == "started":
        _app_resolution(wiring, running)
        return
    if what in ("frozen", "thawed", "exited"):
        freeze_audio(wiring, running, what)
    if what != "exited":
        return
    p = part(wiring)
    if running.app_id in p.res_apps:
        p.res_apps.discard(running.app_id)
        # reset: without a value of its own, display.game_resolution applies again. Otherwise
        # the next app (browser) would be told the size of the game that ended.
        wiring.app.focus.set_app_options(running.app_id, resolution=None)
    if wiring.perf is not None and getattr(wiring, "_front", None) == running.app_id:
        # do not wait for the focus change: the limit must never stick to the Home
        wiring._front = None
        _perf_job(wiring, wiring.perf.restore_global)


def freeze_audio(wiring: Any, running: Any, what: str) -> None:
    """E137: A game with a heartbeat runs briefly every few seconds even when paused; its sound is
    muted for as long. Both in the sound thread and in sequence: a quick resume undoes what came before."""
    audio = getattr(wiring, "audio", None)
    if audio is None:
        return
    p = part(wiring)
    app_id = running.app_id
    if what == "frozen":
        if not getattr(running, "heartbeat", False):
            return
        from .proc import tree

        def mute() -> None:
            pids = set(tree.descendants(running.reaper_pid))
            p.muted[app_id] = p.muted.get(app_id, []) + audio.mute_streams_of(pids)
        p.audio_lane.submit(mute)
        return

    def unmute() -> None:
        serials = p.muted.pop(app_id, [])
        if serials:
            audio.unmute_streams(serials)
    p.audio_lane.submit(unmute)


# ================================================================ Sound
def setup_audio(wiring: Any) -> None:
    from .settings.audio import AudioService
    from .settings.rows import SettingsError
    app, p = wiring.app, part(wiring)
    audio = AudioService(read3, write3, config=wiring.config, scheduler=p.scheduler,
                         on_change=getattr(wiring, "_audio_changed", None) or (lambda: audio_changed(wiring)),
                         # remembers what applied before the switch (<state>/sink-before)
                         on_default_sink=sinknote.record)
    wiring.audio = audio
    power = getattr(app, "power", None)
    if power is not None:
        # powering off restores the output beforehand; if that fails, back to the TV
        power.on_stay = audio.request_tv

    def on_lane(fn: Callable[[dict], Any]) -> Callable[[dict], Future]:
        def run(params: dict) -> Any:
            try:
                return fn(params)
            except SettingsError as e:
                raise RpcError(e.message, "AudioFailed") from None
        return lambda params: p.audio_lane.submit(run, params)

    def audio_get(params: dict) -> dict:
        got = audio.get()
        push_volume(wiring, got)
        return got

    # Volume and mute do not re-read anything (no pw-dump per key press): the state of the
    # status bar is updated from the result, the observer re-reads in bundles.
    def set_volume(params: dict) -> dict:
        result = audio.set_volume(params.get("level"))
        push_volume(wiring, {**p.volume, "level": result["level"]})
        return result

    def set_muted(params: dict) -> dict:
        result = audio.set_muted(bool(params.get("muted")))
        push_volume(wiring, {**p.volume, "muted": result["muted"]})
        return result

    def set_sink(params: dict) -> dict:
        name = audio.set_sink(str(params.get("id", "")))
        try:
            push_volume(wiring, audio.get())
        except Exception:
            _log.exception("Reading sound after the output switch")
        return {"sink": name}

    app.rpc.register("audio.get", on_lane(audio_get))
    app.rpc.register("audio.setVolume", on_lane(set_volume))
    app.rpc.register("audio.setMuted", on_lane(set_muted))
    app.rpc.register("audio.setSink", on_lane(set_sink))
    wiring.after_ready.append(lambda: audio_start(wiring))


def audio_start(wiring: Any) -> None:
    """After the ready signal: start the observer (pactl subscribe, read only) and make the TV
    the output (debounced, in the background; if the user chose another device, it stays
    that way). The supervisor restores the old default at session end, before
    shutdown, restart and desktop switch the Home itself (power.py, sinknote.py)."""
    audio = wiring.audio
    if audio is None:
        return
    p = part(wiring)

    def start() -> None:
        try:
            audio.start_watch(popen=p.popen)
            if wiring.main.closed.is_set():
                audio.stop_watch()              # the Home ended while the observer was starting
                return
            # Controller via cable/dongle (E75): audio output per setting, microphone as input
            for step in (audio.apply_controller_output, audio.prefer_controller_mic):
                try:
                    if step() is True and step is audio.apply_controller_output:
                        # WirePlumber was restarted: the page's audio output is gone with it. Once the sinks are back,
                        # put the UI streams on the sink and have the page rebuild its output (sound.js "audio.restarted").
                        import time
                        time.sleep(3.0)
                        audio.follow_own_streams()
                        wiring.app.rpc.emit("audio.restarted", {})
                except Exception as e:  # noqa: BLE001
                    _log.warning("Sound, controller: %s", e)
        except Exception:
            _log.exception("Sound observer")
    wiring._bg(start)
    audio.request_tv()
    request_volume(wiring)


def push_volume(wiring: Any, got: dict) -> None:
    app, p = wiring.app, part(wiring)
    volume = {"level": got.get("level", 0), "muted": bool(got.get("muted")), "sink": got.get("sink") or ""}
    p.volume = volume
    wiring.main.post(lambda: app.state.update(volume=volume))


def request_volume(wiring: Any) -> None:
    """Re-read the sound state in the sound thread and write it to sys.state; several requests in
    quick succession become one read."""
    audio = wiring.audio
    if audio is None:
        return
    p = part(wiring)
    with p.lock:
        if p.volume_pending:
            return
        p.volume_pending = True

    def read() -> None:
        with p.lock:
            p.volume_pending = False
        try:
            push_volume(wiring, audio.get())
        except Exception:
            _log.exception("Re-reading sound")
    p.audio_lane.submit(read)


def audio_changed(wiring: Any) -> None:
    """The observer reports a change from outside (bundled, from a worker thread)."""
    request_volume(wiring)
    mute_background(wiring)                     # a new stream of an app in the background is silenced at once
    _emit_changed(wiring, "audio")


# ================================================================ Settings tree
def _emit_changed(wiring: Any, page_id: str) -> None:
    app = wiring.app
    wiring.main.post(lambda: app.rpc.emit("settings.changed", {"page": page_id}))


def settings_changed(wiring: Any, page_id: str) -> None:
    """An area reports a change (can come from any thread): notify the page
    and update whatever of it appears in sys.state."""
    _emit_changed(wiring, page_id)
    _follow(wiring, str(page_id).split(".", 1)[0].split(":", 1)[0], inline=False)


def _follow(wiring: Any, area: str, inline: bool) -> None:
    """After a change in the area area, renew the corresponding part of sys.state.
    inline: the caller is already a worker thread and may read itself."""
    if area == "audio":
        request_volume(wiring)
        return
    fn = {"network": lambda: push_network(wiring, fresh=True), "display": lambda: push_hdr(wiring),
          "system": lambda: push_update_badge(wiring)}.get(area)
    if fn is None:
        return
    if inline:
        try:
            fn()
        except Exception:
            _log.exception("State after a change in %s", area)
    else:
        wiring._bg(fn)


def pads_for_settings(wiring: Any) -> list[dict]:
    """Pads for the “Accessories” page; "type" gives the connection there (bluetooth | usb)."""
    pads = [dict(p) for p in (wiring.main.call(wiring.app.input.pads) or []) if isinstance(p, dict)]
    tree = wiring.tree
    accessories = tree.area("accessories") if tree is not None else None
    if accessories is None or not pads:
        return pads
    try:
        connected = {str(d.get("mac", "")).upper() for d in accessories.bt_state()["devices"] if d.get("connected")}
    except Exception:
        _log.exception("Bluetooth devices for the pad list")
        return pads
    for pad in pads:
        ident = str(pad.get("id") or "")
        if _MAC.match(ident):
            pad["type"] = "bluetooth" if ident.upper() in connected else "usb"
    return pads


def busy_sentences(wiring: Any) -> list[str]:
    """Sentences for the confirmation prompts before shutdown, desktop switch and Steam handover (E31): what
    is still open and what the other parts report (installations, copies)."""
    app = wiring.app

    def collect() -> list[str]:
        out: list[str] = []
        titles = []
        for running in app.procs.running() or []:
            title = str(getattr(getattr(running, "spec", None), "title", "") or "")
            if not title:
                entry = app.library.get(running.entry_id)
                title = entry.title if entry is not None else str(running.entry_id)
            titles.append("“%s”" % title)
        if titles:
            out.append("Still open: %s." % ", ".join(titles))
        busy = getattr(wiring, "busy", None)
        if callable(busy):
            out += [str(t) for t in busy()]
        return out
    return wiring.main.call(collect)


def backup_settings(app: Any) -> str | None:
    """Before “Reset settings”: back up settings.json as it is now, next to it
    (settings.json.bak-<time>). Worker thread. Without a file there is nothing to back up."""
    from . import system
    path = getattr(app.config, "path", None) or paths.settings_file()
    writer = getattr(app, "writer", None)
    if writer is not None and hasattr(writer, "flush"):
        writer.flush(2.0)                       # whatever is still in the writer thread belongs to it
    try:
        with open(path, "rb") as f:
            data = f.read()
    except FileNotFoundError:
        return None
    except OSError as e:
        _log.warning("Settings not readable before reset: %s", e)
        return None
    backup = "%s.bak-%s" % (path, time.strftime("%Y%m%d-%H%M%S"))
    try:
        system.write_atomic(backup, data)
    except OSError as e:
        _log.warning("Settings backup not writable: %s", e)
        return None
    _log.info("Settings backed up before reset: %s", backup)
    return backup


def reset_settings(app: Any) -> None:
    """“Reset settings” (reset settings): everything to the defaults (a single write, observers
    learn of every change) and apply right away what only the next start would otherwise do.
    Blocking, call from a worker thread."""
    wiring = app.wiring
    backup_settings(app)
    reset_all = getattr(app.config, "reset_all", None)
    if reset_all is not None:
        wiring.main.call(reset_all)
    else:
        for key in list(app.config.all()):
            wiring.config.reset(key)
    tree = wiring.tree
    display = tree.area("display") if tree is not None else None
    if display is not None and hasattr(display, "apply_on_start"):
        display.apply_on_start()                # also writes "HDR off" explicitly
        push_hdr(wiring)
    if wiring.perf is not None:
        _perf_job(wiring, wiring.perf.refresh)
    if wiring.audio is not None:
        wiring.audio.request_tv()               # audio.sink is empty again: the TV
    push_ui(wiring)


def _connector() -> str:
    """Connector of the TV (E104, settings/drm_modes.tv_connector): first the session's OUTPUT_CONNECTOR
    (e.g. "HDMI-A-1,*" gives HDMI-A-1), otherwise the first connected output from /sys/class/drm (HDMI before DP
    before eDP), otherwise "" (“No TV detected” = no TV detected). Reads only a few small files."""
    from .settings import drm_modes
    try:
        env = paths.session_env()
    except Exception:
        env = {}
    try:
        return drm_modes.tv_connector(env)
    except Exception:
        _log.exception("TV connector")
        return ""














def build_extra(wiring: Any) -> dict:
    """deps.extra for the areas. Everything that other parts provide is late-bound."""
    app, main = wiring.app, wiring.main
    src = wiring.sources

    def aurelia_update() -> Any:
        """Settings > Modules: the update of the Aurelia program (couch/aurelia_update.py), made on first use."""
        upd = getattr(wiring, "aurelia_update", None)
        if upd is None:
            from . import aurelia_update as au
            from .launch import aurelia_binary

            def games_running() -> bool:
                for run in app.procs.running():
                    entry = app.library.get(getattr(run, "entry_id", ""))
                    if entry is not None and getattr(entry, "kind", "") == "game":
                        return True
                return False
            upd = wiring.aurelia_update = au.AureliaUpdate(
                lambda: aurelia_binary(app), games_running, os.path.join(paths.state_dir(), "aurelia-update.json"))
        return upd

    def power(action: str) -> None:
        # The settings rows ask for themselves (confirm-action), also about running games:
        # the core then does not ask again (confirmed=True). Only if a busy_check
        # reports something (installation, prefix copy, system update) does it pose its own question with exactly
        # these sentences, because not every row names them (E31).
        def run() -> Any:
            busy = getattr(wiring, "busy", None)
            return app.power.do(action, not (callable(busy) and busy()))
        try:
            work = main.call(run)
        except RpcError as e:                   # “An operation is already running.” (an operation is already running)
            raise _settings_error(e.message) from None
        if isinstance(work, Future):
            work.add_done_callback(app.power.tell_failed)

    def rescan() -> None:
        fn = _late("library", "rescan")
        if fn is not None:
            fn(app)
        else:
            main.call(app.library.rescan)

    def launch(entry_id: str) -> None:
        fn = _late("launch", "launch_entry")
        if fn is not None:
            fn(app, entry_id)                   # raises LaunchError with a German sentence
        else:
            main.call(app.shell.launch, entry_id)

    def has_entry(entry_id: str) -> bool:
        return main.call(app.library.get, entry_id) is not None

    def games() -> list[dict]:
        fn = _late("library", "game_dirs")
        return list(fn(app) or []) if fn is not None else []

    def local_entries() -> list[dict]:
        fn = _late("library", "local_entries")
        out = []
        for e in (fn(app) or []) if fn is not None else []:
            if isinstance(e, dict) and e.get("id"):
                # the storage page measures the folder under "path"
                out.append({**e, "path": e.get("path") or e.get("install_dir") or ""})
        return out

    def delete_local(entry_id: str) -> dict:
        fn = _late("install", "delete_local")
        if fn is not None:
            result = fn(app, entry_id)
        elif wiring.installer is not None:
            result = wiring.installer.delete(entry_id)
        else:
            raise _settings_error("Deleting isn't available right now.")
        if isinstance(result, dict) and result.get("ok") is False:
            raise _settings_error(str(result.get("message") or "Couldn't delete the game."))
        return result if isinstance(result, dict) else {}

    def steam_account() -> dict:
        # display only: an error while reading the Steam files must not cost the page
        try:
            fn = _late("library", "steam_account")
            if fn is not None:
                return fn(app) or {}
            if src is None:
                return {}
            from .library import steam
            return steam.steam_account(src) or {}
        except Exception:
            _log.exception("Reading Steam account")
            return {}

    def emudeck_info() -> dict:
        try:
            fn = _late("library", "emudeck_info")
            if fn is not None:
                return fn(app) or {}
            if src is None:
                return {}
            from .library import emulators
            return emulators.emudeck_info(src) or {}
        except Exception:
            _log.exception("Reading EmuDeck data")
            return {}

    def running_kinds() -> list[str]:
        def collect() -> list[str]:
            return [str(getattr(getattr(a, "spec", None), "kind", "") or "game") for a in app.procs.running()]
        return main.call(collect)

    def fetch_all_art() -> dict:
        fn = _late("library", "fetch_all_art")
        if fn is None:
            raise _settings_error("Image downloads aren't available right now.")
        return fn(app)

    def art_sources() -> list:
        # Is SteamGridDB resting after failures? The key row under Home screen says so (E99)
        fn = _late("art", "sources_state")
        return (fn(app) or []) if fn is not None else []

    extra: dict = {
        "perf": wiring.perf,
        "audio": wiring.audio,
        "apply_display": lambda: main.call(app.focus.apply_session_defaults),
        "pads": lambda: pads_for_settings(wiring),
        "power": power,
        # Game = game/emulator; media apps, browser and desktop are not (finding 2026-10-14:
        # the confirmation otherwise spoke of the "running game" when only YouTube was running)
        "game_running": lambda: any(k in ("game", "emulator") for k in running_kinds()),
        "running_kinds": running_kinds,
        "busy": lambda: busy_sentences(wiring),
        "rescan": rescan,
        "launch": launch,
        "has_entry": has_entry,
        "games": games,
        "local_entries": local_entries,
        "delete_local": delete_local,
        "steam_account": steam_account,
        "bridge_service": lambda: (_late("bridge", "service_note") or (lambda a: ""))(app),
        "bridge_service_install": lambda: (_late("bridge", "service_install_now") or (lambda a: None))(app),
        "bridge_connection": lambda: (_late("bridge", "connection_note") or (lambda a: ""))(app),
        "emudeck_info": emudeck_info,
        "fetch_all_art": fetch_all_art,
        "art_sources": art_sources,
        "reset_settings": lambda: reset_settings(app),
        "release_dir": paths.release_dir(),
        "connector": _connector(),
        "games_disk": (src.games_disk if src is not None and src.games_disk else None) or paths.games_disk(),
        # Updates (updates.py): search, Proton; late-bound, the search starts only after startup
        "updates": lambda: getattr(wiring, "update_watch", None),
        "aurelia_update": aurelia_update,
        "bt_hci": lambda: bt_hci(wiring),
        # Proton versions (E101/E102): the queue from wiring_proton, late-bound (part "proton")
        "proton": lambda: getattr(wiring, "proton_jobs", None),
        # E103: services of the parts that hook in only after this one (wiring.PARTS), late-bound:
        # deps.extra["late"]("<name>") -> getattr(wiring, name) or None (nothing private)
        "late": lambda name: getattr(wiring, name, None) if isinstance(name, str) and not name.startswith("_") else None,
    }
    if src is not None:
        extra["steam_roots"] = [src.steam_root]
        extra["compat_tools_dirs"] = _compat_dirs(app, wiring)
    if paths.test_mode():
        # The TV on the real connector is none of a test run's business (connector from _connector, E104)
        from .settings import drm_modes
        extra["drm_summary"] = lambda: drm_modes.summarize(extra.get("connector") or "", None, None)
    # For tests and test runs: plug in stand-ins (bluez, os_update_helper, ostree_lister …)
    extra.update(getattr(wiring, "extra_overrides", None) or {})
    return {k: v for k, v in extra.items() if v is not None}


def setup_settings(wiring: Any) -> None:
    from .settings import tree as settings_tree
    app, p = wiring.app, part(wiring)
    deps = SimpleNamespace(
        config=wiring.config, run_read=read3, run_write=write3, gs=wiring.gs,
        paths=SimpleNamespace(config_dir=paths.config_dir(), data_dir=paths.data_dir(),
                              state_dir=paths.state_dir(), run_dir=paths.run_dir(),
                              cache_dir=paths.cache_dir()),
        scheduler=p.scheduler,
        notify=lambda title, body="", icon="": app.notify.push(title, body, icon or "info"),
        extra=build_extra(wiring))
    tree = settings_tree.SettingsTree(deps)
    wiring.tree = tree
    app.settings = tree
    for name, why in tree.skipped.items():
        _log.warning("Settings area %s missing: %s", name, why)
    tree.on_changed(lambda page_id: settings_changed(wiring, page_id))

    def forward(kind: str, params: dict) -> dict:
        """settings.set / settings.action / settings.reset: the area's result goes
        unchanged to the page ({rows?, rows_page?, message?, error?, page?, trial?, ui?}); never
        an exception."""
        row_id = str(params.get("id", ""))
        try:
            if kind == "reset":
                out = tree.reset(row_id)            # settings.reset {id}: to the row's default
            else:
                call = tree.set if kind == "set" else tree.action
                out = call(row_id, params.get("value"))
        except Exception:
            _log.exception("settings.%s %s", kind, row_id)
            out = {"error": True, "message": GENERIC_ERROR}
        out = out if isinstance(out, dict) else {}
        try:
            _follow(wiring, row_id.split(".", 1)[0].split(":", 1)[0], inline=True)
        except Exception:
            _log.exception("State after settings.%s %s", kind, row_id)
        return out

    def page(params: dict) -> dict:
        return tree.page(str(params.get("id", "")))        # returns a notice page on errors

    def action(params: dict) -> Future:
        """settings.action {id, value?, confirmed?}. Zeilen vom Typ confirm-action (Unumkehrbares:
        remove device, forget Wi-Fi, reset, power off …) the core only executes if
        the page asked with the sentence from Row.confirm (confirmed: true). Otherwise it asks itself
        in the overlay (default Cancel); declined: {cancelled: true}, nothing happened. This way
        even a page without its own confirmation never triggers anything irreversible."""
        if params.get("confirmed") is True:
            return wiring._bg(forward, "action", params)
        row_id, value = str(params.get("id", "")), params.get("value")
        out: Future = Future()

        def prepare() -> tuple:
            try:
                question = tree.confirm_for(row_id, value)
            except Exception:
                _log.exception("Confirmation for %s", row_id)
                question = dict(getattr(settings_tree, "GENERIC_CONFIRM", {}))
            if question is None:
                return ("done", forward("action", params))
            return ("ask", question)

        def settle(fut: Future) -> None:
            try:
                out.set_result(fut.result())
            except BaseException:               # forward wirft nie; zur Sicherheit
                _log.exception("settings.action %s", row_id)
                out.set_result({"error": True, "message": GENERIC_ERROR})

        def answered(asked: Future) -> None:
            try:
                yes = asked.result() == "yes"
            except BaseException:
                yes = False
            if not yes:
                _log.info("settings.action %s: confirmation declined", row_id)
                out.set_result({"cancelled": True})
                return
            wiring._bg(forward, "action", params).add_done_callback(settle)

        def step(first: Future) -> None:        # main loop (the confirmation belongs to the shell)
            try:
                kind, value_or_question = first.result()
            except BaseException:
                _log.exception("settings.action %s", row_id)
                out.set_result({"error": True, "message": GENERIC_ERROR})
                return
            if kind == "done":
                out.set_result(value_or_question)
                return
            q = value_or_question
            confirm = getattr(app.shell, "confirm", None)
            if not callable(confirm):
                # nobody can ask: better do nothing and return the sentence
                out.set_result({"error": True, "message": "This needs to be confirmed first.", "confirm": q})
                return
            _log.info("settings.action %s: confirmation in the overlay (%s)", row_id, q.get("title"))
            try:
                asked = confirm(q.get("title") or "", q.get("text") or "",
                                [{"value": "yes", "label": q.get("ok") or "OK"},
                                 {"value": "no", "label": q.get("cancel") or "Cancel"}], default="no")
            except Exception:
                _log.exception("Confirmation for %s", row_id)
                out.set_result({"error": True, "message": GENERIC_ERROR})
                return
            asked.add_done_callback(lambda a: wiring.main.post(answered, a))

        wiring._bg(prepare).add_done_callback(lambda f: wiring.main.post(step, f))
        return out

    app.rpc.register("settings.categories", lambda params: wiring._bg(lambda: {"categories": tree.categories()}))
    app.rpc.register("settings.page", lambda params: wiring._bg(page, params))
    app.rpc.register("settings.set", lambda params: wiring._bg(forward, "set", params))
    app.rpc.register("settings.reset", lambda params: wiring._bg(forward, "reset", params))
    app.rpc.register("settings.action", action)


def started(wiring: Any) -> None:
    """Called by main after the shell has hooked in its callbacks."""
    app = wiring.app
    inp = app.input
    if hasattr(inp, "on_type_error"):
        # If typing on the on-screen keyboard fails (no window with keyboard focus), it should
        # be visible on screen and not only in the log
        inp.on_type_error = lambda text: app.notify.push("Typing didn't work", str(text), icon="warn")
    if hasattr(inp, "on_idle_off"):
        inp.on_idle_off = lambda pad: idle_off(wiring, pad)
    if hasattr(inp, "on_cable_pad"):
        inp.on_cable_pad = lambda pad: cable_pad(wiring, pad)
    shell_cb = inp.on_pads_changed

    def pads_changed() -> None:
        if shell_cb:
            shell_cb()
        if wiring.tree is not None:
            wiring.tree.changed("accessories")  # page “Accessories” (accessories) shows the pads
    inp.on_pads_changed = pads_changed
    start_idle(wiring)
    start_capture(wiring)
    start_updates(wiring)


def _http_json(url: str) -> Any:
    import json
    import urllib.request
    req = urllib.request.Request(url, headers={"User-Agent": "VorbisOS", "Accept": "application/vnd.github+json"})
    with urllib.request.urlopen(req, timeout=20) as resp:
        return json.loads(resp.read(4 * 1024 * 1024).decode("utf-8"))


def bt_hci(wiring: Any) -> str:
    """hciN of the Bluetooth adapter that accessories is currently using (the one with the controller)."""
    tree = wiring.tree
    accessories = tree.area("accessories") if tree is not None else None
    try:
        adapter = accessories.bt_state()["adapter"] if accessories is not None else None
    except Exception:  # noqa: BLE001
        adapter = None
    return os.path.basename(adapter["path"]) if adapter else "hci0"




UPDATE_PAGES = ("system.apps", "system.software", "system", "updates")      # E133: the "Updates" overview


def show_updates(wiring: Any) -> None:
    """Main loop: have pages with update status redrawn. The open page reloads only
    when its own ID arrives (screens/settings.js): "Updates" is system.apps, the count is
    on system.software (2026-10-21: Proton's progress stood still until the page was reopened)."""
    if wiring.tree is not None:
        for page in UPDATE_PAGES:
            wiring.tree.changed(page)


def start_updates(wiring: Any) -> None:
    """Search for updates for apps, Proton and Epic games (updates.py); the system software is searched by
    its own daily updater. In test mode nothing (no network, not the user's folders)."""
    if paths.test_mode():
        return
    setup_updates(wiring).start()


def setup_updates(wiring: Any) -> Any:
    """The UpdateWatch with its hooks, without searching (only its timer asks; tests call just this)."""
    from . import updates
    from .library.apps import APPS, CHROME
    app = wiring.app
    names = {row[3]: row[1] for row in APPS if row[2] == "flatpak"}    # (id, title, kind, target, …): E105 appends fields
    names[CHROME] = "Google Chrome"             # the "Browser" tile has been the own browser since E59

    def os_state() -> tuple[bool, str]:
        _system, updater = _updater(wiring)
        if updater is None:
            return False, ""
        st = updater.status()
        return st.get("phase") == "available", str(st.get("checked_at") or "")

    def apps() -> list:
        from .settings.backends import flatpak
        found, error = flatpak.read_updates(read3)
        if error:
            raise RuntimeError(error)
        return [{**u, "name": names.get(u["id"], u["name"])} for u in found]

    def compat_dir() -> str:
        dirs = _compat_dirs(app, wiring)
        return dirs[0] if dirs else ""

    def proton() -> dict | None:
        d = compat_dir()
        return updates.proton_update(d, _http_json) if d else None

    def games() -> list:
        return []                       # no store games to update

    def steam_games() -> list:
        from .store import steam_updates
        return steam_updates.check_all()

    def publish(found: dict) -> None:
        gate = getattr(wiring, "steam_update_gate", None)
        if gate is not None and isinstance(found.get("steam"), list):
            gate.feed(found["steam"])           # opening a game with an update then asks at once
        apps_n = [a for a in found.get("apps") or [] if not a.get("runtime")]
        value = {"os": bool(found.get("os")), "apps": len(apps_n),
                 "runtimes": len(found.get("apps") or []) - len(apps_n),
                 "proton": (found.get("proton") or {}).get("name") or "", "games": len(found.get("games") or [])}

        def apply() -> None:
            app.state.update(updates=value)
            wiring._bg(push_update_badge, wiring)
            show()
        wiring.main.post(apply)

    def show() -> None:
        show_updates(wiring)

    def changed() -> None:
        wiring.main.post(show)

    def install(rel: dict, progress: Callable[[int], None]) -> str:
        # One way (E101/E102): via the Proton queue if the part "proton" is present (one at a time),
        # otherwise directly; both load via proton_repair.install
        jobs = getattr(wiring, "proton_jobs", None)
        if jobs is not None and callable(getattr(jobs, "install_wait", None)):
            return jobs.install_wait(rel["name"], progress, size=int(rel.get("size") or 0))
        return updates.install_proton(rel, compat_dir(), progress)

    def leftovers() -> None:
        # Leftovers of a download that broke off with the last Home (E99); never during a download
        d = compat_dir()
        if d and watch.busy_text() is None:
            updates.cleanup_proton(d)

    sched = app.shell.sched
    watch = updates.UpdateWatch(
        {"os": os_state, "apps": apps, "proton": proton, "games": games, "steam": steam_games}, publish,
        lambda title, body: app.notify.push(title, body, icon="update"),
        lambda seconds, fn: sched.later(seconds * 1000, fn), wiring._bg, proton_installer=install, changed=changed)
    wiring.update_watch = watch
    # Power off, log out and sleep mode ask for confirmation while Proton is downloading (otherwise it would break off)
    wiring.busy_checks.append(watch.busy_text)
    wiring.after_ready.append(lambda: wiring._bg(leftovers))
    return watch


def after_resume(wiring: Any) -> None:
    """Main loop, after waking up (ResumeWatch). The timers of the update searches run on
    the monotonic clock and stand still in sleep mode: catch up due searches by the wall clock (E99)."""
    watch = getattr(wiring, "update_watch", None)
    if watch is not None:
        try:
            watch.resumed()
        except Exception:
            _log.exception("Update search after waking up")
    p = part(wiring)
    if p.closed or not p.update_armed:
        return
    # check_if_due compares with the wall clock: if no day has passed, it does not ask the helper at all
    p.scheduler.cancel(p.resume_timer)
    p.resume_timer = p.scheduler.later(UPDATE_RESUME_S, lambda: None if p.closed else update_check(wiring))


def start_capture(wiring: Any) -> None:
    """Screenshot via PS + Create or Create (capture.py); the shell passes the gesture through."""
    from . import capture, system
    app = wiring.app
    shell = app.shell
    if not hasattr(shell, "front_title"):
        return
    cap = capture.Capture(app.config, shell.front_title, system.run_write,
                          lambda title, body, ok: app.notify.push(title, body, icon="screen" if ok else "warn",
                                                                  important=True),
                          wiring._bg)
    wiring.capture = cap
    shell.capture = cap.on_gesture


def start_idle(wiring: Any) -> None:
    """Screensaver and sleep mode after idle time (idle.py), in the main loop."""
    from . import idle, system
    app = wiring.app
    shell, inp = app.shell, app.input
    if not hasattr(shell, "open_saver") or not callable(getattr(inp, "idle_seconds", None)):
        return

    # Locks at logind are read by a worker thread (busctl, up to 5 s): the check runs in the
    # main loop, in the last minute every 10 s and, as long as a download keeps sleep
    # from happening, for hours (E21, E99)
    inhibit: dict = {"at": None, "value": [], "pending": False}

    def read_inhibitors() -> None:
        try:
            inhibit["value"] = idle.logind_blockers(system.run_read)
        finally:
            inhibit["at"] = time.monotonic()
            inhibit["pending"] = False

    def inhibitors() -> list:
        at = inhibit["at"]
        age = None if at is None else time.monotonic() - at
        if (age is None or age >= LOGIND_FRESH_S) and not inhibit["pending"]:
            inhibit["pending"] = True
            wiring._bg(read_inhibitors)
            at = inhibit["at"]                  # a worker thread in the test handles it immediately
            age = None if at is None else time.monotonic() - at
        if age is None or age >= LOGIND_STALE_S:
            return ["Checking what's preventing sleep."]    # wait one beat instead of guessing
        return list(inhibit["value"])

    def blockers() -> list:
        out = list(wiring.busy())               # installation, prefix copy, store, system update
        if any(d.get("state") in ("running", "queued") for d in (app.state.value("downloads") or []) if isinstance(d, dict)):
            out.append("A download is running.")
        ops = getattr(wiring, "file_ops", None)
        if ops is not None and ops.jobs:
            out.append("A file operation is running.")
        if getattr(app.power, "busy", None) or shell.ending:
            out.append("A power action is already in progress.")
        # ask logind only if nothing else keeps sleep from happening
        return out or inhibitors()

    def suspend() -> None:
        try:
            work = app.power.do("suspend", confirmed=True)
        except RpcError as e:
            _log.warning("Sleep mode after idle: %s", e.message)
            return
        if isinstance(work, Future):
            work.add_done_callback(app.power.tell_failed)

    saver = SimpleNamespace(open=shell.open_saver, close=shell.close_saver, is_open=shell.saver_open)
    wiring.idle = idle.IdleWatch(
        shell.sched, app.config, inp.idle_seconds, shell.front_kind, saver, blockers,
        lambda title, body: app.notify.push(title, body, icon="power", important=True), suspend)
    wiring.idle.start()
    # Woke up: idle counts anew, a hint without a controller (Shell.after_resume), due
    # update searches follow (after_resume), then the parts' hooks (E142: wake the TV)
    def on_resume() -> None:
        for fn in (wiring.idle.resumed, shell.after_resume, lambda: after_resume(wiring),
                   *list(getattr(wiring, "resume_hooks", None) or [])):
            try:
                fn()
            except Exception:
                _log.exception("After waking up: %r", fn)
    wiring.resume_watch = idle.ResumeWatch(shell.sched, on_resume)
    wiring.resume_watch.start()


def bt_trial_restore(wiring: Any) -> None:
    """Worker thread after the ready signal: if an earlier Home switched Bluetooth off
    on trial and then crashed, switch it back on (settings/accessories.py)."""
    tree = wiring.tree
    accessories = tree.area("accessories") if tree is not None else None
    fn = getattr(accessories, "restore_after_restart", None)
    if fn is not None:
        try:
            fn()
        except Exception:
            _log.exception("Catching up Bluetooth trial period")


def idle_off(wiring: Any, pad: dict) -> None:
    """The input service reports a Bluetooth pad that has been unused for input.idle_off_minutes
    (main loop). Disconnecting happens in the worker thread via run_write; never while an app is
    in front."""
    app = wiring.app
    if app.focus.foreground is not None:
        return
    ident = str((pad or {}).get("id") or "")
    if not _MAC.match(ident):
        return

    def work() -> None:
        from .settings.backends import bluez
        tree = wiring.tree
        accessories = tree.area("accessories") if tree is not None else None
        if accessories is None:
            return
        try:
            device = next((d for d in accessories.bt_state()["devices"]
                           if str(d.get("mac", "")).upper() == ident.upper() and d.get("connected")), None)
            if device is None:
                return                          # on the cable or already gone
            rc, _out, err = write3(bluez.cmd_disconnect(device["path"]), timeout=15)
        except Exception:
            _log.exception("Disconnecting pad %s", ident)
            return
        if rc != 0:
            _log.warning("Pad %s could not be disconnected: %s", ident, (err or "").strip())
        else:
            _log.info("Pad %s disconnected after idle", ident)
    wiring._bg(work)


def cable_pad(wiring: Any, pad: dict) -> None:
    """The input service reports a DualSense on the USB cable (main loop). The cable pairing
    (settings/accessories.py, E78) reads and writes the pad and asks BlueZ: worker thread."""
    def work() -> None:
        tree = wiring.tree
        accessories = tree.area("accessories") if tree is not None else None
        fn = getattr(accessories, "cable_pair", None)
        if fn is None:
            return
        try:
            fn(pad)
        except Exception:
            _log.exception("Cable pairing %s", (pad or {}).get("id"))
    wiring._bg(work)


# ================================================================ sys.state
def push_network(wiring: Any, fresh: bool = False) -> None:
    """Worker thread: network for status bar and Control Center."""
    tree = wiring.tree
    network = tree.area("network") if tree is not None else None
    if network is None or not hasattr(network, "summary"):
        return
    app = wiring.app
    try:
        if fresh and hasattr(network, "invalidate"):
            network.invalidate()
        s = network.summary()
        value = {"state": s.get("state") or "unknown", "type": s.get("type") or "", "name": s.get("name") or ""}
    except Exception:
        _log.exception("Reading network")
        return
    wiring.main.post(lambda: app.state.update(network=value))


def push_hdr(wiring: Any) -> None:
    """Worker thread: HDR state {supported, enabled, active}."""
    tree = wiring.tree
    display = tree.area("display") if tree is not None else None
    if display is None or not hasattr(display, "hdr_state"):
        return
    app = wiring.app
    try:
        value = {k: bool(v) for k, v in dict(display.hdr_state()).items()}
    except Exception:
        _log.exception("Reading HDR state")
        return
    wiring.main.post(lambda: app.state.update(hdr=value))


def _updater(wiring: Any) -> tuple[Any, Any]:
    tree = wiring.tree
    system = tree.area("system") if tree is not None else None
    updater = getattr(system, "updater", None)
    # In test mode the updater is switched off (except with a stand-in script plugged in):
    # then neither is anything searched here nor is the state of the real system read.
    if updater is None or not getattr(updater, "enabled", False):
        return None, None
    return system, updater


def _launcher_new(wiring: Any) -> bool:
    """E116: Is there a new version of Vorbis OS that is not installed yet (wiring_selfupdate)?"""
    svc = getattr(wiring, "self_update", None)
    try:
        return bool(svc is not None and svc.available() and not svc.pending())
    except Exception:
        _log.exception("Self-update: state")
        return False


def push_update_badge(wiring: Any) -> None:
    """Worker thread: badge on the gear (sys.state.update_available)."""
    system, _updater_obj = _updater(wiring)
    if system is None:
        return
    app = wiring.app
    try:
        available = system.update_badge().get("state") == "available"
    except Exception:
        _log.exception("Update badge")
        return
    # plus apps, Proton and games (updates.py; runtimes alone do not make a dot)
    found = getattr(getattr(wiring, "update_watch", None), "found", None) or {}
    others = any(not a.get("runtime") for a in found.get("apps") or []) or bool(found.get("proton")) \
        or bool(found.get("games")) or _launcher_new(wiring)
    wiring.main.post(lambda: app.state.update(update_available=bool(available or others)))


def update_check(wiring: Any) -> dict | None:
    """Worker thread: the daily search for system updates (E32). The updater searches at most
    once a day and never while a game is running. If it finds something: a notification and the
    badge on the gear. Installation happens only on a button press in the settings."""
    _system, updater = _updater(wiring)
    if updater is None:
        return None
    try:
        result = updater.check_if_due()
    except Exception:
        _log.exception("Search for system updates")
        return None
    push_update_badge(wiring)
    if result and result.get("phase") == "available":
        _log.info("System update available")
        wiring.app.notify.push("System software update available",
                               "Install under Settings › Updates.", icon="update")
    return result


def refresh_state(wiring: Any, periodic: bool = False) -> None:
    """Worker thread: sound, network and HDR for status bar and Control Center. periodic: the
    regular pass reads sound and network only if their observer is not running."""
    p = part(wiring)
    audio = wiring.audio
    watching = audio is not None and audio.watching()
    if not (periodic and watching):
        request_volume(wiring)
    if not (periodic and p.net is not None and p.net.alive()):
        push_network(wiring, fresh=periodic)
    push_hdr(wiring)


def setup_state(wiring: Any) -> None:
    app, p = wiring.app, part(wiring)
    app.state.update(ui=ui_state(app.config))
    push_jobs = getattr(wiring, "_push_jobs", None)
    if push_jobs is not None:
        push_jobs()
    wiring._bg(refresh_state, wiring)

    def tick() -> None:
        if p.closed or wiring.main.closed.is_set():
            return
        try:
            refresh_state(wiring, periodic=True)
        finally:
            p.tick_timer = p.scheduler.later(STATE_TICK_S, tick)
    p.tick_timer = p.scheduler.later(STATE_TICK_S, tick)


# ================================================================ Display
def display_apply(wiring: Any) -> None:
    """Worker thread: write the saved display state to Gamescope (start, after a
    change of output) and report the HDR state. Also ends a trial period that survived a
    crash of the Home (HDR only if ever confirmed)."""
    tree = wiring.tree
    display = tree.area("display") if tree is not None else None
    if display is None:
        return
    try:
        display.apply_on_start()
    except Exception:
        _log.exception("Applying display settings")
    push_hdr(wiring)


def _size_changed(wiring: Any) -> None:
    """Main loop: the root changed size. Only once it has settled, re-apply
    (Gamescope jumps across other connectors on HDMI dropouts)."""
    p = part(wiring)
    if p.closed:
        return

    def settled() -> None:                  # worker thread: do not touch the handle, the main loop resets it
        tree = wiring.tree
        display = tree.area("display") if tree is not None else None
        if display is not None and hasattr(display, "refresh"):
            try:
                display.refresh()               # re-read TV data, have the page redrawn
            except Exception:
                _log.exception("Re-reading display data")
        display_apply(wiring)
        if wiring.perf is not None:
            _perf_job(wiring, wiring.perf.refresh)    # font size “Automatic” (automatic) follows the screen height
    p.scheduler.cancel(p.size_timer)
    p.size_timer = p.scheduler.later(SIZE_SETTLE_S, settled)


# ================================================================ Network
def net_start(wiring: Any) -> None:
    """Worker thread, after the ready signal: start the observer for the network."""
    p = part(wiring)
    if p.net is not None or p.closed:
        return

    def event() -> None:
        if p.closed:
            return
        p.scheduler.cancel(p.net_timer)
        p.net_timer = p.scheduler.later(NET_DEBOUNCE_S, changed)

    def changed() -> None:                  # worker thread, like settled above: do not touch the handle
        push_network(wiring, fresh=True)
        _emit_changed(wiring, "network")        # an open network page redraws
    p.net = NetWatch(event, popen=p.popen)
    p.net.start()
    if p.closed:
        p.net.stop()


# ================================================================ Proton
def _compat_dirs(app: Any, wiring: Any = None) -> list[str]:
    # wiring explicitly: when hooking in, app.wiring is not set yet (setup() sets it at the end)
    src = getattr(wiring if wiring is not None else getattr(app, "wiring", None), "sources", None)
    if src is not None and getattr(src, "steam_root", None):
        return [os.path.join(src.steam_root, "compatibilitytools.d")]
    if paths.test_mode():
        return []                               # in test mode never the user's real folder
    return [os.path.join(paths.home(), ".local", "share", "Steam", "compatibilitytools.d")]


def resolve_proton(app: Any) -> str:
    """Folder name of the default Proton: the one chosen in the settings (games.proton) if
    it exists, otherwise the one that “Automatic” means (builds with FSR 4 first, among them Proton-CachyOS,
    then the newest; games.list_proton_builds). "" = none found. A build entered as a full path comes back unchanged.
    Blocking (reads the builds' folders): call in the worker thread; the result
    is valid for 30 s."""
    from .settings import games
    wanted = str(app.config.get("games.proton", "") or "").strip()
    if os.path.isabs(wanted):
        return wanted if os.path.isfile(os.path.join(wanted, "proton")) else ""
    dirs = _compat_dirs(app)
    stamp = []
    for d in dirs:
        try:
            stamp.append(os.stat(d).st_mtime_ns)
        except OSError:
            stamp.append(0)
    key = (wanted, tuple(dirs), tuple(stamp))
    wiring = getattr(app, "wiring", None)
    holder = part(wiring) if wiring is not None and hasattr(wiring, "settings_part") else None
    now = time.monotonic()
    if holder is not None and holder.proton_cache and holder.proton_cache[0] == key \
            and now - holder.proton_cache[1] < PROTON_CACHE_S:
        return holder.proton_cache[2]
    build = games.resolve_proton(wanted, dirs=dirs)
    name = str(build["id"]) if build else ""
    if holder is not None:
        holder.proton_cache = (key, now, name)
    return name


PROTON_CHOICES_S = 60.0          # the read list of Proton builds is valid this long


def proton_choices(wiring: Any) -> None:
    """Worker thread: read the Proton builds for the per-game selection (lib.get.choices.proton)."""
    from .settings import games
    p = part(wiring)
    try:
        builds = games.list_proton_builds(_compat_dirs(wiring.app, wiring))
        p.proton_builds = [{"value": b["id"], "label": b["label"], "fsr4": bool(b.get("fsr4"))} for b in builds]
    except Exception:
        _log.exception("Reading Proton builds")
    p.proton_builds_at = time.monotonic()
    p.proton_builds_pending = False


def _proton_hook(wiring: Any) -> Callable[[Any, dict], None]:
    """Hook for lib.get (LibraryIndex.detail_hooks, main loop): Windows games get
    choices.proton = [{value: <folder name>, label, fsr4}]. Reading never happens here but in the
    worker thread; the answer carries the last known state. If wine-run exists and the console starts the
    game itself (not Epic, no publisher launcher), also choices.runners = ["proton", "wine-run"]
    (2026-10-28; one stat, launch/winerun.py)."""
    def hook(entry: Any, out: dict) -> None:
        aurelia = entry.source == "steam" and bool(entry.detail.get("aurelia")) and not entry.detail.get("native_linux")
        windows = entry.source == "proton" or (entry.source == "local"
                                               and entry.detail.get("platform") == "windows")
        if not windows and not aurelia:
            return
        p = part(wiring)
        if not p.proton_builds_pending and time.monotonic() - p.proton_builds_at > PROTON_CHOICES_S:
            p.proton_builds_pending = True
            wiring._bg(proton_choices, wiring)
        choices = out.setdefault("choices", {})
        if isinstance(choices, dict):
            choices["proton"] = [dict(b) for b in p.proton_builds]
            if aurelia:
                choices["aurelia"] = True           # the choice goes to `aurelia play --proton` (launch.steam_launcher)
                return
            d = entry.detail
            if not (d.get("epic") or d.get("launcher") or d.get("launcher_app")):
                from .launch import winerun
                # like the starters: in test mode the stand-ins' home (wiring_launch.make_context)
                home = (getattr(getattr(wiring, "launch", None), "home", None)
                        or getattr(getattr(wiring, "sources", None), "home", None)
                        or ("" if paths.test_mode() else paths.home()))
                if home and winerun.script(home):
                    choices["runners"] = ["proton", winerun.RUNNER]
    return hook


# ================================================================ Hooking in
def _defaults() -> dict:
    """Defaults of all keys of this part (the table in config.py lists them too; it wins)."""
    from . import perf
    from .settings import accessibility, display, games, home, notifications
    out: dict = {}
    for table in (perf.DEFAULTS, display.DEFAULTS, games.DEFAULTS, games.SAVES_DEFAULTS, home.DEFAULTS,
                  notifications.DEFAULTS, accessibility.DEFAULTS):     # SAVES_DEFAULTS: save games (E99)
        out.update(table)
    out.update({"audio.ui_sounds": True, "audio.ui_volume": 0.6, "audio.ui_pack": "couch", "audio.sink": "", "notify.seconds": 5,
                "input.idle_off_minutes": 0, "input.rumble": True,
                "input.lightbar": {"color": "blue", "brightness": 100}})
    return out


def extend(wiring: Any) -> None:
    """What goes beyond the methods in wiring.py: defaults, everything slow after the
    ready signal, output size changes, daily update search, hooks at the end."""
    app, p = wiring.app, part(wiring)
    try:
        app.config.add_defaults(_defaults())
    except Exception:
        _log.exception("Registering settings defaults")

    # --- Display: at start and after every size change of the root
    wiring.after_ready.append(lambda: wiring._bg(display_apply, wiring))
    app.gs.watch(lambda what: _size_changed(wiring) if what == "size" else None)

    # --- Network: observer instead of polling
    wiring.after_ready.append(lambda: wiring._bg(net_start, wiring))

    # --- Bluetooth: catch up the trial period of a crashed Home (marker in the state folder)
    wiring.after_ready.append(lambda: wiring._bg(bt_trial_restore, wiring))

    # --- Choice of Proton version per game: read the list after startup, lib.get passes it through
    hooks = getattr(getattr(app, "library", None), "detail_hooks", None)
    if isinstance(hooks, list):
        hooks.append(_proton_hook(wiring))
        wiring.after_ready.append(lambda: wiring._bg(proton_choices, wiring))

    # --- System update: once a day after startup (E32); nothing in test mode
    def update_run() -> None:
        if p.closed:
            return
        try:
            update_check(wiring)
        finally:
            if not p.closed:
                p.update_timer = p.scheduler.later(UPDATE_AGAIN_S, update_run)

    def update_arm() -> None:
        if _updater(wiring)[1] is None:
            return
        wiring._bg(push_update_badge, wiring)   # show right away what the last search found
        p.update_timer = p.scheduler.later(UPDATE_FIRST_S, update_run)
        p.update_armed = True
    wiring.after_ready.append(update_arm)

    # --- Power off/log out: not in the middle of a system update
    def update_busy() -> str | None:
        tree = wiring.tree
        system = tree.area("system") if tree is not None else None
        text = getattr(system, "busy_text", None)
        return text() if callable(text) else None
    wiring.busy_checks.append(update_busy)

    wiring.shutdown_hooks.append(p.close)
