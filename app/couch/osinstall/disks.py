"""Disks and partitions as the installer shows them, from `lsblk --json --bytes`."""
from __future__ import annotations

import json
import os
import subprocess
from typing import Any, Callable

GIB = 1 << 30
MIB = 1 << 20
MIN_DISK = 40 * GIB                    # smallest place for the system, the games come on top

EFI_SYSTEM = "c12a7328-f81f-11d2-ba4b-00a0c93ec93b"
MS_BASIC = "ebd0a0a2-b9e5-4433-87c0-68b6b72699c7"
MS_RESERVED = "e3c9e316-0b5c-4db8-817d-f92df00215ae"

LSBLK = ["lsblk", "--json", "--bytes", "--output",
         "NAME,PATH,SIZE,TYPE,FSTYPE,LABEL,PARTTYPE,PTTYPE,MODEL,TRAN,RM,RO,MOUNTPOINTS,START,LOG-SEC"]
_SKIP = ("loop", "sr", "zram", "ram", "fd", "md")


def boot_mode(sysroot: str = "/") -> str:
    """"uefi" or "bios": how this machine was started (and so how the installed system must boot)."""
    return "uefi" if os.path.isdir(os.path.join(sysroot, "sys/firmware/efi")) else "bios"


def read_disks(run: Callable = subprocess.run) -> list[dict]:
    try:
        done = run(LSBLK, capture_output=True, text=True, timeout=15)
    except (OSError, subprocess.SubprocessError):
        return []
    return parse_lsblk(done.stdout) if done.returncode == 0 else []


def _int(value: Any) -> int:
    try:
        return int(value or 0)
    except (TypeError, ValueError):
        return 0


def _mounts(node: dict) -> list[str]:
    raw = node.get("mountpoints")
    if raw is None:
        raw = [node.get("mountpoint")]
    return [m for m in raw if m]


def parse_lsblk(text: str) -> list[dict]:
    try:
        data = json.loads(text)
    except ValueError:
        return []
    disks = []
    for node in data.get("blockdevices", []):
        if node.get("type") != "disk" or str(node.get("name", "")).startswith(_SKIP):
            continue
        sector = _int(node.get("log-sec")) or 512
        size = _int(node.get("size"))
        parts = []
        mounts = _mounts(node)
        for child in node.get("children") or []:
            if child.get("type") != "part":
                continue
            m = _mounts(child)
            mounts += m
            for grand in child.get("children") or []:
                mounts += _mounts(grand)            # LVM, crypt and the like below the partition
            parts.append({
                "name": child.get("name"), "path": child.get("path"),
                "start": _int(child.get("start")) * sector, "size": _int(child.get("size")),
                "fstype": (child.get("fstype") or "").lower(), "label": child.get("label") or "",
                "parttype": (child.get("parttype") or "").lower(), "mounted": bool(m),
            })
        parts.sort(key=lambda p: p["start"])
        table = {"gpt": "gpt", "dos": "dos"}.get(str(node.get("pttype") or "").lower(), "")
        free = _gaps(parts, size)
        ntfs = any(p["fstype"] == "ntfs" for p in parts)
        efi = any(p["parttype"] == EFI_SYSTEM for p in parts)
        reserved = any(p["parttype"] == MS_RESERVED for p in parts)
        disk = {
            "name": node.get("name"), "path": node.get("path"), "size": size, "model": (node.get("model") or "").strip(),
            "tran": node.get("tran") or "", "removable": bool(node.get("rm")), "readonly": bool(node.get("ro")),
            "table": table, "sector": sector, "partitions": parts, "free": free,
            "efi": efi, "windows": bool(ntfs and (efi or reserved)),
            "live": any(m.startswith("/run/archiso") for m in mounts),
            "inuse": any(m == "/" for m in mounts),
        }
        disk["usable"], disk["reason"] = _usable(disk)
        disks.append(disk)
    return disks


def _gaps(parts: list[dict], size: int) -> list[dict]:
    """Free areas of at least 1 GiB between the partitions (the first and last MiB are kept for the table)."""
    gaps, cursor, end = [], MIB, size - MIB
    for p in parts:
        if p["start"] - cursor >= GIB:
            gaps.append({"start": cursor, "size": p["start"] - cursor})
        cursor = max(cursor, p["start"] + p["size"])
    if end - cursor >= GIB:
        gaps.append({"start": cursor, "size": end - cursor})
    return gaps


def _usable(disk: dict) -> tuple[bool, str]:
    if disk["live"]:
        return False, "live"
    if disk["inuse"]:
        return False, "inuse"
    if disk["readonly"]:
        return False, "readonly"
    if disk["size"] < MIN_DISK:
        return False, "small"
    return True, ""


def largest_gap(disk: dict) -> dict | None:
    return max(disk["free"], key=lambda g: g["size"], default=None)
