"""Gamepad reader: hotplug-proof, several pads; grabs only on request (set_exclusive, E56).

Structure:
  Backend      talks to the system (EvdevBackend: python-evdev + pyudev). In tests and in
               test mode a dummy (fakepad.FakeBackend).
  PadManager   keeps state and logic per pad (padlogic.PadLogic) and reports events to
               a callback. Knows neither GLib nor the UI; time comes in as a parameter.

The integration into the GLib loop is done by service.InputService.
"""
from __future__ import annotations

import ctypes
import errno
import fcntl
import glob
import logging
import os
import struct
import time
from dataclasses import dataclass, field
from typing import Callable, Protocol

from . import ds_codes as c
from .padlogic import PadLogic, PadState

log = logging.getLogger("couch.input")


class DeviceGone(Exception):
    """The event node is gone (pad falls asleep, battery empty, cable pulled)."""


class NotAPad(Exception):
    """The node is not a gamepad for us (another device or Steam's virtual pad): never try again."""


class PadDevice(Protocol):
    """An opened gamepad. Optionally also: vendor, product, absinfo(), filenos(),
    battery(), rumble(strong, weak, ms), rumble_stop(), set_lightbar(r, g, b), set_player(n)."""
    path: str        # /dev/input/eventN, changes with every reconnect
    name: str
    uniq: str        # MAC of the pad, stays the same: that is how we recognise it again
    def fileno(self) -> int | None: ...
    def read(self) -> list[tuple[int, int, int]]: ...            # (type, code, value); DeviceGone
    def snapshot(self) -> tuple[set[int], dict[int, int]]: ...   # pressed keys, axis values
    def close(self) -> None: ...


class Backend(Protocol):
    def enumerate(self) -> list[str]: ...                        # Pfade aller Gamepad-Knoten
    def open(self, path: str) -> PadDevice | None: ...           # None: (not yet) openable; NotAPad
    def hotplug_fileno(self) -> int | None: ...
    def poll_hotplug(self) -> list[tuple[str, str]]: ...         # ("add"|"remove", path)


@dataclass
class PadEvent:
    kind: str            # connected, disconnected, button, press, ps
    pad: str             # uniq (MAC) or path
    code: int = 0        # button: evdev-Code
    value: float = 0     # button: 1/0; ps: Fortschritt 0..1
    slot: int = 0        # player number from 1, stable as long as the pad is connected
    name: str = ""       # press: key for the UI; ps: short, long, options, options-done, options-cancel
    repeat: bool = False  # press: repeat of a held direction
    path: str = ""       # node of the pad (changes with every reconnect)


@dataclass
class Pad:
    dev: PadDevice
    slot: int
    state: PadState = field(default_factory=PadState)
    logic: PadLogic = None   # type: ignore[assignment]
    dropped: bool = False
    virtual: bool = False    # input of the test control: does not count as a connected pad
    active: bool = False     # at the last report something was pressed or deflected
    grabbed: bool = False    # read exclusively (EVIOCGRAB), see PadManager.set_exclusive

    @property
    def ident(self) -> str:
        return self.dev.uniq or self.dev.path

    @property
    def path(self) -> str:
        return self.dev.path


class PadManager:
    # udev reports "add" before logind has set the access rights (uaccess ACL):
    # the first open() then fails with EACCES. Hence follow up several times.
    OPEN_RETRY_EVERY = 0.15
    OPEN_RETRY_FOR = 3.0

    def __init__(self, backend: Backend, on_event: Callable[[PadEvent], None],
                 on_raw: Callable[[Pad, int, int, int, tuple | None], None] | None = None,
                 ps_long: float = 0.8, ps_quit: float = 3.0):
        self.backend = backend
        self.on_event = on_event
        self.on_raw = on_raw                            # every raw event (for mouse mode)
        self.pads: dict[str, Pad] = {}                  # by path
        self._pending: dict[str, tuple[float, float]] = {}   # path -> (next attempt, deadline)
        self._seen_not_pad: set[str] = set()            # log only once per node
        self._exclusive = False                         # read pads exclusively (home/Control Center above an app)
        self._touch_block = True                        # touchpad not as a mouse for Gamescope (set_touch_block)
        self.last_active: str | None = None             # pad that last pressed a key
        self.last_input: float = 0.0                    # time of the last input of any pad
        self._ps_long, self._ps_quit = ps_long, ps_quit
        self._buttons = True

    # --- Devices come and go -----------------------------------------------------------
    def scan(self, now: float | None = None) -> None:
        now = time.monotonic() if now is None else now
        for path in self.backend.enumerate():
            self._add(path, now)

    def _add(self, path: str, now: float) -> None:
        if path in self.pads:
            return
        try:
            dev = self.backend.open(path)
        except NotAPad:
            if path not in self._seen_not_pad:
                self._seen_not_pad.add(path)
                log.info("Input: %s is not a pad, skipped", path)
            self._pending.pop(path, None)
            return
        if dev is None:
            first = self._pending.get(path, (0.0, now + self.OPEN_RETRY_FOR))
            self._pending[path] = (now + self.OPEN_RETRY_EVERY, first[1])
            return
        self._pending.pop(path, None)
        self.attach(dev, now)

    def attach(self, dev: PadDevice, now: float, virtual: bool = False) -> Pad:
        """Takes in an open device. virtual: input of the test control (without "connected")."""
        used = {p.slot for p in self.pads.values()}
        slot = 0 if virtual else next(n for n in range(1, len(used) + 2) if n not in used)
        pad = Pad(dev=dev, slot=slot, virtual=virtual)
        absinfo = getattr(dev, "absinfo", None)
        if absinfo:
            pad.state.configure(absinfo())
        # Take over the state on opening, but do not report it as a key press: whoever wakes the pad
        # with the PS button held should not trigger something right away.
        keys, axes = dev.snapshot()
        pad.state.resync(keys, axes)
        pad.logic = PadLogic(pad.state, positional=c.is_positional(getattr(dev, "vendor", c.VENDOR_SONY)),
                             ps_long=self._ps_long, ps_quit=self._ps_quit)
        pad.logic.enabled = self._buttons
        pad.logic.prime(now)
        self.pads[dev.path] = pad
        if not virtual:
            self.last_input = now
            log.info("Input: pad connected: %s (%s, slot %d)", getattr(dev, "name", "?"), dev.path, slot)
            self._emit(pad, "connected")
            if self._exclusive:
                self._grab(pad)
            self._block_touch(pad)
        return pad

    def _remove(self, path: str) -> None:
        self._pending.pop(path, None)
        pad = self.pads.pop(path, None)
        if pad is None:
            return
        try:
            pad.dev.close()
        except OSError:
            pass
        # Release cleanly what was pressed at the moment of disconnecting, otherwise it counts as still held
        for code in sorted(pad.state.buttons):
            self._emit(pad, "button", code, 0)
        self._emit(pad, "disconnected")
        if not pad.virtual:
            log.info("Input: pad disconnected: %s", path)
        if self.last_active == pad.ident:
            self.last_active = None

    def on_hotplug(self, now: float | None = None, read_between: bool = False) -> None:
        """Process the backend's messages. read_between (dummies without a file number): before
        unplugging still read what the pad delivered, and read right after plugging in."""
        now = time.monotonic() if now is None else now
        for action, path in self.backend.poll_hotplug():
            if action == "add":
                self._add(path, now)
            elif action == "remove":
                if read_between:
                    self.on_readable(path, now)
                self._remove(path)
            if read_between:
                self.on_readable(path, now)

    def real_pads(self) -> list[Pad]:
        return sorted((p for p in self.pads.values() if not p.virtual), key=lambda p: p.slot)

    def fds(self) -> dict[int, str]:
        """File number -> path of the pad, for monitoring in the main loop."""
        out = {}
        for path, pad in self.pads.items():
            filenos = getattr(pad.dev, "filenos", None)
            for fd in (filenos() if filenos else [pad.dev.fileno()]):
                if fd is not None and fd >= 0:
                    out[fd] = path
        return out

    def close(self) -> None:
        for pad in list(self.pads.values()):
            try:
                pad.dev.close()
            except OSError:
                pass
        self.pads.clear()
        self._pending.clear()

    # --- Settings ----------------------------------------------------------------------
    def set_timing(self, ps_long: float, ps_quit: float) -> None:
        self._ps_long, self._ps_quit = ps_long, ps_quit
        for pad in self.pads.values():
            pad.logic.ps.long_after, pad.logic.ps.quit_after = ps_long, ps_quit

    def set_buttons(self, on: bool) -> None:
        """Does the UI get keys? Every call counts as a change of target (hold_off)."""
        self._buttons = on
        for pad in self.pads.values():
            pad.logic.set_enabled(on)

    # --- Ereignisse --------------------------------------------------------------------
    def on_readable(self, path: str, now: float | None = None) -> int:
        """Reads a pad. Returns the number of events (0 also if the pad disappeared meanwhile)."""
        pad = self.pads.get(path)
        if pad is None:
            return 0
        return self._read(pad, time.monotonic() if now is None else now)

    def read_all(self, now: float | None = None) -> None:
        now = time.monotonic() if now is None else now
        for pad in list(self.pads.values()):
            self._read(pad, now)

    def drop(self, path: str) -> None:
        """Give up a pad as if it had been unplugged (node behaves broken)."""
        self._remove(path)

    def _read(self, pad: Pad, now: float) -> int:
        try:
            events = pad.dev.read()
        except DeviceGone:
            self._remove(pad.path)   # do not wait for udev: the fd would otherwise be "readable" permanently
            return 0
        except Exception:
            log.exception("Pad %s: unexpected error while reading, being disconnected", pad.path)
            self._remove(pad.path)
            return 0
        self.feed(pad, events, now)
        if self._exclusive != pad.grabbed:
            self._grab(pad)
        return len(events)

    def feed(self, pad: Pad, events: list[tuple[int, int, int]], now: float) -> None:
        """Processes raw events of a pad. Also the path of the test control."""
        dirty = False
        for etype, code, value in events:
            if etype == c.EV_SYN:
                if code == c.SYN_DROPPED:
                    pad.dropped = True           # buffer overflowed: the rest until SYN_REPORT is incomplete
                elif code == c.SYN_REPORT:
                    if pad.dropped:
                        pad.dropped = False
                        keys, axes = pad.dev.snapshot()
                        for change in pad.state.resync(keys, axes):
                            self._button(pad, change)
                            if self.on_raw:
                                self.on_raw(pad, c.EV_KEY, change[1], change[2], change)
                        if self.on_raw:      # axes may have changed as well
                            for axis, axis_value in axes.items():
                                self.on_raw(pad, c.EV_ABS, axis, axis_value, None)
                        self.last_input = now
                    if self.on_raw:
                        self.on_raw(pad, etype, code, value, None)
                    # evaluate after EVERY report: a tap (press and release) can be in
                    # a single read()
                    self._evaluate(pad, now)
                    dirty = False
                continue
            if pad.dropped:
                continue
            change = pad.state.feed(etype, code, value)
            if change:
                self._button(pad, change)
                self.last_input = now
            if self.on_raw:
                self.on_raw(pad, etype, code, value, change)
            dirty = True
        if dirty:
            self._evaluate(pad, now)

    def _button(self, pad: Pad, change: tuple[str, int, int]) -> None:
        if change[2]:
            self.last_active = pad.ident
        self._emit(pad, "button", change[1], change[2])

    def _evaluate(self, pad: Pad, now: float) -> None:
        for kind, name, value in pad.logic.update(now):
            if kind == "press":
                self.last_active = pad.ident
                self.on_event(PadEvent("press", pad.ident, slot=pad.slot, name=name, repeat=bool(value), path=pad.path))
            else:
                self.on_event(PadEvent("ps", pad.ident, code=c.PS, value=value, slot=pad.slot, name=name, path=pad.path))
        # releasing is also an input: idle counts from the moment everything is at rest
        active = not pad.state.is_neutral()
        if active or pad.active:
            self.last_input = now
        pad.active = active

    def tick(self, now: float) -> None:
        """Time-dependent things: repeat, held PS button, renewed open attempts."""
        for path, (due, until) in list(self._pending.items()):
            if now >= until:
                del self._pending[path]
                log.warning("Input: %s could not be opened (access), given up", path)
            elif now >= due:
                self._add(path, now)
        for pad in list(self.pads.values()):
            if pad.logic.needs_tick:
                self._evaluate(pad, now)

    def needs_tick(self) -> bool:
        return bool(self._pending) or any(p.logic.needs_tick for p in self.pads.values())

    def all_neutral(self) -> bool:
        return all(p.state.is_neutral() for p in self.pads.values())

    # --- exklusiv lesen ----------------------------------------------------------------
    def set_exclusive(self, on: bool) -> None:
        """If the home screen or the Control Center is above a running app, only couch reads the pad:
        EVIOCGRAB takes the events away from evdev and joydev readers (Kodi, Chromium/VacuumTube, SDL without hidraw)
        while it applies. hidraw readers (Steam, Proton) are not affected. It is grabbed
        only when the pad is at rest (otherwise a key would stay "pressed" in the app), released immediately.
        The kernel releases the grab when the node is closed, also after a crash."""
        self._exclusive = bool(on)
        for pad in self.pads.values():
            if not pad.virtual and pad.grabbed != self._exclusive:
                self._grab(pad)

    def set_touch_block(self, on: bool) -> None:
        """The DualSense touchpad is a separate input device that Gamescope (libinput) takes as a mouse.
        In a game with controller support it thus moved the pointer at the same time (report
        2026-10-24: "When a Sony-profile game is running, the touchpad keys are also the mouse
        control at the same time"), on the home screen it clicked at the invisible pointer position. on: couch grabs the
        touchpad node (EVIOCGRAB on its own click reader); games keep reading the touchpad via hidraw.
        It stays free only in the pointer modes (InputService.set_route)."""
        self._touch_block = bool(on)
        for pad in self.pads.values():
            self._block_touch(pad)

    def _block_touch(self, pad: Pad) -> None:
        fn = getattr(pad.dev, "grab_touch", None)
        if pad.virtual or fn is None:
            return
        try:
            fn(self._touch_block)
        except Exception:
            log.exception("Pad %s: Touchpad %s", pad.path, "blocking" if self._touch_block else "releasing")

    def _grab(self, pad: Pad) -> None:
        if pad.virtual:
            return
        want = self._exclusive
        if getattr(pad, "grabbed", None) == want:
            return          # already so (connected let the shell grab just now): otherwise EBUSY in the log
        if want and not pad.state.is_neutral():
            return                                      # later, on the next read
        fn = getattr(pad.dev, "grab", None)
        if fn is None:
            return
        try:
            ok = fn(want)
        except Exception:
            log.exception("Pad %s: reading exclusively %s failed", pad.path, "on" if want else "off")
            ok = False
        if ok:
            pad.grabbed = want
            log.info("Input: %s %s", pad.path, "exclusive (apps in the background get nothing)" if want else "shared again")

    def _emit(self, pad: Pad, kind: str, code: int = 0, value: float = 0) -> None:
        self.on_event(PadEvent(kind=kind, pad=pad.ident, code=code, value=value, slot=pad.slot, path=pad.path))


# --- echtes Backend --------------------------------------------------------------------
_EVENT = struct.Struct("llHHi")              # struct input_event (64 Bit)
_EVIOCSMASK = 0x40104593                     # _IOW('E', 0x93, struct input_mask)
_EVIOCGRAB = 0x40044590                      # _IOW('E', 0x90, int)
_KEY_BYTES, _ABS_BYTES, _MSC_BYTES, _REL_BYTES = 96, 8, 1, 2


def _set_event_mask(fd: int, etype: int, codes: tuple[int, ...], size: int) -> None:
    """EVIOCSMASK: the kernel then delivers to this reader only the named codes of a type. The size must be
    a multiple of sizeof(long) (bits_from_user), otherwise EINVAL: seen on a real pad 2026-10-24,
    EV_MSC with 1 and EV_REL with 2 bytes failed, and the touchpad click did not arrive at all."""
    size = -(-size // 8) * 8
    bits = bytearray(size)
    for code in codes:
        bits[code // 8] |= 1 << (code % 8)
    buf = ctypes.create_string_buffer(bytes(bits), size)
    fcntl.ioctl(fd, _EVIOCSMASK, struct.pack("=IIQ", etype, size, ctypes.addressof(buf)))


def read_events(fd: int) -> list[tuple[int, int, int]]:
    """Reads raw input_event records from a non-blocking file number."""
    try:
        data = os.read(fd, _EVENT.size * 64)
    except BlockingIOError:
        return []
    usable = len(data) - len(data) % _EVENT.size
    return [(etype, code, value) for _, _, etype, code, value in _EVENT.iter_unpack(data[:usable])]


def open_touchpad_click(event_path: str, sys_root: str = "/sys", dev_root: str = "/dev/input") -> int | None:
    """Opens the touchpad node of the same pad, but only for the click (BTN_LEFT).

    The DualSense touchpad is a separate input device. We do not touch it as a gamepad;
    the click, however, is a UI key. The event mask makes sure that the
    kernel does not send us the finger movements at all. If opening or the mask does not work
    (no permissions: probably on this machine), there is simply no touchpad click.
    UNCONFIRMED: not yet run on a real pad.
    """
    try:
        own = os.path.realpath(os.path.join(sys_root, "class/input", os.path.basename(event_path), "device"))
        hid = os.path.realpath(os.path.join(own, "device"))
        for node in sorted(glob.glob(os.path.join(hid, "input", "input*", "event*"))):
            parent = os.path.dirname(node)
            if os.path.realpath(parent) == own:
                continue
            with open(os.path.join(parent, "properties"), encoding="ascii") as f:
                props = int(f.read().strip() or "0", 16)
            if not props & (1 << c.INPUT_PROP_BUTTONPAD):
                continue                      # Bewegungssensor, Klinkenbuchse
            fd = os.open(os.path.join(dev_root, os.path.basename(node)), os.O_RDONLY | os.O_NONBLOCK | os.O_CLOEXEC)
            try:
                _set_event_mask(fd, c.EV_ABS, (), _ABS_BYTES)
                _set_event_mask(fd, c.EV_MSC, (), _MSC_BYTES)
                _set_event_mask(fd, c.EV_REL, (), _REL_BYTES)
                _set_event_mask(fd, c.EV_KEY, (c.TOUCHPAD_CLICK,), _KEY_BYTES)
            except OSError:
                os.close(fd)                  # without a mask hundreds of events per second would arrive
                continue
            return fd
    except (OSError, ValueError):
        pass
    return None


def read_ids(event_path: str, sys_root: str = "/sys") -> tuple[int, int]:
    """Vendor and product of a node from sysfs, without opening it. (0, 0) = unknown."""
    base = os.path.join(sys_root, "class/input", os.path.basename(event_path), "device/id")
    try:
        with open(os.path.join(base, "vendor"), encoding="ascii") as f:
            vendor = int(f.read().strip(), 16)
        with open(os.path.join(base, "product"), encoding="ascii") as f:
            product = int(f.read().strip(), 16)
        return vendor, product
    except (OSError, ValueError):
        return 0, 0


class _EvdevPad:
    TOUCH_RETRY_AFTER = 1.0      # the touchpad node appears shortly after the gamepad node

    def __init__(self, dev, touch_fd: int | None = None):
        self._dev = dev
        self._touch_fd = touch_fd
        self._touch_retry_at = None if touch_fd is not None else time.monotonic() + self.TOUCH_RETRY_AFTER
        self._touch_want: bool | None = None      # desired grab of the touchpad node (grab_touch)
        self._touch_grabbed = False
        self._rumble = None
        self.path, self.name, self.uniq = dev.path, dev.name, dev.uniq or ""
        self.vendor, self.product, self.bus = dev.info.vendor, dev.info.product, dev.info.bustype

    def fileno(self) -> int:
        return self._dev.fd

    def filenos(self) -> list[int]:
        return [self._dev.fd] if self._touch_fd is None else [self._dev.fd, self._touch_fd]

    def read(self) -> list[tuple[int, int, int]]:
        try:
            events = [(e.type, e.code, e.value) for e in self._dev.read()]
        except BlockingIOError:
            events = []
        except OSError as exc:
            # ENODEV is the normal case (pad falls asleep). Any other read error also ends
            # the pad: a node that is permanently "readable" and only returns errors would let the
            # main loop spin idle.
            if exc.errno not in (errno.ENODEV, errno.EBADF, errno.EIO):
                log.warning("pad %s: read error %s, will be disconnected", self.path, exc)
            raise DeviceGone(self.path) from exc
        if self._touch_retry_at is not None and time.monotonic() >= self._touch_retry_at:
            self._touch_retry_at = None                   # exactly one second attempt
            self._touch_fd = open_touchpad_click(self.path)
            if self._touch_want is not None:
                self.grab_touch(self._touch_want)
        if self._touch_fd is not None:
            try:
                events += read_events(self._touch_fd)
            except OSError:
                self._close_touch()           # the gamepad node reports the end itself
        return events

    def snapshot(self) -> tuple[set[int], dict[int, int]]:
        try:
            keys = set(self._dev.active_keys())
            axes = {code: info.value for code, info in self._dev.capabilities(absinfo=True).get(c.EV_ABS, [])}
            return keys, axes
        except OSError:
            return set(), {}

    def absinfo(self) -> dict[int, tuple[int, int]]:
        try:
            return {code: (info.min, info.max) for code, info in self._dev.capabilities(absinfo=True).get(c.EV_ABS, [])}
        except OSError:
            return {}

    # --- Accessories (everything may fail silently; the caller catches OSError) ---------
    def _sysfs(self):
        from . import dualsense_fx as fx
        return fx.PadSysfs.from_event_node(self.path)     # anew every time: the names change with each connection

    def battery(self) -> tuple[int, str] | None:
        from . import dualsense_fx as fx
        pad = self._sysfs()
        return fx.read_battery(pad) if pad else None

    def hidraw(self) -> str | None:
        pad = self._sysfs()
        return pad.hidraw_node() if pad else None

    def grab_touch(self, on: bool) -> bool:
        """Touchpad node exclusively (EVIOCGRAB) on its own click reader: libinput then receives no
        movement and no click any more, couch still the click (event mask stays). False without a node."""
        self._touch_want = bool(on)
        if self._touch_fd is None:
            return False
        if self._touch_grabbed == self._touch_want:
            return True
        try:
            fcntl.ioctl(self._touch_fd, _EVIOCGRAB, 1 if on else 0)
        except OSError as e:
            log.warning("Pad %s: touchpad grab(%s) failed: %s", self.path, on, e)
            return False
        self._touch_grabbed = self._touch_want
        log.info("Input: touchpad of %s %s", self.path, "locked (no mouse for Gamescope)" if on else "free as a mouse")
        return True

    def grab(self, on: bool) -> bool:
        """EVIOCGRAB on/off. False if it did not work (already grabbed by others, node gone)."""
        try:
            if on:
                self._dev.grab()
            else:
                self._dev.ungrab()
            return True
        except OSError as e:
            log.warning("Pad %s: grab(%s) failed: %s", self.path, on, e)
            return False

    def set_lightbar(self, r: int, g: int, b: int) -> bool:
        from . import dualsense_fx as fx
        pad = self._sysfs()
        return bool(pad) and fx.set_lightbar(pad, r, g, b)

    def set_player(self, number: int) -> bool:
        from . import dualsense_fx as fx
        pad = self._sysfs()
        return bool(pad) and fx.set_player_leds(pad, number)

    def rumble(self, strong: float, weak: float, ms: int) -> None:
        from . import dualsense_fx as fx
        if self._rumble is None:
            self._rumble = fx.Rumble(self._dev)
        self._rumble.pulse(strong, weak, ms)

    def rumble_stop(self) -> None:
        from . import dualsense_fx as fx
        if self._rumble is None:
            self._rumble = fx.Rumble(self._dev)
        self._rumble.silence()

    def release_triggers(self) -> bool:
        """Releases the resistance of the adaptive triggers (DualSense only, via hidraw). A game that
        hangs or is terminated does not get around to it itself; the resistance would remain until switch-off."""
        from . import dualsense_fx as fx
        pad = self._sysfs()
        node = pad.hidraw_node() if pad else None
        if not node or not c.is_dualsense(getattr(self, "vendor", 0), getattr(self, "product", 0)):
            return False
        fd = os.open(node, os.O_WRONLY | os.O_NONBLOCK | os.O_CLOEXEC)
        try:
            return os.write(fd, fx.build_output_report(pad.is_bluetooth(), triggers_off=True)) > 0
        finally:
            os.close(fd)

    def _close_touch(self) -> None:
        if self._touch_fd is not None:
            try:
                os.close(self._touch_fd)        # also releases the grab (kernel)
            except OSError:
                pass
            self._touch_fd = None
            self._touch_grabbed = False

    def close(self) -> None:
        self._close_touch()
        self._dev.close()


class EvdevBackend:
    """python-evdev for the nodes, pyudev for hotplug. Grabbing (EVIOCGRAB) happens only via
    PadManager.set_exclusive (_EvdevPad.grab, E56)."""

    def __init__(self):
        import evdev
        import pyudev
        self._evdev = evdev
        self._ctx = pyudev.Context()
        self._mon = pyudev.Monitor.from_netlink(self._ctx)
        self._mon.filter_by("input")
        self._mon.start()

    def _role(self, dev) -> str | None:
        # absinfo=False: axes as numbers. python-evdev's default (absinfo=True) returns
        # pairs (number, AbsInfo); then classify never found a stick, and no pad was opened.
        caps = dev.capabilities(absinfo=False)
        try:
            props = set(dev.input_props())
        except OSError:
            props = set()
        return c.classify(dev.name, set(caps.get(c.EV_KEY, [])), set(caps.get(c.EV_ABS, [])), props)

    def enumerate(self) -> list[str]:
        # Via udev instead of /dev/input/event*: ID_INPUT_JOYSTICK filters out keyboards and
        # mice without opening them (on this machine the logged-in user may open them).
        return sorted(d.device_node for d in self._ctx.list_devices(subsystem="input", ID_INPUT_JOYSTICK="1")
                      if d.device_node and d.sys_name.startswith("event"))

    def open(self, path: str):
        if c.is_excluded(*read_ids(path)):
            raise NotAPad(path)              # do not even open Steam's virtual pad
        try:
            dev = self._evdev.InputDevice(path)
        except OSError:
            return None                      # EACCES shortly after plugging in, ENOENT if already gone again
        try:
            if c.is_excluded(dev.info.vendor, dev.info.product) or self._role(dev) != c.GAMEPAD:
                dev.close()
                raise NotAPad(path)
        except OSError:
            dev.close()
            return None
        return _EvdevPad(dev, open_touchpad_click(path))

    def hotplug_fileno(self) -> int:
        return self._mon.fileno()

    def poll_hotplug(self) -> list[tuple[str, str]]:
        out = []
        while True:
            d = self._mon.poll(timeout=0)
            if d is None:
                return out
            if d.device_node and d.sys_name.startswith("event") and d.action in ("add", "remove"):
                # On removal the properties are already gone: pass on all "remove",
                # the manager ignores paths it does not know.
                if d.action == "remove" or d.properties.get("ID_INPUT_JOYSTICK") == "1":
                    out.append((d.action, d.device_node))
