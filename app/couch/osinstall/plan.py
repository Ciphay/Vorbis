"""What an installation will do with a disk. Pure: it computes the layout and the warnings; writing it to the disk is the engine's job.

how:   "whole"   the whole disk is erased
       "free"    only the largest free area is used (the partitions that are there stay: dual boot)
       "shrink"  a Windows (NTFS) partition is made smaller by `shrink` bytes, and the room it frees is used (dual boot)
fs:    "btrfs" (with subvolumes for snapshots) or "ext4"
boot:  "uefi" or "bios" (disks.boot_mode)

UEFI: a FAT32 system partition at /boot/efi (a new one, or the one that is already there) and the root.
BIOS: the table is MBR ("dos") with a /boot partition and the root. archinstall can't make the "BIOS boot" partition that GRUB needs on GPT,
so a GPT disk can't be shared in BIOS mode, and a whole disk over 2 TiB can't be used.

Codes of errors and warnings are keys that the screen turns into sentences.
"""
from __future__ import annotations

from .disks import EFI_SYSTEM, GIB, MIB, MIN_DISK, largest_gap

ESP_SIZE = GIB
BOOT_SIZE = GIB
MBR_LIMIT = 2 * (1 << 40)
SHRINK_STEP = 10 * GIB
BTRFS_SUBVOLUMES = (("@", "/"), ("@home", "/home"), ("@log", "/var/log"), ("@pkg", "/var/cache/pacman/pkg"),
                    ("@.snapshots", "/.snapshots"))
FILESYSTEMS = ("btrfs", "ext4")
HOW = ("whole", "free", "shrink")


def _align(area: dict) -> dict:
    start = -(-area["start"] // MIB) * MIB
    return {"start": start, "size": max(0, area["size"] - (start - area["start"]))}


def shrink_candidates(disk: dict) -> list[dict]:
    """The NTFS partitions that could give room, biggest first."""
    return sorted((p for p in disk["partitions"] if p["fstype"] == "ntfs"), key=lambda p: -p["size"])


def make_plan(disk: dict, how: str, fs: str, boot: str, shrink: int = 0, shrink_part: str = "") -> dict:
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
        return _result(disk, how, fs, boot, errors, warnings, [], 0, 0, "")

    reuse_efi = None
    table = "gpt" if boot == "uefi" else "dos"
    shrink_info = None
    if how == "whole":
        area = {"start": MIB, "size": disk["size"] - 2 * MIB}
        warnings.append("erases_disk")
        if disk["windows"]:
            warnings.append("erases_windows")
        if boot == "bios" and disk["size"] > MBR_LIMIT:
            errors.append("mbr_limit")
    else:
        if disk["table"] and disk["table"] != table:
            errors.append("bios_gpt" if boot == "bios" else "uefi_mbr")
        table = disk["table"] or table
        if how == "free":
            gap = largest_gap(disk)
            if gap is None or gap["size"] < MIN_DISK:
                errors.append("no_free_space")
            area = _align(gap) if gap else None
        else:
            target = next((p for p in shrink_candidates(disk) if not shrink_part or p["path"] == shrink_part), None)
            if target is None:
                errors.append("no_windows")
                area = None
            elif shrink < MIN_DISK or shrink > target["size"] - SHRINK_STEP:
                errors.append("shrink_size")
                area = None
            else:
                shrink = (shrink // GIB) * GIB
                new_end = target["start"] + target["size"] - shrink
                area = _align({"start": new_end, "size": shrink})
                shrink_info = {"partition": target["path"], "newSize": target["size"] - shrink, "freed": area["size"]}
                warnings.append("shrinks_windows")
        if disk["windows"]:
            warnings += ["windows_fast_startup", "windows_bitlocker"]
        if boot == "uefi":
            reuse_efi = next((p for p in disk["partitions"] if p["parttype"] == EFI_SYSTEM), None)
        elif len(disk["partitions"]) > 2 and table == "dos":
            errors.append("no_partition_slot")
    if errors or area is None:
        return _result(disk, how, fs, boot, errors, warnings, [], 0, 0, table)

    parts: list[dict] = []
    rest = area["size"]
    if boot == "uefi":
        if reuse_efi is not None:
            parts.append({"role": "efi", "mount": "/boot/efi", "fs": "fat32", "path": reuse_efi["path"], "format": False,
                          "size": reuse_efi["size"], "start": reuse_efi["start"], "exists": True})
        else:
            parts.append({"role": "efi", "mount": "/boot/efi", "fs": "fat32", "format": True, "size": ESP_SIZE})
            rest -= ESP_SIZE
    else:
        parts.append({"role": "boot", "mount": "/boot", "fs": "ext4", "format": True, "size": BOOT_SIZE})
        rest -= BOOT_SIZE
    if rest < MIN_DISK - GIB:
        return _result(disk, how, fs, boot, ["no_free_space"], warnings, [], 0, 0, table)
    root = {"role": "root", "mount": "/", "fs": fs, "format": True, "size": rest}
    if fs == "btrfs":
        root["subvolumes"] = [{"name": n, "mount": m} for n, m in BTRFS_SUBVOLUMES]
    parts.append(root)
    out = _result(disk, how, fs, boot, errors, warnings, parts, rest, area["start"], table)
    out["shrink"] = shrink_info
    return out


def _result(disk, how, fs, boot, errors, warnings, parts, root_size, area_start, table) -> dict:
    return {"ok": not errors, "disk": disk.get("path"), "how": how, "fs": fs, "boot": boot, "table": table,
            "errors": errors, "warnings": warnings, "partitions": parts, "rootSize": root_size, "areaStart": area_start,
            "snapshots": fs == "btrfs", "shrink": None}
