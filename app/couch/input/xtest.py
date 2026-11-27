"""Type text and keys through XTEST into the Gamescope Xwayland of the front app.

For our own on-screen keyboard. No input device is created in the kernel (no uinput):
the input goes through Xwayland and libei via Gamescope to the window with
keyboard focus and only takes effect in this Gamescope session.

What was measured in the invisible Gamescope 3.16 and determines the design:

1. Modifier keys: in the invisible Gamescope 3.16, Shift and AltGr did not arrive via XTEST. In the
   real session (TV, 2026-10-22) they do arrive: xdotool typed "@", capital letters and
   "!" into the Rockstar Launcher, and the login went through. The temporarily remapped key
   (ChangeKeyboardMapping), however, does NOT arrive there: "Ab@!Z" became "b", no
   capital letters and no "@" could be typed. Therefore: characters on the layout with the Shift or
   AltGr key (level 2 or 3); only characters that are not on it at all (€ on us) get
   a temporary own, otherwise unused keycode as a fallback.
   Addendum 2026-10-24: for GTK windows (own browser, terminal) Gamescope does NOT pass Shift and Ctrl
   from XTEST on, not even with xdotool and pauses ("@" became "2", Ctrl+A an "a"). Text goes
   there directly instead (oskdirect, shell.OSK_DIRECT); only keys without Shift come from here.
2. The first XTEST key press switches Gamescope to its virtual keyboard; in doing so
   Xwayland replaces the whole layout (e.g. us -> de) and discards own mappings.
   That is why a probe key (VoidSymbol, does nothing) is pressed before typing and its
   arrival is awaited; only then is the layout read. If someone later replaces the
   layout (MappingNotify over many keys), this starts over.
3. Whether a key arrived is shown by an XInput2 raw event on THIS X server. If it
   does not come, no window here has keyboard focus (the app is on the other server or the
   overlay holds the input): then nothing is typed and the error is reported, instead of sending characters
   with the wrong layout into a foreign window.

Displays without GAMESCOPE_XWAYLAND_SERVER_ID are refused: DISPLAY=:0 is outside the
game mode the user's desktop.
"""
from __future__ import annotations

import logging
import os
import select
import struct
import time
from collections import deque
from typing import Callable

log = logging.getLogger("couch.input")


class NotGamescope(RuntimeError):
    """The display is not a Gamescope Xwayland. Nothing is ever typed or clicked there."""


def is_gamescope_display(d) -> bool:
    """Is this the X server of a Gamescope? Detected by GAMESCOPE_XWAYLAND_SERVER_ID on the root.

        Any GAMESCOPE… property is NOT enough: the Steam client also sets some on the
        KDE desktop (GAMESCOPE_ALLOW_TEARING, GAMESCOPE_COMPOSITE_FORCE …) on the root
        of KWin's Xwayland. The server id is written only by Gamescope itself.
    """
    try:
        atom = d.get_atom("GAMESCOPE_XWAYLAND_SERVER_ID", only_if_exists=True)
        if not atom:
            return False
        return d.screen().root.get_full_property(atom, 0) is not None      # 0 = AnyPropertyType
    except Exception:
        return False


def open_display(name: str | None):
    """X connection for XTEST. Raises NotGamescope if no Gamescope runs there."""
    from Xlib import display           # erst hier: Unit-Tests brauchen kein X
    from .. import xfix
    d = xfix.repair(display.Display(name))
    try:
        if not is_gamescope_display(d):
            raise NotGamescope(f"{d.get_display_name()} is not a Gamescope Xwayland")
        if not d.query_extension("XTEST"):
            raise RuntimeError(f"{d.get_display_name()}: X-Server ohne XTEST")
    except Exception:
        d.close()
        raise
    return d


# X keycode = evdev code + 8, independent of the keyboard layout
KEYCODES = {
    "Return": 36, "BackSpace": 22, "Escape": 9, "Tab": 23, "space": 65, "Delete": 119,
    "Up": 111, "Down": 116, "Left": 113, "Right": 114,
    "Home": 110, "End": 115, "Page_Up": 112, "Page_Down": 117,
    "Insert": 118,                      # Insert: opens the OptiScaler menu (E118)
    # E139: key bindings in Discord (discord.KEYS); only as a combination via press_combo
    "F11": 95, "F12": 96, "Control_L": 37, "Shift_L": 50, "Alt_L": 64,
}
_ALIASES = {"enter": "Return", "esc": "Escape", "backspace": "BackSpace", "del": "Delete", "ins": "Insert",
            "pageup": "Page_Up", "pagedown": "Page_Down", "page_up": "Page_Up", "page_down": "Page_Down"}
_BY_LOWER = {name.lower(): name for name in KEYCODES}


def keycode_for(name: str) -> int:
    """Keycode for a key name ("Return", "BackSpace", "Escape", "Tab", arrows …)."""
    key = _ALIASES.get(name.lower()) or _BY_LOWER.get(name.lower())
    if key is None:
        raise ValueError(f"unknown key: {name!r}")
    return KEYCODES[key]


def keysym_to_char(keysym: int) -> str | None:
    if 0x20 <= keysym <= 0x7E or 0xA0 <= keysym <= 0xFF:
        return chr(keysym)                      # Latin-1: Keysym = Codepunkt
    if 0x01000100 <= keysym <= 0x0110FFFF:
        return chr(keysym - 0x01000000)         # Unicode-Keysym
    return None                                 # function, dead and Alt keys


def char_to_keysym(ch: str) -> int | None:
    cp = ord(ch)
    if 0x20 <= cp <= 0x7E or 0xA0 <= cp <= 0xFF:
        return cp
    if cp >= 0x100:
        return 0x01000000 | cp
    return None                                 # Steuerzeichen


_VOID = 0xFFFFFF                # VoidSymbol: Taste ohne Wirkung
_SHIFT_L, _LEVEL3 = 0xFFE1, 0xFE03      # Shift_L, ISO_Level3_Shift (AltGr)
_GENERIC_EVENT = 35
_RAW_KEY_RELEASE = 14           # XI_RawKeyRelease
_CONTROL = {"\n": "Return", "\r": "Return", "\t": "Tab", "\b": "BackSpace", "\x1b": "Escape"}


class XTestTyper:
    """Types text and keys. Works through a queue without blocking.

            typer = XTestTyper(":1")
            typer.type_text("Grüße"); typer.press_key("Return")
            wait = typer.pump()        # seconds until the next needed call, None = done
        The service calls pump() when the X connection is readable (fileno()) and after the reported
        deadline. For tools and tests run() blocks until everything is typed.
    """
    ACK_TIMEOUT = 0.30      # how long the acknowledgement of a key may stay out
    COMBO_HOLD = 0.12       # E139: how long a combination stays pressed (anyone who only polls the key state
    #                         would never see a press and release in the same instant)
    REUSE_AFTER = 0.15      # only then does a replacement keycode get a different character:
    #                         the receiver reads the layout only when it processes the key
    RELEASE_AFTER = 2.0     # idle time after which the temporary mappings disappear
    CONFIRM_FOR = 1.0       # how long an acknowledgement counts as proof that the keyboard focus is right
    BLIND_SETTLE = 0.08     # replacement for the acknowledgement when XInput2 is missing

    def __init__(self, display_name: str | None = None, *, on_error: Callable[[str], None] | None = None,
                 clock: Callable[[], float] = time.monotonic, blind: bool | None = None):
        from Xlib import X
        from Xlib.ext import xtest
        self._X, self._fake = X, xtest.fake_input
        self._d = open_display(display_name)
        self.display_name = self._d.get_display_name()
        self._d.set_error_handler(lambda err, _req=None: log.warning("xtest: X error %s", err))
        self._clock = clock
        self.on_error = on_error
        self.errors: list[str] = []
        self.broken = False                     # X connection lost: the owner has to close
        if blind is None:
            blind = os.environ.get("COUCH_XTEST_BLIND") == "1"
        self._xi_opcode = None if blind else self._init_xi()
        self._listening = False
        self._queue: deque[tuple[str, object]] = deque()
        self._primed = False
        self._priming_at: float | None = None
        self._probe: int | None = None
        self._width = 1
        self._table: dict[str, int] = {}        # Zeichen ohne Umschalttaste -> Tastencode
        self._shifted: dict[str, tuple[int, tuple[int, ...]]] = {}   # Zeichen -> (Tastencode, Umschalttasten)
        self._free: list[int] = []              # unbenutzte Tastencodes
        self._slots: dict[str, int] = {}        # character -> temporarily assigned keycode
        self._slot_time: dict[int, float] = {}
        self._pending: dict[int, int] = {}      # keycode -> sent, but not yet acknowledged
        self._sent: dict[int, float] = {}
        self._timed_out: set[int] = set()
        self._own_maps: dict[int, int] = {}     # keycode -> own mappings whose echo is still pending
        self._last_send = 0.0
        self._confirmed_at = float("-inf")      # time of the last acknowledgement

    # --- Aufbau ------------------------------------------------------------------------
    def _init_xi(self) -> int | None:
        """Register XInput 2.2. With 2.0 raw events would not arrive while a game holds a grab."""
        try:
            from Xlib.ext import xinput
            if not self._d.has_extension(xinput.extname):
                return None
            opcode = self._d.display.get_extension_major(xinput.extname)
            xinput.XIQueryVersion(display=self._d.display, opcode=opcode, major_version=2, minor_version=2)
            return opcode
        except Exception as exc:
            log.warning("xtest: XInput2 not usable (%s): typing without acknowledgement", exc)
            return None

    def _listen(self, on: bool) -> None:
        """Subscribe to raw events only while typing: otherwise every key of the player wakes us."""
        if self._xi_opcode is None or on == self._listening:
            return
        from Xlib.ext import xinput
        self._d.screen().root.xinput_select_events(
            [(xinput.AllMasterDevices, xinput.RawKeyReleaseMask if on else 0)])
        self._listening = on

    def fileno(self) -> int:
        return self._d.fileno()

    @property
    def busy(self) -> bool:
        return bool(self._queue) or any(self._pending.values())

    # --- Jobs ----------------------------------------------------------------------
    def type_text(self, text: str) -> None:
        for ch in text:
            if ch in _CONTROL:
                self._queue.append(("key", KEYCODES[_CONTROL[ch]]))
            else:
                self._queue.append(("char", ch))

    def press_key(self, name: str) -> None:
        self._queue.append(("key", keycode_for(name)))

    def press_combo(self, names, hold: float | None = None) -> None:
        """E139: key combination, e.g. ("Control_L", "Shift_L", "Alt_L", "F11"): press the modifiers in this order,
                then the last key, hold everything for hold seconds, release in reverse order. Acknowledgement
                works as for any key, through the release of the last one."""
        codes = [keycode_for(n) for n in names]
        if not codes:
            raise ValueError("empty key combination")
        self._queue.append(("combo", (tuple(codes[:-1]), codes[-1],
                                      self.COMBO_HOLD if hold is None else max(0.0, float(hold)))))

    # --- Ablauf ------------------------------------------------------------------------
    def pump(self, now: float | None = None) -> float | None:
        """Types whatever is possible right now. Returns the wait until the next call or None."""
        now = self._clock() if now is None else now
        try:
            return self._pump(now)
        except Exception as exc:       # X connection gone: none of this may hit the caller
            self.broken = True
            self._fail(f"Typing cancelled: {exc!r}")
            return None

    def run(self, timeout: float = 5.0) -> bool:
        """Blocking for tools and tests: True if everything was typed without errors."""
        seen = len(self.errors)
        end = self._clock() + timeout
        while True:
            wait = self.pump()
            if not self.busy:
                return len(self.errors) == seen
            if self._clock() >= end:
                self._fail("Typing canceled: timed out")
                return False
            select.select([self._d.fileno()], [], [], min(wait or 0.02, 0.05))

    def _pump(self, now: float) -> float | None:
        self._drain(now)
        if self._queue:
            self._listen(True)
        while self._queue:
            if not self._primed:
                wait = self._prime(now)
                if wait is not None:
                    self._d.flush()
                    return wait
                continue
            kind, value = self._queue[0]
            mods: tuple[int, ...] = ()
            if kind == "release":
                # E139: second half of a held combination
                held, code, at = value
                if now < at:
                    self._d.flush()
                    return at - now
                self._queue.popleft()
                self._fake(self._d, self._X.KeyRelease, code)
                for mod in reversed(held):
                    self._fake(self._d, self._X.KeyRelease, mod)
                self._pending[code] = self._pending.get(code, 0) + 1
                self._sent[code] = now
                self._last_send = now
                continue
            if kind == "combo":
                held, code, hold = value
                if (self._xi_opcode is not None and now - self._confirmed_at > self.CONFIRM_FOR
                        and any(self._pending.values())):
                    self._d.flush()
                    return 0.02
                self._queue.popleft()
                for mod in held:
                    self._fake(self._d, self._X.KeyPress, mod)
                self._fake(self._d, self._X.KeyPress, code)
                self._last_send = now
                self._queue.appendleft(("release", (held, code, now + hold)))
                continue
            if kind == "key":
                code = value
            elif value not in self._table and value in self._shifted:
                code, mods = self._shifted[value]
            else:
                code = self._keycode_for_char(value, now)
                if code is None:                   # all replacement keycodes are still warm
                    self._d.flush()
                    return 0.02
                if code == 0:
                    self._queue.popleft()
                    self._error(f"Character {value!r} can't be typed")
                    continue
            if (self._xi_opcode is not None and now - self._confirmed_at > self.CONFIRM_FOR
                    and any(self._pending.values())):
                # After a pause first send ONE key and wait for its acknowledgement: if in the meantime
                # another window has the keyboard focus, at most this one key lands there.
                self._d.flush()
                return 0.02
            self._queue.popleft()
            self._tap(code, now, mods)
        self._d.flush()
        if any(self._pending.values()):
            return 0.05
        idle = now - self._last_send
        if self._slots or self._listening:
            if idle < self.RELEASE_AFTER:
                return self.RELEASE_AFTER - idle
            self._release_slots()
            self._listen(False)
            self._d.flush()
        return None

    def _drain(self, now: float) -> None:
        X = self._X
        while self._d.pending_events():
            ev = self._d.next_event()
            if ev.type == X.MappingNotify:
                if ev.request != X.MappingKeyboard:
                    continue
                if ev.count > 1:
                    # many keys at once = new layout (expected during the probe)
                    if self._priming_at is None:
                        self._forget_keymap()
                    self._own_maps.clear()
                elif self._own_maps.get(ev.first_keycode):
                    self._own_maps[ev.first_keycode] -= 1          # Echo einer eigenen Zuordnung
                else:
                    self._foreign_change(ev.first_keycode)
            elif (ev.type == _GENERIC_EVENT and self._xi_opcode is not None
                  and ev.extension == self._xi_opcode and ev.evtype == _RAW_KEY_RELEASE):
                code = struct.unpack_from("=I", ev.data, 6)[0]     # after deviceid (2) and time (4)
                if self._pending.get(code):
                    self._pending[code] -= 1
                    self._confirmed_at = now
        limit = self.BLIND_SETTLE if self._xi_opcode is None else self.ACK_TIMEOUT
        lost = False
        for code, count in self._pending.items():
            if count and now - self._sent.get(code, now) >= limit:
                self._pending[code] = 0
                if self._xi_opcode is not None:
                    self._timed_out.add(code)
                    lost = lost or code != self._probe
        if lost:
            self._fail("Typing canceled: keystrokes are no longer arriving (keyboard focus lost?)")

    def _foreign_change(self, code: int) -> None:
        """Someone else remapped a keycode (a second program that types the way we do)."""
        for table in (self._table, self._slots):
            for ch in [ch for ch, mapped in table.items() if mapped == code]:
                del table[ch]
        for ch in [ch for ch, (mapped, keys) in self._shifted.items() if code == mapped or code in keys]:
            del self._shifted[ch]
        self._slot_time.pop(code, None)
        if code in self._free:
            self._free.remove(code)
        if code == self._probe:
            self._primed = False               # without the probe a layout change cannot be waited for

    def _forget_keymap(self) -> None:
        self._primed = False
        self._slots.clear()
        self._slot_time.clear()
        self._free = []
        self._probe = None

    def _load_keymap(self) -> None:
        lo, hi = self._d.display.info.min_keycode, self._d.display.info.max_keycode
        rows = self._d.get_keyboard_mapping(lo, hi - lo + 1)
        self._width = len(rows[0]) if rows else 1
        table: dict[str, int] = {}
        shifted: dict[str, tuple[int, tuple[int, ...]]] = {}
        free: list[int] = []
        mods = {sym: lo + i for i, syms in reversed(list(enumerate(rows))) for sym in syms[:1] if sym in (_SHIFT_L, _LEVEL3)}
        shift, level3 = mods.get(_SHIFT_L), mods.get(_LEVEL3)
        # columns of the core layout: 0 none, 1 Shift, 4 AltGr, 5 AltGr+Shift (2/3 = second group)
        levels = [(1, (shift,)), (4, (level3,)), (5, (shift, level3))]
        for i, syms in enumerate(rows):
            code = lo + i
            if all(sym in (0, _VOID) for sym in syms):
                # unused (or only our probe from an earlier round): usable as a replacement
                if code > 8:                   # 8 would be KEY_RESERVED
                    free.append(code)
                continue
            ch = keysym_to_char(syms[0])
            if ch is not None and ch not in table:
                table[ch] = code
            for col, keys in levels:
                ch = keysym_to_char(syms[col]) if col < len(syms) and all(keys) else None
                if ch is not None and ch not in shifted:
                    shifted[ch] = (code, keys)
        self._table, self._shifted, self._free = table, shifted, free
        self._slots.clear()
        self._slot_time.clear()

    def _map(self, code: int, keysym: int) -> None:
        self._d.change_keyboard_mapping(code, [(keysym,) * self._width])
        self._own_maps[code] = self._own_maps.get(code, 0) + 1     # the MappingNotify for it is ours

    def _prime(self, now: float) -> float | None:
        """Press the probe key and wait for its arrival. None = ready (or gave up)."""
        if self._priming_at is None:
            if self._slots:
                self._release_slots()          # leftovers of an earlier round: do not adopt as fixed keys
            self._load_keymap()
            if not self._free:
                # no free key: continue without the probe; characters with Shift then do not work
                log.warning("xtest: no free keycode on %s", self.display_name)
                self._primed = True
                return None
            self._probe = self._free.pop()
            self._map(self._probe, _VOID)
            self._timed_out.discard(self._probe)
            self._priming_at = now
            self._tap(self._probe, now)
            return 0.02
        if self._pending.get(self._probe):
            return 0.02
        self._priming_at = None
        if self._probe in self._timed_out:
            self._timed_out.discard(self._probe)
            self._fail("Can't type: no window has keyboard focus on this X server")
            return None
        # The probe is through: a layout change (if there was one) is now complete
        self._load_keymap()
        if self._probe in self._free:
            self._free.remove(self._probe)
        else:                                  # the new layout uses this code itself
            self._probe = self._free.pop() if self._free else None
        if self._probe is not None:
            self._map(self._probe, _VOID)      # the change deleted the probe's mapping
        self._primed = True
        return None

    def _keycode_for_char(self, ch: str, now: float) -> int | None:
        """Keycode for a character; 0 = not typable, None = ask again later."""
        code = self._table.get(ch) or self._slots.get(ch)
        if code:
            return code
        keysym = char_to_keysym(ch)
        if keysym is None:
            return 0
        if self._free:
            code = self._free.pop()
        elif self._slots:
            old, code = min(self._slots.items(), key=lambda item: self._slot_time.get(item[1], 0.0))
            if self._pending.get(code) or now - self._slot_time.get(code, 0.0) < self.REUSE_AFTER:
                return None
            del self._slots[old]
        else:
            return 0
        self._map(code, keysym)
        self._slots[ch] = code
        self._slot_time[code] = now
        return code

    def _tap(self, code: int, now: float, mods: tuple[int, ...] = ()) -> None:
        X = self._X
        for mod in mods:
            self._fake(self._d, X.KeyPress, mod)
        self._fake(self._d, X.KeyPress, code)
        self._fake(self._d, X.KeyRelease, code)
        for mod in reversed(mods):
            self._fake(self._d, X.KeyRelease, mod)
        self._pending[code] = self._pending.get(code, 0) + 1
        self._sent[code] = now
        if code in self._slot_time:
            self._slot_time[code] = now
        self._last_send = now

    def _release_slots(self) -> None:
        for code in self._slots.values():
            self._map(code, 0)
            self._free.append(code)
        self._free.sort()
        self._slots.clear()
        self._slot_time.clear()

    # --- Fehler ------------------------------------------------------------------------
    def _error(self, message: str) -> None:
        """Never swallow silently: log it and report it to the caller."""
        log.warning("xtest %s: %s", self.display_name, message)
        self.errors.append(message)
        del self.errors[:-20]
        if self.on_error:
            try:
                self.on_error(message)
            except Exception:
                log.exception("xtest: on_error")

    def _let_go(self) -> None:
        """E139: if a held combination is still pending, release it now (never end with Ctrl held down)."""
        for kind, value in list(self._queue):
            if kind == "release":
                held, code, _at = value
                try:
                    self._fake(self._d, self._X.KeyRelease, code)
                    for mod in reversed(held):
                        self._fake(self._d, self._X.KeyRelease, mod)
                except Exception:
                    pass

    def _fail(self, message: str) -> None:
        self._let_go()
        dropped = len([item for item in self._queue if item[0] != "release"])
        self._queue.clear()
        try:
            self._release_slots()              # otherwise the replacement keycodes would be lost one by one
        except Exception:
            self._slots.clear()
            self._slot_time.clear()
        self._pending.clear()
        self._timed_out.clear()
        self._priming_at = None
        self._primed = False
        self._error(f"{message} ({dropped} inputs discarded)" if dropped else message)

    def close(self) -> None:
        try:
            self._let_go()
            self._release_slots()
            if self._probe is not None:
                self._map(self._probe, 0)
            self._listen(False)
            self._d.sync()
        except Exception:
            pass
        try:
            self._d.close()
        except Exception:
            pass
