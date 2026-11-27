"""padmouse: the gamepad as mouse and keyboard for the desktop, browser and dialogs in games.

Mapping:
    left stick        pointer, with an acceleration curve; L3 held = fine mode
    right stick       scrolling, vertical and horizontal
    R2 / Cross        left mouse button (hold = drag)
    L2                right mouse button
    R3                middle mouse button
    D-pad             arrow keys
    Circle            Escape
    Square            Backspace
    Triangle          on-screen keyboard (callback; the shell opens it)
    L1 / R1           back / forward (mouse buttons 8/9, understood by browsers and Dolphin)
    PS, touchpad      padmouse does not touch them: PS belongs to the shell, the touchpad is
                      already a pointing device through the kernel (libinput) – otherwise double input
    Create, Options   unassigned (Options is part of PS + Options)

Game mode (profile="game", E64) for games without controller support (request 2026-10-18:
"Games that do not support a controller should still work with the controller"):
    left stick        W A S D
    right stick       mouse (look around, aim; in menus the pointer)
    R2 / L2           left / right mouse button;  R3 middle mouse button
    Cross             Space          Circle  C      Square   R      Triangle E
    L1 / R1           Q / F          L3      Left Shift (run)
    D-pad             arrow keys     Options Escape  Create   Tab
  This can be remapped per game (E109, option pad_keys via keys=…, game_keymap): every key except
  the sticks and PS to a target from TARGET_CODES (key by position, mouse button, mouse wheel or nothing).
  Without keys exactly the table above applies (GAME_DEFAULT).

Pointer mode (profile="cards", E97) for games that are played only with the mouse (request 2026-10-23:
"Could Hearthstone also be played without mouse-keyboard mode? When I leave controller mode
on, nothing happens"):
    left stick        pointer as in mouse mode;  L3 held = fine mode
    right stick       scrolling
    Cross / R2        left mouse button (select, play a card; hold = drag)
    Circle / L2       right mouse button (cancel)
    R3                middle mouse button      Options   Escape (the game's menu)
    Triangle          on-screen keyboard
    D-pad, L1, R1     jump of the pointer to fixed places of the game (layout, LAYOUTS), without
                      click; without a jump place arrow keys or nothing
    Hold Create + D-pad/L1/R1  remember the current pointer position for this key (E99, own
                      places, option pad_spots; they take precedence over LAYOUTS); this Create press is then
                      not a screenshot (the hold-back is done by service.py)

OptiScaler menu (profile="opti", E118), as long as OptiScaler's menu opened by the shell is open
(request 2026-10-25: "Can't that be controlled entirely with the controller?"). OptiScaler's ImGui menu
can be operated with the keyboard, but its gamepad control does not see the DualSense under Proton:
    D-pad             arrow keys (choose entry; after Cross on a slider: change value)
    Cross             Space (select, toggle, edit slider)
    Circle            Escape (back)         L1 / R1   Page up / Page down
    Options           Insert (closes the menu), then on_leave reports: the pad belongs to the game again
    otherwise as in mouse mode: left stick pointer, right stick scrolling, R2 / L2 left / right mouse button

Terminal mode (profile="term", E72) for the app "Claude Code" (couch-terminal). What the keys
do in the terminal is decided by the app; padmouse only sends fixed keys:
    D-pad, left stick  arrow keys             right stick  scrolling
    Cross Enter    Circle Escape    Square Backspace    R1 Tab
    Triangle       F9 (the app opens its input field), then the on-screen keyboard
    Options        F12 (commands)   L1  F10 (Shift+Tab: mode)   L2 / R2  F7 / F8 (scrolling)

Structure: PadMouse is pure logic and writes to a sink (Sink):
    XTestSink    XTEST into Gamescope's Xwayland (no device in the kernel)
    LogSink      only log, for tuning the curves on a real pad
Virtual input devices (uinput) deliberately do not exist here: Steam grabs every new
device and turns it into input on the desktop.
"""
from __future__ import annotations

import sys
from dataclasses import dataclass
from typing import Callable, Protocol

from . import ds_codes as c
from .padlogic import PadState, curve

# Ausgabe-Codes (linux/input-event-codes.h)
BTN_LEFT, BTN_RIGHT, BTN_MIDDLE, BTN_SIDE, BTN_EXTRA = 0x110, 0x111, 0x112, 0x113, 0x114
KEY_ESC, KEY_BACKSPACE, KEY_TAB, KEY_ENTER = 1, 14, 15, 28
KEY_UP, KEY_LEFT, KEY_RIGHT, KEY_DOWN = 103, 105, 106, 108
KEY_PAGEUP, KEY_PAGEDOWN, KEY_INSERT = 104, 109, 110
WHEEL_NOTCH = 120                      # one notch in high-resolution scroll units

KEYS = {c.CIRCLE: KEY_ESC, c.SQUARE: KEY_BACKSPACE}
# Keys mode (profile="keys") for apps with a TV interface (YouTube/VacuumTube): D-pad
# and left stick are arrow keys, Cross Enter, Circle Escape, Square Backspace; no pointer,
# no scrolling, no mouse buttons. VacuumTube's own pad polling did not arrive in Game Mode
# (2026-10-15 on the TV), arrow keys via XTEST did.
KEYS_TV = {c.CROSS: KEY_ENTER, c.CIRCLE: KEY_ESC, c.SQUARE: KEY_BACKSPACE}
STICK_KEY_ON, STICK_KEY_OFF = 0.6, 0.4    # stick as arrow key: pressed from here, released below
BUTTONS = {c.CROSS: BTN_LEFT, c.L1: BTN_SIDE, c.R1: BTN_EXTRA, c.R3: BTN_MIDDLE}
# Game mode (profile="game", E64): key codes by position, not by layout (W stays W, even on QWERTZ)
KEY_Q, KEY_W, KEY_E, KEY_R, KEY_A, KEY_S, KEY_D, KEY_F, KEY_C = 16, 17, 18, 19, 30, 31, 32, 33, 46
KEY_SPACE, KEY_LEFTSHIFT = 57, 42
KEY_F7, KEY_F8, KEY_F9, KEY_F10, KEY_F12 = 65, 66, 67, 68, 88
KEYS_GAME = {c.CROSS: KEY_SPACE, c.CIRCLE: KEY_C, c.SQUARE: KEY_R, c.TRIANGLE: KEY_E, c.L1: KEY_Q, c.R1: KEY_F,
             c.L3: KEY_LEFTSHIFT, c.OPTIONS: KEY_ESC, c.CREATE: KEY_TAB}
BUTTONS_GAME = {c.R3: BTN_MIDDLE}
# E109: key mapping per game in game mode. Names of the pad keys and targets as in library.model
# (PAD_KEY_BUTTONS, PAD_KEY_TARGETS); a target is ("key", code by position), ("button", mouse button),
# ("wheel", +1 up / -1 down) or None (nothing). The D-pad counts as a key per direction.
KEY_LEFTCTRL, KEY_LEFTALT = 29, 56
PAD_KEY_CODES = {"cross": c.CROSS, "circle": c.CIRCLE, "square": c.SQUARE, "triangle": c.TRIANGLE,
                 "l1": c.L1, "r1": c.R1, "l2": c.L2, "r2": c.R2, "l3": c.L3, "r3": c.R3,
                 "options": c.OPTIONS, "create": c.CREATE, "dpad_up": c.BTN_DPAD_UP, "dpad_down": c.BTN_DPAD_DOWN,
                 "dpad_left": c.BTN_DPAD_LEFT, "dpad_right": c.BTN_DPAD_RIGHT}
TARGET_CODES = {
    **{ch: ("key", code) for ch, code in zip("qwertyuiop", range(16, 26))},
    **{ch: ("key", code) for ch, code in zip("asdfghjkl", range(30, 39))},
    **{ch: ("key", code) for ch, code in zip("zxcvbnm", range(44, 51))},
    **{str(n % 10): ("key", 1 + n) for n in range(1, 11)},              # 1 … 9 = 2 … 10, 0 = 11
    **{"f%d" % n: ("key", 58 + n) for n in range(1, 11)}, "f11": ("key", 87), "f12": ("key", KEY_F12),
    "space": ("key", KEY_SPACE), "enter": ("key", KEY_ENTER), "esc": ("key", KEY_ESC), "tab": ("key", KEY_TAB),
    "backspace": ("key", KEY_BACKSPACE), "shift": ("key", KEY_LEFTSHIFT), "ctrl": ("key", KEY_LEFTCTRL),
    "alt": ("key", KEY_LEFTALT), "up": ("key", KEY_UP), "down": ("key", KEY_DOWN), "left": ("key", KEY_LEFT),
    "right": ("key", KEY_RIGHT), "mouse_left": ("button", BTN_LEFT), "mouse_right": ("button", BTN_RIGHT),
    "mouse_middle": ("button", BTN_MIDDLE), "wheel_up": ("wheel", 1), "wheel_down": ("wheel", -1), "none": None,
}
# The E64 mapping as such a table: KEYS_GAME, BUTTONS_GAME, R2/L2 left/right mouse button, D-pad arrows
GAME_DEFAULT = {**{b: ("key", k) for b, k in KEYS_GAME.items()}, **{b: ("button", k) for b, k in BUTTONS_GAME.items()},
                c.R2: ("button", BTN_LEFT), c.L2: ("button", BTN_RIGHT),
                c.BTN_DPAD_UP: ("key", KEY_UP), c.BTN_DPAD_DOWN: ("key", KEY_DOWN),
                c.BTN_DPAD_LEFT: ("key", KEY_LEFT), c.BTN_DPAD_RIGHT: ("key", KEY_RIGHT)}


def game_keymap(keys: dict | None = None) -> dict:
    """Effective mapping of game mode: GAME_DEFAULT (E64), on top of it keys {key: target} (option pad_keys,
    E109). Unknown keys and targets are dropped; validation already happens in library.model.pad_keys_value."""
    table = dict(GAME_DEFAULT)
    for name, target in (keys.items() if isinstance(keys, dict) else ()):
        code = PAD_KEY_CODES.get(name)
        if code is not None and isinstance(target, str) and target in TARGET_CODES:
            table[code] = TARGET_CODES[target]
    return table

# Terminal mode (profile="term", E72): Triangle (F9) additionally opens the on-screen keyboard
KEYS_TERM = {c.CROSS: KEY_ENTER, c.CIRCLE: KEY_ESC, c.SQUARE: KEY_BACKSPACE, c.TRIANGLE: KEY_F9,
             c.OPTIONS: KEY_F12, c.L1: KEY_F10, c.R1: KEY_TAB, c.L2: KEY_F7, c.R2: KEY_F8}
TRIGGERS_TERM = {c.L2_ANALOG: KEY_F7, c.R2_ANALOG: KEY_F8}
# OptiScaler menu (profile="opti", E118): Cross is the space bar here (selection in ImGui), clicking is done with R2
KEYS_OPTI = {c.CROSS: KEY_SPACE, c.L1: KEY_PAGEUP, c.R1: KEY_PAGEDOWN, c.OPTIONS: KEY_INSERT}
# Zeiger-Modus (profile="cards", E97)
KEYS_CARDS = {c.OPTIONS: KEY_ESC}
BUTTONS_CARDS = {c.CROSS: BTN_LEFT, c.CIRCLE: BTN_RIGHT, c.R3: BTN_MIDDLE}
DPAD_SPOTS = {(0, -1): c.BTN_DPAD_UP, (0, 1): c.BTN_DPAD_DOWN, (-1, 0): c.BTN_DPAD_LEFT, (1, 0): c.BTN_DPAD_RIGHT}
DPAD_BUTTONS = frozenset(DPAD_SPOTS.values())      # D-pad as keys (hid-steam and others), PadState.hat
# Jump places per game as a fraction of the screen (0…1, top left 0/0). Hearthstone (16:9; the board
# scales with the picture height): own hand at the bottom, own hero and hero power above it, opposing
# hero at the top, "end turn" at the right in the middle.
LAYOUTS = {
    "hearthstone": {
        c.BTN_DPAD_UP: (0.500, 0.190),      # opposing hero
        c.BTN_DPAD_DOWN: (0.500, 0.930),    # own hand (middle)
        c.BTN_DPAD_LEFT: (0.500, 0.760),    # own hero
        c.BTN_DPAD_RIGHT: (0.592, 0.755),   # hero power
        c.L1: (0.500, 0.550),               # own board: play a minion
        c.R1: (0.812, 0.455),               # Zug beenden
    },
}
WARP_MIN_WINDOW = 200        # smaller windows with focus (helpers, 1×1) do not count as game windows
# Own jump places (E99): hold Create + key to remember the pointer place. Names as in the option
# pad_spots (library.model.PAD_SPOT_KEYS); stored as a fraction of the window including its size
SPOT_BUTTONS = {"up": c.BTN_DPAD_UP, "down": c.BTN_DPAD_DOWN, "left": c.BTN_DPAD_LEFT, "right": c.BTN_DPAD_RIGHT,
                "l1": c.L1, "r1": c.R1}
SPOT_NAMES = {code: name for name, code in SPOT_BUTTONS.items()}
SPOT_HOLD = c.CREATE
# An own place applies only with (almost) the same aspect ratio as when it was remembered: with a different
# resolution per game the picture shifts, the fraction would miss (then the built-in place)
ASPECT_TOLERANCE = 0.03
ARROWS = (KEY_LEFT, KEY_RIGHT, KEY_UP, KEY_DOWN)
WASD = (KEY_A, KEY_D, KEY_W, KEY_S)
PROFILES = ("mouse", "keys", "game", "term", "cards", "opti")
OSK_BUTTON, PRECISION_BUTTON = c.TRIANGLE, c.L3


class Sink(Protocol):
    def move(self, dx: int, dy: int) -> None: ...
    def warp(self, fx: float, fy: float, aspect: float | None = None) -> bool | None: ...   # to a place, as a fraction
    # (fx, fy, width, height) of the pointer position as warp means it, None = unknown (own jump places, E99)
    def where(self) -> tuple | None: ...
    def scroll(self, v_hires: int, v_steps: int, h_hires: int, h_steps: int) -> None: ...
    def button(self, code: int, down: bool) -> None: ...
    def key(self, code: int, down: bool) -> None: ...
    def flush(self) -> None: ...
    def close(self) -> None: ...


@dataclass
class Config:
    deadzone: float = 0.18
    pointer_min: float = 45.0          # pixels/s right after the dead zone
    pointer_max: float = 1500.0        # pixels/s at full deflection
    pointer_exponent: float = 2.2      # >1: lots of travel in the slow range
    pointer_boost: float = 1.6         # after boost_after s of full deflection: factor for long distances
    boost_after: float = 0.45
    precision: float = 0.30            # factor while L3 is held
    scroll_max: float = 16.0           # notches/s at full deflection
    scroll_exponent: float = 1.8
    look_min: float = 60.0             # game mode: right stick as mouse, pixels/s behind the dead zone …
    look_max: float = 1400.0           # … and at full deflection (times the look factor from the game settings)
    look_exponent: float = 1.6         # flatter than for the pointer: aiming needs an even pace
    walk_on: float = 0.45              # game mode: left stick as W A S D, pressed from here …
    walk_off: float = 0.30             # … and released only below
    trigger_press: float = 0.55        # trigger counts as pressed from here …
    trigger_release: float = 0.35      # … and as released only below (otherwise the mouse button flutters)
    analog_triggers: bool = True       # False for pads without analog triggers: then BTN_TL2/BTN_TR2


class PadMouse:
    """Translates the events of ONE gamepad device. Several pads share a sink.

    With its own state (feed) or on the reader's state (state=…, handle): in the service
    the PadManager keeps the state anyway, so it is not maintained twice.
    """

    def __init__(self, sink: Sink, config: Config | None = None, osk_toggle: Callable[[], None] | None = None,
                 state: PadState | None = None, profile: str = "mouse", look: float = 1.0, layout: str = "",
                 spots: dict | None = None, on_spot: Callable[[str, dict], None] | None = None,
                 keys: dict | None = None, on_leave: Callable[[], None] | None = None):
        self.sink = sink
        self.on_leave = on_leave                # OptiScaler menu: Options has closed it (E118)
        self.profile = profile if profile in PROFILES else "mouse"
        # Game mode: effective mapping per pad key (E64, remapped with keys = option pad_keys, E109)
        self._game = game_keymap(keys) if self.profile == "game" else {}
        # Pointer mode: built-in jump places (fx, fy) and on top of them own ones (fx, fy, w, h; E99)
        self._base = dict(LAYOUTS.get(layout, {})) if self.profile == "cards" else {}
        self._own: dict[int, tuple] = {}
        self.on_spot = on_spot                  # (name, {x, y, w, h}): a place was remembered
        self.spot_taken = False                 # this Create press has remembered a place (no screenshot)
        self.set_spots(spots)
        self.look = min(4.0, max(0.25, float(look or 1.0)))     # game mode: pace of looking around
        self._stick = (0, 0)                    # keys and game mode: left stick as a direction
        self.cfg = config or Config()
        self.osk_toggle = osk_toggle
        self.state = state if state is not None else PadState()
        self.enabled = False
        # only what we pressed ourselves do we release: key -> sources (E109: two pad keys with
        # the same target share the key, like Cross and R2 the left mouse button)
        self._held_keys: dict[int, set] = {}
        self._held_buttons: dict[int, set] = {}  # mouse button -> sources (Cross and R2 share the left one)
        self._hat = (0, 0)
        self._hat_due = False                   # pointer mode: evaluate the D-pad at the end of the report (E99)
        self._trig: dict[int, bool] = {}        # trigger logically pressed (tracked also in the muted state)
        self._acc = [0.0, 0.0, 0.0, 0.0]        # remainders: pointer x/y, scrolling vertical/horizontal (hi-res)
        self._steps = [0, 0]                    # hi-res remainders for whole notches (old programs)
        self._last_tick: float | None = None
        self._full_since: float | None = None

    # --- on/off ------------------------------------------------------------------------
    def set_enabled(self, on: bool) -> None:
        if on == self.enabled:
            return
        self.enabled = on
        self._acc = [0.0, 0.0, 0.0, 0.0]
        self._steps = [0, 0]
        self._last_tick = None
        self._full_since = None
        if not on:
            self.release_all()
        else:
            self.adopt_state()

    def adopt_state(self) -> None:
        """What is already held now counts as known: only new key presses trigger something.

        Whoever starts the desktop with Cross and still holds R2 should not click there right away.
        """
        self._hat = self.state.hat
        self._trig = {axis: self.state.trigger(axis) >= self.cfg.trigger_press
                      for axis in (c.R2_ANALOG, c.L2_ANALOG)}

    def release_all(self) -> None:
        """Stuck keys would be fatal (mouse button permanently pressed): release everything."""
        for code in sorted(self._held_keys):
            self.sink.key(code, False)
        for code in sorted(self._held_buttons):
            self.sink.button(code, False)
        self._held_keys.clear()
        self._held_buttons.clear()
        self._hat = (0, 0)
        self._stick = (0, 0)
        self.sink.flush()

    def reset_clock(self) -> None:
        """After a pause of the tick: the first step only measures the time, moves nothing."""
        self._last_tick = None

    @property
    def wants_tick(self) -> bool:
        """A stick is deflected: pointer or scrolling need the tick."""
        if not self.enabled:
            return False
        dz = self.cfg.deadzone
        if self.profile == "keys":
            return self.state.left(dz) != (0.0, 0.0) or self._stick != (0, 0)
        if self.profile in ("game", "term"):
            return self.state.left(dz) != (0.0, 0.0) or self._stick != (0, 0) or self.state.right(dz) != (0.0, 0.0)
        return self.state.left(dz) != (0.0, 0.0) or self.state.right(dz) != (0.0, 0.0)

    @property
    def spots(self) -> dict:
        """Jump places per key: built-in ones, the own ones on top."""
        return {**self._base, **self._own}

    def set_spots(self, spots: dict | None) -> None:
        """Own jump places {name: {x, y, w, h}} (option pad_spots, E99); pointer mode only."""
        own: dict[int, tuple] = {}
        if self.profile == "cards":
            for name, spot in (spots or {}).items():
                code = SPOT_BUTTONS.get(name)
                try:
                    if code is not None:
                        own[code] = (float(spot["x"]), float(spot["y"]), int(spot["w"]), int(spot["h"]))
                except (KeyError, TypeError, ValueError):
                    continue
        self._own = own

    @property
    def _analog(self) -> bool:
        return self.cfg.analog_triggers and self.state.trigger_axes is not None

    # --- Output with bookkeeping -------------------------------------------------------
    def _key(self, code: int, down: bool, source: int | None = None) -> None:
        """Press or release a key. source: which pad key holds it (E109); it is released only when
        no source holds it any more. Without source (sticks, the fixed mappings) one source as before."""
        sources = self._held_keys.get(code)
        if down and self.enabled:
            if sources is None:
                self._held_keys[code] = {source}
                self.sink.key(code, True)
            else:
                sources.add(source)
        elif not down and sources is not None and source in sources:   # release also in the muted state
            sources.discard(source)
            if not sources:
                del self._held_keys[code]
                self.sink.key(code, False)

    def _press(self, target: tuple | None, down: bool, source: int) -> None:
        """Game mode (E109): press or release a target from game_keymap. The mouse wheel notches once per press;
        None (nothing) does nothing."""
        if target is None:
            return
        kind, code = target
        if kind == "key":
            self._key(code, down, source)
        elif kind == "button":
            self._button(code, down, source)
        elif kind == "wheel" and down and self.enabled:
            self.sink.scroll(code * WHEEL_NOTCH, code, 0, 0)

    def _button(self, code: int, down: bool, source: int) -> None:
        sources = self._held_buttons.get(code)
        if down and self.enabled:
            if sources is None:
                self._held_buttons[code] = {source}
                self.sink.button(code, True)
            else:
                sources.add(source)
        elif not down and sources is not None:          # release also in the muted state
            sources.discard(source)
            if not sources:
                del self._held_buttons[code]
                self.sink.button(code, False)

    # --- Input -------------------------------------------------------------------------
    def feed(self, etype: int, code: int, value: int) -> None:
        """Raw event with own state."""
        self.handle(etype, code, self.state.feed(etype, code, value))

    def handle(self, etype: int, code: int, change: tuple | None) -> None:
        """Raw event after the state has already taken it in (change = key change)."""
        if etype == c.EV_SYN:
            if self._hat_due:
                self._hat_due = False
                self._dpad_spots()
            self.sink.flush()
            return
        if change and change[1] in DPAD_BUTTONS:
            # If the pad reports its D-pad as keys instead of axes, the same applies as for the
            # axes; both paths read state.hat (E99). Otherwise no profile would receive arrow keys.
            if self.profile == "cards":
                self._hat_due = True
            elif self.profile == "game":
                self._dpad_game()
            else:
                self._dpad()
            return
        if self.profile == "keys":
            if change:
                _, button, down = change
                if button in KEYS_TV:
                    self._key(KEYS_TV[button], bool(down))
            elif etype == c.EV_ABS and code in (c.DPAD_X, c.DPAD_Y):
                self._dpad()
            return
        if self.profile == "term":
            if change:
                _, button, down = change
                if button in (c.L2, c.R2) and self._analog:
                    return                              # comes via the axis (_trigger_key)
                if button in KEYS_TERM:
                    self._key(KEYS_TERM[button], bool(down))
                    if button == OSK_BUTTON and down and self.enabled and self.osk_toggle:
                        self.sink.flush()               # first the app's input field, then the keyboard
                        self.osk_toggle()
            elif etype == c.EV_ABS:
                if code in (c.DPAD_X, c.DPAD_Y):
                    self._dpad()
                elif self._analog and code in TRIGGERS_TERM:
                    self._trigger_key(code, TRIGGERS_TERM[code])
            return
        if self.profile == "cards":
            if change:
                _, button, down = change
                if button == SPOT_HOLD:
                    if down:
                        self.spot_taken = False
                elif button in SPOT_NAMES and down and self.enabled and SPOT_HOLD in self.state.buttons:
                    self._remember(button)
                elif button in self.spots:
                    if down and self.enabled:
                        self._jump(button)
                elif button in KEYS_CARDS:
                    self._key(KEYS_CARDS[button], bool(down))
                elif button in BUTTONS_CARDS:
                    self._button(BUTTONS_CARDS[button], bool(down), button)
                elif button == OSK_BUTTON and down and self.enabled and self.osk_toggle:
                    self.osk_toggle()
                elif not self._analog and button in (c.R2, c.L2):
                    self._button(BTN_LEFT if button == c.R2 else BTN_RIGHT, bool(down), button)
            elif etype == c.EV_ABS:
                if code in (c.DPAD_X, c.DPAD_Y):
                    # only at the end of the report (EV_SYN): if both axes come in one report, it is
                    # a diagonal press and not a press to the right followed by one upwards
                    self._hat_due = True
                elif self._analog and code in (c.R2_ANALOG, c.L2_ANALOG):
                    self._trigger(code, BTN_LEFT if code == c.R2_ANALOG else BTN_RIGHT)
            return
        if self.profile == "game":
            # Mapping from game_keymap (E64, remapped per E109); every pad key is its own source
            if change:
                _, button, down = change
                if button in (c.R2, c.L2) and self._analog:
                    return                              # comes via the axis (_trigger_target)
                if button in self._game:
                    self._press(self._game[button], bool(down), button)
            elif etype == c.EV_ABS:
                if code in (c.DPAD_X, c.DPAD_Y):
                    self._dpad_game()
                elif self._analog and code in (c.R2_ANALOG, c.L2_ANALOG):
                    self._trigger_target(code, self._game.get(c.R2 if code == c.R2_ANALOG else c.L2))
            return
        if change:
            _, button, down = change
            if self.profile == "opti" and button in KEYS_OPTI:
                self._key(KEYS_OPTI[button], bool(down))
                if button == c.OPTIONS and not down and self.enabled and self.on_leave is not None:
                    self.sink.flush()                   # first Insert, then back to the game
                    self.on_leave()
            elif button in KEYS:
                self._key(KEYS[button], bool(down))
            elif button in BUTTONS:
                self._button(BUTTONS[button], bool(down), button)
            elif button == OSK_BUTTON and down and self.enabled and self.osk_toggle:
                self.osk_toggle()
            elif not self._analog and button in (c.R2, c.L2):
                self._button(BTN_LEFT if button == c.R2 else BTN_RIGHT, bool(down), button)
        elif etype == c.EV_ABS:
            if code in (c.DPAD_X, c.DPAD_Y):
                self._dpad()
            elif self._analog and code in (c.R2_ANALOG, c.L2_ANALOG):
                self._trigger(code, BTN_LEFT if code == c.R2_ANALOG else BTN_RIGHT)

    def _trigger(self, axis: int, out: int) -> None:
        v = self.state.trigger(axis)
        was = self._trig.get(axis, False)
        down = v > self.cfg.trigger_release if was else v >= self.cfg.trigger_press
        if down != was:
            self._trig[axis] = down
            self._button(out, down, axis)

    def _trigger_target(self, axis: int, target: tuple | None) -> None:
        """Game mode: trigger to its target (E109; without own mapping R2/L2 left/right mouse button),
        with the same threshold and source (the axis) as _trigger."""
        v = self.state.trigger(axis)
        was = self._trig.get(axis, False)
        down = v > self.cfg.trigger_release if was else v >= self.cfg.trigger_press
        if down != was:
            self._trig[axis] = down
            self._press(target, down, axis)

    def _trigger_key(self, axis: int, key: int) -> None:
        """Trigger as a key (terminal mode), with the same threshold as the mouse buttons."""
        v = self.state.trigger(axis)
        was = self._trig.get(axis, False)
        down = v > self.cfg.trigger_release if was else v >= self.cfg.trigger_press
        if down != was:
            self._trig[axis] = down
            self._key(key, down)

    def _arrows(self, old: tuple, new: tuple, keys: tuple = ARROWS) -> None:
        for old_v, new_v, neg, pos in ((old[0], new[0], keys[0], keys[1]),
                                       (old[1], new[1], keys[2], keys[3])):
            if old_v == new_v:
                continue
            if old_v:
                self._key(neg if old_v < 0 else pos, False)
            if new_v:
                self._key(neg if new_v < 0 else pos, True)

    def _stick_keys(self, keys: tuple = ARROWS, on: float = STICK_KEY_ON, off: float = STICK_KEY_OFF) -> None:
        """Left stick as keys (arrows or W A S D), per axis with threshold and fallback."""
        lx, ly = self.state.left(self.cfg.deadzone)
        new = []
        for v, old in ((lx, self._stick[0]), (ly, self._stick[1])):
            if old and abs(v) > off and (v > 0) == (old > 0):
                new.append(old)                         # stays pressed until it returns
            elif abs(v) >= on:
                new.append(1 if v > 0 else -1)
            else:
                new.append(0)
        new = tuple(new)
        if new != self._stick:
            self._arrows(self._stick, new, keys)
            self._stick = new
            self.sink.flush()

    def _look(self, dt: float) -> bool:
        """Game mode: right stick as relative mouse movement. True if something moved."""
        cfg = self.cfg
        rx, ry = self.state.right(cfg.deadzone)
        mag = (rx * rx + ry * ry) ** 0.5
        if mag <= 0.0:
            self._acc[0] = self._acc[1] = 0.0
            return False
        speed = (cfg.look_min + (cfg.look_max - cfg.look_min) * curve(mag, cfg.look_exponent)) * self.look
        self._acc[0] += rx / mag * speed * dt
        self._acc[1] += ry / mag * speed * dt
        dx, dy = int(self._acc[0]), int(self._acc[1])
        if not (dx or dy):
            return False
        self._acc[0] -= dx
        self._acc[1] -= dy
        self.sink.move(dx, dy)
        return True

    def _dpad(self) -> None:
        new = self.state.hat
        for old_v, new_v, neg, pos in ((self._hat[0], new[0], KEY_LEFT, KEY_RIGHT),
                                       (self._hat[1], new[1], KEY_UP, KEY_DOWN)):
            if old_v == new_v:
                continue
            if old_v:
                self._key(neg if old_v < 0 else pos, False)
            if new_v:
                self._key(neg if new_v < 0 else pos, True)
        self._hat = new

    def _dpad_game(self) -> None:
        """Game mode: the D-pad per direction to its target (E109), in the same order as _dpad
        (per axis first the old direction released, then the new one); without own mapping thus arrow keys."""
        new = self.state.hat
        for old_v, new_v, neg, pos in ((self._hat[0], new[0], c.BTN_DPAD_LEFT, c.BTN_DPAD_RIGHT),
                                       (self._hat[1], new[1], c.BTN_DPAD_UP, c.BTN_DPAD_DOWN)):
            if old_v == new_v:
                continue
            if old_v:
                way = neg if old_v < 0 else pos
                self._press(self._game.get(way), False, way)
            if new_v:
                way = neg if new_v < 0 else pos
                self._press(self._game.get(way), True, way)
        self._hat = new

    def _dpad_spots(self) -> None:
        """Pointer mode, once per report: the D-pad jumps to the place of the newly pressed
        direction; a direction without a place stays an arrow key (a single own place takes
        nothing from the others, E99). With Create held, the direction remembers the pointer place instead,
        but never diagonally: both directions would otherwise get the same place (E99)."""
        old, new = self._hat, self.state.hat
        self._hat = new
        spots = self.spots
        for axis, (neg, pos) in enumerate(((KEY_LEFT, KEY_RIGHT), (KEY_UP, KEY_DOWN))):
            if old[axis] == new[axis]:
                continue
            if old[axis]:
                self._key(neg if old[axis] < 0 else pos, False)     # only if we pressed them
            if not new[axis]:
                continue
            button = DPAD_SPOTS[(new[axis], 0) if axis == 0 else (0, new[axis])]
            if SPOT_HOLD in self.state.buttons:
                if self.enabled and new[0] and new[1]:
                    self.spot_taken = True      # diagonal: remember nothing, but no screenshot either
                elif self.enabled:
                    self._remember(button)
            elif button in spots:
                if self.enabled:
                    self._jump(button)
            else:
                self._key(neg if new[axis] < 0 else pos, True)

    def _jump(self, button: int) -> None:
        """Jump to the key's place, never with a click. An own place no longer fits if the window's
        aspect ratio has changed: then the built-in one applies, otherwise none."""
        own = self._own.get(button)
        if own is not None and own[3] > 0 and self.sink.warp(own[0], own[1], own[2] / own[3]) is not False:
            return
        base = self._base.get(button)
        if base is not None:
            self.sink.warp(*base)

    def _remember(self, button: int) -> None:
        """Create held + jump key (E99): current pointer place as this key's own place."""
        self.spot_taken = True                  # even without a result: this Create press is not a screenshot
        where = getattr(self.sink, "where", None)
        pos = where() if where is not None else None
        if not pos:
            return
        fx, fy, w, h = pos
        self._own[button] = (fx, fy, w, h)
        if self.on_spot is not None:
            self.on_spot(SPOT_NAMES[button], {"x": fx, "y": fy, "w": w, "h": h})

    # --- Bewegung ----------------------------------------------------------------------
    def tick(self, now: float) -> None:
        """Pointer and scrolling from the current stick state. Call on the tick as long as wants_tick."""
        last, self._last_tick = self._last_tick, now
        if self.profile == "keys":
            if self.enabled:
                self._stick_keys()
            return
        if self.profile == "game":
            if self.enabled:
                self._stick_keys(WASD, self.cfg.walk_on, self.cfg.walk_off)
                if last is not None and self._look(min(now - last, 0.05)):
                    self.sink.flush()
            return
        if self.profile == "term":
            if self.enabled:
                self._stick_keys()
                if last is not None and self._scroll(min(now - last, 0.05)):
                    self.sink.flush()
            return
        if not self.enabled or last is None:
            return
        dt = min(now - last, 0.05)             # do not make a jump after a hiccup
        cfg = self.cfg
        moved = False

        lx, ly = self.state.left(cfg.deadzone)
        mag = (lx * lx + ly * ly) ** 0.5
        if mag > 0.0:
            speed = cfg.pointer_min + (cfg.pointer_max - cfg.pointer_min) * curve(mag, cfg.pointer_exponent)
            if mag >= 0.98:
                self._full_since = self._full_since if self._full_since is not None else now
                if now - self._full_since >= cfg.boost_after:
                    speed *= cfg.pointer_boost
            else:
                self._full_since = None
            if PRECISION_BUTTON in self.state.buttons:
                speed *= cfg.precision
            self._acc[0] += lx / mag * speed * dt
            self._acc[1] += ly / mag * speed * dt
            dx, dy = int(self._acc[0]), int(self._acc[1])      # keep the remainder: slow = even
            if dx or dy:
                self._acc[0] -= dx
                self._acc[1] -= dy
                self.sink.move(dx, dy)
                moved = True
        else:
            self._full_since = None
            self._acc[0] = self._acc[1] = 0.0

        if self._scroll(dt):
            moved = True
        if moved:
            self.sink.flush()

    def _scroll(self, dt: float) -> bool:
        """Right stick as mouse wheel. True if it scrolled."""
        cfg = self.cfg
        rx, ry = self.state.right(cfg.deadzone)
        rmag = (rx * rx + ry * ry) ** 0.5
        if rmag <= 0.0:
            self._acc[2] = self._acc[3] = 0.0
            self._steps = [0, 0]
            return False
        rate = cfg.scroll_max * curve(rmag, cfg.scroll_exponent) * WHEEL_NOTCH * dt
        # Stick down (ry > 0) scrolls down = negative scroll direction
        self._acc[2] += -ry / rmag * rate
        self._acc[3] += rx / rmag * rate
        v, h = int(self._acc[2]), int(self._acc[3])
        if not (v or h):
            return False
        self._acc[2] -= v
        self._acc[3] -= h
        self._steps[0] += v
        self._steps[1] += h
        vs, hs = int(self._steps[0] / WHEEL_NOTCH), int(self._steps[1] / WHEEL_NOTCH)
        self._steps[0] -= vs * WHEEL_NOTCH
        self._steps[1] -= hs * WHEEL_NOTCH
        self.sink.scroll(v, vs, h, hs)
        return True


# --- Senken ----------------------------------------------------------------------------
class LogSink:
    """Only logs. For tuning the curves on a real pad, without any effect."""

    def __init__(self, out=sys.stdout):
        self.out = out

    def move(self, dx, dy): print(f"move {dx:+d} {dy:+d}", file=self.out)
    def warp(self, fx, fy, aspect=None): print(f"warp {fx:.3f} {fy:.3f}", file=self.out)
    def where(self): return None
    def scroll(self, v, vs, h, hs): print(f"scroll v={v:+d} ({vs:+d}) h={h:+d} ({hs:+d})", file=self.out)
    def button(self, code, down): print(f"button {code:#x} {'down' if down else 'up'}", file=self.out)
    def key(self, code, down): print(f"key {code} {'down' if down else 'up'}", file=self.out)
    def flush(self): self.out.flush()
    def close(self): pass


class XTestSink:
    """Inputs via the X extension XTEST into Gamescope's Xwayland.

    No device arises in the kernel: nothing that Steam could grab as a controller, nothing
    that is left over after a crash, and the inputs only land in this Gamescope session.
    Refuses every display that is not a Gamescope Xwayland (xtest.open_display).

    Limits: scrolling only in whole notches (X buttons 4-7). Keys go as key codes
    (evdev code + 8) and therefore need no mapping. Modifier keys arrive in the real
    session (xtest.py, point 1; KEYS_GAME sends L3 as Shift), only not in the invisible Gamescope.
    UNCONFIRMED: tested only in the invisible Gamescope, not in the real Game Mode on the TV.
    """
    X_BUTTON = {BTN_LEFT: 1, BTN_MIDDLE: 2, BTN_RIGHT: 3, BTN_SIDE: 8, BTN_EXTRA: 9}

    def __init__(self, display_name: str | None = None):
        from Xlib import X             # only here: unit tests do not need X
        from Xlib.ext import xtest as xt
        from .xtest import open_display
        self._X, self._fake = X, xt.fake_input
        self._d = open_display(display_name)
        self.display_name = self._d.get_display_name()

    def move(self, dx, dy):
        self._fake(self._d, self._X.MotionNotify, detail=1, x=dx, y=dy)      # detail=1: relativ

    def _area(self) -> tuple[int, int, int, int]:
        """What fractions refer to: the window with focus (a game can be smaller than the
        root; Gamescope only stretches it in the picture), without a usable window the whole screen."""
        s = self._d.screen()
        area = (0, 0, s.width_in_pixels, s.height_in_pixels)
        try:
            win = self._d.get_input_focus().focus
            g = win.get_geometry()
            if g.width >= WARP_MIN_WINDOW and g.height >= WARP_MIN_WINDOW:
                t = s.root.translate_coords(win, 0, 0)
                area = (t.x, t.y, g.width, g.height)
        except Exception:
            pass                        # focus PointerRoot/None or window just disappeared
        return area

    def warp(self, fx, fy, aspect=None):
        """Jump to a place (fraction of _area). aspect: aspect ratio when remembering an own
        place (E99); if the window deviates from it, nothing jumps and False is returned."""
        s = self._d.screen()
        x0, y0, w, h = self._area()
        if aspect and abs(w / h - aspect) > ASPECT_TOLERANCE * aspect:
            return False
        x = x0 + round(min(1.0, max(0.0, fx)) * (w - 1))
        y = y0 + round(min(1.0, max(0.0, fy)) * (h - 1))
        self._fake(self._d, self._X.MotionNotify, detail=0, root=s.root, x=x, y=y)   # detail=0: absolut
        return True

    def where(self):
        """Pointer place as a fraction of _area (the inverse of warp) including its size: (fx, fy, w, h).
        None if the pointer is next to the window with focus: a place pushed to the edge
        would not be the one that was shown (E99)."""
        p = self._d.screen().root.query_pointer()
        x0, y0, w, h = self._area()
        if not (x0 <= p.root_x < x0 + w and y0 <= p.root_y < y0 + h):
            return None
        fx = min(1.0, max(0.0, (p.root_x - x0) / max(1, w - 1)))
        fy = min(1.0, max(0.0, (p.root_y - y0) / max(1, h - 1)))
        return round(fx, 4), round(fy, 4), int(w), int(h)

    def _click(self, button, times):
        for _ in range(times):
            self._fake(self._d, self._X.ButtonPress, button)
            self._fake(self._d, self._X.ButtonRelease, button)

    def scroll(self, v, vs, h, hs):
        # positive means up = X button 4, or to the right = X button 7
        if vs:
            self._click(4 if vs > 0 else 5, abs(vs))
        if hs:
            self._click(7 if hs > 0 else 6, abs(hs))

    def button(self, code, down):
        self._fake(self._d, self._X.ButtonPress if down else self._X.ButtonRelease, self.X_BUTTON[code])

    def key(self, code, down):
        self._fake(self._d, self._X.KeyPress if down else self._X.KeyRelease, code + 8)

    def flush(self):
        self._d.flush()

    def pointer(self) -> tuple[int, int]:
        p = self._d.screen().root.query_pointer()
        return p.root_x, p.root_y

    def close(self):
        self._d.close()
