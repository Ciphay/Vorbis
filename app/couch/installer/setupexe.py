"""Windows installers from own files (plan E114): detect, name, estimate space,
silent switches and return values. Read-only.

Nothing is executed here: the silent run through Proton is done by jobs.py, the start of the command and the environment
come from the wiring (wiring_install, as for GOG and itch.io in the prefix of the later entry).
Detection is like in the store (E100, winsetup.installer_type): Inno Setup, NSIS and MSI.
Unconfirmed: the silent switches of NSIS and MSI (only from the documentation, as for itch.io).

A look at the file header reads up to 8 MB (that is where the signatures of Inno Setup and NSIS are).
Folder lists (explorer, file picker) therefore look into only a few files per list
(DEEP_LIMIT) and remember the result per file (path, size, modification time).
"""
from __future__ import annotations

import os
import re
import stat
import threading

from . import InstallError

# Estimated size after installation = installer plus .bin files times INSTALL_FACTOR. Inno Setup,
# NSIS and MSI pack with LZMA or CAB; game data (textures, sound, video) is mostly already packed and
# grows only a little when installing. The store queue counts 2.2 × download for GOG for
# download plus installation, so about 1.2 × for the installation itself (wiring_store, E99). 1.6 leaves
# room for more strongly packed older games; the reserve of the games disk (install.reserve_gib) comes on top,
# and during the run jobs.py watches the free space as when extracting.
INSTALL_FACTOR = 1.6
DEEP_LIMIT = 8                      # this many .exe per folder list get a look at the file header (each up to 8 MB)
MIN_DEEP_BYTES = 64 * 1024          # smaller .exe are never an installer (saves the look)
CACHE_MAX = 512
TYPE_LABELS = {"inno": "Inno Setup", "nsis": "NSIS", "msi": "Windows Installer"}
# Return values that mean "done". MSI: 3010 and 1641 = done, restart recommended (meaningless under Wine)
OK_CODES = {"inno": (0,), "nsis": (0,), "msi": (0, 1641, 3010)}

MSG_UNKNOWN = ("Vorbis OS doesn't know this installer. Only Inno Setup, NSIS and MSI installers can be installed "
               "silently.")
MSG_NOT_SETUP = ("This file isn't an installer. If it's the game itself, start it with “Run” in the file explorer "
                 "or under Downloads.")

_SETUP_SUFFIX = re.compile(r"(?i)setup\.exe$")          # "GameSetup.exe": no separator before setup
_VERSION_CUT = re.compile(r"(?i)[ _-]+v?\d+(\.\d+)+.*$")  # from the first version number with a dot
# single words at which the title ends: v12, build123, a checksum like "bd1679ce" (GOG)
_VERSION_WORD = re.compile(r"(?i)^(v\d+[a-z]?|build\d*|(?=[0-9a-f]*\d)(?=[0-9a-f]*[a-f])[0-9a-f]{7,})$")
_GENERIC_PARENT = {"downloads", "download", "dokumente", "documents", "desktop", "schreibtisch", "home"}

_cache: dict = {}                   # (path, size, modification time) -> kind ("" = no known installer)
_cache_lock = threading.Lock()


# ---------------------------------------------------------------- Erkennen
def is_setup_name(name: str) -> bool:
    """Does the file name say "installer"? .msi always; .exe like setup_*.exe, *-setup.exe,
        *installer.exe (probe.INSTALLER_NAME) or *Setup.exe. Only the name, no disk access."""
    from . import probe
    low = os.path.basename(str(name or "")).lower()
    if low.endswith(".msi"):
        return True
    return low.endswith(".exe") and bool(probe.INSTALLER_NAME.match(low) or _SETUP_SUFFIX.search(low))


def _regular(path: str):
    """os.stat of an ordinary file or None (never open a FIFO: reading would hang)."""
    try:
        st = os.stat(path)
    except (OSError, ValueError):
        return None
    return st if stat.S_ISREG(st.st_mode) else None


def installer_type(path: str) -> str:
    """inno | nsis | msi | "" (no known installer). Reads up to 8 MB; remembered per file."""
    st = _regular(path)
    if st is None:
        return ""
    key = (os.path.realpath(path), st.st_size, st.st_mtime_ns)
    with _cache_lock:
        if key in _cache:
            return _cache[key]
    from .winsetup import installer_type as detect
    kind = detect(path)
    with _cache_lock:
        if len(_cache) >= CACHE_MAX:
            _cache.clear()
        _cache[key] = kind
    return kind


def known_type(path: str) -> str | None:
    """Kind from memory, without reading; None = never looked at yet."""
    st = _regular(path)
    if st is None:
        return None
    with _cache_lock:
        return _cache.get((os.path.realpath(path), st.st_size, st.st_mtime_ns))


class Budget:
    """How many files of a folder list still get a look at the file header."""

    def __init__(self, n: int = DEEP_LIMIT):
        self.left = n

    def take(self) -> bool:
        if self.left <= 0:
            return False
        self.left -= 1
        return True


def listing_flag(path: str, name: str, size: int, budget: Budget | None = None) -> bool:
    """For folder lists: is this file an installer that should offer "Install"?
        .msi always; an .exe if the file header says Inno Setup or NSIS. If the budget is used up (or
        the disk is slow: budget None), an earlier look decides, otherwise the name."""
    low = str(name or "").lower()
    if low.endswith(".msi"):
        return True
    if not low.endswith(".exe"):
        return False
    seen = known_type(path)
    if seen is not None:
        return bool(seen)
    if budget is not None and isinstance(size, int) and size >= MIN_DEEP_BYTES and budget.take():
        return bool(installer_type(path))
    return is_setup_name(name)


def succeeded(kind: str, rc) -> bool:
    return isinstance(rc, int) and rc in OK_CODES.get(kind, (0,))


def silent_command(kind: str, installer: str, target: str) -> list:
    """Command without umu-run in front for an invisible run into target (like itch.io, E100)."""
    from . import winsetup
    try:
        return winsetup.silent_command(kind, installer, target)
    except winsetup.InstallError as e:
        raise InstallError("unknown-installer", MSG_UNKNOWN) from e


# ---------------------------------------------------------------- Title and size
def companions(path: str) -> list:
    """Data next to the installer: <name>-1.bin, <name>-2.bin … (Inno Setup, GOG offline installer). Read-only."""
    folder, name = os.path.split(os.path.abspath(path))
    stem = os.path.splitext(name)[0]
    rx = re.compile(re.escape(stem) + r"-\d+\.bin$", re.I)
    try:
        names = os.listdir(folder)
    except OSError:
        return []
    return sorted(os.path.join(folder, n) for n in names if rx.match(n) and _regular(os.path.join(folder, n)))


def estimate(path: str) -> dict:
    """{files: [names], setup_bytes, installed_bytes} for the space check (assumption: INSTALL_FACTOR)."""
    parts = [os.path.abspath(path)] + companions(path)
    total = 0
    for part in parts:
        st = _regular(part)
        total += st.st_size if st is not None else 0
    return {"files": [os.path.basename(p) for p in parts], "setup_bytes": total,
            "installed_bytes": int(total * INSTALL_FACTOR)}


def title_of(path: str) -> str:
    """File name of an installer -> game title: without setup_/install in front and -setup/installer at the end,
        without brackets (GOG build), version numbers, checksums and underscores. GOG writes everything in lower case:
        then every word gets a capital first letter. setup.exe alone: the folder above."""
    from . import probe
    stem = os.path.splitext(os.path.basename(str(path or "")))[0]
    t = re.sub(r"\(.*?\)|\[.*?\]|\{.*?\}", " ", stem).strip(" _.-")
    t = re.sub(r"(?i)^(setup|install(er)?)(?=[ _.-]|$)[ _.-]*", "", t)
    t = re.sub(r"(?i)[ _.-]*(setup|installer|install)$", "", t).strip(" _.-")
    t = _VERSION_CUT.sub("", t)
    words = []
    for word in [w for w in re.split(r"[ _]+", t) if w]:
        if words and _VERSION_WORD.match(word):
            break
        words.append(word)
    t = probe.clean_name(" ".join(words)) if words else ""
    t = re.sub(r"\s+", " ", t).strip(" -._")
    if t and t == t.lower():
        t = " ".join(w[:1].upper() + w[1:] for w in t.split(" "))
    if t:
        return t
    parent = os.path.basename(os.path.dirname(os.path.abspath(str(path or ""))))
    if parent and probe.norm(parent) not in _GENERIC_PARENT | probe.GENERIC_TOP:
        return probe.clean_name(parent)
    return "game"
