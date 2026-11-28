"""A simulated machine for the interface (COUCH_OSINSTALL_FAKE=1): disks, hardware and a run that only waits. Nothing is written."""
from __future__ import annotations

import json

GIB = 1 << 30

# lsblk --json --bytes of three disks: a laptop SSD with Windows and free space, an empty SATA disk, the USB stick of the installer
FAKE_LSBLK = {"blockdevices": [
    {"name": "nvme0n1", "path": "/dev/nvme0n1", "size": 1000 * GIB, "type": "disk", "pttype": "gpt", "model": "Samsung SSD 980 1TB",
     "tran": "nvme", "rm": False, "ro": False, "mountpoints": [None], "log-sec": 512, "children": [
         {"name": "nvme0n1p1", "path": "/dev/nvme0n1p1", "size": 260 * (1 << 20), "type": "part", "fstype": "vfat", "label": "SYSTEM",
          "parttype": "c12a7328-f81f-11d2-ba4b-00a0c93ec93b", "start": 2048, "mountpoints": [None]},
         {"name": "nvme0n1p2", "path": "/dev/nvme0n1p2", "size": 16 * (1 << 20), "type": "part", "fstype": None, "label": None,
          "parttype": "e3c9e316-0b5c-4db8-817d-f92df00215ae", "start": 534528, "mountpoints": [None]},
         {"name": "nvme0n1p3", "path": "/dev/nvme0n1p3", "size": 600 * GIB, "type": "part", "fstype": "ntfs", "label": "Windows",
          "parttype": "ebd0a0a2-b9e5-4433-87c0-68b6b72699c7", "start": 567296, "mountpoints": [None]}]},
    {"name": "sda", "path": "/dev/sda", "size": 500 * GIB, "type": "disk", "pttype": None, "model": "CT500MX500SSD1",
     "tran": "sata", "rm": False, "ro": False, "mountpoints": [None], "log-sec": 512, "children": []},
    {"name": "sdb", "path": "/dev/sdb", "size": 32 * GIB, "type": "disk", "pttype": "dos", "model": "USB DISK 3.0",
     "tran": "usb", "rm": True, "ro": False, "mountpoints": [None], "log-sec": 512, "children": [
         {"name": "sdb1", "path": "/dev/sdb1", "size": 3 * GIB, "type": "part", "fstype": "iso9660", "label": "VORBISOS", "parttype": "",
          "start": 2048, "mountpoints": ["/run/archiso/bootmnt"]}]},
]}


def fake_lsblk() -> str:
    return json.dumps(FAKE_LSBLK)


FAKE_GPUS = ["amd"]
