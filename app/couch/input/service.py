"""InputService: read pads, translate them into UI keys, PS button, mouse mode, typing.

Contract: interfaces.InputService. Everything runs in the GLib main loop, without a thread: the file
descriptors of the pads and of the hotplug monitor hang in the loop as sources; a 60 Hz tick runs only
while something time-dependent is pending (repeat of a direction, held PS button, deflected
stick in mouse mode, follow-up when opening). The pads are grabbed (EVIOCGRAB) only while Home or
the overlay sit above a running app (set_exclusive, E56).

Target of the keys (route):
    home, overlay   on_button(key, repeat); the shell hands it to the right side
    app             nothing to on_button (a game is in front and reads the pad itself)
    mouse           padmouse: the pad as mouse/keyboard via XTEST; Triangle reports on_button("triangle", False),
                    in the OptiScaler menu (profile "opti", E118) Options reports on_button("options", False)
PS events (on_ps) arrive in every route. Exception pointer mode (profile "cards"): Create alone
("create-solo", screenshot E83) arrives only on release of Create and not at all if
Create held has remembered a jump spot (E99, on_spot).

Settings (blueprint E22), all effective immediately:
    input.rumble            vibration when operating the UI ("stop" always applies)
    input.lightbar          color of the light bar ({"color", "brightness"} or "#rrggbb")
    input.idle_off_minutes  0 = never (default). Otherwise the service reports a Bluetooth pad on which
                            nothing was pressed for that long via on_idle_off({id, name, slot});
                            the wiring then disconnects it (run_write, bluez.cmd_disconnect).
                            Never while an app is in front (route "app"/"mouse"): a game
                            reads the pad itself, and nobody presses anything during a cutscene.
    input.ps_long_ms, input.ps_quit_ms, input.mouse_speed

Test mode (COUCH_TEST=1 or COUCH_TEST_ROOT set): NO real devices are opened,
except with COUCH_REAL_PADS=1. Pads then arrive only via inject() or the dummy backend
(fakepad.FakeBackend, also via the FIFO in COUCH_FAKE_PAD_FIFO).
"""
from __future__ import annotations

import logging
import os
import time
from typing import Any, Callable

from . import ds_codes as c
from . import dualsense_fx as fx
from .padmouse import Config as MouseConfig
from .padlogic import CREATE_SOLO
from .padmouse import PadMouse
from .padreader import Pad, PadEvent, PadManager

log = logging.getLogger("couch.input")

ROUTES = ("home", "overlay", "app", "mouse")
TOUCH_POINTER_PROFILES = ("mouse", "game", "cards", "opti")    # here the touchpad may move the pointer
TICK_MS = 16                    # 60 Hz
BATTERY_FIRST_MS = 3000         # the driver first reports 100 % / Unknown after connecting
BATTERY_EVERY_MS = 45000        # battery level changes without an event: poll
EMPTY_READS_LIMIT = 200         # how often a node may be "readable" without delivering anything
IDLE_CHECK_MS = 30000           # idle shutdown: how often to check (only when enabled)
IDLE_MAX_MINUTES = 24 * 60

_SYN = (c.EV_SYN, c.SYN_REPORT, 0)
# keys of the test control that are axes on the pad: name -> (axis, pressed, released)
_INJECT_AXES = {
    "up": (c.DPAD_Y, -1, 0), "down": (c.DPAD_Y, 1, 0), "left": (c.DPAD_X, -1, 0), "right": (c.DPAD_X, 1, 0),
    "l2": (c.L2_ANALOG, 255, 0), "r2": (c.R2_ANALOG, 255, 0),
    "ls-up": (c.LEFT_Y, 0, 128), "ls-down": (c.LEFT_Y, 255, 128),
    "ls-left": (c.LEFT_X, 0, 128), "ls-right": (c.LEFT_X, 255, 128),
    "rs-up": (c.RIGHT_Y, 0, 128), "rs-down": (c.RIGHT_Y, 255, 128),
    "rs-left": (c.RIGHT_X, 0, 128), "rs-right": (c.RIGHT_X, 255, 128),
}


def in_test_mode() -> bool:
    from .. import paths                # the one definition of the test mode
    return paths.test_mode()


def _usb_dualsense(dev: Any) -> bool:
    """DualSense or DualSense Edge on the USB cable (BUS_USB = 3; Bluetooth is 5)."""
    return getattr(dev, "bus", 0) == 0x03 and c.is_dualsense(getattr(dev, "vendor", 0), getattr(dev, "product", 0))


class GLibLoop:
    """Thin wrapper around the GLib main loop; replaceable by a dummy in unit tests."""

    def __init__(self):
        import gi
        from gi.repository import GLib
        self._glib = GLib
        try:
            gi.require_version("GLibUnix", "2.0")
            from gi.repository import GLibUnix
            self._fd_add = GLibUnix.fd_add_full          # successor of GLib.unix_fd_add_full
        except (ImportError, ValueError):
            self._fd_add = GLib.unix_fd_add_full
        self._cond = GLib.IOCondition.IN | GLib.IOCondition.HUP | GLib.IOCondition.ERR

    def watch_fd(self, fd: int, callback: Callable[[], None]) -> int:
        def run(*_args) -> bool:
            # An exception must not end the source: the pad would be mute afterwards
            try:
                callback()
            except Exception:
                log.exception("Input: error while reading file descriptor %d", fd)
            return True
        return self._fd_add(self._glib.PRIORITY_DEFAULT, fd, self._cond, run)

    def timeout(self, ms: int, callback: Callable[[], bool]) -> int:
        """callback returns True as long as the timer should keep running."""
        def run() -> bool:
            try:
                return bool(callback())
            except Exception:
                log.exception("Input: error in a timer (%d ms)", ms)
                return False
        return self._glib.timeout_add(ms, run)

    def remove(self, source_id: int) -> None:
        self._glib.source_remove(source_id)


class _NoBackend:
    """Before start(): no devices."""
    def enumerate(self): return []
    def open(self, path): return None
    def hotplug_fileno(self): return None
    def poll_hotplug(self): return []


class _InjectPad:
    """Entry of the test control: a pad without a device. It runs through the same path as a real one."""
    path, name, uniq = "inject", "Test control", "inject"
    vendor, product = c.VENDOR_SONY, c.PRODUCT_DUALSENSE
    def fileno(self): return None
    def read(self): return []
    def snapshot(self): return set(), {}
    def absinfo(self): return dict(c.DUALSENSE_RANGES)
    def close(self): pass


class InputService:
    def __init__(self, config: Any, gs: Any, *, backend: Any = None, loop: Any = None,
                 clock: Callable[[], float] = time.monotonic,
                 sink_factory: Callable[[str], Any] | None = None,
                 typer_factory: Callable[..., Any] | None = None):
        """config: settings (get/on_change), gs: Gamescope per interfaces.py or None.

        backend, loop, clock and the factories are for tests; in operation they stay empty.
        """
        self.route = "home"
        self._mouse_profile = "mouse"
        self._mouse_look = 1.0                  # Spiel-Modus: Tempo des Umschauens (E64)
        self._mouse_layout = ""                 # Zeiger-Modus: Sprungstellen des Spiels (E97)
        self._mouse_spots: dict = {}            # Zeiger-Modus: eigene Sprungstellen {name: {x, y, w, h}} (E99)
        self._mouse_keys: dict = {}             # game mode: key mapping of the game {key: target} (E109)
        self._create_held: set[str] = set()     # pads whose "create-solo" waits for the release of Create
        self.on_button: Callable[[str, bool], None] | None = None
        self.on_ps: Callable[[str, float], None] | None = None
        self.on_pads_changed: Callable[[], None] | None = None
        self.on_type_error: Callable[[str], None] | None = None     # Zusatz: Tippen gescheitert (deutscher Satz)
        # Extra: a Bluetooth pad was unused for input.idle_off_minutes ({id, name, slot});
        # the wiring disconnects it. Without a callback nothing happens.
        self.on_idle_off: Callable[[dict], None] | None = None
        # Extra: a DualSense is plugged in via USB ({id, name, hidraw}); the wiring registers this
        # PC as its Bluetooth counterpart (E78)
        self.on_cable_pad: Callable[[dict], None] | None = None
        # Extra: pointer mode, Create held + jump key has remembered the pointer spot
        # (name, {x, y, w, h}); the shell saves it per game (option pad_spots, E99)
        self.on_spot: Callable[[str, dict], None] | None = None
        self._config, self._gs = config, gs
        self._given_backend, self._loop, self._clock = backend, loop, clock
        self._sink_factory, self._typer_factory = sink_factory, typer_factory
        self.backend: Any = _NoBackend()
        self._mgr = PadManager(self.backend, self._on_pad_event, ps_long=self._ms("input.ps_long_ms", 800),
                               ps_quit=self._ms("input.ps_quit_ms", 3000))
        self._inject: Pad = self._mgr.attach(_InjectPad(), clock(), virtual=True)
        self._mgr.last_input = clock()          # idle counting starts now, not at system boot
        self._empty_reads: dict[str, int] = {}
        self._started = False
        self._hotplug_watch: int | None = None
        self._control_watch: int | None = None
        self._watches: dict[tuple[int, str], int] = {}
        self._tick_id: int | None = None
        self._in_tick = False
        self._battery: dict[str, tuple[int, str]] = {}          # by path
        self._battery_timer: int | None = None
        self._battery_first: int | None = None
        self._mice: dict[str, PadMouse] = {}                    # by path
        self._sink: Any = None
        self._sink_display: str | None = None
        self._typer: Any = None
        self._typer_display: str | None = None
        self._typer_watch: int | None = None
        self._typer_timer: int | None = None
        self._idle_timer: int | None = None
        self._idle_sent: set[str] = set()       # pads already reported for this idle period

    # --- Einstellungen -----------------------------------------------------------------
    def _cfg(self, key: str, default: Any) -> Any:
        try:
            value = self._config.get(key, default) if self._config is not None else default
        except Exception:
            value = default
        return default if value is None else value

    def _ms(self, key: str, default: int) -> float:
        try:
            return max(0.05, float(self._cfg(key, default)) / 1000.0)
        except (TypeError, ValueError):
            return default / 1000.0

    def _on_config(self, key: str, _value: Any = None) -> None:
        if key in ("input.ps_long_ms", "input.ps_quit_ms"):
            self._mgr.set_timing(self._ms("input.ps_long_ms", 800), self._ms("input.ps_quit_ms", 3000))
        elif key == "input.lightbar":
            for pad in self._mgr.real_pads():
                self._apply_lightbar(pad)
        elif key == "input.idle_off_minutes":
            self._idle_sent.clear()
            self._update_idle_timer()

    # --- Leerlauf-Abschaltung ----------------------------------------------------------
    def _idle_minutes(self) -> float:
        """Setting input.idle_off_minutes; anything unusable means 0 = never."""
        raw = self._cfg("input.idle_off_minutes", 0)
        if isinstance(raw, bool) or not isinstance(raw, (int, float)):
            return 0.0
        return float(raw) if 0 < raw <= IDLE_MAX_MINUTES else 0.0

    def _update_idle_timer(self) -> None:
        """The timer runs only when shutdown is enabled and a pad is present."""
        if self._loop is None:
            return
        want = self._started and self._idle_minutes() > 0 and bool(self._mgr.real_pads())
        if want and self._idle_timer is None:
            self._idle_timer = self._loop.timeout(IDLE_CHECK_MS, self._idle_check)
        elif not want and self._idle_timer is not None:
            self._loop.remove(self._idle_timer)
            self._idle_timer = None

    def _idle_check(self) -> bool:
        minutes = self._idle_minutes()
        pads = self._mgr.real_pads()
        if minutes <= 0 or not pads:
            self._idle_timer = None
            return False
        idle = self.idle_seconds()
        if idle < minutes * 60:
            self._idle_sent.clear()             # pressed again: start counting anew
            return True
        if self.route not in ("home", "overlay"):
            return True                         # an app is in front: never disconnect (see module header)
        for pad in pads:
            # Bluetooth only: a pad on a cable cannot be disconnected and needs no battery
            if getattr(pad.dev, "bus", 0) != c.BUS_BLUETOOTH or pad.ident in self._idle_sent:
                continue
            self._idle_sent.add(pad.ident)
            log.info("Pad %s unused for %.0f min: reported for shutdown", pad.ident, idle / 60)
            self._call(self.on_idle_off, {"id": pad.ident, "name": pad.dev.name, "slot": pad.slot})
        return True

    # --- Start and end ----------------------------------------------------------------
    def start(self) -> None:
        if self._started:
            return
        self._started = True
        if self._loop is None:
            self._loop = GLibLoop()
        try:
            self.backend = self._given_backend if self._given_backend is not None else self._make_backend()
        except Exception:
            self._started = False
            raise
        self._mgr.backend = self.backend
        fd = self.backend.hotplug_fileno()
        if fd is not None:
            self._hotplug_watch = self._loop.watch_fd(fd, self._on_hotplug)
        control = getattr(self.backend, "control_fileno", None)
        if control and control() is not None:
            self._control_watch = self._loop.watch_fd(control(), self._on_control)
        on_change = getattr(self._config, "on_change", None)
        if on_change:
            try:
                on_change("input.", self._on_config)
            except Exception:
                log.exception("Input: settings cannot be observed")
        self._mgr.last_input = self._clock()
        self._mgr.scan(self._clock())
        self._after()
        self._update_idle_timer()
        log.info("Input running: %s, %d pad(s)", type(self.backend).__name__, len(self._mgr.real_pads()))

    def _make_backend(self) -> Any:
        if in_test_mode() and os.environ.get("COUCH_REAL_PADS") != "1":
            from .fakepad import FakeBackend
            return FakeBackend(os.environ.get("COUCH_FAKE_PAD_FIFO") or None)
        # If evdev/pyudev is missing (system update), start() should fail: a Home without input would be
        # a dead end; without the ready signal the fallback kicks in.
        from .padreader import EvdevBackend
        return EvdevBackend()

    def stop(self) -> None:
        """Release everything and close (session end, tests)."""
        self._leave_mouse()
        loop = self._loop
        ids = [self._hotplug_watch, self._control_watch, self._tick_id, self._battery_timer, self._battery_first,
               self._typer_watch, self._typer_timer, self._idle_timer, *self._watches.values()]
        for source in ids:
            if source is not None and loop is not None:
                loop.remove(source)
        self._hotplug_watch = self._control_watch = self._tick_id = None
        self._battery_timer = self._battery_first = self._typer_watch = self._typer_timer = None
        self._idle_timer = None
        self._idle_sent.clear()
        self._watches.clear()
        for thing in (self._sink, self._typer):
            if thing is not None:
                try:
                    thing.close()
                except Exception:
                    pass
        self._sink = self._typer = self._sink_display = self._typer_display = None
        self._mgr.close()
        close = getattr(self.backend, "close", None)
        if close:
            close()
        # state as if freshly built: inject() keeps working, start() may run again
        self.backend = self._mgr.backend = _NoBackend()
        self._inject = self._mgr.attach(_InjectPad(), self._clock(), virtual=True)
        self._battery.clear()
        self._started = False

    # --- Schleife ----------------------------------------------------------------------
    def poll(self, now: float | None = None) -> None:
        """Once by hand: hotplug, read, tick. For tests without a main loop and for dummies."""
        now = self._clock() if now is None else now
        self._mgr.on_hotplug(now, read_between=getattr(self.backend, "manual_read", False))
        self._mgr.read_all(now)
        self._mgr.tick(now)
        for mouse in list(self._mice.values()):
            self._mouse_call(mouse.tick, now)
        self._after()

    def _on_hotplug(self) -> None:
        now = self._clock()
        manual = getattr(self.backend, "manual_read", False)
        self._mgr.on_hotplug(now, read_between=manual)
        if manual:
            self._mgr.read_all(now)
        self._after()

    def _on_control(self) -> None:
        self.backend.on_control_readable()
        self._on_hotplug()

    def _on_fd(self, path: str) -> None:
        if self._mgr.on_readable(path, self._clock()):
            self._empty_reads.pop(path, None)
        elif path in self._mgr.pads:
            # "readable" but nothing to read: if this persists, the loop would spin idle
            count = self._empty_reads[path] = self._empty_reads.get(path, 0) + 1
            if count >= EMPTY_READS_LIMIT:
                log.error("Pad %s reports itself readable but delivers nothing: giving up", path)
                self._empty_reads.pop(path, None)
                self._mgr.drop(path)
        self._after()

    def _after(self) -> None:
        """After each processing step: adapt monitoring, tick and notifications to the state."""
        self._rewatch()
        self._update_tick()

    def _rewatch(self) -> None:
        if self._loop is None:
            return
        wanted = {(fd, path) for fd, path in self._mgr.fds().items()}
        for key in [k for k in self._watches if k not in wanted]:
            self._loop.remove(self._watches.pop(key))
        for key in wanted:
            if key not in self._watches:
                self._watches[key] = self._loop.watch_fd(key[0], lambda path=key[1]: self._on_fd(path))

    def _needs_tick(self) -> bool:
        return self._mgr.needs_tick() or any(m.wants_tick for m in self._mice.values())

    def _update_tick(self) -> None:
        if self._loop is None or self._in_tick:
            return
        need = self._needs_tick()
        if need and self._tick_id is None:
            for mouse in self._mice.values():
                mouse.reset_clock()
            self._tick_id = self._loop.timeout(TICK_MS, self._tick)
        elif not need and self._tick_id is not None:
            self._loop.remove(self._tick_id)
            self._tick_id = None

    def _tick(self) -> bool:
        now = self._clock()
        self._in_tick = True
        try:
            self._mgr.tick(now)
            for mouse in list(self._mice.values()):
                self._mouse_call(mouse.tick, now)
            self._rewatch()
            if self._needs_tick():
                return True
        except Exception:
            # The tick ends; the next event of a pad registers it again
            log.exception("Input: error in the tick")
        finally:
            self._in_tick = False
        self._tick_id = None        # no idle tick: the source ends until something is pending again
        return False

    def _call(self, fn: Callable | None, *args: Any) -> None:
        if fn is None:
            return
        try:
            fn(*args)
        except Exception:
            log.exception("Input: callback %s%r failed", getattr(fn, "__name__", fn), args)

    # --- Pad events -----------------------------------------------------------
    def _on_pad_event(self, ev: PadEvent) -> None:
        if ev.kind == "press":
            if self.route in ("home", "overlay"):
                self._call(self.on_button, ev.name, ev.repeat)
        elif ev.kind == "ps":
            if ev.name == CREATE_SOLO and self._hold_create(ev.path):
                return
            self._call(self.on_ps, ev.name, float(ev.value))
        elif ev.kind == "connected":
            pad = self._mgr.pads.get(ev.path)
            if pad is not None:
                self._connected(pad)
        elif ev.kind == "disconnected":
            self._battery.pop(ev.path, None)
            self._empty_reads.pop(ev.path, None)
            self._idle_sent.discard(ev.pad)
            self._create_held.discard(ev.path)
            mouse = self._mice.pop(ev.path, None)
            if mouse is not None:
                self._mouse_call(mouse.set_enabled, False)
            log.info("Pad disconnected: %s", ev.pad)
            if not self._mgr.real_pads() and self._battery_timer is not None and self._loop is not None:
                self._loop.remove(self._battery_timer)
                self._battery_timer = None
            self._update_idle_timer()
            self._call(self.on_pads_changed)

    def _connected(self, pad: Pad) -> None:
        log.info("Pad connected: %s (%s), slot %d", pad.dev.name, pad.ident, pad.slot)
        self._read_battery(pad)
        self._apply_lightbar(pad)
        self._apply_player(pad)
        if self.route == "mouse" and self._sink is not None:
            self._add_mouse(pad)
        if self._loop is not None:
            if self._battery_timer is None:
                self._battery_timer = self._loop.timeout(BATTERY_EVERY_MS, self._battery_poll)
            if self._battery_first is None:
                self._battery_first = self._loop.timeout(BATTERY_FIRST_MS, self._battery_once)
        self._update_idle_timer()
        self._call(self.on_pads_changed)        # immediately: the shell knows the pad before its keys arrive
        if self.on_cable_pad is not None and _usb_dualsense(pad.dev):
            hidraw = getattr(pad.dev, "hidraw", None)
            self._call(self.on_cable_pad, {"id": pad.ident, "name": pad.dev.name,
                                           "hidraw": hidraw() if callable(hidraw) else None})

    # --- Akku, Lichtleiste, Vibration --------------------------------------------------
    def _read_battery(self, pad: Pad) -> bool:
        """Reads the battery of a pad; True if level or charging state changed."""
        reader = getattr(pad.dev, "battery", None)
        try:
            value = reader() if reader else None
        except Exception as exc:
            log.debug("Battery of %s not readable: %s", pad.ident, exc)
            value = None
        old = self._battery.get(pad.path)
        if value is None:
            self._battery.pop(pad.path, None)
        else:
            self._battery[pad.path] = value
        return value != old

    def _battery_poll(self) -> bool:
        changed = False
        for pad in self._mgr.real_pads():
            changed = self._read_battery(pad) or changed
        if changed:
            self._call(self.on_pads_changed)
        return True

    def _battery_once(self) -> bool:
        self._battery_first = None
        self._battery_poll()
        return False

    def _lightbar_color(self) -> tuple[int, int, int] | None:
        """Color from the setting input.lightbar; None = do not touch (driver color).

        Two forms: "#rrggbb" or that of the "Accessories" area ({"color": name, "brightness": %},
        also True/False); names and brightness are converted by its lightbar_rgb().
        """
        raw = self._cfg("input.lightbar", "")
        if raw == "":
            return None
        if isinstance(raw, str):
            return fx.parse_color(raw)
        try:
            from ..settings.accessories import lightbar_rgb
            r, g, b = lightbar_rgb(raw)
            return int(r), int(g), int(b)
        except Exception as exc:
            log.debug("light bar: setting %r cannot be evaluated: %s", raw, exc)
            return None

    def _apply_lightbar(self, pad: Pad) -> None:
        color = self._lightbar_color()
        setter = getattr(pad.dev, "set_lightbar", None)
        if color is None or setter is None:
            return
        try:
            if not setter(*color):
                log.info("Light bar of %s not writable", pad.ident)
        except Exception as exc:
            log.info("Light bar of %s: %s", pad.ident, exc)

    def _apply_player(self, pad: Pad) -> None:
        """Player LEDs to our slot number; without write permission in sysfs nothing happens."""
        setter = getattr(pad.dev, "set_player", None)
        if setter is None:
            return
        try:
            setter(pad.slot)
        except Exception as exc:
            log.debug("player LEDs of %s: %s", pad.ident, exc)

    def release_triggers(self) -> int:
        """Release adaptive triggers of all DualSense (after a game ends, E137). Fails silently;
        returns on how many pads it worked."""
        done = 0
        for pad in self._mgr.real_pads():
            release = getattr(pad.dev, "release_triggers", None)
            if release is None:
                continue
            try:
                done += int(bool(release()))
            except OSError as exc:
                log.debug("Trigger of %s: %s", pad.ident, exc)
        return done

    def rumble(self, kind: str) -> None:
        """Short feedback on the pad: "tick", "confirm", "error", "boundary", "home"; "stop" = motors off.

        "stop" always applies (before stopping a game), the rest only with the setting input.rumble.
        Fails silently.
        """
        try:
            pads = self._mgr.real_pads()
            if kind == "stop":
                for pad in pads:
                    stop = getattr(pad.dev, "rumble_stop", None)
                    if stop:
                        stop()
                return
            if not self._cfg("input.rumble", True):
                return
            pattern = fx.FEEDBACK.get(kind)
            if pattern is None:
                log.debug("Vibration: unknown pattern %r", kind)
                return
            # only the pad in hand: the one last pressed on
            active = [p for p in pads if p.ident == self._mgr.last_active] or pads
            for pad in active:
                pulse = getattr(pad.dev, "rumble", None)
                if pulse:
                    pulse(*pattern)
        except Exception as exc:
            log.info("Vibration %r failed: %s", kind, exc)

    # --- Vertrag -----------------------------------------------------------------------
    @property
    def mouse_profile(self) -> str:
        return self._mouse_profile

    @property
    def mouse_look(self) -> float:
        return self._mouse_look

    @property
    def mouse_layout(self) -> str:
        return self._mouse_layout

    @property
    def mouse_spots(self) -> dict:
        return dict(self._mouse_spots)

    @property
    def mouse_keys(self) -> dict:
        """Game mode: the current key mapping of the game (E109, copy); {} = mapping of E64."""
        return dict(self._mouse_keys)

    def set_spots(self, spots: dict | None) -> None:
        """Pointer mode: own jump spots of the game in front ({name: {x, y, w, h}}, option pad_spots,
        E99), via the built-in one (layout). Takes effect immediately on all pads, without rebuilding
        the mouse: a held click stays held. set_route resets them."""
        self._mouse_spots = dict(spots or {})
        for mouse in list(self._mice.values()):
            self._mouse_call(mouse.set_spots, self._mouse_spots)

    def set_exclusive(self, on: bool) -> None:
        """Read pads exclusively (PadManager.set_exclusive): Home/Control Center above a running
        app, so that the app in the background is not operated too."""
        self._mgr.set_exclusive(on)

    def set_route(self, route: str, display: str | None = None, profile: str = "mouse", look: float = 1.0,
                  layout: str = "", keys: dict | None = None) -> None:
        """profile (route "mouse" only): "mouse" = pad as mouse and keyboard, "keys" = only
        arrow keys, Enter, Escape, Backspace (apps with a TV interface, padmouse.KEYS_TV),
        "game" = keyboard and mouse for games without controller support (padmouse.KEYS_GAME, E64; look =
        speed of looking around; keys = key mapping of the game {key: target}, option pad_keys, E109,
        None or {} = E64), "term" = "Claude Code" terminal (padmouse.KEYS_TERM, E72), "cards" =
        pointer for games played only with the mouse (E97; layout = jump spots,
        padmouse.LAYOUTS), "opti" = OptiScaler menu (padmouse.KEYS_OPTI, E118)."""
        if route not in ROUTES:
            raise ValueError(f"unknown target: {route!r}")
        keys = dict(keys) if isinstance(keys, dict) and profile == "game" else {}
        if route == self.route and (route != "mouse" or (display in (None, self._sink_display)
                                                          and profile == self._mouse_profile
                                                          and look == self._mouse_look
                                                          and layout == self._mouse_layout
                                                          and keys == self._mouse_keys)):
            return
        self._leave_mouse()             # releases every key held by padmouse
        self._mouse_profile = profile
        self._mouse_look = look
        self._mouse_layout = layout
        self._mouse_keys = keys
        self._mouse_spots = {}          # belong to the game: the shell sets them afterwards with set_spots
        self.route = route
        # Slip-through protection: what is pressed now counts in the new target only after release
        self._mgr.set_buttons(route in ("home", "overlay"))
        # Touchpad as mouse only in the pointer modes; otherwise only couch (click) or the game reads it
        # via hidraw (2026-10-24: in the Sony profile it moved the pointer at the same time)
        self._mgr.set_touch_block(not (route == "mouse" and profile in TOUCH_POINTER_PROFILES))
        if route == "mouse":
            self._enter_mouse(display)
        self._update_tick()

    def inject(self, button: str, phase: str = "press") -> None:
        """Shared entry for the test control: keys as from the pad.

        button: up down left right cross circle square triangle l1 r1 l2 r2 l3 r3 options create
        touchpad ps, plus the sticks as ls-up … ls-right and rs-up … rs-right.
        phase: "down", "up" or "press" (tap = both).
        Short forms: "ps" + press = short press; "ps-long" + press = long press immediately;
        "ps-options" + press = combination immediately to the end. With down/up "ps-long" and
        "ps-options" run in real time (as if held on the pad).
        """
        if phase not in ("press", "down", "up"):
            raise ValueError(f"unknown phase: {phase!r}")
        if button in ("ps-long", "ps-options"):
            if phase == "press":
                if button == "ps-long":
                    self._call(self.on_ps, "long", 0.0)
                else:
                    self._call(self.on_ps, "options", 0.5)
                    self._call(self.on_ps, "options-done", 1.0)
                return
            names = ["ps"] if button == "ps-long" else ["ps", "options"]
        else:
            names = [button]
        now = self._clock()
        for down in ((True, False) if phase == "press" else (phase == "down",)):
            for name in names:
                self._mgr.feed(self._inject, self._raw(name, down), now)
        self._after()

    @staticmethod
    def _raw(button: str, down: bool) -> list[tuple[int, int, int]]:
        if button in _INJECT_AXES:
            axis, on, off = _INJECT_AXES[button]
            return [(c.EV_ABS, axis, on if down else off), _SYN]
        code = c.BUTTON_CODES.get(button)
        if code is None:
            raise ValueError(f"unknown key: {button!r}")
        return [(c.EV_KEY, code, 1 if down else 0), _SYN]

    def all_neutral(self) -> bool:
        """Nothing pressed, nothing deflected, on no pad. Only then may a game thaw."""
        return self._mgr.all_neutral()

    def pads(self) -> list[dict]:
        out = []
        for pad in self._mgr.real_pads():
            dev = pad.dev
            battery = self._battery.get(pad.path)
            out.append({
                "id": pad.ident,
                "name": dev.name,
                "battery": battery[0] if battery else None,
                "charging": bool(battery and battery[1] in ("Charging", "Full")),
                "type": c.pad_type(getattr(dev, "vendor", 0), getattr(dev, "product", 0)),
                "slot": pad.slot,
            })
        return out

    def idle_seconds(self) -> float:
        """Seconds since the last input; 0 while something is held."""
        if not self._mgr.all_neutral():
            return 0.0
        return max(0.0, self._clock() - self._mgr.last_input)

    # --- Maus-Modus --------------------------------------------------------------------
    def _enter_mouse(self, display: str | None) -> None:
        if display is None and self._gs is not None:
            try:
                display = self._gs.game_display()
            except Exception as exc:
                log.warning("mouse mode: display of the games unknown: %s", exc)
        if not display:
            log.warning("Mouse mode without a Gamescope display: stays off")
            return
        if self._sink is None or self._sink_display != display:
            self._close_sink()
            try:
                if self._sink_factory is not None:
                    self._sink = self._sink_factory(display)
                else:
                    from .padmouse import XTestSink
                    self._sink = XTestSink(display)     # refuses everything except Gamescope-Xwayland
            except Exception as exc:
                log.error("Mouse mode on %s not possible: %s", display, exc)
                self._sink = None
                return
            self._sink_display = display
        for pad in self._mgr.pads.values():
            self._add_mouse(pad)
        log.info("Mouse mode on %s: profile %s, %d pad(s), exclusive %s", display, self._mouse_profile,
                 len(self._mice), getattr(self._mgr, "_exclusive", None))
        self._mgr.on_raw = self._on_raw

    def _mouse_config(self) -> MouseConfig:
        """Pointer speed: setting input.mouse_speed as a factor (to be tuned on the TV)."""
        try:
            factor = min(4.0, max(0.25, float(self._cfg("input.mouse_speed", 1.0))))
        except (TypeError, ValueError):
            factor = 1.0
        base = MouseConfig()
        return MouseConfig(pointer_min=base.pointer_min * factor, pointer_max=base.pointer_max * factor)

    def _add_mouse(self, pad: Pad) -> PadMouse:
        mouse = PadMouse(self._sink, self._mouse_config(), self._osk, state=pad.state,
                         profile=getattr(self, "_mouse_profile", "mouse"), look=getattr(self, "_mouse_look", 1.0),
                         layout=getattr(self, "_mouse_layout", ""), spots=self._mouse_spots,
                         on_spot=self._spot_remembered, keys=getattr(self, "_mouse_keys", None),
                         on_leave=self._opti_leave)
        # What is already held triggers nothing; as long as PS is held, the pad belongs to the shell
        self._mouse_call(mouse.set_enabled, c.PS not in pad.state.buttons)
        self._mice[pad.path] = mouse
        return mouse

    def _leave_mouse(self) -> None:
        self._mgr.on_raw = None
        self._create_held.clear()       # a held-back Create photo lapses with the mouse mode
        for mouse in self._mice.values():
            self._mouse_call(mouse.set_enabled, False)
        self._mice.clear()

    def _close_sink(self) -> None:
        if self._sink is not None:
            try:
                self._sink.close()
            except Exception:
                pass
        self._sink = self._sink_display = None

    def _osk(self) -> None:
        self._call(self.on_button, "triangle", False)

    def _opti_leave(self) -> None:
        self._call(self.on_button, "options", False)

    def _on_raw(self, pad: Pad, etype: int, code: int, _value: int, change: tuple | None) -> None:
        mouse = self._mice.get(pad.path)
        if mouse is None:
            return
        if change and change[1] == c.PS:
            if change[2]:
                self._create_held.discard(pad.path)     # Create, then PS: that is PS + Create (own photo)
            self._mouse_call(mouse.set_enabled, not change[2])
            return
        self._mouse_call(mouse.handle, etype, code, change)
        if change and change[1] == c.CREATE and not change[2] and pad.path in self._create_held:
            self._create_held.discard(pad.path)
            if not mouse.spot_taken:            # Create only pressed: the held-back photo
                self._call(self.on_ps, CREATE_SOLO, 0.0)

    def _hold_create(self, path: str) -> bool:
        """Pointer mode (E99): Create alone can be the start of "Create held + jump key".
        The screenshot (create-solo, E83) therefore waits for the release and is dropped if
        a spot was remembered meanwhile. True = held back."""
        mouse = self._mice.get(path)
        if mouse is None or mouse.profile != "cards" or not mouse.enabled:
            return False
        self._create_held.add(path)
        return True

    def _spot_remembered(self, name: str, spot: dict) -> None:
        """A pad has remembered a jump spot: valid for all pads, the shell stores it."""
        self._mouse_spots = {**self._mouse_spots, name: dict(spot)}
        for mouse in list(self._mice.values()):
            mouse.set_spots(self._mouse_spots)
        self._call(self.on_spot, name, dict(spot))

    def _mouse_call(self, fn: Callable, *args: Any) -> None:
        try:
            fn(*args)
        except Exception as exc:
            # X connection gone: end mouse mode instead of failing again on every event
            log.error("Mouse mode cancelled: %r", exc)
            self._mgr.on_raw = None
            self._mice.clear()
            self._create_held.clear()   # without a mouse the release of Create never arrives here again (E99)
            self._close_sink()

    # --- Tippen ------------------------------------------------------------------------
    def type_text(self, text: str) -> None:
        """Text via XTEST into the front app (Xwayland of the games). Errors: log and on_type_error."""
        if not text:
            return
        typer = self._get_typer()
        if typer is not None:
            typer.type_text(text)
            self._pump_typer()

    def typing_busy(self) -> bool:
        """Keys still in flight via XTEST (ordering with the direct path, oskdirect)."""
        return bool(self._typer is not None and getattr(self._typer, "busy", False))

    def press_key(self, name: str) -> None:
        """Einzelne Taste: Return, BackSpace, Escape, Tab, Up, Down, Left, Right, Delete, Home, End …"""
        from .xtest import keycode_for
        keycode_for(name)               # unknown name is a programming error: ValueError
        typer = self._get_typer()
        if typer is not None:
            typer.press_key(name)
            self._pump_typer()

    def press_combo(self, names) -> None:
        """E139: key combination via XTEST into the front app, held (xtest.XTestTyper.press_combo), e.g. the
        key mappings for Discord. Unknown name: ValueError."""
        from .xtest import keycode_for
        names = [str(n) for n in names]
        for name in names:
            keycode_for(name)
        typer = self._get_typer()
        if typer is not None:
            typer.press_combo(names)
            self._pump_typer()

    def _type_error(self, message: str) -> None:
        self._call(self.on_type_error, message)

    def _get_typer(self) -> Any:
        display = None
        if self._gs is not None:
            try:
                display = self._gs.game_display()
            except Exception as exc:
                log.warning("typing: display of the games unknown: %s", exc)
        if not display:
            log.warning("Typing not possible: no Gamescope display")
            self._type_error("Typing isn't possible here.")
            return None
        if self._typer is not None and (self._typer_display != display or getattr(self._typer, "broken", False)):
            self._drop_typer()
        if self._typer is None:
            try:
                if self._typer_factory is not None:
                    self._typer = self._typer_factory(display, on_error=self._type_error)
                else:
                    from .xtest import XTestTyper
                    self._typer = XTestTyper(display, on_error=self._type_error)
            except Exception as exc:
                log.error("Typing on %s not possible: %s", display, exc)
                self._type_error("Typing isn't possible here.")
                self._typer = None
                return None
            self._typer_display = display
            if self._loop is not None:
                self._typer_watch = self._loop.watch_fd(self._typer.fileno(), self._pump_typer)
        return self._typer

    def _drop_typer(self) -> None:
        for attr in ("_typer_watch", "_typer_timer"):
            source = getattr(self, attr)
            if source is not None and self._loop is not None:
                self._loop.remove(source)
            setattr(self, attr, None)
        if self._typer is not None:
            try:
                self._typer.close()
            except Exception:
                pass
        self._typer = self._typer_display = None

    def _pump_typer(self) -> None:
        if self._typer is None:
            return
        if self._typer_timer is not None and self._loop is not None:
            self._loop.remove(self._typer_timer)
            self._typer_timer = None
        wait = self._typer.pump()
        if getattr(self._typer, "broken", False):
            self._drop_typer()
        elif wait is not None and self._loop is not None:
            self._typer_timer = self._loop.timeout(max(1, int(wait * 1000)), self._typer_due)

    def _typer_due(self) -> bool:
        self._typer_timer = None
        self._pump_typer()
        return False
