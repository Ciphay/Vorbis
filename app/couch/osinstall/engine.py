"""The configuration for archinstall (4.x) that follows from the choices and the plan: `user_configuration.json` and `user_credentials.json`.
Pure: it builds the two dictionaries; the privileged helper (app/bin/vorbis-install-run) writes them to /run/vorbis-installer and runs archinstall.

The layout is the plan made explicit: every partition with its start and size in bytes, the existing EFI partition of a dual boot as an
"existing" entry, the btrfs subvolumes with Snapper for the snapshots. GRUB, with os-prober for the other systems; NetworkManager; PipeWire;
Bluetooth; zram. Our own packages come from the repository the ISO carries (/opt/vorbis-repo), which the installed system keeps.
"""
from __future__ import annotations

import uuid

MIB = 1 << 20
REPO_PATH = "/opt/vorbis-repo"
REPO_NAME = "vorbis-local"
# Where the packages come from. The live system has no mirror list of its own that works (reflector is not run), so the configuration names
# the servers: the Arch geo mirror first (it sends the machine to a close one), then two large mirrors in case it does not answer.
MIRRORS = ("https://geo.mirror.pkgbuild.com/$repo/os/$arch",
           "https://mirrors.kernel.org/archlinux/$repo/os/$arch",
           "https://mirror.rackspace.com/archlinux/$repo/os/$arch")


def _size(nbytes: int, sector: int) -> dict:
    return {"sector_size": {"unit": "B", "value": sector}, "unit": "B", "value": int(nbytes)}


def _partition(part: dict, start: int, sector: int) -> dict:
    flags = {"efi": ["boot", "esp"], "boot": ["boot"]}.get(part["role"], [])
    out = {
        "obj_id": str(uuid.uuid4()),
        "status": "existing" if part.get("exists") else "create",
        "type": "primary",
        "start": _size(start, sector),
        "size": _size(part["size"], sector),
        "fs_type": part["fs"] or None,
        "mountpoint": part["mount"] or None,
        "mount_options": [],
        "flags": flags,
        "btrfs": [],
        "dev_path": part.get("path"),
    }
    if part.get("subvolumes"):
        out["btrfs"] = [{"name": s["name"], "mountpoint": s["mount"]} for s in part["subvolumes"]]
        out["mountpoint"] = None                    # the subvolumes carry the mount points
    return out


def disk_config(plan: dict, disk: dict) -> dict:
    sector = disk.get("sector") or 512
    cursor = plan["areaStart"]
    partitions = []
    for part in plan["partitions"]:
        if part.get("exists"):
            partitions.append(_partition(part, part["start"], sector))      # untouched, only mounted
            continue
        partitions.append(_partition(part, cursor, sector))
        cursor += part["size"]
    config = {
        "config_type": "default_layout" if plan["how"] == "whole" else "manual_partitioning",
        "device_modifications": [{"device": plan["disk"], "wipe": plan["how"] == "whole", "partitions": partitions}],
    }
    # archinstall 4.5 drops "btrfs_options" when the configuration comes from a JSON file (it compares the subvolume name, a str, with a Path),
    # so the snapshots are set up by custom_commands instead (Snapper, snap-pac, grub-btrfs).
    return config


def _locale(locale: str) -> tuple[str, str]:
    lang, _, enc = locale.partition(".")
    return lang, enc or "UTF-8"


def snapshot_commands() -> list[str]:
    """btrfs only: Snapper for / (the configuration comes from the package vorbis-system), a snapshot before and after every pacman
    transaction (snap-pac), and the snapshots in the GRUB menu (grub-btrfs)."""
    return [
        "install -Dm644 /usr/share/vorbis/snapper-root.conf /etc/snapper/configs/root",
        "sed -i 's/^SNAPPER_CONFIGS=.*/SNAPPER_CONFIGS=\"root\"/' /etc/conf.d/snapper",
        "systemctl enable snapper-timeline.timer snapper-cleanup.timer grub-btrfsd.service",
    ]


def custom_commands(username: str, btrfs: bool = False, uefi: bool = False) -> list[str]:
    """Run inside the installed system at the end: the game mode session for this user, snapshots on btrfs, GRUB that looks for the other
    systems, the first-start service."""
    return (snapshot_commands() if btrfs else []) + [
        "/usr/lib/vorbis/session/vorbis-set-session --user %s vorbis" % username,
        "sed -i 's/^#\\?GRUB_DISABLE_OS_PROBER=.*/GRUB_DISABLE_OS_PROBER=false/' /etc/default/grub",
        "grep -q '^GRUB_DISABLE_OS_PROBER=false' /etc/default/grub || echo 'GRUB_DISABLE_OS_PROBER=false' >> /etc/default/grub",
        "sed -i 's/^GRUB_TIMEOUT=.*/GRUB_TIMEOUT=3/; s/^GRUB_DEFAULT=.*/GRUB_DEFAULT=saved/' /etc/default/grub",
        # the boot screen of Vorbis OS (plymouth, vorbis-plymouth): quiet boot, and the hook in the initramfs right after udev
        "sed -i 's/^GRUB_CMDLINE_LINUX_DEFAULT=.*/GRUB_CMDLINE_LINUX_DEFAULT=\"quiet splash loglevel=3 rd.udev.log_level=3 systemd.show_status=false vt.global_cursor_default=0\"/' /etc/default/grub",
        "grep -q 'plymouth' /etc/mkinitcpio.conf || sed -i '/^HOOKS=/ s/\\budev\\b/udev plymouth/' /etc/mkinitcpio.conf",
        "mkinitcpio -P",
        "grep -q '^GRUB_SAVEDEFAULT=' /etc/default/grub || echo 'GRUB_SAVEDEFAULT=true' >> /etc/default/grub",
        # the name in GRUB's menu entries (the os-release of the system is made by vorbis-system's hook and install script)
        "sed -i 's/^#\\?GRUB_DISTRIBUTOR=.*/GRUB_DISTRIBUTOR=\"Vorbis OS\"/' /etc/default/grub",
        "grep -q '^GRUB_DISTRIBUTOR=' /etc/default/grub || echo 'GRUB_DISTRIBUTOR=\"Vorbis OS\"' >> /etc/default/grub",
        "/usr/lib/vorbis/vorbis-grub-name",        # 10_linux would name the entries "Vorbis OS Linux"
    ] + ([
        # archinstall puts GRUB's folder in the boot partition's mount point, and with UEFI that is the EFI partition (/boot/efi): the files are
        # in /boot/efi/grub, while grub-mkconfig, grub-btrfs and os-prober all use /boot/grub. A link makes them one (the kernels stay on the
        # btrfs root, with the snapshots; with BIOS /boot is a partition of its own and the folder is really there).
        "[ -e /boot/grub ] || ln -s efi/grub /boot/grub",
        # Many PCs lose or ignore the boot entries stored in the firmware (and a reinstall leaves stale ones): the fallback path is the one every
        # firmware tries last. Never over another system's file there (a dual boot shares this partition).
        "[ -e /boot/efi/EFI/BOOT/BOOTX64.EFI ] || install -Dm644 /boot/efi/EFI/GRUB/grubx64.efi /boot/efi/EFI/BOOT/BOOTX64.EFI",
    ] if uefi else []) + [
        # the performance tuning (vorbis-tuning): the boot service, and apply (in the chroot it only enables the units of the parts)
        "systemctl enable vorbis-tuning.service",
        "vorbis-tune apply",
        "grub-mkconfig -o /boot/grub/grub.cfg",
        "systemctl enable vorbis-firstboot.service",
    ]


def build(choices: dict, plan: dict, disk: dict, packages: list[str]) -> tuple[dict, dict]:
    """-> (user_configuration, user_credentials)."""
    lang, enc = _locale(choices["locale"])
    config = {
        "archinstall-language": "English",
        "hostname": choices["hostname"],
        "kernels": ["linux"],
        "ntp": True,
        "timezone": choices.get("timezone") or "UTC",
        "locale_config": {"kb_layout": choices["keyboard"], "sys_enc": enc, "sys_lang": lang},
        "disk_config": disk_config(plan, disk),
        "bootloader_config": {"bootloader": "Grub", "uki": False, "removable": False},
        "network_config": {"type": "nm"},
        "app_config": {"audio_config": {"audio": "pipewire"}, "bluetooth_config": {"enabled": True}},
        "swap": {"enabled": True, "algorithm": "zstd"},
        "pacman_config": {"parallel_downloads": 5},
        "mirror_config": {
            "custom_servers": [{"url": url} for url in MIRRORS],
            "optional_repositories": ["multilib"],
            "custom_repositories": [{"name": REPO_NAME, "url": "file://" + REPO_PATH, "sign_check": "Optional", "sign_option": "TrustAll"}],
        },
        "packages": list(packages),
        "services": ["sddm.service", "bluetooth.service"],
        "custom_commands": custom_commands(choices["username"], plan["fs"] == "btrfs", plan.get("boot") == "uefi"),
    }
    creds = {"users": [{"username": choices["username"], "!password": choices["password"], "sudo": True}]}
    return config, creds
