"""Gamepad as console accessory: vibration, light bar, player LEDs, battery. All without root.

Ways, from gentlest to most direct:
  1. evdev force feedback on the gamepad node         -> vibration (rumble)
  2. sysfs /sys/class/leds/inputN:rgb:indicator       -> Lichtleiste
     sysfs /sys/class/leds/inputN:white:player-K      -> player LEDs (only if writable)
     sysfs <HID device>/power_supply/*                -> battery
  3. hidraw reports (only assembly and parsing, no hidraw is opened here): build_output_report,
     parse_input_report. The only thing written is releasing the triggers after a game
     (padreader.release_triggers, E137). Layout: drivers/hid/hid-playstation.c (struct dualsense_output_report_*).

Everything that touches the pad fails silently: callers get False/None, never an exception.
UNCONFIRMED: The sysfs names, permissions and the vibration come from the driver source; not yet
measured on an awake pad (tools/probe-pad).
"""
from __future__ import annotations

import glob
import os
import zlib
from dataclasses import dataclass

# --- Ausgabebericht --------------------------------------------------------------------
REPORT_USB, REPORT_BT = 0x02, 0x31
SIZE_USB, SIZE_BT = 63, 78
BT_TAG = 0x10
CRC_SEED_OUTPUT, CRC_SEED_INPUT = 0xA2, 0xA1

FLAG0_COMPATIBLE_VIBRATION, FLAG0_HAPTICS_SELECT = 0x01, 0x02
FLAG0_RIGHT_TRIGGER, FLAG0_LEFT_TRIGGER = 0x04, 0x08
FLAG1_MIC_MUTE_LED, FLAG1_LIGHTBAR, FLAG1_PLAYER_LEDS = 0x01, 0x04, 0x10
FLAG2_COMPATIBLE_VIBRATION2 = 0x04

# Offsets im gemeinsamen Teil (47 Bytes)
O_FLAG0, O_FLAG1, O_MOTOR_RIGHT, O_MOTOR_LEFT, O_MUTE_LED = 0, 1, 2, 3, 8
O_RIGHT_TRIGGER, O_LEFT_TRIGGER = 10, 21          # 11 bytes of trigger effect each, the first is the kind
TRIGGER_OFF = 0x05                                # kind "off": no resistance, no vibration
O_FLAG2, O_PLAYER_LEDS, O_RED, O_GREEN, O_BLUE = 38, 43, 44, 45, 46
COMMON_SIZE = 47

# Players 1..5 arranged centered as on the console (dualsense_set_player_leds)
PLAYER_PATTERNS = {1: 0b00100, 2: 0b01010, 3: 0b10101, 4: 0b11011, 5: 0b11111}


def ps_crc32(seed: int, data: bytes) -> int:
    """CRC of the Bluetooth reports: plain CRC-32 over a seed byte plus the data."""
    return zlib.crc32(bytes([seed]) + data) & 0xFFFFFFFF


def build_output_report(bluetooth: bool, seq: int = 0, *,
                        lightbar: tuple[int, int, int] | None = None,
                        player_leds: int | None = None,
                        mic_led: bool | None = None,
                        rumble: tuple[int, int] | None = None,
                        vibration_v2: bool = True,
                        triggers_off: bool = False) -> bytes:
    """Builds an output report. rumble = (strong/left, weak/right), each 0..255. triggers_off releases
    both triggers (a game that ends without taking back its resistance)."""
    common = bytearray(COMMON_SIZE)
    if triggers_off:
        common[O_FLAG0] |= FLAG0_RIGHT_TRIGGER | FLAG0_LEFT_TRIGGER
        common[O_RIGHT_TRIGGER] = common[O_LEFT_TRIGGER] = TRIGGER_OFF
    if lightbar is not None:
        common[O_FLAG1] |= FLAG1_LIGHTBAR
        common[O_RED], common[O_GREEN], common[O_BLUE] = (max(0, min(255, v)) for v in lightbar)
    if player_leds is not None:
        common[O_FLAG1] |= FLAG1_PLAYER_LEDS
        common[O_PLAYER_LEDS] = player_leds & 0x1F
    if mic_led is not None:
        common[O_FLAG1] |= FLAG1_MIC_MUTE_LED
        common[O_MUTE_LED] = 1 if mic_led else 0
    if rumble is not None:
        common[O_FLAG0] |= FLAG0_HAPTICS_SELECT
        if vibration_v2:                       # Firmware ab 2.21 (alle aktuellen Pads)
            common[O_FLAG2] |= FLAG2_COMPATIBLE_VIBRATION2
        else:
            common[O_FLAG0] |= FLAG0_COMPATIBLE_VIBRATION
        common[O_MOTOR_LEFT], common[O_MOTOR_RIGHT] = (max(0, min(255, v)) for v in rumble)

    if not bluetooth:
        return bytes([REPORT_USB]) + bytes(common) + bytes(SIZE_USB - 1 - COMMON_SIZE)
    # Bluetooth: sequence number in the upper nibble, fixed tag, CRC over everything before it at the end
    body = bytes([REPORT_BT, (seq & 0x0F) << 4, BT_TAG]) + bytes(common) + bytes(SIZE_BT - 3 - COMMON_SIZE - 4)
    return body + ps_crc32(CRC_SEED_OUTPUT, body).to_bytes(4, "little")


# --- Input report (only what we need) ---------------------------------------------
@dataclass
class RawState:
    ps: bool
    touchpad_click: bool
    mute: bool
    battery_percent: int
    charging: bool


def parse_input_report(data: bytes) -> RawState | None:
    """Reads the PS, touchpad and mute buttons as well as the battery directly from a hidraw report.

    The mute button exists ONLY here: the kernel itself toggles the microphone with it and
    does not pass it on as an evdev key.
    """
    if len(data) == 64 and data[0] == 0x01:            # USB
        base = 1
    elif len(data) == 78 and data[0] == 0x31:          # Bluetooth, voller Bericht
        if ps_crc32(CRC_SEED_INPUT, data[:74]) != int.from_bytes(data[74:78], "little"):
            return None                                 # radio interference: discard the report like the kernel
        base = 2
    else:
        return None
    buttons2 = data[base + 9]                           # x,y,rx,ry,z,rz,seq, buttons[0..3]
    status0 = data[base + 52]
    level, charge = status0 & 0x0F, status0 >> 4
    return RawState(ps=bool(buttons2 & 0x01), touchpad_click=bool(buttons2 & 0x02), mute=bool(buttons2 & 0x04),
                    battery_percent=100 if charge == 2 else min(level * 10 + 5, 100), charging=charge == 1)


# --- sysfs -----------------------------------------------------------------------------
@dataclass
class PadSysfs:
    """Paths of a pad, derived from its gamepad node (/dev/input/eventN).

    Never cache: inputN and with it the LED names change on every
    reconnect.
    """
    input_name: str            # "input57"
    hid_dir: str               # …/0005:054C:0CE6.000C
    sys_root: str = "/sys"

    @classmethod
    def from_event_node(cls, event_path: str, sys_root: str = "/sys") -> "PadSysfs | None":
        dev = os.path.realpath(os.path.join(sys_root, "class/input", os.path.basename(event_path), "device"))
        hid = os.path.realpath(os.path.join(dev, "device"))
        if not os.path.isdir(dev):
            return None
        return cls(input_name=os.path.basename(dev), hid_dir=hid, sys_root=sys_root)

    @property
    def lightbar_dir(self) -> str:
        return os.path.join(self.sys_root, "class/leds", f"{self.input_name}:rgb:indicator")

    def player_led(self, n: int) -> str:
        return os.path.join(self.sys_root, "class/leds", f"{self.input_name}:white:player-{n}", "brightness")

    def hidraw_node(self) -> str | None:
        nodes = glob.glob(os.path.join(self.hid_dir, "hidraw", "hidraw*"))
        return "/dev/" + os.path.basename(nodes[0]) if nodes else None

    def battery_dir(self) -> str | None:
        # DualSense: ps-controller-battery-<mac>; andere Treiber nennen ihren Akku anders
        dirs = sorted(glob.glob(os.path.join(self.hid_dir, "power_supply", "*")))
        named = [d for d in dirs if os.path.basename(d).startswith("ps-controller-battery-")]
        return (named or dirs or [None])[0]

    def is_bluetooth(self) -> bool:
        return os.path.basename(self.hid_dir).startswith("0005:")     # 0003 = USB, 0005 = Bluetooth


def set_lightbar(pad: PadSysfs, r: int, g: int, b: int) -> bool:
    """Color via the multicolor LED. True if written."""
    try:
        # Order according to multi_index: red green blue. Writing multi_intensity applies
        # the color immediately at the current brightness; the driver starts at 255.
        # Only touch brightness if someone turned it down (0 = light bar off).
        with open(os.path.join(pad.lightbar_dir, "multi_intensity"), "w") as f:
            f.write(f"{max(0, min(255, r))} {max(0, min(255, g))} {max(0, min(255, b))}")
        with open(os.path.join(pad.lightbar_dir, "brightness")) as f:
            dimmed = f.read().strip() != "255"
        if dimmed:
            with open(os.path.join(pad.lightbar_dir, "brightness"), "w") as f:
                f.write("255")
        return True
    except OSError:
        return False


def set_player_leds(pad: PadSysfs, player: int) -> bool:
    """Player LEDs via sysfs. Without its own udev rule only root may do this: then False."""
    pattern = PLAYER_PATTERNS.get(player, 0)
    try:
        for n in range(1, 6):
            with open(pad.player_led(n), "w") as f:
                f.write("1" if pattern & (1 << (n - 1)) else "0")
        return True
    except OSError:
        return False


def read_battery(pad: PadSysfs) -> tuple[int, str] | None:
    """(Prozent, Status). Prozent kommt in Zehnerstufen (5, 15 … 95, 100); Status wie im Kernel."""
    d = pad.battery_dir()
    if not d:
        return None
    try:
        with open(os.path.join(d, "capacity")) as f:
            cap = int(f.read())
        with open(os.path.join(d, "status")) as f:
            return cap, f.read().strip()        # Charging, Discharging, Full, Not charging, Unknown
    except (OSError, ValueError):
        return None


def parse_color(text: str) -> tuple[int, int, int] | None:
    """"#rrggbb" -> (r, g, b); anything else None (= do not touch the light bar)."""
    text = (text or "").strip().lstrip("#")
    if len(text) != 6:
        return None
    try:
        return int(text[0:2], 16), int(text[2:4], 16), int(text[4:6], 16)
    except ValueError:
        return None


# --- Vibration via evdev ---------------------------------------------------------------
class Rumble:
    """Short vibration bursts as feedback from the UI.

    Needs write permission on the gamepad node (the logged-in user has it via the uaccess ACL).
    `device` is an evdev.InputDevice; the effects live in the kernel and must be
    deleted again, otherwise the 16 slots eventually run out.
    """

    def __init__(self, device):
        from evdev import ecodes, ff
        self._dev, self._e, self._ff = device, ecodes, ff
        self._effect: int | None = None

    def pulse(self, strong: float, weak: float, ms: int) -> None:
        """strong = linker, schwerer Motor; weak = rechter, leichter. Werte 0..1."""
        e, ff = self._e, self._ff
        self.stop()
        rumble = ff.Rumble(strong_magnitude=int(max(0.0, min(1.0, strong)) * 0xFFFF),
                           weak_magnitude=int(max(0.0, min(1.0, weak)) * 0xFFFF))
        effect = ff.Effect(e.FF_RUMBLE, -1, 0, ff.Trigger(0, 0), ff.Replay(ms, 0), ff.EffectType(ff_rumble_effect=rumble))
        try:
            self._effect = self._dev.upload_effect(effect)
            self._dev.write(e.EV_FF, self._effect, 1)       # 1 = einmal abspielen; Dauer steht im Effekt
        except OSError:
            self._effect = None                             # pad gone or opened read-only

    def silence(self) -> None:
        """Motors off, even if another program turned them on.

        A paused game can no longer switch off its vibration. An effect with strength
        zero makes the driver send a report with idle motors.
        UNCONFIRMED (assumption from the driver source; check on the pad).
        """
        self.pulse(0.0, 0.0, 20)

    def stop(self) -> None:
        if self._effect is not None:
            try:
                self._dev.erase_effect(self._effect)
            except OSError:
                pass
            self._effect = None


# Ready-made patterns for the UI: (strong, weak, milliseconds)
FEEDBACK = {
    "tick": (0.0, 0.25, 18),        # Fokus wandert
    "confirm": (0.0, 0.5, 35),      # Auswahl
    "boundary": (0.45, 0.0, 60),    # Ende einer Liste
    "error": (0.8, 0.4, 160),       # does not work
    "home": (0.3, 0.3, 45),         # PS-Taste angenommen
}
