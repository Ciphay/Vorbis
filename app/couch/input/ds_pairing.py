"""Cable pairing as on the console: when a DualSense is plugged in over USB, the PC registers itself as its
Bluetooth counterpart. After unplugging, the pad connects to the PC via the PS button.

Over USB the console writes its address and a key into the pad (feature report 0x0A) and
switches its radio briefly off and on (0x08). Here only the address goes in; the key is
random, which BlueZ does not know. The pad connects, finds no matching key and pairs
anew ("Just Works"). Bazzite allows this without a prompt (/etc/bluetooth/main.conf:
JustWorksRepairing=always, AlwaysPairable=true). So neither root nor any change to
/var/lib/bluetooth is needed. BlueZ's own cable pairing (plugins/sixaxis.c) only knows PS3 and PS4 pads
and does it the same way there (key of zeros).

Layout of the reports (controllers.fandom.com/wiki/Sony_DualSense/Data_Structures, lengths from the
pad's HID descriptor):
  0x09 read, 20 bytes:  ID, pad address (6, reversed), 08 25 00, counterpart (6, reversed), 3 free
  0x0A write, 27 B.:    ID, counterpart (6, reversed), key (16), 4 free
  0x08 write, 48 B.:    ID, radio (1 = on, 2 = off), rest free
UNCONFIRMED: that the pad re-pairs by itself after a wrong key (proven on the DS4, BlueZ #2678).

Everything here blocks briefly (ioctl, a few tenths of a second of pause) and belongs in a worker thread.
"""
from __future__ import annotations

import fcntl
import os
import re
import time

REPORT_PAIRING_INFO, REPORT_SET_PAIRING, REPORT_BT_CONTROL = 0x09, 0x0A, 0x08
SIZE_PAIRING_INFO, SIZE_SET_PAIRING, SIZE_BT_CONTROL = 20, 27, 48
BT_ON, BT_OFF = 1, 2
PAUSE = 0.3                 # seconds between the steps, so that the pad processes them one by one
_MAC = re.compile(r"^[0-9A-F]{2}(:[0-9A-F]{2}){5}$")


def _ioc_rw(nr: int, size: int) -> int:
    # _IOC(_IOC_READ | _IOC_WRITE, 'H', nr, size) from linux/hidraw.h
    return (3 << 30) | (size << 16) | (ord("H") << 8) | nr


def hidiocgfeature(size: int) -> int:
    return _ioc_rw(0x07, size)


def hidiocsfeature(size: int) -> int:
    return _ioc_rw(0x06, size)


def valid_mac(mac: str) -> bool:
    return bool(_MAC.match(str(mac).upper()))


def mac_to_le(mac: str) -> bytes:
    """"12:34:56:78:9A:BC" -> b"\\xbc\\x9a\\x78\\x56\\x34\\x12" (that is how it is stored in the pad)."""
    if not valid_mac(mac):
        raise ValueError(f"not a Bluetooth address: {mac!r}")
    return bytes(reversed(bytes.fromhex(mac.replace(":", ""))))


def mac_from_le(data: bytes) -> str:
    return ":".join(f"{b:02X}" for b in reversed(data))


def parse_pairing_info(data: bytes) -> tuple[str, str] | None:
    """Report 0x09 -> (address of the pad, address of its counterpart). None if it does not fit."""
    if len(data) < 16 or data[0] != REPORT_PAIRING_INFO:
        return None
    return mac_from_le(data[1:7]), mac_from_le(data[10:16])


def build_set_pairing(host_mac: str, key: bytes) -> bytes:
    if len(key) != 16:
        raise ValueError("Key needs 16 bytes")
    body = bytes([REPORT_SET_PAIRING]) + mac_to_le(host_mac) + bytes(key)
    return body + bytes(SIZE_SET_PAIRING - len(body))


def build_bt_control(state: int) -> bytes:
    return bytes([REPORT_BT_CONTROL, state]) + bytes(SIZE_BT_CONTROL - 2)


class Hidraw:
    """Feature reports over an opened hidraw node (tests replace this with a dummy)."""

    def __init__(self, path: str):
        self.fd = os.open(path, os.O_RDWR | os.O_CLOEXEC)

    def get_feature(self, report_id: int, size: int) -> bytes:
        buf = bytearray(size)
        buf[0] = report_id
        n = fcntl.ioctl(self.fd, hidiocgfeature(size), buf, True)
        return bytes(buf[:n if isinstance(n, int) and 0 < n <= size else size])

    def set_feature(self, data: bytes) -> None:
        fcntl.ioctl(self.fd, hidiocsfeature(len(data)), bytearray(data), True)

    def close(self) -> None:
        os.close(self.fd)


def read_pairing(dev) -> tuple[str, str] | None:
    try:
        return parse_pairing_info(dev.get_feature(REPORT_PAIRING_INFO, SIZE_PAIRING_INFO))
    except OSError:
        return None


def pair_over_cable(dev, host_mac: str, key: bytes | None = None, pause: float | None = None) -> dict:
    """Registers host_mac as the counterpart if the pad still has a different one.

    Result {"status": ..., "pad": address of the pad, "host": counterpart before}; status is
    "already" (already pairs with this PC), "paired" (newly registered and read back),
    "ignored" (the device accepted the write but did not keep it - radio adapters that pose as a
    pad) or "unreadable".
    """
    host_mac = host_mac.upper()
    pause = PAUSE if pause is None else pause
    info = read_pairing(dev)
    if info is None:
        return {"status": "unreadable", "pad": "", "host": ""}
    pad, before = info
    out = {"pad": pad, "host": before}
    if before == host_mac:
        return {**out, "status": "already"}
    try:
        dev.set_feature(build_set_pairing(host_mac, key if key is not None else os.urandom(16)))
        time.sleep(pause)
        # Radio off and on again, as the console does: only then does the pad look for the new counterpart
        dev.set_feature(build_bt_control(BT_OFF))
        time.sleep(pause)
        dev.set_feature(build_bt_control(BT_ON))
        time.sleep(pause)
    except OSError as e:
        return {**out, "status": "ignored", "error": str(e)}
    after = read_pairing(dev)
    if after is None or after[1] != host_mac:
        return {**out, "status": "ignored"}
    return {**out, "status": "paired"}
