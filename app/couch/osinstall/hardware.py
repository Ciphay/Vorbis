"""The GPU and the package lists that follow from the choices."""
from __future__ import annotations

import os
import re
import subprocess
from typing import Callable

VENDORS = {"10de": "nvidia", "1002": "amd", "1022": "amd", "8086": "intel"}
_LSPCI = re.compile(r"\[(?:03(?:00|02|80))\]:.*\[([0-9a-f]{4}):[0-9a-f]{4}\]", re.I)


def detect_gpus(run: Callable = subprocess.run) -> list[str]:
    """Vendors of the graphics cards found ("amd", "intel", "nvidia"), in the order lspci lists them, without repeats."""
    try:
        done = run(["lspci", "-nn"], capture_output=True, text=True, timeout=10)
    except (OSError, subprocess.SubprocessError):
        return []
    found: list[str] = []
    for line in (done.stdout or "").splitlines():
        m = _LSPCI.search(line)
        vendor = VENDORS.get(m.group(1).lower()) if m else None
        if vendor and vendor not in found:
            found.append(vendor)
    return found


def read_list(path: str) -> list[str]:
    try:
        with open(path, encoding="utf-8") as fh:
            return [ln.strip() for ln in fh if ln.strip() and not ln.lstrip().startswith("#")]
    except OSError:
        return []


def package_lists(folder: str, fs: str, gpus: list[str]) -> list[str]:
    """The packages to install: base, desktop and gaming always, the lists of the GPUs found and of the filesystem; no repeats, in order."""
    names = ["base", "kde", "gaming"] + ["gpu-" + g for g in gpus] + (["fs-btrfs"] if fs == "btrfs" else [])
    out: list[str] = []
    for name in names:
        for pkg in read_list(os.path.join(folder, name + ".list")):
            if pkg not in out:
                out.append(pkg)
    return out


def bluetooth_present(sysroot: str = "/") -> bool:
    """Is there a Bluetooth adapter (a hciN entry under /sys/class/bluetooth)? Without one a controller can only be used with a cable."""
    try:
        return any(name.startswith("hci") for name in os.listdir(os.path.join(sysroot, "sys/class/bluetooth")))
    except OSError:
        return False
