"""Wayland protocol "gamescope_control", without a third-party library: screenshot WITH overlay.

Why not gamescopectl: `gamescopectl screenshot file 3` only passes one argument on,
so the type stays 1 (base layer only). A photo that should show the overlay needs type 3.

    screenshot("/path/image.png")             # type 3 = full composition
    pixels("/path/image.png", [(100, 300)])   # -> ["#0000ff"]

The display comes from the display argument, otherwise from $GAMESCOPE_WAYLAND_DISPLAY. There is
deliberately no default "gamescope-0": in Game Mode that would be the real session.
Both functions block (screenshot: typically 0.1 to 0.3 s); call them from the main loop only in
tests, otherwise via system.background().
"""
from __future__ import annotations

import os
import socket
import struct
import time

from . import GamescopeError

BASE_PLANE, ALL_REAL_LAYERS, FULL_COMPOSITION, SCREEN_BUFFER = 1, 2, 3, 4
_PNG_END = b"IEND\xaeB`\x82"

FEATURES = {0: "done", 1: "reshade_shaders", 2: "display_info", 3: "pixel_filter",
            4: "refresh_cycle_only_change_refresh_rate", 5: "mura_correction", 6: "look",
            7: "perf_query", 8: "keyboard_layout", 9: "sgsr_filter"}


class _Wayland:
    """Just enough Wayland for one object and a few messages."""

    def __init__(self, name: str):
        if name.startswith("/"):
            path = name
        else:
            runtime = os.environ.get("XDG_RUNTIME_DIR") or "/run/user/%d" % os.getuid()
            path = os.path.join(runtime, name)
        self.s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        try:
            self.s.connect(path)
        except OSError as e:
            self.s.close()
            raise GamescopeError("Gamescope socket %s not reachable: %s" % (path, e)) from e
        self.buf = b""
        self.next_id = 2

    def close(self) -> None:
        self.s.close()

    def new_id(self) -> int:
        i = self.next_id
        self.next_id += 1
        return i

    @staticmethod
    def string(text: str) -> bytes:
        raw = text.encode() + b"\0"
        return struct.pack("<I", len(raw)) + raw + b"\0" * (-len(raw) % 4)

    def send(self, obj: int, opcode: int, payload: bytes = b"") -> None:
        self.s.sendall(struct.pack("<IHH", obj, opcode, 8 + len(payload)) + payload)

    def events(self, timeout: float):
        """Returns (object, opcode, data) for everything that arrives within timeout."""
        end = time.monotonic() + timeout
        while True:
            while len(self.buf) >= 8:
                obj, opcode, size = struct.unpack("<IHH", self.buf[:8])
                if size < 8 or len(self.buf) < size:
                    break
                data, self.buf = self.buf[8:size], self.buf[size:]
                yield obj, opcode, data
            left = end - time.monotonic()
            if left <= 0:
                return
            self.s.settimeout(left)
            try:
                chunk = self.s.recv(65536)
            except (socket.timeout, TimeoutError):
                return
            except OSError:
                return
            if not chunk:
                return
            self.buf += chunk

    def sync(self, timeout: float = 2.0, on_event=None) -> None:
        done = self.new_id()
        self.send(1, 0, struct.pack("<I", done))            # wl_display.sync
        for obj, opcode, data in self.events(timeout):
            if obj == done and opcode == 0:
                return
            if on_event:
                on_event(obj, opcode, data)


def _read_string(data: bytes, off: int) -> tuple[str, int]:
    (n,) = struct.unpack_from("<I", data, off)
    text = data[off + 4:off + 4 + n - 1].decode(errors="replace") if n else ""
    return text, off + 4 + n + (-n % 4)


def _display(display: str | None) -> str:
    name = display or os.environ.get("GAMESCOPE_WAYLAND_DISPLAY") or ""
    if not name:
        raise GamescopeError("GAMESCOPE_WAYLAND_DISPLAY isn't set.")
    return name


def _bind(display: str | None) -> tuple[_Wayland, int]:
    wl = _Wayland(_display(display))
    try:
        return wl, _bind_control(wl, display)
    except BaseException:
        wl.close()                                          # even if Gamescope hangs up midway
        raise


def _bind_control(wl: _Wayland, display: str | None) -> int:
    registry = wl.new_id()
    wl.send(1, 1, struct.pack("<I", registry))              # wl_display.get_registry
    found = []

    def on_global(obj, opcode, data):
        if obj == registry and opcode == 0 and not found:   # wl_registry.global
            (name,) = struct.unpack_from("<I", data, 0)
            iface, off = _read_string(data, 4)
            (version,) = struct.unpack_from("<I", data, off)
            if iface == "gamescope_control":
                control = wl.new_id()
                wl.send(registry, 0, struct.pack("<I", name) + _Wayland.string(iface) +
                        struct.pack("<II", min(version, 7), control))
                found.append(control)

    wl.sync(2.0, on_global)
    if not found:
        raise GamescopeError("gamescope_control missing on %s (no Gamescope?)" % _display(display))
    return found[0]


def _complete(path: str) -> bool:
    try:
        with open(path, "rb") as f:
            f.seek(0, os.SEEK_END)
            if f.tell() < 64:
                return False
            f.seek(-8, os.SEEK_END)
            return f.read() == _PNG_END
    except OSError:
        return False


def screenshot(path: str, kind: int = FULL_COMPOSITION, display: str | None = None,
               timeout: float = 10.0) -> str:
    """Writes a PNG to path and returns the path. kind: 1 base layer only, 2 all
    real layers, 3 full composition (with overlay), 4 framebuffer 1:1.
    GamescopeError if no image arrives (Gamescope is then currently showing nothing)."""
    path = os.path.abspath(path)
    try:
        os.unlink(path)
    except FileNotFoundError:
        pass
    wl, control = _bind(display)
    try:
        wl.send(control, 2, _Wayland.string(path) + struct.pack("<II", int(kind), 0))   # take_screenshot
        end = time.monotonic() + timeout
        for obj, opcode, _data in wl.events(timeout):
            if obj == control and opcode == 2:              # screenshot_taken
                break
        # Older versions report nothing back, and the message can arrive before the last
        # byte: in any case wait for the complete file.
        while True:
            if _complete(path):
                return path
            if time.monotonic() >= end + 1.0:
                break
            time.sleep(0.02)
    finally:
        wl.close()
    raise GamescopeError("No picture from Gamescope (is it showing nothing right now?)")


def info(display: str | None = None) -> dict:
    """Capabilities and display according to gamescope_control (read only)."""
    wl, control = _bind(display)
    out: dict = {"features": {}, "displays": []}

    def on_event(obj, opcode, data):
        if obj != control:
            return
        if opcode == 0:                                     # feature_support
            feat, ver, flags = struct.unpack("<III", data[:12])
            out["features"][FEATURES.get(feat, str(feat))] = {"version": ver, "flags": flags}
        elif opcode == 1:                                   # active_display_info
            conn, off = _read_string(data, 0)
            make, off = _read_string(data, off)
            model, off = _read_string(data, off)
            flags, alen = struct.unpack_from("<II", data, off)
            rates = struct.unpack_from("<%dI" % (alen // 4), data, off + 8)
            out["displays"].append({"connector": conn, "make": make, "model": model,
                                    "internal": bool(flags & 1), "hdr": bool(flags & 2),
                                    "vrr": bool(flags & 4), "rates": list(rates)})

    try:
        wl.sync(2.0, on_event)
    finally:
        wl.close()
    return out


def pixels(path: str, points: list[tuple[int, int]]) -> list[str]:
    """Colors of individual points of a photo as "#rrggbb" (pixel probe for tests)."""
    from PIL import Image
    with Image.open(path) as im:
        rgb = im.convert("RGB")
        return ["#%02x%02x%02x" % rgb.getpixel((int(x), int(y))) for x, y in points]
