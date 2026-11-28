"""What the live session carries over to the installed system, so that the first start already has internet and the controller:
the saved connections of NetworkManager (Wi-Fi passwords included) and the Bluetooth pairings. Copies regular files only, never follows a
link, keeps the permissions private (the connection files hold passwords)."""
from __future__ import annotations

import os
import shutil

NETWORK_DIR = "etc/NetworkManager/system-connections"
BLUETOOTH_DIR = "var/lib/bluetooth"


def _regular_files(folder: str) -> list[str]:
    out = []
    for base, dirs, files in os.walk(folder, followlinks=False):
        dirs[:] = [d for d in dirs if not os.path.islink(os.path.join(base, d))]
        for name in files:
            path = os.path.join(base, name)
            if os.path.isfile(path) and not os.path.islink(path):
                out.append(path)
    return sorted(out)


def _copy(src_root: str, dst_root: str, sub: str, only=None) -> int:
    src = os.path.join(src_root, sub)
    if not os.path.isdir(src) or os.path.islink(src):
        return 0
    count = 0
    for path in _regular_files(src):
        rel = os.path.relpath(path, src)
        if only and not only(rel):
            continue
        dest = os.path.join(dst_root, sub, rel)
        os.makedirs(os.path.dirname(dest), mode=0o700, exist_ok=True)
        shutil.copyfile(path, dest, follow_symlinks=False)
        os.chmod(dest, 0o600)
        count += 1
    return count


def carry_over(src_root: str, dst_root: str) -> dict:
    """Copies the connections and the pairings from src_root to the installed system at dst_root. -> {"network": n, "bluetooth": n}."""
    return {
        "network": _copy(src_root, dst_root, NETWORK_DIR, only=lambda rel: rel.endswith(".nmconnection") and os.sep not in rel),
        "bluetooth": _copy(src_root, dst_root, BLUETOOTH_DIR),
    }
