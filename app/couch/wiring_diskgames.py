"""Installed games per drive (Settings › Storage › "Installed with this console"), hooked in via wiring.PARTS.

RPC storage.games {} -> {ok, disks: [{key, label, path, total, free, used, games: [{id, title, bytes, pending, source}]}]}
The games come from the library (Aurelia Steam games, shortcuts, own installations, emulator games with a
folder); the drive is the file system their folder lives on (df). Sizes: SizeOnDisk for Steam games, otherwise
du in the background (only folders on safe file systems, one at a time); the event storage.games.changed
tells the page that new sizes are available.
"""
from __future__ import annotations

import json
import os
import threading
from typing import Any

from . import log, paths

_log = log.get("wiring.diskgames")

MSG_MOUNT_DENIED = ("This session isn't allowed to mount disks. An administrator has to allow it once: see "
                    "packaging/polkit/README.md.")


class DiskGames:
    def __init__(self, wiring: Any):
        self.wiring = wiring
        self.app = wiring.app
        self.sizes: dict[str, int | None] = {}
        self.queue: list[str] = []
        self.running = False
        self.lock = threading.Lock()

    # ------------------------------------------------------------ Sizes
    def _measure(self, path: str) -> int | None:
        from .settings.storage import fstype_of, unsafe_fs
        if not os.path.isdir(path) or os.path.islink(path) or unsafe_fs(fstype_of(path)):
            return None
        from . import system
        r = system.run_read(["ionice", "-c3", "nice", "-n", "19", "du", "-sxb", "--", path], timeout=600.0)
        first = (r.stdout or "").split()[0] if (r.stdout or "").split() else ""
        return int(first) if first.isdigit() else None

    def _work(self) -> None:
        while True:
            with self.lock:
                if not self.queue:
                    self.running = False
                    return
                path = self.queue.pop(0)
            size = self._measure(path)
            with self.lock:
                self.sizes[path] = size
            self.app.rpc.emit("storage.games.changed", {})

    def _want(self, path: str) -> None:
        with self.lock:
            if path in self.sizes or path in self.queue:
                return
            self.queue.append(path)
            if self.running:
                return
            self.running = True
        threading.Thread(target=self._work, name="couch-disksize", daemon=True).start()

    # ------------------------------------------------------------ Reading
    def _games(self) -> list[dict]:
        from .library import describe
        out = []
        for entry in self.wiring.main.call(lambda: list(self.app.library.entries())):
            if entry.kind != "game" or not entry.installed:
                continue
            path = describe.location(entry)
            if not path or not os.path.isabs(path) or not os.path.isdir(path):
                continue
            size = int((entry.detail or {}).get("size_on_disk") or 0)
            appid = int((entry.detail or {}).get("appid") or 0)
            # Installing, moving and verifying apply only to Aurelia Steam games (not shortcuts)
            manage = entry.source == "steam" and bool((entry.detail or {}).get("aurelia")) and 0 < appid < 2 ** 31 \
                and not (entry.detail or {}).get("shortcut")
            lib = ""
            if manage:
                from .library import aurelia as _aur
                lib = _aur._library_of(path)
            out.append({"id": entry.id, "title": entry.title, "path": path, "source": entry.source, "bytes": size or None,
                        "manage": manage, "lib": lib})
        return out

    def _disk(self, path: str, cache: dict) -> dict | None:
        from .settings.storage import parse_df
        try:
            dev = os.stat(path).st_dev
        except OSError:
            return None
        if dev in cache:
            return cache[dev]
        from . import system
        r = system.run_read(["df", "-B1", "--output=target,fstype,size,used,avail", path], timeout=5.0)
        info = parse_df(r.stdout or "") if r.returncode == 0 else None
        cache[dev] = info
        return info

    def _label(self, target: str) -> str:
        real = os.path.realpath(target).rstrip("/") or "/"
        home = os.path.realpath(paths.home())
        if real == "/" or home == real or home.startswith(real + "/"):
            return "Console storage"          # the file system containing the home folder
        games = os.path.realpath(paths.games_disk())
        if games == real or games.startswith(real + "/"):
            return "Games location"
        return os.path.basename(real) or real

    USABLE_FS = ("ext4", "ext3", "ext2", "btrfs", "xfs", "f2fs", "exfat", "ntfs", "ntfs3", "jfs")

    def _block_devices(self) -> list[dict]:
        from . import system
        r = system.run_read(["lsblk", "-J", "-b", "-p", "-o", "NAME,LABEL,FSTYPE,SIZE,MOUNTPOINTS,TYPE"], timeout=8.0)
        try:
            tree = json.loads(r.stdout or "{}")
        except ValueError:
            return []
        out: list[dict] = []

        def walk(nodes: list) -> None:
            for n in nodes or []:
                out.append(n)
                walk(n.get("children"))
        walk(tree.get("blockdevices"))
        return out

    def unmounted(self) -> list[dict]:
        """Disks (partitions with a usable file system) that are not mounted: shown as "not mounted", Start mounts them."""
        found = []
        for n in self._block_devices():
            fs = str(n.get("fstype") or "").lower()
            mounts = [m for m in (n.get("mountpoints") or []) if m]
            if fs not in self.USABLE_FS or mounts or n.get("type") not in ("part", "disk"):
                continue
            dev = str(n.get("name") or "")
            found.append({"key": "dev:" + dev, "label": str(n.get("label") or os.path.basename(dev)), "path": "", "device": dev,
                          "mounted": False, "total": int(n.get("size") or 0), "used": 0, "free": 0, "libs": [], "games": []})
        return found

    def mount(self, device: str) -> dict:
        if not any(d["device"] == device for d in self.unmounted()):
            return {"ok": False, "message": "This disk is no longer available or is already mounted."}
        from . import system
        r = system.run_write(["udisksctl", "mount", "-b", device, "--no-user-interaction"], timeout=60.0, note="storage")
        if r.returncode != 0:
            why = (r.stderr or r.stdout or "").strip().splitlines()[-1:] or [""]
            _log.warning("mount %s failed: %s", device, why[0])
            if "NotAuthorized" in why[0]:                # polkit: a session without a seat may not mount (needs a rule)
                return {"ok": False, "message": MSG_MOUNT_DENIED}
            return {"ok": False, "message": "The disk could not be mounted. " + why[0][:160]}
        try:                                    # what Aurelia and the library answered while the disk was away is stale
            from .library import aurelia as _aur
            _aur._CACHE.clear()
        except Exception:  # noqa: BLE001
            _log.exception("Aurelia cache after mounting")
        self._refresh_library()
        self.app.rpc.emit("storage.games.changed", {})
        return {"ok": True, "message": "The disk is mounted."}

    def _refresh_library(self) -> None:
        """Re-read the library so the games on the newly mounted disk become available (waits, we are in a worker thread)."""
        try:
            from . import wiring_library
            wiring_library.rescan(self.app).result(timeout=90)
        except Exception:  # noqa: BLE001
            _log.exception("Library rescan after mounting")

    def disks(self) -> dict:
        cache: dict = {}
        by_dev: dict = {}
        for g in self._games():
            info = self._disk(g["path"], cache)
            if info is None:
                continue
            slot = by_dev.setdefault(info["target"], {"info": info, "games": []})
            if g["bytes"] is None:
                with self.lock:
                    known = g["path"] in self.sizes
                    g["bytes"] = self.sizes.get(g["path"])
                g["pending"] = not known
                if not known:
                    self._want(g["path"])
            else:
                g["pending"] = False
            slot["games"].append(g)
        libs = []
        try:
            from .library import aurelia as _aur
            for lib in _aur.libraries() or []:
                info = self._disk(str(lib["path"]), cache) if os.path.isdir(str(lib["path"])) else None
                if info is not None:
                    libs.append((info["target"], str(lib["path"])))
        except Exception:  # noqa: BLE001
            _log.exception("Aurelia libraries")
        out = []
        for target, slot in by_dev.items():
            info = slot["info"]
            games = sorted(slot["games"], key=lambda g: g["title"].casefold())
            out.append({"key": target, "mounted": True, "label": self._label(target), "path": target, "total": info["total"], "used": info["used"],
                        "free": info["free"], "libs": [p for t, p in libs if t == target],
                        "games": [{k: g[k] for k in ("id", "title", "bytes", "pending", "source", "manage", "lib")} for g in games]})
        have = {d["key"] for d in out}
        for target, path in libs:
            if target in have:
                continue
            info = self._disk(path, cache)
            if info is not None:
                have.add(target)
                out.append({"key": target, "mounted": True, "label": self._label(target), "path": target, "total": info["total"], "used": info["used"],
                            "free": info["free"], "libs": [p for t, p in libs if t == target], "games": []})
        out += self.unmounted()
        rank = {"Console storage": 0, "Games location": 1}
        out.sort(key=lambda d: (rank.get(d["label"], 2), d["label"].casefold()))
        return {"ok": True, "disks": out}


def extend(wiring: Any) -> None:
    part = DiskGames(wiring)
    wiring.diskgames_part = part
    wiring.app.rpc.register("storage.games", lambda params: wiring._bg(part.disks))
    wiring.app.rpc.register("storage.mount", lambda params: wiring._bg(part.mount, str((params or {}).get("device") or "")))
