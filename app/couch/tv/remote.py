"""Android TV remote control, protocol v2 (E142): pairing (port 6467) and control (port 6466), both TLS with the
own client certificate (keys.py). The TV's certificate is self-signed and is not verified; what
matters is that it accepted our certificate during pairing.

Pairing: envelope {1: protocol 2, 2: status 200}. Request (field 10: service, name) -> options (field 20:
encoding HEX with 6 characters, preferred role INPUT) -> configuration (field 30) -> the TV shows a code
-> secret (field 40, keys.pairing_secret) -> status 200 means paired. Pairing keeps the connection open between
start() and finish() (the user types the code with the on-screen keyboard), at most PAIR_WAIT_S.

Control (RemoteSession): the TV sends remote_configure (field 1) and set_active (field 2), both are
answered, after which it accepts keys (field 10 {code, SHORT}) and app links (field 90 {address}); pings (field 8) get
their reply (field 9) in the own reader thread, field 40 says whether the screen is on. An unpaired certificate is
rejected by the TV (TLS error or end before remote_configure): NotPaired. The volume from field 50 is not used by the
UI (with sound over an amplifier there is no usable value there).
"""
from __future__ import annotations

import logging
import socket
import ssl
import threading
import time
from typing import Any, Callable

from . import TvError, TEXT_REJECTED, TEXT_UNREACHABLE, keys, proto
from .proto import first, msg, parse, sub

log = logging.getLogger("couch.tv")

CONNECT_S = 3.0             # connection setup including TLS
READY_S = 4.0               # until remote_configure and set_active are answered
PAIR_STEP_S = 6.0           # per pairing step
PAIR_WAIT_S = 180.0         # pairing stays open this long until the code arrives
SERVICE_NAME = "atvremote"
CLIENT_NAME = keys.COMMON_NAME
# Features: ping, key, on/off, volume, app link (not IME and voice)
FEATURES = 1 | 2 | 32 | 64 | 512
DIRECTION_SHORT = 3
STATUS_OK = 200
ENC_HEX, ROLE_INPUT = 3, 1


def _context(cert: str, key: str) -> ssl.SSLContext:
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    ctx.check_hostname = False
    ctx.verify_mode = ssl.CERT_NONE         # self-signed; whoever knows our certificate is paired
    ctx.load_cert_chain(cert, key)
    return ctx


def tls_connect(host: str, port: int, cert: str, key: str, timeout: float = CONNECT_S,
                connect: Callable | None = None) -> ssl.SSLSocket:
    """TCP and TLS. Unreachable if nobody answers; Rejected if the handshake fails."""
    try:
        raw = (connect or socket.create_connection)((host, port), timeout=timeout)
    except OSError as e:
        raise TvError(TEXT_UNREACHABLE, "Unreachable") from e
    try:
        raw.settimeout(timeout)
        return _context(cert, key).wrap_socket(raw)
    except (ssl.SSLError, ConnectionError) as e:
        raw.close()
        raise TvError(TEXT_REJECTED, "NotPaired") from e
    except OSError as e:
        raw.close()
        raise TvError(TEXT_UNREACHABLE, "Unreachable") from e


# ---------------------------------------------------------------- Pairing
def _pair_msg(*pairs: tuple[int, Any]) -> bytes:
    return msg((1, 2), (2, STATUS_OK), *pairs)


class Pairing:
    """One pairing with a TV. start() -> the TV shows the code; finish(code) -> paired.
    Not for several threads at the same time (the part keeps at most one open)."""

    def __init__(self, host: str, port: int, cert: str, key: str, cert_pem: bytes, connect: Callable | None = None,
                 clock: Callable[[], float] = time.monotonic):
        self.host, self.port = host, port
        self._cert, self._key, self._pem = cert, key, cert_pem
        self._connect = connect
        self._clock = clock
        self._sock: Any = None
        self.started_at: float | None = None
        self.server_name = ""

    def _send(self, payload: bytes) -> dict:
        self._sock.sendall(proto.frame(payload))
        reply = parse(proto.read_frame(self._sock))
        status = first(reply, 2, 0)
        if status != STATUS_OK:
            raise TvError("The TV refused the pairing (status %s)." % status, "Rejected")
        return reply

    def start(self) -> None:
        try:
            self._sock = tls_connect(self.host, self.port, self._cert, self._key, connect=self._connect)
        except TvError as e:
            if e.code == "NotPaired":       # even the handshake fails: no TV with this remote
                raise TvError("No Google TV or Android TV answers at this address.", "Unreachable") from None
            raise
        try:
            self._sock.settimeout(PAIR_STEP_S)
            ack = self._send(_pair_msg((10, msg((1, SERVICE_NAME), (2, CLIENT_NAME)))))
            name = first(sub(ack, 11), 2, b"")
            self.server_name = name.decode("utf-8", "replace") if isinstance(name, bytes) else ""
            enc = msg((1, ENC_HEX), (2, 6))
            self._send(_pair_msg((20, msg((1, enc), (3, ROLE_INPUT)))))
            self._send(_pair_msg((30, msg((1, enc), (2, ROLE_INPUT)))))
        except TvError:
            self.close()
            raise
        except (OSError, proto.ProtoError) as e:
            self.close()
            raise TvError("Pairing with the TV was interrupted. Please try again.", "Unreachable") from e
        self.started_at = self._clock()
        self._sock.settimeout(PAIR_STEP_S)
        log.info("TV shows the pairing code")

    def expired(self) -> bool:
        return self._sock is None or self.started_at is None or self._clock() - self.started_at > PAIR_WAIT_S

    def finish(self, code: str) -> None:
        """code: already checked (6 hex characters, uppercase). If the checksum does not match, the pairing stays open (BadCode,
        nothing was sent); if the TV rejects, it is closed."""
        if self.expired():
            self.close()
            raise TvError("The pairing has expired. Choose the TV again.", "Expired")
        secret = keys.pairing_secret(self._pem, self._sock.getpeercert(binary_form=True), code)
        if not keys.check_code(secret, code):
            from . import TEXT_CODE_TYPO
            raise TvError(TEXT_CODE_TYPO, "BadCode")
        try:
            self._send(_pair_msg((40, msg((1, secret)))))
        except TvError:
            self.close()
            raise TvError("The TV didn't accept the code. Request a new code.", "Rejected") from None
        except (OSError, proto.ProtoError) as e:
            self.close()
            raise TvError("Pairing with the TV was interrupted. Please try again.", "Unreachable") from e
        self.close()

    def close(self) -> None:
        sock, self._sock = self._sock, None
        if sock is not None:
            try:
                sock.close()
            except OSError:
                pass


# ---------------------------------------------------------------- Control
class RemoteSession:
    """One connection to the remote. open() waits until the TV accepts keys; an own thread reads
    (pings, on/off). key()/app_link() send immediately. If the connection ends, alive is False; a new one needs open()."""

    def __init__(self, host: str, port: int, cert: str, key: str, connect: Callable | None = None):
        self.host, self.port = host, port
        self._cert, self._key, self._connect = cert, key, connect
        self._sock: Any = None
        self._send_lock = threading.Lock()
        self._ready = threading.Event()
        self._closed = threading.Event()
        self._power = threading.Event()
        self.on: bool | None = None             # screen on (field 40); None = not yet reported
        self.errors = 0
        self._reading = False

    # ------------------------------------------------------------ Setup
    def open(self, timeout: float = READY_S) -> "RemoteSession":
        self._sock = tls_connect(self.host, self.port, self._cert, self._key, timeout=min(CONNECT_S, timeout),
                                 connect=self._connect)
        self._sock.settimeout(None)
        self._reading = True
        threading.Thread(target=self._reader, args=(self._sock,), name="tv-remote", daemon=True).start()
        end = time.monotonic() + timeout
        while not self._ready.is_set() and not self._closed.is_set() and time.monotonic() < end:
            self._ready.wait(0.05)
        if not self._ready.is_set():
            got_any = self._closed.is_set()
            self.close()
            # The connection was up, but the TV rejected (unknown certificate) or stayed silent
            raise TvError(TEXT_REJECTED, "NotPaired") if got_any else TvError(TEXT_UNREACHABLE, "Unreachable")
        return self

    @property
    def alive(self) -> bool:
        return self._ready.is_set() and not self._closed.is_set()

    def _send(self, payload: bytes) -> None:
        sock = self._sock
        if sock is None or self._closed.is_set():
            raise TvError(TEXT_UNREACHABLE, "Unreachable")
        try:
            with self._send_lock:
                sock.sendall(proto.frame(payload))
        except OSError as e:
            self.close()
            raise TvError(TEXT_UNREACHABLE, "Unreachable") from e

    def _reader(self, sock: Any) -> None:
        try:
            while not self._closed.is_set():
                self._handle(parse(proto.read_frame(sock)))
        except (OSError, ConnectionError, ssl.SSLError, proto.ProtoError, ValueError, TvError) as e:
            if not self._closed.is_set():
                log.info("Remote disconnected: %s", type(e).__name__)
        finally:
            self._closed.set()
            self._power.set()
            # Only this thread closes the socket: if close() closed it from outside, the next connection would
            # possibly get the same file number, and this thread would read its TLS data (seen like this in the tests)
            try:
                sock.close()
            except OSError:
                pass

    def _handle(self, m: dict) -> None:
        if 1 in m:                              # remote_configure: capabilities and details about us
            # The launcher does not need the TV's own details (model, manufacturer): not read
            info = msg((1, CLIENT_NAME), (2, "couch"), (3, 1), (4, "1"), (5, SERVICE_NAME), (6, "1.0.0"))
            self._send(msg((1, msg((1, FEATURES), (2, info)))))
        if 2 in m:                              # set_active
            self._send(msg((2, msg((1, FEATURES)))))
            self._ready.set()
        if 8 in m:                              # ping
            self._send(msg((9, msg((1, first(sub(m, 8), 1, 0))))))
        if 40 in m:                             # remote_start: screen on/off
            self.on = bool(first(sub(m, 40), 1, 0))
            self._power.set()
        if 3 in m:                              # remote_error
            self.errors += 1
            log.info("Remote reports an error")

    # ------------------------------------------------------------ Commands
    def wait_power(self, seconds: float) -> bool | None:
        """On/off as soon as the TV has reported it (at most seconds); None = unknown."""
        if self.on is None:
            self._power.wait(max(0.0, seconds))
        return self.on

    def key(self, code: int) -> None:
        self._send(msg((10, msg((1, int(code)), (2, DIRECTION_SHORT)))))

    def app_link(self, uri: str) -> None:
        self._send(msg((90, msg((1, uri)))))

    def close(self) -> None:
        self._closed.set()
        self._power.set()
        sock, self._sock = self._sock, None
        if sock is None:
            return
        try:
            if self._reading:                   # wakes the reader thread (EOF), which then closes itself
                socket.socket.shutdown(sock, socket.SHUT_RDWR)
            else:
                sock.close()
        except OSError:
            pass
