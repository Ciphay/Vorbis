"""What an installation will do with a disk. Pure: it computes the layout and the warnings; writing it to the disk is the runner's job.

how:   "whole"  the whole disk is erased
       "free"   only the largest free area is used (the partitions that are there stay: dual boot)
fs:    "btrfs" (with subvolumes for snapshots) or "ext4"
boot:  "uefi" or "bios" (disks.boot_mode)

Codes of errors and warnings are keys that the screen turns into sentences.
"""
from __future__ import annotations

from .disks import GIB, MIB, MIN_DISK, largest_gap

ESP_SIZE = GIB
BTRFS_SUBVOLUMES = (("@", "/"), ("@home", "/home"), ("@log", "/var/log"), ("@pkg", "/var/cache/pacman/pkg"),
                    ("@.snapshots", "/.snapshots"))
FILESYSTEMS = ("btrfs", "ext4")
HOW = ("whole", "free")


def make_plan(disk: dict, how: str, fs: str, boot: str) -> dict:
    errors: list[str] = []
    warnings: list[str] = []
    if how not in HOW:
        errors.append("how")
    if fs not in FILESYSTEMS:
        errors.append("fs")
    if boot not in ("uefi", "bios"):
        errors.append("boot")
    if not disk.get("usable"):
        errors.append("disk_" + (disk.get("reason") or "unusable"))
    if errors:
        return _result(disk, how, fs, boot, errors, warnings, [], 0)

    parts: list[dict] = []
    if how == "whole":
        area = {"start": MIB, "size": disk["size"] - 2 * MIB}
        reuse_efi = None
        warnings.append("erases_disk")
        if disk["windows"]:
            warnings.append("erases_windows")
        table = "gpt"
        if disk["table"] == "dos" and boot == "bios":
            warnings.append("gpt_on_bios")
    else:
        area = largest_gap(disk)
        if area is None or area["size"] < MIN_DISK:
            errors.append("no_free_space")
            return _result(disk, how, fs, boot, errors, warnings, [], 0)
        table = disk["table"] or "gpt"
        reuse_efi = next((p for p in disk["partitions"] if p["parttype"] == "c12a7328-f81f-11d2-ba4b-00a0c93ec93b"), None)
        if table == "dos" and len(disk["partitions"]) >= 4:
            errors.append("no_partition_slot")
            return _result(disk, how, fs, boot, errors, warnings, [], 0)
        if disk["windows"]:
            warnings += ["windows_fast_startup", "windows_bitlocker"]

    rest = area["size"]
    if boot == "uefi":
        if reuse_efi is not None:
            parts.append({"role": "efi", "mount": "/boot/efi", "fs": reuse_efi["fstype"] or "vfat", "path": reuse_efi["path"],
                          "format": False, "size": reuse_efi["size"]})
        else:
            parts.append({"role": "efi", "mount": "/boot/efi", "fs": "vfat", "format": True, "size": ESP_SIZE})
            rest -= ESP_SIZE
    elif table == "gpt":
        parts.append({"role": "bios_boot", "mount": "", "fs": "", "format": False, "size": MIB})
        rest -= MIB
    parts.append({"role": "root", "mount": "/", "fs": fs, "format": True, "size": rest})
    if fs == "btrfs":
        parts[-1]["subvolumes"] = [{"name": n, "mount": m} for n, m in BTRFS_SUBVOLUMES]
    if how == "free":
        parts[-1]["start"] = area["start"]
    return _result(disk, how, fs, boot, errors, warnings, parts, rest, table)


def _result(disk, how, fs, boot, errors, warnings, parts, root_size, table="") -> dict:
    return {"ok": not errors, "disk": disk.get("path"), "how": how, "fs": fs, "boot": boot, "table": table,
            "errors": errors, "warnings": warnings, "partitions": parts, "rootSize": root_size,
            "snapshots": fs == "btrfs"}
