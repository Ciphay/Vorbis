"""Inspect an archive without unpacking it and return an installation plan (read-only).

From docs/research/prototypes/apps/archive_probe.py. probe() calls `7z l` or `unrar lt` in
bubblewrap (everything read-only, no network), and with a password additionally a test of the smallest
encrypted file. Nothing is created, unpacked or deleted.
E114: A Windows installer (setup.exe, .msi) also gets a plan; detected are
Inno Setup, NSIS and MSI (setupexe.py); an archive with an installer inside is just as installable.

probe() blocks (subprocess, disk): belongs in a thread.

Passwords unavoidably appear on the command line of 7z/unrar (-p...); they are never
logged and appear in no result. The tools' stdin is always /dev/null, -p is always
set (otherwise they ask on the terminal).
"""
from __future__ import annotations

import json
import math
import os
import re
import subprocess

from . import human_size, test_mode_violation, thread_limit
from . import setupexe, trash
from ..setup import catalog as _catalog

DUMMY_PW = "\x7fcouch-kein-kennwort\x7f"   # keeps 7z from asking for a password
SUPPORTED_FORMATS = ("zip", "7z", "rar")
SETUP_FORMATS = ("exe", "msi")             # E114: an installer as a file (not an archive)
LIST_TIMEOUT = 120
PASSWORD_TEST_TIMEOUT = 300
SPACE_FACTOR = 1.05                        # margin for file system overhead

# ---------------------------------------------------------------- Format and parts

MAGIC = [
    (0, b"PK\x03\x04", "zip"), (0, b"PK\x05\x06", "zip"), (0, b"PK\x07\x08", "zip"),
    (0, b"7z\xbc\xaf\x27\x1c", "7z"),
    (0, b"Rar!\x1a\x07\x01\x00", "rar"), (0, b"Rar!\x1a\x07\x00", "rar"),
    (0, b"\x1f\x8b", "gz"), (0, b"\xfd7zXZ\x00", "xz"), (0, b"BZh", "bz2"), (0, b"\x28\xb5\x2f\xfd", "zst"),
    (257, b"ustar", "tar"), (32769, b"CD001", "iso"), (0, b"MZ", "exe"),
    # OLE compound file: Windows Installer (.msi), but also old Office files; it only counts as MSI with .msi
    (0, b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1", "ole"),
]


def sniff(path: str, deep: bool = True) -> str | None:
    """Detect the format from the file header. deep=False reads only 8 bytes (cheap, for file selection)."""
    try:
        with open(path, "rb") as fh:
            head = fh.read(34000 if deep else 8)
    except OSError:
        return None
    for off, sig, kind in MAGIC:
        if head[off:off + len(sig)] == sig:
            return kind
    return None


VOLUME_PATTERNS = [
    (re.compile(r"^(?P<base>.+)\.part(?P<n>\d+)\.rar$", re.I), "rar-part"),
    (re.compile(r"^(?P<base>.+)\.(?P<ext>7z|zip|rar)\.(?P<n>\d{3,})$", re.I), "split"),
    (re.compile(r"^(?P<base>.+)\.r(?P<n>\d{2})$", re.I), "rar-old"),
    (re.compile(r"^(?P<base>.+)\.z(?P<n>\d{2})$", re.I), "zip-old"),
]


def volume_set(path: str, siblings: list | None = None) -> dict:
    """Finds all parts of a multi-part archive, no matter which part it starts from.

    Returns: {"kind", "base", "first", "parts", "missing"}. siblings: names in the same folder
    (if the caller already has them, otherwise the folder is listed)."""
    folder, name = os.path.split(os.path.abspath(path))
    if siblings is None:
        try:
            siblings = os.listdir(folder)
        except OSError:
            siblings = [name]
    for rx, kind in VOLUME_PATTERNS:
        m = rx.match(name)
        if not m:
            continue
        base = m.group("base")
        found = {}
        for s in siblings:
            sm = rx.match(s)
            if sm and sm.group("base").lower() == base.lower() and \
               (kind != "split" or sm.group("ext").lower() == m.group("ext").lower()):
                found[int(sm.group("n"))] = s
        if kind == "rar-old":      # name.rar is part 1, .r00 part 2 ...
            head = next((s for s in siblings if s.lower() == (base + ".rar").lower()), None)
            parts = ([head] if head else []) + [found[k] for k in sorted(found)]
            missing = ([] if head else [base + ".rar"]) + \
                      [("%s.r%02d" % (base, k)) for k in range(0, max(found) + 1) if k not in found]
            first = head
        elif kind == "zip-old":    # name.z01 ... and name.zip as the last part; 7z gets name.zip
            tail = next((s for s in siblings if s.lower() == (base + ".zip").lower()), None)
            parts = [found[k] for k in sorted(found)] + ([tail] if tail else [])
            missing = [("%s.z%02d" % (base, k)) for k in range(1, max(found) + 1) if k not in found] + \
                      ([] if tail else [base + ".zip"])
            first = tail
        else:
            parts = [found[k] for k in sorted(found)]
            width = len(m.group("n"))
            if kind == "rar-part":
                missing = ["%s.part%0*d.rar" % (base, width, k) for k in range(1, max(found) + 1) if k not in found]
            else:
                missing = ["%s.%s.%0*d" % (base, m.group("ext"), width, k) for k in range(1, max(found) + 1) if k not in found]
            first = found.get(1)
        return {"kind": kind, "base": base, "first": os.path.join(folder, first) if first else None,
                "parts": [os.path.join(folder, p) for p in parts], "missing": missing}
    # name.rar with .r00 siblings or name.zip with .z01 siblings
    stem, ext = os.path.splitext(name)
    for own_ext, sibling_rx in ((".rar", r"\.r\d{2}$"), (".zip", r"\.z\d{2}$")):
        if ext.lower() == own_ext:
            other = next((s for s in siblings if re.match(re.escape(stem) + sibling_rx, s, re.I)), None)
            if other:
                return volume_set(os.path.join(folder, other), siblings)
    return {"kind": "single", "base": os.path.splitext(name)[0], "first": os.path.abspath(path),
            "parts": [os.path.abspath(path)], "missing": []}


# ---------------------------------------------------------------- Tools in the sandbox

HIDDEN_IN_SANDBOX = ("/tmp", "/run")   # empty in the sandbox: the sockets of X11, D-Bus, Wayland, PipeWire live there


def tool_argv(tools: dict | None, name: str) -> list:
    """Command for a tool ("7z", "unrar", "bwrap"). tools may replace it (tests: dummy)."""
    value = (tools or {}).get(name) or name
    return list(value) if isinstance(value, (list, tuple)) else [str(value)]


def _hidden(path: str) -> bool:
    return any(path == prefix or path.startswith(prefix + "/") for prefix in HIDDEN_IN_SANDBOX)


def sandbox_argv(argv: list, *, read_only: list, writable: str | None = None, tools: dict | None = None) -> list:
    """Wraps a command in bubblewrap: everything read-only, no network, own process IDs.

    read_only: folders the command must read (folder of the archive). If they are under /tmp or
    /run, they are bound in explicitly, because those two are empty in the sandbox.
    writable: the one folder that may be written to (content of the staging folder), or None."""
    box = tool_argv(tools, "bwrap") + ["--ro-bind", "/", "/", "--dev", "/dev", "--proc", "/proc",
                                      "--tmpfs", "/tmp", "--tmpfs", "/run"]
    needed = [os.path.realpath(p) for p in read_only]
    # A replaced tool (dummy in a test) must also stay readable in the sandbox
    needed += [os.path.dirname(os.path.realpath(a)) for a in argv[:3] if isinstance(a, str) and a.startswith("/")]
    seen = set()
    for real in needed:
        if _hidden(real) and real not in seen:
            seen.add(real)
            box += ["--ro-bind", real, real]
    if writable:
        box += ["--bind", writable, writable]
    box += ["--unshare-net", "--unshare-ipc", "--unshare-pid", "--die-with-parent", "--cap-drop", "ALL",
            "--chdir", "/", "--"]
    return box + list(argv)


TOOL_ENV = {"PATH": "/usr/bin:/bin", "LC_ALL": "C.UTF-8", "LANG": "C.UTF-8", "HOME": "/tmp"}


class ToolFailure(Exception):
    """A tool could not be started or ran too long."""


def _run(argv: list, timeout: int) -> tuple:
    """Read-only tool call. Never log: argv may contain a password."""
    try:
        p = subprocess.run(argv, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                           timeout=timeout, env=TOOL_ENV, cwd="/")
    except subprocess.TimeoutExpired:
        raise ToolFailure("The archive couldn't be read in time.")
    except OSError as exc:
        raise ToolFailure("A tool for reading the archive is missing (%s)." % (exc.filename or exc.strerror))
    return p.returncode, p.stdout.decode("utf-8", "replace")


# ---------------------------------------------------------------- Auflisten

def list_7z(path: str, password: str | None, tools: dict | None = None, run=_run) -> dict:
    argv = tool_argv(tools, "7z") + ["l", "-slt", "-ba", "-sccUTF-8", "-p" + (password or DUMMY_PW), "--", path]
    rc, out = run(sandbox_argv(argv, read_only=[os.path.dirname(path)], tools=tools), LIST_TIMEOUT)
    if "Wrong password" in out or "Cannot open encrypted archive" in out:
        return {"status": "password-wrong" if password else "password-headers", "entries": [], "log": ""}
    if rc not in (0, 1) and "Path = " not in out:
        return {"status": "error", "entries": [], "log": out[-600:]}
    entries = []
    for block in re.split(r"\n\s*\n", out):
        f = dict(re.findall(r"^([A-Za-z ]+?) = (.*)$", block, re.M))
        if "Path" not in f:
            continue
        attr = f.get("Attributes", "")
        entries.append({
            "path": f["Path"].replace("\\", "/"),
            "size": int(f.get("Size") or 0) if (f.get("Size") or "0").isdigit() else 0,
            "dir": f.get("Folder") == "+" or attr.startswith("D"),
            "encrypted": f.get("Encrypted") == "+",
            "link": bool(re.search(r"(^|\s)l[rwx-]{9}", attr)) or bool(f.get("Symbolic Link")),
        })
    # 7z: 0 good, 1 warning (e.g. data after the end of the archive), from 2 error (e.g. aborted download)
    status = "ok" if rc == 0 else "warnings" if rc == 1 else "damaged"
    return {"status": status, "entries": entries, "log": "" if rc == 0 else out[-600:]}


def list_rar(path: str, password: str | None, tools: dict | None = None, run=_run) -> dict:
    # -v: alle Teile eines mehrteiligen Archivs auflisten; -p-: nie nachfragen
    argv = tool_argv(tools, "unrar") + ["lt", "-v", "-cfg-", "-p" + (password or "-"), "--", path]
    rc, out = run(sandbox_argv(argv, read_only=[os.path.dirname(path)], tools=tools), LIST_TIMEOUT)
    if rc == 11 or "Incorrect password" in out:
        return {"status": "password-wrong" if password else "password-headers", "entries": [], "log": ""}
    entries, seen = [], set()
    for block in re.split(r"\n\s*\n", out):
        f = dict((k.strip(), v) for k, v in re.findall(r"^\s*([A-Za-z0-9 -]+?): (.*)$", block, re.M))
        if "Name" not in f or "Type" not in f:
            continue
        if f["Name"] in seen:          # file spanning several parts: count only once
            continue
        seen.add(f["Name"])
        entries.append({
            "path": f["Name"].replace("\\", "/"),
            "size": int(f.get("Size") or 0) if (f.get("Size") or "0").isdigit() else 0,
            "dir": f["Type"].lower().startswith("dir"),
            "encrypted": "encrypted" in f.get("Flags", ""),
            "link": "link" in f["Type"].lower(),
        })
    if rc == 6 or "Cannot find volume" in out:
        return {"status": "incomplete", "entries": entries, "log": ""}
    if rc != 0 and not entries:
        return {"status": "error", "entries": [], "log": out[-600:]}
    # unrar reports even a truncated archive only with return code 1: any deviation counts as damaged
    return {"status": "ok" if rc == 0 else "damaged", "entries": entries, "log": "" if rc == 0 else out[-600:]}


def check_password(kind: str, path: str, password: str, entries: list, tools: dict | None = None, run=_run) -> bool | None:
    """Checks the password against the smallest encrypted file. None: cannot be checked (takes too long)."""
    enc = sorted((e for e in entries if e["encrypted"] and not e["dir"]), key=lambda e: e["size"])
    if not enc:
        return True
    target = enc[0]["path"]
    if kind == "rar":
        argv = tool_argv(tools, "unrar") + ["t", "-cfg-", "-idq", "-p" + password, "--", path, target]
    else:
        # -spd: take the file name literally. The name is an argument after the archive, not -i!...
        argv = tool_argv(tools, "7z") + ["t", "-bso0", "-bsp0", "-spd", "-mmt=%d" % thread_limit(), "-p" + password,
                                         "--", path, target]
    try:
        rc, _ = run(sandbox_argv(argv, read_only=[os.path.dirname(path)], tools=tools), PASSWORD_TEST_TIMEOUT)
    except ToolFailure:
        return None
    return rc == 0


# ---------------------------------------------------------------- Path safety

def path_issues(entries: list) -> list:
    issues = []
    for e in entries:
        p = e["path"]
        parts = p.split("/")
        if p.startswith("/") or re.match(r"^[A-Za-z]:", p):
            issues.append(("absolute path", p))
        if ".." in parts:
            issues.append(("Path leaves the target folder (..)", p))
        if e["link"]:
            issues.append(("symbolischer Link", p))
        if any(len(x.encode("utf-8", "replace")) > 255 for x in parts):
            issues.append(("Name longer than 255 bytes", p[:80] + "…"))
        if re.search(r"[\x00-\x1f]", p):
            issues.append(("Control characters in the name", repr(p)))
    return issues


# ---------------------------------------------------------------- Title and folder name

# E143: without names of release groups
NOISE = r"(?i)\b(gog|portable|multi\d*|x64|x86|win64|win32|windows|linux|" \
        r"iso|goty|proper|incl|dlcs?|update|build|unity|unreal|drm[ -]?free|eur|usa|pal|ntsc)\b"


def clean_name(raw: str) -> str:
    """Archive or folder name -> readable game title."""
    t = raw
    t = re.sub(r"(?i)\.(part\d+\.rar|7z\.\d+|zip\.\d+|rar\.\d+|rar|zip|7z|r\d\d|z\d\d|tar\.(gz|xz|zst|bz2)|tgz)$", "", t)
    t = re.sub(r"\(.*?\)|\[.*?\]|\{.*?\}", " ", t)
    if " " not in t.strip():                       # Szene-Schreibweise: Punkte/Unterstriche/Bindestriche statt Leerzeichen
        if re.search(r"[._]", t):
            t = re.sub(r"-[A-Za-z0-9]{2,12}$", "", t)  # -GROUP at the end
        t = re.sub(r"(?i)(?<![A-Za-z0-9])v\d+(\.\d+){1,4}[a-z]?\b.*$", "", t)   # cut off v1.2.3 while the dots are still there
        t = re.sub(r"[._]+", " ", t)
        if " " not in t.strip() and t.count("-") >= 2:
            t = t.replace("-", " ")                # words-with-hyphens
    t = t.replace("_", " ")
    t = re.sub(r"(?i)\bv?\d+(\.\d+){1,4}[a-z]?\b.*$", "", t)   # cut off from the version number on
    t = re.sub(r"(?i)\bbuild\s*\d+.*$", "", t)
    t = re.sub(NOISE, " ", t)
    t = re.sub(r"\s+", " ", t).strip(" -._")
    return t or raw


def norm(s: str) -> str:
    return re.sub(r"[^a-z0-9]+", "", s.lower())


def safe_folder_name(title: str) -> str:
    """Title -> a single, visible folder name (no path, not hidden, never "." or "..")."""
    name = re.sub(r'[/\\:*?"<>|\x00-\x1f\x7f]', "", title or "")
    name = re.sub(r"\s+", " ", name).strip(" .")
    while len(os.fsencode(name)) > 120:           # bytes on disk (even with broken encoding)
        name = name[:-1]
    return name.strip(" .") or "game"


def free_name(parent: str, name: str) -> str | None:
    """Erster freier Ordnername „<name> (2)“, „<name> (3)“ … in parent. Nur lesend."""
    for n in range(2, 100):
        candidate = "%s (%d)" % (name, n)
        if not os.path.lexists(os.path.join(parent, candidate)):
            return candidate
    return None


# ---------------------------------------------------------------- Einordnung

ROM_EXT = {   # only extensions that clearly belong to one system
    "xci": "switch", "nsp": "switch", "nsz": "switch", "xcz": "switch",
    "wud": "wiiu", "wux": "wiiu", "wua": "wiiu",
    "rvz": "gc", "gcz": "gc", "gcm": "gc", "wbfs": "wii", "wad": "wii",
    "3ds": "n3ds", "cia": "n3ds", "cci": "n3ds", "nds": "nds", "dsi": "nds",
    "gba": "gba", "gbc": "gbc", "gb": "gb", "sfc": "snes", "smc": "snes",
    "nes": "nes", "fds": "nes", "n64": "n64", "z64": "n64", "v64": "n64",
    "md": "genesis", "gen": "genesis", "smd": "genesis", "sms": "mastersystem", "gg": "gamegear",
    "32x": "sega32x", "pce": "pcengine", "ngp": "ngp", "ngc": "ngpc", "ws": "wonderswan", "wsc": "wonderswancolor",
    "lnx": "atarilynx", "a26": "atari2600", "j64": "atarijaguar", "vb": "virtualboy",
    "cso": "psp", "pbp": "psp", "gdi": "dreamcast", "cdi": "dreamcast",
}
ROM_AMBIGUOUS = {"iso", "bin", "cue", "chd", "img", "ccd", "mdf", "mds", "nrg", "elf", "m3u"}
# Systems that the installer classifies: subfolder of the ROM root and the launcher that must exist.
# E13: Switch and Wii U from the SRM configuration with the user's own launchers. E105: plus every system whose emulator
# reads the ROM source (wizard catalog), target <emu.root>/roms/<system>, launcher "" = the emulator's Flatpak
# must be installed. Wii U only via SRM (the ROM source does not read folder games).
ROM_SYSTEMS = {"switch": ("switch", "eden-launch"), "wiiu": ("wiiu/roms", "cemu-launch")}
ROM_SYSTEMS.update({f: (f, "") for f in _catalog.library_systems(srm=False) if f not in ROM_SYSTEMS})
SYSTEM_LABELS = {k: v[0] for k, v in _catalog.SYSTEMS.items()}
# Extensions from the catalog that belong to exactly one system (.rpx only in Wii U folders)
for _ext, _folder in _catalog.unique_extensions().items():
    if _ext not in ROM_AMBIGUOUS and _ext != "rpx":
        ROM_EXT.setdefault(_ext, _folder)

EXE_HARD_EXCLUDE = re.compile(
    r"(?i)^(unins\d*|uninst.*|uninstall.*|vc_?redist.*|vcredist.*|dxsetup|dxwebsetup|directx.*|dotnet.*|ndp\d.*|"
    r"dotnetfx.*|windowsdesktop-runtime.*|oalinst|physx.*|ue4prereqsetup.*|ueprereqsetup.*|"
    r"unitycrashhandler(32|64)?|crashreportclient|crashpad_handler|crashsender\d*|bssndrpt(64)?|crs-handler|"
    r"easyanticheat.*|eac_?launcher|beservice.*|battleye.*|quicksfv|cefsharp\.browsersubprocess|"
    r"qtwebengineprocess|notification_helper|7z(a|g|r)?|python(w)?|cleanup|touchup|activation|"
    r"steam_?setup|gamelaunchhelper|createdump|sendrpt|dxdiag|.*subprocess.*)\.exe$")
EXE_BAD_DIRS = re.compile(
    r"(?i)(^|/)(_commonredist|__?redist|redist|redistributables?|__installer|_installer|directx|prerequisites?|"
    r"support|easyanticheat|battleye|extras|bonus|tools?|sdk|engine/extras|engine/binaries/thirdparty|"
    r"__macosx|dotnet|vcredist|soundtrack|manual)(/|$)")
EXE_SOFT_BAD = re.compile(
    r"(?i)(setup|install|config|settings|server|editor|crash|report|helper|updat|patch|redist|benchmark|"
    r"diag|register|trainer|keygen|language|launcher|modtool|dedicated|test)")
GENERIC_TOP = {"game", "games", "installer", "install", "setup", "bin", "app", "data", "release", "files",
               "windows", "win64", "linux", "build", "disc1", "cd1", "dvd", "iso", "newfolder", "neuerordner"}
INSTALLER_NAME = re.compile(r"(?i)^(setup.*|install(er)?.*|.*_setup|.*-setup|.*installer)\.(exe|msi)$")

# Extras next to the actual game folder (readme, link to the download page, start batch):
# otherwise they turn "one top folder" into "loose files" and the game would be one level too deep.
STRAY_EXT = {".txt", ".nfo", ".diz", ".md", ".url", ".lnk", ".html", ".htm", ".pdf", ".rtf", ".bat", ".cmd",
             ".jpg", ".jpeg", ".png", ".ico", ".webp"}
STRAY_MAX_FILES = 10
STRAY_MAX_BYTES = 10 * 1024 * 1024


def only_strays(items: list) -> bool:
    """items: [(name, size)] of the files at top level. True if all are only extras (also: none)."""
    return (len(items) <= STRAY_MAX_FILES and sum(size for _name, size in items) <= STRAY_MAX_BYTES
            and all(os.path.splitext(name)[1].lower() in STRAY_EXT for name, _size in items))


CHOICE_MIN_SCORE = 30    # below this the UI asks for the launch file
CHOICE_MIN_GAP = 15      # likewise if the second candidate is closer


def needs_choice(candidates: list) -> bool:
    """Is the best launch file not clear-cut? candidates: by score descending, each {"score"}."""
    if not candidates:
        return True
    if candidates[0]["score"] < CHOICE_MIN_SCORE:
        return True
    return len(candidates) > 1 and candidates[0]["score"] - candidates[1]["score"] < CHOICE_MIN_GAP


def classify(entries: list, archive_title: str) -> dict:
    """Classifies the content. Returns: {"kind", "title", "layout", "top_folder", ...} depending on kind.

    kind: "windows-game" | "linux-game" | "rom" | "windows-installer" | "disc-image" | "unknown".
    Candidates: {"archive_path" (path in the archive), "path" (in the finished game folder), "score", "why", "size"}."""
    files = [e for e in entries if not e["dir"]]
    tops = sorted({e["path"].split("/")[0] for e in entries if e["path"]})
    top_files = [e for e in files if "/" not in e["path"]]
    top_dirs = sorted({e["path"].split("/")[0] for e in entries if "/" in e["path"] or e["dir"]} - {""})
    # One top folder; next to it at most a few extras that are dropped on install
    single_top = len(top_dirs) == 1 and len(tops) == 1 + len(top_files) and \
        only_strays([(e["path"], e["size"]) for e in top_files])
    strays = [e["path"] for e in top_files] if single_top else []
    if single_top:
        files = [e for e in files if "/" in e["path"]]
        tops = top_dirs
    prefix = tops[0] + "/" if single_top else ""

    def rel(e):
        return e["path"][len(prefix):] if prefix else e["path"]

    # Top folders like "Game" or "Installer" say nothing about the title
    generic = single_top and norm(tops[0]) in GENERIC_TOP
    title = clean_name(tops[0]) if single_top and not generic else archive_title
    lower = [(rel(e).lower(), e) for e in files]
    result = {"layout": "single-folder" if single_top else "loose", "top_folder": tops[0] if single_top else None,
              "title": title, "candidates": [], "excluded": [], "exe": None, "needs_choice": False,
              "system": None, "rom_layout": None, "rom_items": [], "note": "", "stray": strays}

    # --- Wii U (folder with code/*.rpx and meta/meta.xml), also one level deeper
    all_paths = {e["path"].lower() for e in files}
    for e in files:
        m = re.match(r"(?i)^(?:(.*)/)?code/[^/]+\.rpx$", e["path"])
        if not m:
            continue
        inner = m.group(1) or ""               # folder in the archive containing code/ and meta/ ("" = top level)
        if ((inner + "/" if inner else "") + "meta/meta.xml").lower() in all_paths:
            result.update(kind="rom", system="wiiu", rom_layout="folder", rom_items=[inner or "."])
            if inner:
                result["title"] = clean_name(os.path.basename(inner))
            return result

    # --- ROM files with an unambiguous extension
    roms = [(r, e) for r, e in lower if r.rsplit(".", 1)[-1] in ROM_EXT]
    big = sum(e["size"] for _, e in lower) or 1
    if roms and sum(e["size"] for _, e in roms) / big > 0.8:
        systems = sorted({ROM_EXT[r.rsplit(".", 1)[-1]] for r, _ in roms})
        result.update(kind="rom", system=systems[0] if len(systems) == 1 else None,
                      rom_layout="files", rom_items=[e["path"] for _, e in roms])
        if len(roms) == 1:
            result["title"] = clean_name(os.path.splitext(os.path.basename(roms[0][1]["path"]))[0])
        return result

    exes = [(r, e) for r, e in lower if r.endswith(".exe")]
    msis = [(r, e) for r, e in lower if r.endswith(".msi")]

    # --- Linux
    linux = []
    for r, e in lower:
        b = os.path.basename(r)
        depth = r.count("/")
        if b.endswith(".appimage"):
            linux.append((90 - depth * 10, e, "AppImage"))
        elif re.match(r"^(start|run|launch|play)[^/]*\.sh$", b) or b == norm(title) + ".sh":
            linux.append((85 - depth * 10, e, "Start script"))
        elif b.endswith((".x86_64", ".x64")):
            linux.append((65 - depth * 10, e, "Linux program"))
        elif b.endswith(".x86"):
            linux.append((40 - depth * 10, e, "Linux program (32-bit)"))
        elif b.endswith(".sh") and depth == 0:
            linux.append((30, e, "Shell script"))
    linux.sort(key=lambda x: (-x[0], rel(x[1]).lower()))
    linux_candidates = [{"archive_path": e["path"], "path": rel(e), "score": s, "why": [w], "size": e["size"]}
                        for s, e, w in linux[:12]]
    if linux and not exes:
        result.update(kind="linux-game", candidates=linux_candidates, exe=linux_candidates[0]["path"],
                      needs_choice=needs_choice(linux_candidates))
        return result

    # --- Installer or disc image
    game_markers = any(re.search(r"(_data/|/binaries/win64/|/content/paks/|\.pak$|unityplayer\.dll$|\.pck$)", r) for r, _ in lower)
    top_installers = [(r, e) for r, e in exes + msis if "/" not in r and INSTALLER_NAME.match(os.path.basename(r))]
    # Fully installed games often still bring a setup_*.exe (e.g. the vendor's launcher).
    # If a convincing game executable is next to it, the archive is not an installer.
    scored = score_exes(exes, lower, title, prefix) if exes else []
    strong_game_exe = any(c["score"] >= CHOICE_MIN_SCORE and not INSTALLER_NAME.match(os.path.basename(c["path"]))
                          for c in scored)
    if (top_installers and not game_markers and not strong_game_exe) or (msis and not exes):
        pick = sorted(top_installers or msis, key=lambda x: (not x[0].endswith(".exe"), -x[1]["size"]))[0]
        result.update(kind="windows-installer", exe=rel(pick[1]))
        return result
    discs = [(r, e) for r, e in lower if r.rsplit(".", 1)[-1] in ("iso", "mdf", "nrg", "cue", "bin", "img")]
    if discs and not exes and sum(e["size"] for _, e in discs) / big > 0.8:
        result.update(kind="disc-image", rom_items=[e["path"] for _, e in discs])
        return result

    # --- Windows-Spiel: Exe-Kandidaten bewerten
    if exes:
        usable = [c for c in scored if c["score"] > -50]
        result.update(kind="windows-game", candidates=usable[:12],
                      excluded=[c["path"] for c in scored if c["score"] <= -50][:12],
                      exe=usable[0]["path"] if usable else None, needs_choice=needs_choice(usable))
        return result

    if linux:
        result.update(kind="linux-game", candidates=linux_candidates, exe=linux_candidates[0]["path"],
                      needs_choice=needs_choice(linux_candidates))
        return result

    amb = [e["path"] for r, e in lower if r.rsplit(".", 1)[-1] in ROM_AMBIGUOUS]
    result.update(kind="unknown", note=("Contains %d image/ROM files with an ambiguous extension." % len(amb)) if amb else "")
    return result


def score_exes(exes: list, lower: list, title: str, prefix: str = "") -> list:
    """Bewertet .exe-Dateien (Tabelle in docs/research/06, Abschnitt 5.9). Beste zuerst."""
    names = {r for r, _ in lower}
    dirs = set()
    for r in names:
        parts = r.split("/")
        for i in range(1, len(parts)):
            dirs.add("/".join(parts[:i]))
    max_size = max(e["size"] for _, e in exes) or 1
    tnorm = norm(title)
    has64 = any(re.search(r"(win64|x64|bin64|64\.exe$)", r) for r, _ in exes)
    out = []
    for r, e in exes:
        base = os.path.basename(r)
        stem = base[:-4]
        folder = os.path.dirname(r)
        depth = r.count("/")
        score, why = 0, []
        if EXE_HARD_EXCLUDE.match(base):
            score -= 100
            why.append("helper program (exclusion list)")
        if EXE_BAD_DIRS.search(folder + "/"):
            score -= 80
            why.append("is in a redist/tool folder")
        snorm = norm(re.sub(r"(?i)[-_ ]?(win64|win32|x64|x86|64|shipping|dx11|dx12|vulkan|final|game)\b", "", stem))
        if tnorm and tnorm in (snorm, norm(stem)):
            score += 50
            why.append("Name = game title")
        elif tnorm and snorm and (snorm in tnorm or tnorm in snorm) and len(snorm) >= 4:
            score += 30
            why.append("Name resembles the game title")
        elif tnorm and snorm and _initials(title) == snorm and len(snorm) >= 3:
            score += 20
            why.append("Name = initials of the title")
        if (folder + "/" if folder else "") + stem + "_data" in dirs:
            score += 35
            why.append("Unity: folder %s_Data next to it" % os.path.basename(e["path"])[:-4])
        if re.search(r"-win64-shipping\.exe$", base):
            score += 20
            why.append("Unreal: shipping program")
        if depth == 0 and any(re.match(re.escape(stem) + r"/binaries/win64/.+\.exe$", n) for n in names):
            score += 45
            why.append("Unreal: launcher in the main folder")
        score += max(0, 12 - depth * 6)
        if depth == 0:
            why.append("in the main folder")
        size_part = int(20 * math.log10(max(e["size"], 1)) / math.log10(max_size)) if max_size > 1 else 0
        score += size_part - 10
        if e["size"] == max_size:
            score += 8
            why.append("largest exe")
        if e["size"] < 150_000:
            score -= 10
            why.append("very small")
        if re.search(r"(win64|x64|bin64|64\.exe$)", r):
            score += 6
        elif has64 and re.search(r"(win32|x86|bin32|32\.exe$)", r):
            score -= 15
            why.append("32-Bit-Variante")
        m = EXE_SOFT_BAD.search(stem)
        if m and score > -50:
            score -= 15 if m.group(1).lower() == "launcher" else 35
            why.append("Name contains “%s”" % m.group(1))
        # archive_path = path in the archive, path = path in the finished game folder (top folder removed)
        out.append({"archive_path": e["path"], "path": e["path"][len(prefix):], "size": e["size"],
                    "score": score, "why": why})
    out.sort(key=lambda c: (-c["score"], c["path"].count("/"), c["path"].lower()))
    return out


def _initials(title: str) -> str:
    return "".join(w[0] for w in re.findall(r"[A-Za-z0-9]+", title)).lower()


# ---------------------------------------------------------------- Target and space

def default_rom_dirs(home: str | None = None) -> dict:
    """ROM folders of the systems for which an emulator is set up on this machine. Read-only.

    E13: The ROM root is in the configuration of Steam ROM Manager (EmuDeck); Switch and Wii U only count
    if their folder and their launcher (~/.local/bin/eden-launch, cemu-launch) exist.
    E105: If library.roms is on, <emu.root>/roms/<system> of every catalog system counts too, if the folder exists
    (no link; nothing is created here) and the Flatpak of a matching emulator is installed."""
    home = home or os.path.expanduser("~")
    found = {}
    srm = os.path.isfile(os.path.join(home, ".config/steam-rom-manager/userData/userConfigurations.json"))
    try:
        with open(os.path.join(home, ".config/steam-rom-manager/userData/userSettings.json"), encoding="utf-8") as fh:
            roms = json.load(fh)["environmentVariables"]["romsDirectory"]
    except (OSError, ValueError, KeyError, TypeError):
        roms = None
    if isinstance(roms, str) and os.path.isabs(roms):
        for system, (sub, launcher) in ROM_SYSTEMS.items():
            if not launcher:
                continue
            folder = os.path.join(roms, sub)
            if os.path.isdir(folder) and os.path.exists(os.path.join(home, ".local/bin", launcher)):
                found[system] = folder
    try:
        found.update({k: v for k, v in _catalog_rom_dirs(home, srm).items() if k not in found})
    except Exception:  # noqa: BLE001  (only an extra: the SRM folders from above still apply)
        pass
    return found


def _catalog_rom_dirs(home: str, srm: bool) -> dict:
    """E105: {system: <emu.root>/roms/<system>} of the catalog systems with an installed emulator."""
    import stat as stat_mod
    from .. import paths, setup
    from ..library import sources
    from ..setup import folders
    if not setup.flag("library.roms", True):
        return {}
    fx = sources.fixtures_root()
    disk = setup.abspath_setting("library.games_disk") or (os.path.join(fx, "games") if fx else paths.games_disk())
    root = folders.emu_root(setup.abspath_setting("emu.root"), home, disk)
    roms = folders.roms_dir(root)               # "" without an emulator folder
    if not roms:
        return {}
    dirs = [os.path.join(fx, "flatpak")] if fx else ["/var/lib/flatpak", os.path.join(home, ".local/share/flatpak")]
    out = {}
    for system, emus in _catalog.library_systems(srm).items():
        if system == "wiiu" or ROM_SYSTEMS.get(system, ("", ""))[1]:
            continue                            # Wii U and SRM systems: at the top
        folder = os.path.join(roms, system)
        try:
            if not stat_mod.S_ISDIR(os.lstat(folder).st_mode):
                continue
        except OSError:
            continue
        if any(os.path.isdir(os.path.join(d, "app", e["flatpak"], "current", "active")) for d in dirs for e in emus):
            out[system] = folder
    return out


def check_games_root(games_root: str, mounts=None) -> str | None:
    """Is the games folder usable? None = yes, otherwise a German reason. Read-only.

    The folder is never created: if the disk is missing, nothing is written to the system disk."""
    if not isinstance(games_root, str) or not os.path.isabs(games_root):
        return "No valid games folder is set."
    # Same rule as the trash: never create anything that could not be removed again
    refusal = trash.root_refusal(games_root)
    if refusal is not None:
        return refusal
    real = os.path.realpath(games_root)
    if not os.path.isdir(real):
        return "The games location isn't mounted (%s)." % games_root
    if real.startswith("/run/media/"):
        # Under /run/media an empty folder sometimes remains although nothing is mounted
        try:
            mounted = real in set((mounts or trash.read_mounts)())
        except OSError:
            mounted = False
        if not mounted:
            return "The games location isn't mounted (%s)." % games_root
    if not os.access(real, os.W_OK | os.X_OK):
        return "Can't write to the games location (%s)." % games_root
    return test_mode_violation(real)


def resolve_target(content: dict, folder: str | None, games_root: str, rom_dirs: dict | None) -> dict:
    """Where does the content go? Purely computed plus lexists queries, nothing is created.

    Returns: {"mode": "game"|"rom-folder"|"rom-files"|None, "root", "parent", "name", "dir",
               "files", "exists", "existing", "suggestion", "problem": (code, text) | None}."""
    kind = content.get("kind")
    target = {"mode": None, "root": games_root, "parent": None, "name": None, "dir": None, "files": [],
              "exists": False, "existing": [], "suggestion": None, "problem": None}
    if kind in ("windows-game", "linux-game", "windows-installer"):
        # E114: An installer installs into its own game folder like an archive game
        target.update(mode="game", parent=games_root)
    elif kind == "rom":
        system = content.get("system")
        if system not in ROM_SYSTEMS or system not in (rom_dirs or {}):
            label = SYSTEM_LABELS.get(system) or system or "this system"
            target["problem"] = ("unsupported", "No emulator is set up for %s on this console." % label)
            return target
        rom_dir = rom_dirs[system]
        real_rom, real_root = os.path.realpath(rom_dir), os.path.realpath(games_root)
        try:
            same_device = os.stat(real_rom).st_dev == os.stat(real_root).st_dev
        except OSError:
            same_device = False
        if not real_rom.startswith(real_root + os.sep) or not same_device:
            # Version 1 writes exclusively below the games folder (E16), and the
            # staging folder must be on the same file system as the target (rename)
            target["problem"] = ("unsupported", "The ROM folder (%s) isn't in the games location." % rom_dir)
            return target
        target.update(mode="rom-folder" if content.get("rom_layout") == "folder" else "rom-files", parent=rom_dir)
    else:
        return target
    if target["mode"] == "rom-files":
        target["dir"] = target["parent"]
        target["files"] = [safe_folder_name(os.path.basename(item)) for item in content.get("rom_items", [])]
        target["existing"] = [n for n in target["files"] if os.path.lexists(os.path.join(target["parent"], n))]
        target["exists"] = bool(target["existing"])
        if len(set(target["files"])) != len(target["files"]):
            target["problem"] = ("unsupported", "The archive contains several ROM files with the same name.")
    else:
        name = safe_folder_name(folder or content.get("title") or "")
        target.update(name=name, dir=os.path.join(target["parent"], name))
        target["exists"] = os.path.lexists(target["dir"])
        if target["exists"]:
            target["existing"] = [name]
            target["suggestion"] = free_name(target["parent"], name)
    return target


def free_bytes(path: str, statvfs=os.statvfs) -> int:
    st = statvfs(path)
    return st.f_bavail * st.f_frsize


# ---------------------------------------------------------------- Plan

KIND_LABELS = {"windows-game": "PC game (Windows)", "linux-game": "PC game (Linux)", "rom": "Emulator game",
               "windows-installer": "Installer (Windows)", "disc-image": "Disc image",
               "unknown": "Unknown content", "windows-exe": "Program (Windows)"}
SETUP_LABEL = "Installer (%s)"     # with setupexe.TYPE_LABELS, if the type is known
PLATFORMS = {"windows-game": "windows", "linux-game": "linux", "windows-installer": "windows"}


def _problem(plan: dict, code: str, message: str) -> None:
    plan["problems"].append({"code": code, "message": message})


def _finish(plan: dict) -> dict:
    """Sets status, message, supported and ready from the problem list."""
    codes = [p["code"] for p in plan["problems"]]
    # supported=False only if version 1 can fundamentally do nothing with this file
    plan["supported"] = not any(c in codes for c in ("unsupported", "unknown-format", "not-found", "error", "damaged"))
    plan["ready"] = not plan["problems"]
    if plan["problems"]:
        plan["status"] = plan["problems"][0]["code"]
        plan["message"] = plan["problems"][0]["message"]
    else:
        plan["status"] = "ok-with-warnings" if plan.get("issues") else "ok"
        plan["message"] = ""
    return plan


def probe(path: str, password: str | None = None, *, games_root: str, reserve_bytes: int,
          rom_dirs: dict | None = None, folder: str | None = None, verify_password: bool = True,
          tools: dict | None = None, statvfs=os.statvfs, mounts=None, run=_run) -> dict:
    """Looks into an archive and returns the plan. Blocking (subprocess, disk). Read-only.

    path: an archive or any part of a multi-part set.
    games_root, reserve_bytes: from the settings. rom_dirs: {"switch": <folder>, "wiiu": <folder>}.
    folder: desired folder name (otherwise from the title). verify_password=False skips the password test.

    Plan (JSON-friendly), always present:
      archive, name, format, volumes{kind,count,missing,first,packed_bytes}, supported, ready,
      status, message, problems[{code,message}]
    after a successful listing additionally:
      kind, kind_label, platform, system, title, files, unpacked_bytes, password ("none"|"content"|
      "headers"), needs_password, issues[{problem,path}], paths_safe, layout, top_folder,
      stray[extras next to the game folder that are not installed along],
      candidates[{archive_path,path,score,why,size}], excluded, exe, needs_choice, rom_layout, rom_items,
      target{mode,root,parent,name,dir,files,exists,existing,suggestion}, space{needed_bytes,
      free_bytes,reserve_bytes,ok,missing_bytes,checked_at}
    E114, installers: in the archive additionally installed_bytes (estimate); as a file (format
      "exe"/"msi") installer_type ("inno"|"nsis"|"msi"|None), setup_files, setup_bytes, installed_bytes,
      kind "windows-installer" or "windows-exe" (ordinary program, not supported)
    ready=True means: can be installed as is. supported=False means: version 1 cannot do this."""
    password = password or None
    plan = {"archive": os.path.abspath(path), "name": os.path.basename(path), "format": None, "volumes": None,
            "supported": False, "ready": False, "status": "", "message": "", "problems": [], "kind": None}
    if not os.path.isfile(path):
        _problem(plan, "not-found", "The file wasn't found.")
        return _finish(plan)
    vols = volume_set(path)
    plan["volumes"] = {"kind": vols["kind"], "count": len(vols["parts"]), "missing": vols["missing"],
                       "first": vols["first"],
                       "packed_bytes": sum(os.path.getsize(p) for p in vols["parts"] if os.path.isfile(p))}
    plan["format"] = next((k for k in (sniff(p) for p in vols["parts"][:1]) if k), None)
    if vols["missing"] or not vols["first"]:
        _problem(plan, "incomplete", "Parts of the archive are missing: " + ", ".join(vols["missing"] or ["the first part"]) + ".")
        return _finish(plan)
    first = vols["first"]
    plan["archive"] = first
    plan["name"] = os.path.basename(first)
    kind = sniff(first)
    if kind == "ole":
        kind = "msi" if first.lower().endswith(".msi") else None
    plan["format"] = kind
    if kind is None:
        _problem(plan, "unknown-format", "This file isn't an archive the console can unpack.")
        return _finish(plan)
    if kind in SETUP_FORMATS:
        return _probe_setup(plan, first, folder=folder, games_root=games_root, reserve_bytes=reserve_bytes,
                            statvfs=statvfs, mounts=mounts)
    if kind not in SUPPORTED_FORMATS:
        plan["kind"] = "unknown"
        _problem(plan, "unsupported", "This archive format (%s) isn't supported yet." % kind)
        return _finish(plan)

    lister = list_rar if kind == "rar" else list_7z
    try:
        # First without a password: this shows whether even the file names are encrypted
        listing = lister(first, None, tools, run)
        names_hidden = listing["status"] == "password-headers"
        if names_hidden and password:
            listing = lister(first, password, tools, run)
    except ToolFailure as exc:
        _problem(plan, "error", str(exc))
        return _finish(plan)
    plan["password"] = "headers" if names_hidden else "none"
    plan["needs_password"] = names_hidden
    if listing["status"] == "password-headers":
        _problem(plan, "password-needed", "This archive is password-protected.")
        return _finish(plan)
    if listing["status"] == "password-wrong":
        _problem(plan, "password-wrong", "Incorrect password.")
        return _finish(plan)
    if listing["status"] == "incomplete":
        _problem(plan, "incomplete", "Parts of the archive are missing.")
        return _finish(plan)
    if listing["status"] == "error":
        _problem(plan, "error", "The archive can't be read. It's damaged or incomplete.")
        return _finish(plan)

    entries = listing["entries"]
    files = [e for e in entries if not e["dir"]]
    total = sum(e["size"] for e in files)
    plan["files"] = len(files)
    plan["unpacked_bytes"] = total
    plan["issues"] = [{"problem": a, "path": b} for a, b in path_issues(entries)][:20]
    plan["paths_safe"] = not plan["issues"]
    if listing["status"] == "warnings":
        plan["issues"].append({"problem": "The archive reports warnings while reading", "path": ""})
    elif listing["status"] == "damaged":
        # The listing is incomplete: do not fail only after many gigabytes while unpacking
        _problem(plan, "damaged", "The archive is damaged or incomplete (for example, an interrupted download).")

    content = classify(entries, clean_name(os.path.basename(vols["base"] if vols["kind"] != "single" else first)))
    for key in ("kind", "title", "layout", "top_folder", "candidates", "excluded", "exe", "needs_choice",
                "system", "rom_layout", "rom_items", "stray"):
        plan[key] = content[key]
    plan["platform"] = PLATFORMS.get(content["kind"])
    plan["kind_label"] = KIND_LABELS[content["kind"]]
    if content["kind"] == "rom" and content["system"] in SYSTEM_LABELS:
        plan["kind_label"] = "Game for " + SYSTEM_LABELS[content["system"]]
    if not files:
        _problem(plan, "unsupported", "This archive is empty.")
    elif content["kind"] == "disc-image":
        _problem(plan, "unsupported", "Disk images aren't supported yet.")
    elif content["kind"] == "unknown":
        _problem(plan, "unsupported", "No game was found in this archive."
                 + (" " + content["note"] if content["note"] else ""))
    elif content["kind"] == "rom" and content["system"] is None:
        _problem(plan, "unsupported", "The archive contains games for multiple systems.")

    if any(e["encrypted"] for e in entries) and not names_hidden:
        plan["password"] = "content"
        plan["needs_password"] = True
        # If the names are readable and there is no game in it, the password is not even asked for
        if not plan["problems"]:
            if not password:
                _problem(plan, "password-needed", "This archive is password-protected.")
            elif verify_password and check_password(kind, first, password, entries, tools, run) is False:
                _problem(plan, "password-wrong", "Incorrect password.")

    need = int(total * SPACE_FACTOR)
    if content["kind"] == "windows-installer":
        # E114: The setup files lie unpacked in the staging folder until the installer has
        # installed into the game folder; both at once on the games disk (assumption as setupexe.INSTALL_FACTOR)
        plan["installed_bytes"] = int(total * setupexe.INSTALL_FACTOR)
        need += plan["installed_bytes"]
    _target_and_space(plan, content, folder, games_root, rom_dirs, need + int(reserve_bytes), int(reserve_bytes),
                      statvfs, mounts)
    return _finish(plan)


def _target_and_space(plan: dict, content: dict, folder: str | None, games_root: str, rom_dirs: dict | None,
                      need: int, reserve: int, statvfs, mounts) -> None:
    """Enter target (plan["target"]) and space (plan["space"]), including problems. need: bytes including reserve."""
    target = resolve_target(content, folder, games_root, rom_dirs)
    problem = target.pop("problem")
    plan["target"] = target
    root_problem = check_games_root(games_root, mounts)
    target["available"] = root_problem is None
    if problem and not any(p["code"] == "unsupported" for p in plan["problems"]):
        _problem(plan, *problem)
    if target["mode"] is not None:
        if root_problem:
            _problem(plan, "no-target", root_problem)
        elif target["exists"]:
            if target["mode"] == "rom-files":
                _problem(plan, "target-exists", "There's already a file with this name in the ROM folder: %s." % ", ".join(target["existing"]))
            else:
                _problem(plan, "target-exists", "There's already a folder “%s” in the games location." % target["name"])

    plan["space"] = {"needed_bytes": need, "free_bytes": None, "reserve_bytes": reserve, "ok": False,
                     "missing_bytes": None, "checked_at": games_root}
    if target["available"]:
        try:
            free = free_bytes(os.path.realpath(games_root), statvfs)
        except OSError:
            free = None
        if free is not None:
            plan["space"].update(free_bytes=free, ok=free >= need, missing_bytes=max(0, need - free))
            if free < need and target["mode"] is not None:
                _problem(plan, "no-space", "Not enough storage space. %s are missing." % human_size(need - free))


def _probe_setup(plan: dict, path: str, *, folder: str | None, games_root: str, reserve_bytes: int,
                 statvfs, mounts) -> dict:
    """E114: Plan for an installer as a file (setup.exe with the .bin next to it, .msi). Read-only.

    Known (Inno Setup, NSIS, MSI): kind "windows-installer", installer_type, title from the file name,
    setup_files, setup_bytes, installed_bytes (estimate), target in the games folder. Otherwise not supported:
    an unknown installer (the name says "Setup") or an ordinary program (kind "windows-exe";
    that is started with “Start”, E93). The file itself stays in place."""
    itype = setupexe.installer_type(path)
    plan.update(platform="windows" if itype else None, password="none", needs_password=False, issues=[], paths_safe=True,
                layout=None, top_folder=None, candidates=[], excluded=[], exe=None, needs_choice=False, system=None,
                rom_layout=None, rom_items=[], stray=[], unpacked_bytes=None, installer_type=itype or None,
                title=setupexe.title_of(path))
    need = 0
    if itype:
        found = setupexe.estimate(path)
        plan.update(kind="windows-installer", kind_label=SETUP_LABEL % setupexe.TYPE_LABELS[itype],
                    files=len(found["files"]), setup_files=found["files"], setup_bytes=found["setup_bytes"],
                    installed_bytes=found["installed_bytes"])
        need = found["installed_bytes"]
    else:
        named = setupexe.is_setup_name(plan["name"])
        plan["kind"] = "windows-installer" if named else "windows-exe"
        plan["kind_label"] = KIND_LABELS[plan["kind"]]
        plan["files"] = 1
        _problem(plan, "unsupported", setupexe.MSG_UNKNOWN if named else setupexe.MSG_NOT_SETUP)
    content = {"kind": plan["kind"] if itype else "unknown", "title": plan["title"]}
    _target_and_space(plan, content, folder, games_root, None, need + int(reserve_bytes), int(reserve_bytes),
                      statvfs, mounts)
    return _finish(plan)
