"""Helpers for Windows installers run inside a Proton prefix (archive installer, E114): detect the installer
type, build the silent command, map Linux paths to Windows paths, read GOG-style goggame-*.info launch tasks.
Pure functions, no network."""
from __future__ import annotations

import json
import os
import re



INNO_ARGS = ["/VERYSILENT", "/SUPPRESSMSGBOXES", "/NORESTART", "/SP-", "/NOICONS"]


HEAD_BYTES = 8 * 1024 * 1024          # Inno Setup and NSIS look for their signature this far at the front



class InstallError(Exception):
    """A German sentence for the UI."""


def windows_dir(path: str) -> str:
    """Linux path as a Windows path via drive Z: (Wine maps / onto it)."""
    return "Z:" + path.replace("/", "\\")


def installer_args(target: str) -> list[str]:
    return INNO_ARGS + ["/DIR=" + windows_dir(target)]


def on_disk(root: str, rel: str) -> str:
    """rel (with /) in the spelling that is on the disk. GOG writes paths like Windows regardless of
    upper and lower case (Pizza Connection: "DOSBOX\\dosbox.exe", the file is called DOSBox.exe); on Linux
    the launcher would not find them otherwise. Parts that do not exist stay as they are."""
    cur, out = root, []
    for part in [p for p in rel.split("/") if p]:
        if part not in (".", "..") and not os.path.lexists(os.path.join(cur, part)):
            try:
                part = next((n for n in sorted(os.listdir(cur)) if n.lower() == part.lower()), part)
            except OSError:
                pass
        out.append(part)
        cur = os.path.join(cur, part)
    return "/".join(out)


def play_task(target: str, product_id: int) -> dict | None:
    """Launch file from goggame-<id>.info: {exe (relative to target, spelling as on the disk), args, working_dir}."""
    candidates = [os.path.join(target, "goggame-%d.info" % product_id)]
    try:
        candidates += [os.path.join(target, n) for n in sorted(os.listdir(target)) if re.fullmatch(r"goggame-\d+\.info", n)]
    except OSError:
        pass
    for path in candidates:
        try:
            with open(path, encoding="utf-8-sig") as fh:
                info = json.load(fh)
        except (OSError, ValueError):
            continue
        # The file comes from the installer (also from foreign archives, E114): wrong types like a broken file
        listed = info.get("playTasks") if isinstance(info, dict) else None
        if not isinstance(listed, list):
            continue
        tasks = [t for t in listed if isinstance(t, dict) and t.get("type") == "FileTask" and t.get("path")]
        task = next((t for t in tasks if t.get("isPrimary")), tasks[0] if tasks else None)
        if task:
            rel = on_disk(target, str(task["path"]).replace("\\", "/"))
            work = on_disk(target, str(task.get("workingDir") or "").replace("\\", "/"))
            return {"exe": rel, "args": str(task.get("arguments") or ""), "working_dir": work}
    return None


def installer_type(path: str) -> str:
    """inno | nsis | msi | "" (no known installer: then the .exe is the game)."""
    try:
        with open(path, "rb") as fh:
            head = fh.read(HEAD_BYTES)
    except OSError:
        return ""
    if head.startswith(b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1") or str(path).lower().endswith(".msi"):
        return "msi"                            # OLE compound file: Windows Installer
    if not head.startswith(b"MZ"):
        return ""
    # Signatures are in the loader as ASCII or as UTF-16 in the version info of the .exe
    for marks, kind in (((b"Inno Setup Setup Data", b"Inno Setup"), "inno"), ((b"NullsoftInst", b"Nullsoft"), "nsis")):
        for mark in marks:
            if mark in head or mark.decode("ascii").encode("utf-16-le") in head:
                return kind
    return ""


def silent_command(kind: str, installer: str, target: str) -> list:
    """Command (without umu-run in front) for an invisible run into target (Linux paths).
    NSIS: /D= must be the last switch, without quotation marks (even with spaces).
    MSI: msiexec from the prefix; TARGETDIR/INSTALLDIR per documentation (unconfirmed)."""
    win = windows_dir(target)
    if kind == "inno":
        return [installer] + INNO_ARGS + ["/DIR=" + win]
    if kind == "nsis":
        return [installer, "/S", "/D=" + win]
    if kind == "msi":
        return ["msiexec", "/i", windows_dir(installer), "/qn", "/norestart", "TARGETDIR=" + win, "INSTALLDIR=" + win]
    raise InstallError("The Vorbis OS doesn't know this installer.")
