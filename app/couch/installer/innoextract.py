"""Unpack GOG installers without Wine when the silent run under Proton fails (E131).

Finding 2026-10-27 (Pizza Connection, Inno Setup 5.5.9, GOG installer from 2018): with /VERYSILENT as with /SILENT
the installer ends after 3 s with return value 1, its log says "Current Page: Welcome – Failed to proceed
to next wizard page; aborting". The installer's script does not get past the welcome page under Wine,
regardless of target and language. Linux programs for GOG (Lutris, Minigalaxy) therefore unpack such installers
with innoextract; the launcher now does the same.

innoextract comes only from the system: from the PATH or from Homebrew (/home/linuxbrew/.linuxbrew/bin, Bazzite ships
Homebrew; the PATH of the Game Mode session often does not list it). Lutris' runtime has no longer been
used since E134. The launcher itself downloads no program from the network. In test mode only the stand-in from
COUCH_TEST_INNOEXTRACT applies.

Flow: unpack into a staging folder inside the game's own folder (one language: German, otherwise English), move everything
except the installer's helper folders into the game folder, plus __support/app (settings, e.g.
dosbox_*.conf) and __support/save (initial state of the saves), which GOG's script would otherwise copy to this location.
The rest of the staging folder goes to the trash; nothing is deleted.
"""
from __future__ import annotations

import os
import shutil
import signal
import subprocess
from typing import Any, Callable

from .. import log, paths

_log = log.get("installer.innoextract")

STAGING = ".gog-extract"
SKIP = frozenset({"tmp", "commonappdata", "__redist", "__support"})    # installer helper folders
SUPPORT = ("__support/app", "__support/save")
TIMEOUT_S = 2 * 3600
# E134: besides the PATH only Homebrew (Bazzite); fixed, so that no folder from the environment gets in
EXTRA_DIRS = ("/home/linuxbrew/.linuxbrew/bin",)


def find_tool(environ: dict | None = None, extra_dirs=EXTRA_DIRS) -> str | None:
    """Path to innoextract or None: the PATH first, then Homebrew (extra_dirs). In test mode only the
    stand-in from COUCH_TEST_INNOEXTRACT."""
    env = os.environ if environ is None else environ
    if paths.test_mode():
        fake = env.get("COUCH_TEST_INNOEXTRACT") or ""
        return fake if fake and os.access(fake, os.X_OK) else None
    found = shutil.which("innoextract", path=env.get("PATH"))
    if found:
        return found
    for folder in extra_dirs:
        tool = os.path.join(folder, "innoextract")
        if os.path.isfile(tool) and os.access(tool, os.X_OK):
            return tool
    return None


NAMES = {"de": ("german", "deutsch"), "en": ("english",)}     # older installers name the language by name


def pick_language(listing: str, wanted=("de", "en")) -> str:
    """Language from `innoextract --list-languages` (" - en-US" or " - german"); "" = unpack all."""
    langs = [line.strip()[2:].split(":")[0].strip() for line in listing.splitlines() if line.strip().startswith("- ")]
    for want in wanted:
        for lang in langs:
            low = lang.lower()
            if low == want or low.startswith((want + "-", want + "_")) or low in NAMES.get(want, ()):
                return lang
    return ""


def _run(argv: list, log_fh: Any, cancel: Any, timeout: float, on_proc: Callable[[Any], None] | None) -> int:
    proc = subprocess.Popen(argv, stdin=subprocess.DEVNULL, stdout=log_fh, stderr=log_fh, start_new_session=True)
    if on_proc:
        on_proc(proc)
    try:
        waited = 0.0
        while True:
            try:
                return proc.wait(timeout=1.0)
            except subprocess.TimeoutExpired:
                waited += 1.0
                if (cancel is not None and cancel.is_set()) or waited >= timeout:
                    os.killpg(proc.pid, signal.SIGKILL)      # eigene Prozessgruppe (start_new_session)
                    proc.wait()
                    return -1
    finally:
        if on_proc:
            on_proc(None)


def _merge(src: str, dst: str) -> None:
    """Move src into dst (same drive: rename). Folders are merged, files with the same name
    are replaced (the unpacked version wins); nothing is deleted."""
    for name in os.listdir(src):
        s, d = os.path.join(src, name), os.path.join(dst, name)
        if os.path.isdir(s) and not os.path.islink(s) and os.path.isdir(d) and not os.path.islink(d):
            _merge(s, d)
        elif os.path.isdir(d) and not os.path.islink(d):
            _log.warning("GOG: %s stays in the staging folder (a folder already exists there)", name)
        else:
            os.replace(s, d)


def extract(tool: str, installer: str, target: str, log_fh: Any, cancel: Any = None,
            on_proc: Callable[[Any], None] | None = None, trash: Callable[[str], None] | None = None,
            wanted: tuple = ("de", "en")) -> str:
    """Unpack installer into target. Returns: the chosen language ("" = all). Error: RuntimeError with
    a German sentence. target is the dedicated, marked game folder (wiring_store._new_target). wanted: languages in
    the UI's order."""
    listing = subprocess.run([tool, "--list-languages", installer], capture_output=True, text=True,
                             timeout=120, stdin=subprocess.DEVNULL)
    if listing.returncode != 0:
        raise RuntimeError("innoextract cannot read this installer.")
    lang = pick_language(listing.stdout, wanted)
    staging = os.path.join(target, STAGING)
    os.makedirs(staging, exist_ok=True)
    argv = [tool, "--gog", "--exclude-temp", "--silent", "--progress=0", "-d", staging]
    if lang:
        argv += ["--language", lang]
    rc = _run(argv + [installer], log_fh, cancel, TIMEOUT_S, on_proc)
    if cancel is not None and cancel.is_set():
        raise RuntimeError("Canceled.")
    if rc != 0:
        raise RuntimeError("innoextract did not finish (exit code %s)." % rc)
    for name in sorted(os.listdir(staging)):
        if name in SKIP:
            continue
        src, dst = os.path.join(staging, name), os.path.join(target, name)
        if os.path.isdir(src) and not os.path.islink(src) and os.path.isdir(dst) and not os.path.islink(dst):
            _merge(src, dst)                # leftovers of a half run under Wine: merge
        elif not (os.path.isdir(dst) and not os.path.islink(dst)):
            os.replace(src, dst)
    for rel in SUPPORT:
        src = os.path.join(staging, rel)
        if os.path.isdir(src) and not os.path.islink(src):
            _merge(src, target)
    if trash is not None:
        try:
            trash(staging)                  # leftovers (tmp, __redist ...) to the trash
        except (OSError, ValueError) as e:
            _log.warning("GOG: staging folder not moved to the trash: %s", e)
    return lang
