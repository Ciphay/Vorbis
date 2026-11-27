"""Control the TV (E142, wish 2026-10-30: "I wanted to control the volume, and also switch off and change input" - "And it
has to work for others too, not everyone has my setup").

Only for TVs with Google TV or Android TV, only over the home network (the PC has no HDMI-CEC; the TV
passes volume keys on to an amplifier itself via CEC):
  remote.py   remote protocol v2 of the Android TV remote: pairing (TLS, port 6467, code on the TV)
              and control (TLS, port 6466) with its own client certificate
  adb.py      optional: ADB over the network (port 5555), only the fixed list in adb.COMMANDS, to read inputs, their names and
              the active input; for this the user switches on "Network debugging" on the TV and confirms it there
  inputs.py   read dumpsys tv_input (AOSP layout), the PC's input from the EDID (CEC address in the HDMI vendor block)
  net.py      discovery (mDNS _androidtvremote2._tcp via avahi-browse), MAC from the neighbor table, Wake-on-LAN
  keys.py     own keys in <config>/tv (folder 0700, files 0600); if python3-cryptography is missing, a hint
  store.py    the paired TV (tv.json): address, name, MAC, learned inputs, the PC's input
  service.py  everything together, in worker threads with short time limits; never in the main loop

Off by default (tv.enabled). Before switching on and pairing nothing goes onto the network, not even discovery. Only the
address of the paired TV is spoken to (plus discovery while pairing and the Wake-on-LAN packet to the broadcast
addresses). Anything the user's computer cannot do shows a line with the reason instead of an error.

This module: fixed values and small checks, without network and without files.
"""
from __future__ import annotations

import ipaddress
import re
import urllib.parse

TITLE = "TV"

# Defaults of the module's own keys (E22; the table in config.py lists them as well)
DEFAULTS = {
    "tv.enabled": False,            # control the TV (everything else only takes effect with this)
    "tv.off_with_pc": "never",      # on idle mode and shutdown: never | pc (only if it shows the PC) | always
    "tv.wake_with_pc": False,       # on wake-up and after the PC is switched on: switch on, switch to the PC
}
OFF_CHOICES = ("never", "pc", "always")

REMOTE_PORT = 6466
PAIR_PORT = 6467
ADB_PORT = 5555
SERVICE = "_androidtvremote2._tcp"

# Android key codes (KeyEvent). Volume is passed on to an amplifier via CEC when the sound plays there.
KEYS = {
    "volume_up": 24,
    "volume_down": 25,
    "mute": 164,
    "power": 26,            # toggles: only send when the TV reports "on"
    "wakeup": 224,          # only wakes, never switches off
    "input_menu": 178,      # KEYCODE_TV_INPUT: input selection on the TV (last fallback)
}
VOLUME_KEYS = ("volume_up", "volume_down", "mute")
# KEYCODE_TV_INPUT_HDMI_1..4: some TVs ignore them (seen), others switch with them
HDMI_KEYS = {1: 243, 2: 244, 3: 245, 4: 246}
MAX_PORT = 8

PASSTHROUGH = "content://android.media.tv/passthrough/"
# ID of an input from dumpsys tv_input, e.g. "com.vendor.tvinput/.PassThrough/HW7" (package/service/device)
_INPUT_ID = re.compile(r"[A-Za-z][A-Za-z0-9_.]*/[A-Za-z0-9_.$]+(?:/[A-Za-z0-9_.$-]+)?")
_HOSTNAME = re.compile(r"(?=.{1,253}$)[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?(?:\.[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}"
                       r"[A-Za-z0-9])?)*\.?")
_CODE = re.compile(r"[0-9A-F]{6}")

TEXT_OFF = "TV control is turned off. Turn it on under Settings › Screen and video › Control the TV."
TEXT_NOT_PAIRED = ("The TV isn't paired. Pair it under Settings › Screen and video › Control the TV.")
TEXT_UNREACHABLE = ("The TV doesn't answer. If it's in standby, “Network standby” (depending on the maker “Wake on"
                    " LAN” or “Turn on via network”) must be on in its settings.")
TEXT_REJECTED = ("The TV no longer knows this PC (pairing removed or TV set up again). Pair it again under "
                 "Settings › Screen and video › Control the TV.")
TEXT_CODE_FORMAT = "The code has 6 characters: digits 0 to 9 and letters A to F."
TEXT_CODE_TYPO = "The code doesn't match. A typo? Compare it with the code on the TV again."
TEXT_TEST_HOST = "In test mode, Vorbis OS only talks to 127.0.0.1."


class TvError(Exception):
    """Error with a German sentence for the UI and a short code (Unreachable, NotPaired, Rejected, BadCode,
    BadRequest, NoAdb, AdbDenied, Unavailable, Busy, TvOff)."""

    def __init__(self, message: str, code: str = "TvError"):
        super().__init__(message)
        self.message = message
        self.code = code


def enabled(config) -> bool:
    try:
        return config.get("tv.enabled", False) is True
    except AttributeError:
        return False


def off_mode(config) -> str:
    """never | pc | always; without tv.enabled always never."""
    if not enabled(config):
        return "never"
    value = config.get("tv.off_with_pc", DEFAULTS["tv.off_with_pc"])
    return value if value in OFF_CHOICES else DEFAULTS["tv.off_with_pc"]


def wake_wanted(config) -> bool:
    return enabled(config) and config.get("tv.wake_with_pc", DEFAULTS["tv.wake_with_pc"]) is True


def clean_host(value, test_mode: bool = False) -> str:
    """Entered address: IPv4 or hostname (e.g. "fernseher.local"), without scheme, port and spaces.
    ValueError for anything else. In test mode only 127.0.0.1 (never the real network)."""
    text = value.strip() if isinstance(value, str) else ""
    if not text or len(text) > 253:
        raise ValueError(text)
    try:
        addr = ipaddress.ip_address(text)
    except ValueError:
        addr = None
    if addr is not None:
        if addr.version != 4 or addr.is_multicast or addr.is_unspecified or str(addr).endswith(".255"):
            raise ValueError(text)
        text = str(addr)
    elif not _HOSTNAME.fullmatch(text) or text.replace(".", "").isdigit():
        raise ValueError(text)
    if test_mode and text != "127.0.0.1":
        raise ValueError(text)
    return text.rstrip(".")


def clean_code(value) -> str:
    """Code from the TV: 6 hex characters, spaces and lowercase allowed. ValueError otherwise."""
    text = re.sub(r"\s+", "", value).upper() if isinstance(value, str) else ""
    if not _CODE.fullmatch(text):
        raise ValueError(text)
    return text


def valid_input_id(value) -> bool:
    return isinstance(value, str) and len(value) <= 200 and bool(_INPUT_ID.fullmatch(value))


def passthrough_uri(input_id: str) -> str:
    """App link for an input: content://android.media.tv/passthrough/<ID, "/" as %2F>. Only validated
    IDs (the address is also passed as an argument to "am start"): quote without safe characters leaves only
    letters, digits, _.-~ and %XX."""
    if not valid_input_id(input_id):
        raise ValueError(input_id)
    return PASSTHROUGH + urllib.parse.quote(input_id, safe="")


def port_label(port: int) -> str:
    return "HDMI %d" % int(port)
