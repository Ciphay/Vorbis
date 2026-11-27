"""Pure input logic without devices: dead zone, repeat, PS button, pad state, buttons for the UI.

Everything here receives the time as a parameter (monotonic seconds) and opens nothing. That way
it runs in tests with invented events and in Home with real ones.
"""
from __future__ import annotations

import math
from dataclasses import dataclass, field

from . import ds_codes as c


# --- Dead zone -------------------------------------------------------------------------
def radial_deadzone(x: float, y: float, inner: float = 0.18, outer: float = 0.96) -> tuple[float, float]:
    """Vector -1..1 per axis -> vector with magnitude 0..1, radial dead zone.

    Radial instead of per axis, because a per-axis dead zone slows down diagonal movement and the
    pointer then "sticks" to the axes. The rest is stretched to 0..1 so the movement
    starts at zero at the edge of the dead zone and does not jump.
    """
    mag = math.hypot(x, y)
    if mag <= inner:
        return 0.0, 0.0
    scaled = min(1.0, (mag - inner) / (outer - inner))
    return x / mag * scaled, y / mag * scaled


def stick_vector(raw_x: int, raw_y: int, inner: float = 0.18, outer: float = 0.96) -> tuple[float, float]:
    """Raw DualSense values (0..255, rest 128) -> vector with magnitude 0..1."""
    return radial_deadzone((raw_x - c.STICK_CENTER) / 127.0, (raw_y - c.STICK_CENTER) / 127.0, inner, outer)


def curve(magnitude: float, exponent: float) -> float:
    """Acceleration curve: small deflection fine, full deflection fast."""
    return max(0.0, min(1.0, magnitude)) ** exponent


# --- Navigation with key repeat --------------------------------------------------------
@dataclass
class NavRepeater:
    """Turns d-pad and stick into direction steps for menus.

    First step immediately, then a pause (delay), then repetition that gets faster from `interval` to
    `fast_interval`: long lists can be run through, a short press
    still jumps exactly one entry.
    """
    delay: float = 0.38
    interval: float = 0.13
    fast_interval: float = 0.055
    fast_after: int = 8            # this many repetitions until full speed
    stick_on: float = 0.60         # stick counts as pressed from this deflection …
    stick_off: float = 0.40        # … and only below this as released again (no flutter)

    _dir: tuple[int, int] = (0, 0)
    _next: float = 0.0
    _count: int = 0
    _stick: tuple[int, int] = (0, 0)

    def _stick_dir(self, sx: float, sy: float) -> tuple[int, int]:
        def axis(v: float, old: int) -> int:
            thr = self.stick_off if old else self.stick_on
            return (1 if v > 0 else -1) if abs(v) >= thr else 0
        # only the stronger axis: a slanted deflection should not trigger two steps
        if abs(sx) >= abs(sy):
            return axis(sx, self._stick[0]), 0
        return 0, axis(sy, self._stick[1])

    @property
    def active(self) -> bool:
        """A direction is being held: the repetition needs the tick."""
        return self._dir != (0, 0)

    def reset(self) -> None:
        self._dir, self._stick, self._count = (0, 0), (0, 0), 0

    def poll(self, hat: tuple[int, int], stick: tuple[float, float], now: float) -> list[tuple[int, int, bool]]:
        """Returns the steps due now as (dx, dy, repeat), up = (0, -1)."""
        self._stick = self._stick_dir(*stick)
        want = hat if hat != (0, 0) else self._stick
        if want[0] and want[1]:
            want = (want[0], 0)            # diagonal on the d-pad: horizontal wins
        if want == (0, 0):
            self._dir = (0, 0)
            return []
        if want != self._dir:
            self._dir, self._count, self._next = want, 0, now + self.delay
            return [(want[0], want[1], False)]
        if now < self._next:
            return []
        self._count += 1
        f = min(1.0, self._count / self.fast_after)
        step = self.interval + (self.fast_interval - self.interval) * f
        self._next += step
        if now >= self._next:
            # Main loop stall (E99): do not catch up on missed deadlines, that would be dozens of
            # steps at once and the focus would jump 20–30 entries. One step, tick from now on.
            self._next = now + step
        return [(want[0], want[1], True)]

    def update(self, hat: tuple[int, int], stick: tuple[float, float], now: float) -> list[tuple[int, int]]:
        """Like poll(), without the repeat flag."""
        return [(dx, dy) for dx, dy, _ in self.poll(hat, stick, now)]


# --- PS button -------------------------------------------------------------------------
PS_SHORT, PS_LONG = "short", "long"
PS_OPTIONS, PS_OPTIONS_DONE, PS_OPTIONS_CANCEL = "options", "options-done", "options-cancel"
# Screenshot (2026-10-21): PS held + Create, or Create alone (depending on the setting). Both
# arrive in every route; in a game the game still sees the Create button (no grabbing)
PS_CREATE, CREATE_SOLO = "create", "create-solo"
# Keyboard (2026-11-20): PS held + Square (the position of X on the Xbox pad, like Steam + X) for cases in which a
# game does not request a keyboard and there is no other way; the game itself requests it via Aurelia
PS_KEYBOARD = "keyboard"


@dataclass
class PsButton:
    """Short = Control Center, long = Home, PS + Options held = quit app.

    Short is only reported on release, otherwise a short press would come before every long one.
    Long is reported when the threshold is reached (not only on release), so that the
    UI reacts immediately. The combination deliberately needs 3 s and two keys far
    apart, because it costs unsaved game progress.

    PS + Create + Options is the supervisor's emergency combo: as soon as all three are pressed,
    this press reports nothing any more (a progress indicator already shown is cancelled).
    """
    long_after: float = 0.80
    quit_after: float = 3.0
    # The combination only reports after this period: with the emergency combo three fingers never land
    # at the same instant, and Options often arrives before Create.
    grace: float = 0.12

    _down_at: float | None = None
    _long_sent: bool = False
    _spoiled: bool = False          # PS was part of a combination: neither "short" nor "long"
    _dead: bool = False             # emergency combo or wake-up: nothing at all until release
    _chord_at: float | None = None
    _chord_shown: bool = False
    _chord_done: bool = False
    _create_at: float | None = None # PS + Create: since when (the screenshot comes after grace or on release)
    _create_sent: bool = False      # PS + Create has already reported a screenshot in this press
    _kbd_sent: bool = False         # PS + Square has already reported the keyboard in this press
    square_code: int = c.SQUARE     # Square or X on the Xbox pad (xpad reports it as BTN_NORTH, see button_name)

    def prime(self, pressed: set[int], now: float) -> None:
        """When opening a pad: a PS button that is already held (wake-up!) triggers nothing."""
        if c.PS in pressed:
            self._down_at, self._dead = now, True

    @property
    def pending(self) -> bool:
        """PS is held and something may still become due: the tick must run."""
        if self._down_at is None or self._dead:
            return False
        if self._create_at is not None and not self._create_sent:
            return True
        if self._chord_at is not None:
            return not self._chord_done
        return not self._spoiled and not self._long_sent

    def update(self, pressed: set[int], now: float) -> list[tuple[str, float]]:
        out: list[tuple[str, float]] = []
        if c.PS not in pressed:
            if self._down_at is not None:
                if self._chord_shown and not self._chord_done:
                    out.append((PS_OPTIONS_CANCEL, 0.0))
                elif self._create_at is not None and not self._create_sent and not self._dead:
                    out.append((PS_CREATE, 0.0))            # PS and Create released at the same time
                elif not self._spoiled and not self._long_sent and not self._dead:
                    out.append((PS_SHORT, 0.0))
                self._down_at = self._chord_at = self._create_at = None
                self._long_sent = self._spoiled = self._dead = False
                self._chord_shown = self._chord_done = self._create_sent = self._kbd_sent = False
            return out

        if self._down_at is None:
            self._down_at = now
        if self._dead:
            return out
        options = c.OPTIONS in pressed
        # PS + Square: keyboard, once per press; this PS press does not open the Control Center afterwards
        if self.square_code in pressed and not self._kbd_sent and not options:
            self._kbd_sent, self._spoiled = True, True
            out.append((PS_KEYBOARD, 0.0))
        if options and c.CREATE in pressed:
            if self._chord_shown and not self._chord_done:
                out.append((PS_OPTIONS_CANCEL, 0.0))
            self._dead, self._chord_at, self._chord_shown = True, None, False
            return out
        # PS + Create: screenshot, and this PS press does not open the Control Center afterwards. Only
        # after grace (if Options joins, it is the emergency combo) or as soon as Create is released
        if c.CREATE in pressed:
            if self._create_at is None:
                self._create_at, self._spoiled = now, True
            elif not self._create_sent and now - self._create_at >= self.grace:
                self._create_sent = True
                out.append((PS_CREATE, 0.0))
        elif self._create_at is not None and not self._create_sent:
            self._create_sent = True
            out.append((PS_CREATE, 0.0))

        if options and not self._long_sent and not self._chord_done:
            if self._chord_at is None:
                self._chord_at, self._spoiled = now, True
            held = now - self._chord_at
            if held >= self.quit_after:
                self._chord_done = True
                out.append((PS_OPTIONS_DONE, 1.0))
            elif held >= self.grace:
                self._chord_shown = True
                out.append((PS_OPTIONS, held / self.quit_after))
        elif self._chord_at is not None and not self._chord_done:
            # Options released, PS still held: aborted
            if self._chord_shown:
                out.append((PS_OPTIONS_CANCEL, 0.0))
            self._chord_at, self._chord_shown = None, False

        if not self._spoiled and not self._long_sent and now - self._down_at >= self.long_after:
            self._long_sent = True
            out.append((PS_LONG, 0.0))
        return out


# --- State of a pad --------------------------------------------------------------------
def _sign(v: int) -> int:
    return (v > 0) - (v < 0)


@dataclass
class PadState:
    """Last known state of a gamepad device, fed with raw evdev events.

    Axes are normalised with their reported range: the DualSense delivers 0..255, an
    Xbox pad -32768..32767, and both should react the same.
    """
    buttons: set[int] = field(default_factory=set)
    axes: dict[int, int] = field(default_factory=lambda: {
        c.LEFT_X: c.STICK_CENTER, c.LEFT_Y: c.STICK_CENTER,
        c.RIGHT_X: c.STICK_CENTER, c.RIGHT_Y: c.STICK_CENTER,
        c.L2_ANALOG: 0, c.R2_ANALOG: 0, c.DPAD_X: 0, c.DPAD_Y: 0,
    })
    ranges: dict[int, tuple[int, int]] = field(default_factory=lambda: dict(c.DUALSENSE_RANGES))
    right_axes: tuple[int, int] | None = (c.RIGHT_X, c.RIGHT_Y)
    trigger_axes: tuple[int, int] | None = (c.L2_ANALOG, c.R2_ANALOG)     # (L2, R2)
    # Pads with the right stick on Z/RZ and the triggers on BRAKE/GAS (Xbox Wireless): only the UI reads
    # these as L2/R2; the pad as mouse keeps its digital buttons
    ui_trigger_axes: tuple[int, int] | None = None

    def configure(self, ranges: dict[int, tuple[int, int]]) -> None:
        """Take over the axes of the opened device: ranges and which axis is which."""
        if not ranges:
            return
        self.ranges = {code: (lo, hi) for code, (lo, hi) in ranges.items() if hi > lo}
        have = set(self.ranges)
        self.ui_trigger_axes = None
        if {c.ABS_RX, c.ABS_RY} <= have:
            self.right_axes = (c.ABS_RX, c.ABS_RY)
            self.trigger_axes = (c.ABS_Z, c.ABS_RZ) if {c.ABS_Z, c.ABS_RZ} <= have else None
        elif {c.ABS_Z, c.ABS_RZ} <= have:
            # Simple HID pads put the right stick on Z/RZ and have no analog
            # triggers. Read as a trigger it would sit at "half pressed" at rest.
            self.right_axes, self.trigger_axes = (c.ABS_Z, c.ABS_RZ), None
            if {c.ABS_BRAKE, c.ABS_GAS} <= have:
                self.ui_trigger_axes = (c.ABS_BRAKE, c.ABS_GAS)
        else:
            self.right_axes = self.trigger_axes = None
        sticks = {c.LEFT_X, c.LEFT_Y, *(self.right_axes or ())}
        self.axes = {code: self._center(code) if code in sticks else (0 if lo <= 0 <= hi else lo)
                     for code, (lo, hi) in self.ranges.items()}

    def _center(self, code: int) -> int:
        lo, hi = self.ranges[code]
        return (lo + hi + 1) // 2

    def feed(self, etype: int, code: int, value: int) -> tuple[str, int, int] | None:
        """Processes an event; returns ("button", code, 0/1) on a button change."""
        if etype == c.EV_KEY:
            if value == 2:                      # kernel autorepeat: uninteresting
                return None
            was = code in self.buttons
            (self.buttons.add if value else self.buttons.discard)(code)
            if was != bool(value):
                return ("button", code, 1 if value else 0)
        elif etype == c.EV_ABS:
            self.axes[code] = value
        return None

    def resync(self, active_keys: set[int], abs_values: dict[int, int]) -> list[tuple[str, int, int]]:
        """After SYN_DROPPED or on opening: set the state anew, differences as events."""
        changes = [("button", k, 0) for k in sorted(self.buttons - active_keys)]
        changes += [("button", k, 1) for k in sorted(active_keys - self.buttons)]
        self.buttons = set(active_keys)
        self.axes.update(abs_values)
        return changes

    def _norm(self, code: int) -> float:
        rng = self.ranges.get(code)
        if rng is None:
            return 0.0
        center = (rng[0] + rng[1] + 1) // 2
        return (self.axes.get(code, center) - center) / ((rng[1] - center) or 1)

    @property
    def hat(self) -> tuple[int, int]:
        x, y = _sign(self.axes.get(c.DPAD_X, 0)), _sign(self.axes.get(c.DPAD_Y, 0))
        b = self.buttons
        if not x:
            x = (c.BTN_DPAD_RIGHT in b) - (c.BTN_DPAD_LEFT in b)
        if not y:
            y = (c.BTN_DPAD_DOWN in b) - (c.BTN_DPAD_UP in b)
        return x, y

    def left(self, inner: float = 0.18) -> tuple[float, float]:
        return radial_deadzone(self._norm(c.LEFT_X), self._norm(c.LEFT_Y), inner)

    def right(self, inner: float = 0.18) -> tuple[float, float]:
        if self.right_axes is None:
            return 0.0, 0.0
        return radial_deadzone(self._norm(self.right_axes[0]), self._norm(self.right_axes[1]), inner)

    def trigger(self, code: int) -> float:
        """Analog trigger 0..1; 0 if the pad has no analog triggers."""
        axes = self.trigger_axes or self.ui_trigger_axes
        if axes is None or code not in axes:
            return 0.0
        lo, hi = self.ranges.get(code, (0, c.TRIGGER_MAX))
        return max(0.0, min(1.0, (self.axes.get(code, lo) - lo) / (hi - lo)))

    def is_neutral(self) -> bool:
        """Nothing pressed, nothing deflected. Only then may a paused game continue."""
        return (not self.buttons and self.hat == (0, 0) and self.left() == (0.0, 0.0)
                and self.right() == (0.0, 0.0)
                and self.trigger(c.L2_ANALOG) < 0.1 and self.trigger(c.R2_ANALOG) < 0.1)


# --- Buttons for the UI ----------------------------------------------------------------
DIRECTIONS = {(0, -1): "up", (0, 1): "down", (-1, 0): "left", (1, 0): "right"}
TRIGGER_PRESS, TRIGGER_RELEASE = 0.35, 0.20     # L2/R2 as a button; distance against flutter (Xbox triggers: a short pull must count)


class PadLogic:
    """What the UI sees of ONE pad: buttons, directions with repeat, PS gestures.

    update() runs after every report from the pad and on the tick and returns
        ("press", name, repeat)         name from cross circle square triangle l1 r1 l2 r2 l3 r3
                                        options create touchpad up down left right rs-up rs-down
                                        rs-left rs-right
        ("ps", kind, progress)          kind from short long options options-done options-cancel
                                        create (PS + Create) create-solo (Create without PS)
    Only the press is reported. As long as PS is held, the pad belongs to the system level.
    """

    def __init__(self, state: PadState, positional: bool = True, ps_long: float = 0.8, ps_quit: float = 3.0):
        self.state = state
        self.positional = positional
        self.ps = PsButton(long_after=ps_long, quit_after=ps_quit)
        self.ps.square_code = c.BTN_WEST if positional else c.BTN_NORTH
        self.nav = NavRepeater()
        # right stick scrolls lists and long texts: somewhat faster than the focus steps
        self.rs = NavRepeater(delay=0.28, interval=0.10, fast_interval=0.045)
        self.enabled = True
        self._seen: set[str] = set()
        self._blocked: set[str] = set()
        self._nav_blocked = self._rs_blocked = False
        self._trig = {"l2": False, "r2": False}
        self._create_down = False

    def prime(self, now: float) -> None:
        """After opening: whatever is already held does not count as a press."""
        self.ps.prime(self.state.buttons, now)
        self._create_down = c.CREATE in self.state.buttons
        self.hold_off()

    def set_enabled(self, on: bool) -> None:
        """Off = the UI gets no buttons (a game is in front); PS keeps running."""
        self.enabled = on
        self.hold_off()

    @property
    def needs_tick(self) -> bool:
        return self.ps.pending or (self.enabled and (self.nav.active or self.rs.active))

    def _down(self) -> set[str]:
        st = self.state
        names = set()
        ui_axes = st.trigger_axes or st.ui_trigger_axes
        for code in st.buttons:
            name = c.button_name(code, self.positional)
            # PS runs via PsButton; the digital triggers would arrive twice (digital and analog)
            if name is None or name == "ps" or (ui_axes and name in ("l2", "r2")):
                continue
            names.add(name)
        if ui_axes:
            for name, axis in zip(("l2", "r2"), ui_axes):
                value = st.trigger(axis)
                down = value > TRIGGER_RELEASE if self._trig[name] else value >= TRIGGER_PRESS
                self._trig[name] = down
                if down:
                    names.add(name)
        return names

    @staticmethod
    def _held(hat: tuple[int, int], stick: tuple[float, float], rep: NavRepeater) -> bool:
        return hat != (0, 0) or max(abs(stick[0]), abs(stick[1])) >= rep.stick_off

    def hold_off(self) -> None:
        """Everything that is pressed or deflected now counts again only after release.

        After a change of target (game -> overlay, overlay -> home) the button that triggered
        the change, or that happens to be held, must trigger nothing in the new target.
        """
        st = self.state
        self._seen = self._down()
        self._blocked = set(self._seen)
        self._nav_blocked = self._held(st.hat, st.left(), self.nav)
        self._rs_blocked = self._held((0, 0), st.right(), self.rs)
        self.nav.reset()
        self.rs.reset()

    def _steps(self, rep: NavRepeater, hat, stick, blocked: bool, prefix: str, now: float, out: list) -> bool:
        if blocked:
            if self._held(hat, stick, rep):
                return True
            rep.reset()
        for dx, dy, repeat in rep.poll(hat, stick, now):
            out.append(("press", prefix + DIRECTIONS[(dx, dy)], repeat))
        return False

    def update(self, now: float) -> list[tuple[str, str, float]]:
        st = self.state
        out: list = [("ps", kind, value) for kind, value in self.ps.update(st.buttons, now)]
        # Create without PS, even if the buttons currently do not belong to the UI (game in front)
        create = c.CREATE in st.buttons
        if create and not self._create_down and c.PS not in st.buttons:
            out.append(("ps", CREATE_SOLO, 0.0))
        self._create_down = create
        if c.PS in st.buttons:
            self.hold_off()
            return out
        if not self.enabled:
            return out
        down = self._down()
        self._blocked &= down
        for name in sorted(down - self._seen - self._blocked):
            out.append(("press", name, False))
        self._seen = down
        self._nav_blocked = self._steps(self.nav, st.hat, st.left(), self._nav_blocked, "", now, out)
        self._rs_blocked = self._steps(self.rs, (0, 0), st.right(), self._rs_blocked, "rs-", now, out)
        return out
