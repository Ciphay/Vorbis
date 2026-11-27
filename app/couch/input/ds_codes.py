"""Gamepads on Linux: codes, value ranges and device detection (template: DualSense).

Source of the mapping: drivers/hid/hid-playstation.c (ps_gamepad_buttons, ps_gamepad_create,
dualsense_parse_report). The numbers are deliberately spelled out so the module stays importable
without python-evdev (tests, tools).
"""
from __future__ import annotations

# --- Event types ------------------------------------------------------------------------
EV_SYN, EV_KEY, EV_REL, EV_ABS, EV_MSC, EV_SW, EV_FF = 0x00, 0x01, 0x02, 0x03, 0x04, 0x05, 0x15
SYN_REPORT, SYN_DROPPED = 0, 3

# --- Keys of the gamepad device ---------------------------------------------------------
BTN_SOUTH, BTN_EAST, BTN_NORTH, BTN_WEST = 0x130, 0x131, 0x133, 0x134
BTN_TL, BTN_TR, BTN_TL2, BTN_TR2 = 0x136, 0x137, 0x138, 0x139
BTN_SELECT, BTN_START, BTN_MODE, BTN_THUMBL, BTN_THUMBR = 0x13A, 0x13B, 0x13C, 0x13D, 0x13E
BTN_TRIGGER_HAPPY1 = 0x2C0  # DualSense Edge only: Fn1, Fn2, left paddle, right paddle (…HAPPY4)
# Some pads report the D-pad as buttons instead of an axis
BTN_DPAD_UP, BTN_DPAD_DOWN, BTN_DPAD_LEFT, BTN_DPAD_RIGHT = 0x220, 0x221, 0x222, 0x223

# Note: the kernel names by position, not by symbol. BTN_NORTH is Triangle,
# BTN_WEST is Square (on Xbox pads it is the other way round, see button_name).
CROSS, CIRCLE, TRIANGLE, SQUARE = BTN_SOUTH, BTN_EAST, BTN_NORTH, BTN_WEST
L1, R1, L2, R2 = BTN_TL, BTN_TR, BTN_TL2, BTN_TR2
CREATE, OPTIONS, PS, L3, R3 = BTN_SELECT, BTN_START, BTN_MODE, BTN_THUMBL, BTN_THUMBR

# --- Touchpad device ("… Touchpad") -----------------------------------------------------
BTN_LEFT = 0x110                      # click on the touchpad
TOUCHPAD_CLICK = BTN_LEFT             # comes from the touchpad node, never from the gamepad node
ABS_MT_SLOT, ABS_MT_POSITION_X, ABS_MT_POSITION_Y, ABS_MT_TRACKING_ID = 0x2F, 0x35, 0x36, 0x39
TOUCHPAD_W, TOUCHPAD_H = 1920, 1080   # axes 0..1919 / 0..1079, two fingers
INPUT_PROP_POINTER, INPUT_PROP_BUTTONPAD, INPUT_PROP_ACCELEROMETER = 0x00, 0x02, 0x06

# Names as the UI receives them (position as on the DualSense)
BUTTON_NAMES = {
    CROSS: "cross", CIRCLE: "circle", TRIANGLE: "triangle", SQUARE: "square",
    L1: "l1", R1: "r1", L2: "l2", R2: "r2",
    CREATE: "create", OPTIONS: "options", PS: "ps", L3: "l3", R3: "r3",
    TOUCHPAD_CLICK: "touchpad",
}
BUTTON_CODES = {name: code for code, name in BUTTON_NAMES.items()}

# --- Axes of the gamepad device ---------------------------------------------------------
ABS_X, ABS_Y, ABS_Z, ABS_RX, ABS_RY, ABS_RZ = 0, 1, 2, 3, 4, 5
ABS_GAS, ABS_BRAKE = 9, 10                                         # triggers of Xbox pads on the HID path
ABS_HAT0X, ABS_HAT0Y = 0x10, 0x11
LEFT_X, LEFT_Y, RIGHT_X, RIGHT_Y = ABS_X, ABS_Y, ABS_RX, ABS_RY   # DualSense: 0..255, rest 128, up/left = 0
L2_ANALOG, R2_ANALOG = ABS_Z, ABS_RZ                                # DualSense: 0..255, rest 0
DPAD_X, DPAD_Y = ABS_HAT0X, ABS_HAT0Y                               # -1/0/1, up = -1, left = -1

STICK_MIN, STICK_MAX, STICK_CENTER = 0, 255, 128
TRIGGER_MAX = 255
# DualSense ranges; other pads report their own (PadDevice.absinfo)
DUALSENSE_RANGES = {
    LEFT_X: (0, 255), LEFT_Y: (0, 255), RIGHT_X: (0, 255), RIGHT_Y: (0, 255),
    L2_ANALOG: (0, 255), R2_ANALOG: (0, 255), DPAD_X: (-1, 1), DPAD_Y: (-1, 1),
}

# --- Identifiers ------------------------------------------------------------------------
VENDOR_SONY, VENDOR_NINTENDO, VENDOR_MICROSOFT, VENDOR_VALVE = 0x054C, 0x057E, 0x045E, 0x28DE
PRODUCT_DUALSENSE, PRODUCT_DUALSENSE_EDGE = 0x0CE6, 0x0DF2
PRODUCT_STEAM_VIRTUAL_PAD = 0x11FF      # Steam's "X-Box 360 pad" from Steam Input
PRODUCT_STEAM_DECK = 0x1205             # also InputPlumber's "deck-uhid"
BUS_USB, BUS_BLUETOOTH = 0x03, 0x05

GAMEPAD, TOUCHPAD, MOTION, JACK = "gamepad", "touchpad", "motion", "jack"


def classify(name: str, keys: set[int], abs_axes: set[int], props: set[int]) -> str | None:
    """Assigns an input device to one of a pad's four roles (or None).

    Decides by capabilities instead of names: over USB the pad is called
    "Sony Interactive Entertainment DualSense Wireless Controller", over Bluetooth only
    "DualSense Wireless Controller", and third-party pads should work as well.
    """
    if INPUT_PROP_ACCELEROMETER in props:
        return MOTION                      # has ABS_X..ABS_RZ like a gamepad, but no buttons
    if ABS_MT_POSITION_X in abs_axes and BTN_LEFT in keys:
        return TOUCHPAD                    # belongs to libinput; we never touch it as a gamepad
    if BTN_SOUTH in keys and (ABS_X in abs_axes or ABS_HAT0X in abs_axes):
        return GAMEPAD
    if name.endswith("Headset Jack"):
        return JACK
    return None


def is_dualsense(vendor: int, product: int) -> bool:
    return vendor == VENDOR_SONY and product in (PRODUCT_DUALSENSE, PRODUCT_DUALSENSE_EDGE)


def is_excluded(vendor: int, product: int) -> bool:
    """Only Steam's virtual pad stays out (it mirrors a real one: otherwise double input).

    Not the whole vendor 28de: InputPlumber can hide the real pad behind a device
    28de:1205, and that one must remain usable (finding 8).
    """
    return (vendor, product) == (VENDOR_VALVE, PRODUCT_STEAM_VIRTUAL_PAD)


def is_positional(vendor: int) -> bool:
    """Does the driver report BTN_NORTH/BTN_WEST by position? Sony and Nintendo yes, xpad and hid-steam no."""
    return vendor in (VENDOR_SONY, VENDOR_NINTENDO)


def button_name(code: int, positional: bool = True) -> str | None:
    """Name for the UI. What matters is the position of the button, not its label.

    The xpad driver reports X (on the left) as BTN_NORTH and Y (on top) as BTN_WEST. For
    such pads they are swapped so that "top" is Triangle everywhere and "left" is Square everywhere.
    """
    if not positional:
        if code == BTN_NORTH:
            return "square"
        if code == BTN_WEST:
            return "triangle"
    return BUTTON_NAMES.get(code)


def pad_type(vendor: int, product: int) -> str:
    """Rough type of the pad for display (icon, button images)."""
    if vendor == VENDOR_SONY:
        if product == PRODUCT_DUALSENSE_EDGE:
            return "dualsense-edge"
        return "dualsense" if product == PRODUCT_DUALSENSE else "playstation"
    if vendor == VENDOR_NINTENDO:
        return "switch"
    if vendor == VENDOR_MICROSOFT:
        return "xbox"
    if vendor == VENDOR_VALVE:
        return "steamdeck"
    return "gamepad"
