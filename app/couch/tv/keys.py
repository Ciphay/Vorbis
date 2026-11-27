"""Own keys for the TV (E142) in <config>/tv: folder 0700, files 0600.

  client.key, client.pem   RSA 2048 with a self-signed certificate (CN "Vorbis OS"): Vorbis OS Launcher pairs
                           with it once (code on the TV) and afterwards logs in to the remote control
  adbkey                   RSA 2048 (PEM) for ADB over the network (optional); the TV asks the first time whether
                           it should allow this key

The names are fixed: an existing pair is adopted (no new pairing needed). Existing keys
are never overwritten and never deleted ("forget pairing" only forgets the TV in tv.json). If only
client.pem is missing, it is recreated from client.key.

Needs the Python package cryptography (present on Bazzite). If it is missing, available() returns False and the
settings say so (MISSING) instead of crashing.
"""
from __future__ import annotations

import datetime
import hashlib
import os
import struct
import threading
from typing import Any

from .. import system
from . import TvError

CLIENT_KEY = "client.key"
CLIENT_CERT = "client.pem"
ADB_KEY = "adbkey"
COMMON_NAME = "Vorbis OS"
ADB_KEY_NAME = b"PC5-Launcher@couch"
MISSING = ("This system is missing the Python package “cryptography” (usually python3-cryptography). Without it, "
           "no TV can be paired.")
# DigestInfo of SHA-1 (PKCS#1 v1.5): adbd verifies the signature over the token this way
_SHA1_INFO = bytes.fromhex("3021300906052b0e03021a05000414")
# Checking, creating and writing a key in one go: write_atomic replaces via rename. Two threads during the first
# pairing (selecting twice) would each create a key; the second overwrote the first, the certificate
# no longer matched the key, and since existing files stay, pairing would never work again.
_KEY_LOCK = threading.Lock()


def available() -> bool:
    try:
        import cryptography.x509  # noqa: F401
        from cryptography.hazmat.primitives.asymmetric import rsa  # noqa: F401
    except Exception:  # noqa: BLE001 (even broken installations: then simply not)
        return False
    return True


def _need() -> None:
    if not available():
        raise TvError(MISSING, "Unavailable")


def ensure_folder(folder: str) -> str:
    """Create the folder or bring it to 0700, existing files in it to 0600. Returns the folder."""
    os.makedirs(folder, mode=0o700, exist_ok=True)
    if os.path.islink(folder) or not os.path.isdir(folder):
        raise TvError("The folder for the TV's keys is not a folder.", "Unavailable")
    if os.stat(folder).st_mode & 0o077:
        os.chmod(folder, 0o700)
    for name in os.listdir(folder):
        path = os.path.join(folder, name)
        try:
            st = os.lstat(path)
        except OSError:
            continue
        if not os.path.islink(path) and os.path.isfile(path) and st.st_mode & 0o077:
            os.chmod(path, 0o600)
    return folder


def _read(path: str) -> bytes:
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC)
    with os.fdopen(fd, "rb") as f:
        return f.read(64 * 1024)


def _new_rsa() -> Any:
    from cryptography.hazmat.primitives.asymmetric import rsa
    return rsa.generate_private_key(public_exponent=65537, key_size=2048)


def _pem_private(key: Any) -> bytes:
    from cryptography.hazmat.primitives import serialization
    return key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.TraditionalOpenSSL,
                             serialization.NoEncryption())


def _load_private(path: str) -> Any:
    from cryptography.hazmat.primitives import serialization
    try:
        return serialization.load_pem_private_key(_read(path), password=None)
    except (ValueError, TypeError) as e:
        raise TvError("A key for the TV is unreadable (%s)." % os.path.basename(path), "Unavailable") from e


def _self_signed(key: Any) -> bytes:
    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.x509.oid import NameOID
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, COMMON_NAME)])
    now = datetime.datetime.now(datetime.timezone.utc)
    cert = (x509.CertificateBuilder().subject_name(name).issuer_name(name).public_key(key.public_key())
            .serial_number(x509.random_serial_number()).not_valid_before(now - datetime.timedelta(days=1))
            .not_valid_after(now + datetime.timedelta(days=3650)).sign(key, hashes.SHA256()))
    return cert.public_bytes(serialization.Encoding.PEM)


def client_files(folder: str) -> tuple[str, str]:
    """(certificate, key); creates missing ones. An existing key always stays as it is."""
    _need()
    with _KEY_LOCK:
        ensure_folder(folder)
        key_path, cert_path = os.path.join(folder, CLIENT_KEY), os.path.join(folder, CLIENT_CERT)
        if os.path.isfile(key_path):
            key = _load_private(key_path)
        else:
            key = _new_rsa()
            system.write_atomic(key_path, _pem_private(key), mode=0o600)
        if not os.path.isfile(cert_path):
            system.write_atomic(cert_path, _self_signed(key), mode=0o600)
    return cert_path, key_path


def adb_key(folder: str) -> Any:
    """Private ADB key (creates it the first time)."""
    _need()
    with _KEY_LOCK:
        ensure_folder(folder)
        path = os.path.join(folder, ADB_KEY)
        if os.path.isfile(path):
            return _load_private(path)
        key = _new_rsa()
        system.write_atomic(path, _pem_private(key), mode=0o600)
        return key


def _hex_bytes(n: int) -> bytes:
    text = "%X" % n
    return bytes.fromhex(("0" + text) if len(text) % 2 else text)


def pairing_secret(client_cert_pem: bytes, server_cert_der: bytes, code: str) -> bytes:
    """Pairing secret: SHA-256 over modulus and exponent of both public keys (hex as in the protocol,
    the exponent with a leading zero) and the last two bytes of the code. The first byte must equal the first
    two characters of the code (catches typos, check_code)."""
    from cryptography import x509
    client = x509.load_pem_x509_certificate(client_cert_pem).public_key().public_numbers()
    server = x509.load_der_x509_certificate(server_cert_der).public_key().public_numbers()
    h = hashlib.sha256()
    for number in (client.n, client.e, server.n, server.e):     # 65537 -> 01 00 01, as in the protocol
        h.update(_hex_bytes(number))
    h.update(bytes.fromhex(code[2:]))
    return h.digest()


def check_code(secret: bytes, code: str) -> bool:
    return bool(secret) and secret[0] == int(code[:2], 16)


def android_pubkey(key: Any) -> bytes:
    """Public key in the format of Android's android_pubkey_encode, base64, name and NUL (ADB AUTH 3)."""
    import base64
    n = key.public_key().public_numbers().n
    words = 2048 // 32
    n0inv = (-pow(n % 2 ** 32, -1, 2 ** 32)) % 2 ** 32
    rr = pow(2, 4096, n)
    blob = struct.pack("<II", words, n0inv) + n.to_bytes(256, "little") + rr.to_bytes(256, "little") \
        + struct.pack("<I", 65537)
    return base64.b64encode(blob) + b" " + ADB_KEY_NAME + b"\x00"


def sign_token(key: Any, token: bytes) -> bytes:
    """RSA PKCS#1 v1.5 over the token as a SHA-1 value (this is how adbd verifies). Computed by hand: some systems (Fedora)
    block SHA-1 when signing in OpenSSL via a crypto policy."""
    nums = key.private_numbers()
    n, d = nums.public_numbers.n, nums.d
    size = (n.bit_length() + 7) // 8
    info = _SHA1_INFO + bytes(token)[:20]
    em = b"\x00\x01" + b"\xff" * (size - 3 - len(info)) + b"\x00" + info
    return pow(int.from_bytes(em, "big"), d, n).to_bytes(size, "big")


def cert_pem(folder: str) -> bytes:
    return _read(os.path.join(folder, CLIENT_CERT))
