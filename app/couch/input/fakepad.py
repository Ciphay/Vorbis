"""Dummy backend: pads that exist only in memory.

In check mode (COUCH_TEST=1) the input service does not open real devices; otherwise the
controller someone is playing with right now would steer the tests. Instead it works with this
backend. It creates NO device in the kernel (no uinput): a FakePad is just an object that
delivers the same raw events as an evdev node.

In the same process:
    backend = FakeBackend()
    pad = backend.add("p1")                 # anstecken
    pad.press(ds_codes.CROSS); pad.press(ds_codes.CROSS, 0)
    backend.remove("p1")                    # unplug
From another process via a FIFO (environment variable COUCH_FAKE_PAD_FIFO), one
instruction per line:
    add p1 [dualsense|xbox] [name=My Pad]
    key p1 304 1            EV_KEY: code, 1 = pressed, 0 = released
    abs p1 0 32767          EV_ABS: code, value
    tap p1 304              press and release (two reports)
    battery p1 45 Discharging
    gone p1                 node vanishes on read (like ENODEV), without a udev message
    remove p1
Every key/abs line is a report of its own (with SYN_REPORT).

Axis ranges: without an argument like an Xbox pad (sticks -32768..32767, rest 0; triggers 0..255);
with "dualsense" like the real pad (sticks 0..255, rest 128). That way both are covered.
"""
from __future__ import annotations

import errno
import logging
import os
import stat
from typing import Callable

from . import ds_codes as c
from .padreader import DeviceGone

log = logging.getLogger("couch.input")

LAYOUTS = {
    "xbox": {c.ABS_X: (-32768, 32767), c.ABS_Y: (-32768, 32767), c.ABS_RX: (-32768, 32767), c.ABS_RY: (-32768, 32767),
             c.ABS_Z: (0, 255), c.ABS_RZ: (0, 255), c.ABS_HAT0X: (-1, 1), c.ABS_HAT0Y: (-1, 1)},
    "dualsense": dict(c.DUALSENSE_RANGES),
}
STICK_AXES = (c.ABS_X, c.ABS_Y, c.ABS_RX, c.ABS_RY)


class FakePad:
    """A pad in memory (PadDevice protocol from padreader)."""

    def __init__(self, ident: str, layout: str = "xbox", name: str | None = None,
                 battery: tuple[int, str] | None = None, on_change: Callable[[], None] | None = None):
        self.ident = ident
        self.path = f"fake:{ident}"
        self.uniq = ident
        self.layout = layout
        self.name = name or ("DualSense Wireless Controller" if layout == "dualsense" else "Mock pad")
        # The buttons are named as on the DualSense (position): the dummy presents itself as a Sony pad
        self.vendor, self.product = c.VENDOR_SONY, c.PRODUCT_DUALSENSE
        self._ranges = dict(LAYOUTS[layout])
        self.keys: set[int] = set()
        self.axes: dict[int, int] = {code: ((lo + hi + 1) // 2 if code in STICK_AXES else 0)
                                     for code, (lo, hi) in self._ranges.items()}
        self.queue: list[tuple[int, int, int]] = []
        # State the reader knows (delivered events). snapshot() returns THIS state:
        # Otherwise a button pressed right after "add" would count as "was already held
        # when opened" and would never be reported.
        self._seen_keys: set[int] = set()
        self._seen_axes: dict[int, int] = dict(self.axes)
        self.gone = False
        self.closed = False
        self.battery_state = battery
        self.rumbles: list[tuple] = []          # what the service has requested in vibration
        self.lightbar: tuple[int, int, int] | None = None
        self.player: int | None = None
        self._on_change = on_change

    # --- PadDevice ---------------------------------------------------------------------
    def fileno(self) -> None:
        return None                              # no file descriptor: the backend wakes the service

    def read(self) -> list[tuple[int, int, int]]:
        if self.gone:
            raise DeviceGone(self.path)
        out, self.queue = self.queue, []
        for etype, code, value in out:
            if etype == c.EV_KEY:
                (self._seen_keys.add if value else self._seen_keys.discard)(code)
            elif etype == c.EV_ABS:
                self._seen_axes[code] = value
        return out

    def snapshot(self) -> tuple[set[int], dict[int, int]]:
        return set(self._seen_keys), dict(self._seen_axes)

    def absinfo(self) -> dict[int, tuple[int, int]]:
        return dict(self._ranges)

    def close(self) -> None:
        self.closed = True

    def battery(self) -> tuple[int, str] | None:
        return self.battery_state

    def rumble(self, strong: float, weak: float, ms: int) -> None:
        self.rumbles.append((strong, weak, ms))

    def rumble_stop(self) -> None:
        self.rumbles.append(("stop",))

    def set_lightbar(self, r: int, g: int, b: int) -> bool:
        self.lightbar = (r, g, b)
        return True

    def set_player(self, number: int) -> bool:
        self.player = number
        return True

    # --- Control by the test ------------------------------------------------------
    def _changed(self) -> None:
        if self._on_change:
            self._on_change()

    def press(self, code: int, down: int = 1) -> None:
        (self.keys.add if down else self.keys.discard)(code)
        self.queue += [(c.EV_KEY, code, 1 if down else 0), (c.EV_SYN, c.SYN_REPORT, 0)]
        self._changed()

    def tap(self, code: int) -> None:
        self.press(code, 1)
        self.press(code, 0)

    def axis(self, code: int, value: int) -> None:
        self.axes[code] = value
        self.queue += [(c.EV_ABS, code, value), (c.EV_SYN, c.SYN_REPORT, 0)]
        self._changed()

    def stick(self, x: float, y: float, right: bool = False) -> None:
        """Set the stick to a vector -1..1 per axis (in one report)."""
        events = []
        for code, v in zip((c.ABS_RX, c.ABS_RY) if right else (c.ABS_X, c.ABS_Y), (x, y)):
            lo, hi = self._ranges[code]
            center = (lo + hi + 1) // 2
            raw = max(lo, min(hi, int(round(center + v * ((hi - center) if v >= 0 else (center - lo))))))
            self.axes[code] = raw
            events.append((c.EV_ABS, code, raw))
        self.queue += events + [(c.EV_SYN, c.SYN_REPORT, 0)]
        self._changed()

    def trigger(self, axis: int, amount: float) -> None:
        """Set the triggers (ABS_Z = L2, ABS_RZ = R2) to 0..1."""
        lo, hi = self._ranges[axis]
        self.axis(axis, int(round(lo + max(0.0, min(1.0, amount)) * (hi - lo))))


class FakeBackend:
    """Dummy backend (Backend protocol from padreader), optionally with a FIFO for other processes."""

    manual_read = True      # the pads have no file number: read all of them after every wake-up

    def __init__(self, fifo_path: str | None = None):
        self.devices: dict[str, FakePad] = {}       # by path ("fake:<id>")
        self.denied: dict[str, int] = {}            # path -> how often open() still fails (like EACCES)
        self._hotplug: list[tuple[str, str]] = []
        self._wake_r, self._wake_w = os.pipe2(os.O_NONBLOCK | os.O_CLOEXEC)
        self._fifo_fd: int | None = None
        self._fifo_buf = b""
        self.fifo_path = fifo_path
        if fifo_path:
            self._open_fifo(fifo_path)

    # --- Backend -----------------------------------------------------------------------
    def enumerate(self) -> list[str]:
        return sorted(self.devices)

    def open(self, path: str) -> FakePad | None:
        if self.denied.get(path, 0) > 0:
            self.denied[path] -= 1
            return None
        pad = self.devices.get(path)
        if pad is not None:
            pad.closed = False
        return pad

    def hotplug_fileno(self) -> int:
        return self._wake_r

    def poll_hotplug(self) -> list[tuple[str, str]]:
        try:
            while os.read(self._wake_r, 4096):
                pass
        except BlockingIOError:
            pass
        out, self._hotplug = self._hotplug, []
        return out

    # --- Steuerung ---------------------------------------------------------------------
    def _wake(self) -> None:
        try:
            os.write(self._wake_w, b"x")
        except BlockingIOError:
            pass                                 # pipe full: it will be woken anyway

    def add(self, ident: str, layout: str = "xbox", name: str | None = None,
            battery: tuple[int, str] | None = None) -> FakePad:
        """Plugs in a pad. The same name after remove() = the same pad comes back."""
        if f"fake:{ident}" in self.devices:
            return self.devices[f"fake:{ident}"]     # steckt schon
        pad = FakePad(ident, layout, name, battery, on_change=self._wake)
        self.devices[pad.path] = pad
        self._hotplug.append(("add", pad.path))
        self._wake()
        return pad

    def remove(self, ident: str) -> None:
        path = f"fake:{ident}"
        if self.devices.pop(path, None) is not None:
            self._hotplug.append(("remove", path))
            self._wake()

    def pad(self, ident: str) -> FakePad | None:
        return self.devices.get(f"fake:{ident}")

    def command(self, line: str) -> None:
        """Execute one text line (format see module header). Errors are logged."""
        parts = line.split()
        if not parts or parts[0].startswith("#"):
            return
        try:
            verb, ident, args = parts[0], parts[1], parts[2:]
            if verb == "add":
                layout = next((a for a in args if a in LAYOUTS), "xbox")
                name = next((line.split("name=", 1)[1].strip() for a in args if a.startswith("name=")), None)
                self.add(ident, layout, name)
                return
            if verb == "remove":
                self.remove(ident)
                return
            pad = self.pad(ident)
            if pad is None:
                raise KeyError(f"no pad {ident!r}")
            if verb == "key":
                pad.press(int(args[0], 0), int(args[1], 0))
            elif verb == "abs":
                pad.axis(int(args[0], 0), int(args[1], 0))
            elif verb == "tap":
                pad.tap(int(args[0], 0))
            elif verb == "battery":
                pad.battery_state = (int(args[0]), args[1] if len(args) > 1 else "Discharging")
                self._wake()
            elif verb == "gone":
                pad.gone = True
                self._wake()
            else:
                raise ValueError(f"unknown instruction {verb!r}")
        except (IndexError, ValueError, KeyError) as exc:
            log.warning("fakepad: line %r not understood: %s", line.strip(), exc)

    # --- FIFO --------------------------------------------------------------------------
    def _open_fifo(self, path: str) -> None:
        try:
            try:
                os.mkfifo(path, 0o600)
            except FileExistsError:
                pass
            if not stat.S_ISFIFO(os.stat(path).st_mode):
                raise OSError(errno.EINVAL, "not a FIFO", path)
            # Open for reading AND writing: otherwise the FIFO reports end-of-file as soon as the first
            # writer closes, and the main loop spins idle.
            self._fifo_fd = os.open(path, os.O_RDWR | os.O_NONBLOCK | os.O_CLOEXEC)
        except OSError as exc:
            log.warning("fakepad: FIFO %s not usable: %s", path, exc)
            self._fifo_fd = None

    def control_fileno(self) -> int | None:
        return self._fifo_fd

    def on_control_readable(self) -> None:
        """Execute lines from the FIFO."""
        if self._fifo_fd is None:
            return
        try:
            while True:
                chunk = os.read(self._fifo_fd, 4096)
                if not chunk:
                    break
                self._fifo_buf += chunk
        except BlockingIOError:
            pass
        except OSError as exc:
            log.warning("fakepad: FIFO read error: %s", exc)
            return
        *lines, self._fifo_buf = self._fifo_buf.split(b"\n")
        for raw in lines:
            self.command(raw.decode("utf-8", "replace"))

    def close(self) -> None:
        for fd in (self._wake_r, self._wake_w, self._fifo_fd):
            if fd is not None:
                try:
                    os.close(fd)
                except OSError:
                    pass
        self._fifo_fd = None
