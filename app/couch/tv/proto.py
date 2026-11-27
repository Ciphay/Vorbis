"""Hand-written protobuf and the frames of the Android TV remote protocol (E142).

Both ports (pairing 6467, control 6466) send messages prefixed with a varint length. Only
varint and length-delimited fields are needed; a dedicated code generator or a third-party package is not required. parse() returns
{field: [values]} (varint as int, length-delimited as bytes), as the messages appear on the wire.
"""
from __future__ import annotations

from typing import Any

MAX_FRAME = 64 * 1024           # remote messages are small; anything larger is not a TV


class ProtoError(Exception):
    """Garbage on the wire (wrong wire type, truncated, too large)."""


def varint(n: int) -> bytes:
    if n < 0:
        n &= (1 << 64) - 1           # negative numbers as 64 bit like protobuf
    out = bytearray()
    while True:
        b = n & 0x7F
        n >>= 7
        if n:
            out.append(b | 0x80)
        else:
            out.append(b)
            return bytes(out)


def field(num: int, value: Any) -> bytes:
    """int/bool -> varint, bytes/str -> length-delimited, list -> repeated."""
    if isinstance(value, list):
        return b"".join(field(num, v) for v in value)
    if isinstance(value, bool):
        value = int(value)
    if isinstance(value, int):
        return varint(num << 3) + varint(value)
    if isinstance(value, str):
        value = value.encode("utf-8")
    return varint((num << 3) | 2) + varint(len(value)) + bytes(value)


def msg(*pairs: tuple[int, Any]) -> bytes:
    return b"".join(field(n, v) for n, v in pairs)


def _read_varint(b: bytes, i: int) -> tuple[int, int]:
    r = s = 0
    while True:
        if i >= len(b) or s > 63:
            raise ProtoError("varint abgeschnitten")
        c = b[i]
        i += 1
        r |= (c & 0x7F) << s
        s += 7
        if c < 0x80:
            return r, i


def parse(b: bytes) -> dict[int, list]:
    out: dict[int, list] = {}
    i = 0
    while i < len(b):
        key, i = _read_varint(b, i)
        num, wt = key >> 3, key & 7
        if wt == 0:
            v, i = _read_varint(b, i)
        elif wt == 2:
            n, i = _read_varint(b, i)
            if i + n > len(b):
                raise ProtoError("Feld %d abgeschnitten" % num)
            v, i = b[i:i + n], i + n
        elif wt in (1, 5):
            n = 8 if wt == 1 else 4             # fixed64 bzw. fixed32
            if i + n > len(b):
                raise ProtoError("Feld %d abgeschnitten" % num)
            v, i = b[i:i + n], i + n
        else:
            raise ProtoError("Drahttyp %d" % wt)
        out.setdefault(num, []).append(v)
    return out


def first(m: dict, num: int, default: Any = None) -> Any:
    values = m.get(num)
    return values[0] if values else default


def sub(m: dict, num: int) -> dict:
    """Embedded message (field num) or {} (also on garbage: the remote must not die from it)."""
    value = first(m, num, b"")
    if not isinstance(value, (bytes, bytearray)):
        return {}
    try:
        return parse(bytes(value))
    except ProtoError:
        return {}


def frame(payload: bytes) -> bytes:
    return varint(len(payload)) + payload


def _exact(sock: Any, n: int) -> bytes:
    data = b""
    while len(data) < n:
        part = sock.recv(n - len(data))
        if not part:
            raise ConnectionError("Connection closed by the TV")
        data += part
    return data


def read_frame(sock: Any) -> bytes:
    """Read one message including its length prefix (blocking until the socket timeout)."""
    length, shift = 0, 0
    while True:
        c = _exact(sock, 1)[0]
        length |= (c & 0x7F) << shift
        shift += 7
        if c < 0x80:
            break
        if shift > 28:
            raise ProtoError("Length too large")
    if length > MAX_FRAME:
        raise ProtoError("Message too large (%d bytes)" % length)
    return _exact(sock, length) if length else b""
