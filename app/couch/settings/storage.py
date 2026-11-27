"""Section "Storage": disk usage, game sizes, deleting own installations.

Reading: `df -B1 --output=target,fstype,size,used,avail <path>` (through run_read), Steam sizes from
SizeOnDisk of the manifests, everything else via `du -sxb` in the background with a cache. du always runs
with -x and never descends into FUSE, NTFS or network filesystems (there an
rm -rf went through on 2026-10-12). Nothing is deleted here itself: "Installed with this console" calls the
deletion function of the archive installer (deps.extra["delete_local"]); if it is missing, the row is locked.
There is no "Select all" and no deleting of third-party games (E17).

deps.extra:
    games_disk      path of the games disk (default paths.games_disk(), E104)
    internal_disk   console storage (default the personal folder, realpath)
    steam_roots     Steam roots (default ~/.local/share/Steam); libraries from libraryfolders.vdf
    games           callable -> [{"id", "title", "source", "path"}] (folder per game, without Steam)
    local_entries   callable -> [{"id", "title", "path"}] (entries of the archive installer);
                    if it is missing, the entries from games with source == "local" count
    delete_local    callable(entry_id) (deletion function of the installer)
    late            callable(name) -> service of a part mounted later (E103); if "cleanup" (E110)
                    exists, the row "Make space" appears at the bottom (opens the cleanup screen)
"""
from __future__ import annotations

import glob
import json
import logging
import os
import re
import threading
import time

from .. import jsontext, paths
from . import rows as R
from .backends import TtlCache, fmt_bytes
from .rows import AREA_ORDER, Page, SettingsError

log = logging.getLogger("couch.settings.storage")

# Filesystems that du never descends into: FUSE (portals, NTFS via ntfs-3g), NTFS, network
_UNSAFE_FS = ("fuse", "ntfs", "cifs", "smb", "nfs", "9p", "sshfs", "davfs", "afs", "ceph")
DU_MAX_AGE = 7 * 86400


def parse_df(text: str) -> dict | None:
    """Last line of `df -B1 --output=target,fstype,size,used,avail`. The mount point may
    contain spaces, so split from the right. None for unusable output."""
    lines = [l for l in text.splitlines() if l.strip()]
    if len(lines) < 2:
        return None
    parts = lines[-1].rsplit(None, 4)
    if len(parts) != 5:
        return None
    try:
        total, used, free = int(parts[2]), int(parts[3]), int(parts[4])
    except ValueError:
        return None
    if total <= 0:
        return None
    return {"target": parts[0], "fstype": parts[1], "total": total, "used": used, "free": free}


def read_volume(run_read, path: str, own_mount: bool = True) -> dict:
    """{"path", "mounted", "total", "used", "free", "fstype"}. own_mount (games disk): mounted=False if under
    path no filesystem of its own is mounted (df then names the one above). Without own_mount (console storage) the
    filesystem that path lies on counts: the personal folder is rarely mounted itself (Bazzite: /var/home)."""
    out = {"path": path, "mounted": False, "total": 0, "used": 0, "free": 0, "fstype": ""}
    rc, text, _ = run_read(["df", "-B1", "--output=target,fstype,size,used,avail", path], timeout=5)
    info = parse_df(text) if rc == 0 else None
    if info is None:
        return out
    if own_mount and os.path.realpath(info["target"]) != os.path.realpath(path):
        return out
    out.update(mounted=True, total=info["total"], used=info["used"], free=info["free"], fstype=info["fstype"])
    return out


def fstype_of(path: str, mountinfo: str = "/proc/self/mountinfo") -> str:
    """Filesystem that path lies on (longest matching mount point; on a tie the later one, i.e. the one
    mounted on top, like files.fs_type). "" if unknown."""
    real = os.path.realpath(path)
    best, best_len = "", -1
    try:
        with open(mountinfo, encoding="utf-8", errors="replace") as f:
            for line in f:
                left, sep, right = line.partition(" - ")
                fields = left.split()
                if not sep or len(fields) < 5:
                    continue
                # mountinfo masks spaces as \040
                mp = fields[4].replace("\\040", " ").replace("\\011", "\t").replace("\\134", "\\")
                if (real == mp or real.startswith(mp.rstrip("/") + "/")) and len(mp) >= best_len:
                    best, best_len = right.split()[0] if right.split() else "", len(mp)
    except OSError:
        return ""
    return best


def unsafe_fs(fstype: str) -> bool:
    return not fstype or fstype.lower().startswith(_UNSAFE_FS)


def steam_libraries(roots: list[str]) -> list[str]:
    """Library folders from libraryfolders.vdf (only the "path" fields)."""
    libs: list[str] = []
    for root in roots:
        root = os.path.expanduser(root)
        libs.append(root)
        for rel in ("steamapps/libraryfolders.vdf", "config/libraryfolders.vdf"):
            try:
                with open(os.path.join(root, rel), encoding="utf-8", errors="replace") as f:
                    libs += re.findall(r'"path"\s+"([^"]+)"', f.read())
            except OSError:
                continue
    seen, out = set(), []
    for lib in libs:
        real = os.path.realpath(lib)
        if real not in seen and os.path.isdir(os.path.join(real, "steamapps")):
            seen.add(real)
            out.append(real)
    return out


def steam_sizes(libraries: list[str]) -> list[dict]:
    """[{"id": "steam:<appid>", "title", "bytes", "path", "source": "steam"}] from the manifests."""
    out, seen = [], set()
    for lib in libraries:
        for mf in sorted(glob.glob(os.path.join(lib, "steamapps", "appmanifest_*.acf"))):
            try:
                with open(mf, encoding="utf-8", errors="replace") as f:
                    txt = f.read(65536)
            except OSError:
                continue

            def field(key: str, _txt=txt):
                m = re.search(r'"%s"\s+"([^"]*)"' % key, _txt)
                return m.group(1) if m else None
            appid, name = field("appid"), field("name")
            if not appid or not appid.isdigit() or appid in seen or not name:
                continue
            try:
                size = int(field("SizeOnDisk") or 0)
            except ValueError:
                size = 0
            if size <= 0:
                continue          # tools without content (runtimes report 0)
            seen.add(appid)
            out.append({"id": f"steam:{appid}", "title": name, "bytes": size, "path": lib, "source": "steam"})
    return out


class FolderSizes:
    """Folder sizes via du, in the background and one after another (a game may be running),
    remembered in <cache>/folder-sizes.json."""

    def __init__(self, run_read, scheduler, cache_file: str, on_done=None, clock=time.time,
                 max_age: float = DU_MAX_AGE, mountinfo: str = "/proc/self/mountinfo"):
        self.run_read = run_read
        self.scheduler = scheduler
        self.cache_file = cache_file
        self.on_done = on_done
        self.clock = clock
        self.max_age = max_age
        self.mountinfo = mountinfo
        self._lock = threading.Lock()
        self._queue: list[str] = []
        self._running = False
        self._data: dict[str, dict] = self._load()

    def _load(self) -> dict:
        try:
            with open(self.cache_file, encoding="utf-8") as f:
                data = json.load(f)
            return {k: v for k, v in data.items() if isinstance(v, dict)} if isinstance(data, dict) else {}
        except (OSError, ValueError):
            return {}

    def _save(self) -> None:
        try:
            os.makedirs(os.path.dirname(self.cache_file), exist_ok=True)
            tmp = self.cache_file + ".tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                f.write(jsontext.dumps(self._data))
            os.replace(tmp, self.cache_file)
        except OSError as e:
            log.warning("size cache not writable: %s", e)

    def get(self, path: str) -> dict:
        """{"bytes": int|None, "pending": bool, "skipped": str}. If the value is missing or old,
        it is measured in the background; pending indicates that."""
        key = os.path.realpath(path)
        with self._lock:
            hit = self._data.get(key)
            fresh = hit is not None and self.clock() - hit.get("at", 0) < self.max_age
            if not fresh and key not in self._queue:
                self._queue.append(key)
                start = not self._running
                self._running = True
            else:
                start = False
            pending = not fresh
        if start:
            self.scheduler.background(self._work)
        if hit is None:
            return {"bytes": None, "pending": True, "skipped": ""}
        return {"bytes": hit.get("bytes"), "pending": pending and hit.get("bytes") is None,
                "skipped": hit.get("skipped", "")}

    def invalidate(self, path: str | None = None) -> None:
        with self._lock:
            if path is None:
                self._data.clear()
            else:
                self._data.pop(os.path.realpath(path), None)
        self._save()

    def _work(self) -> None:
        changed = False
        while True:
            with self._lock:
                if not self._queue:
                    self._running = False
                    break
                key = self._queue[0]
            result = self.measure(key)
            with self._lock:
                self._data[key] = {**result, "at": self.clock()}
                self._queue.pop(0)
            changed = True
        if changed:
            self._save()
            if self.on_done:
                self.on_done()

    def measure(self, real: str) -> dict:
        """One folder, blocking (seconds to minutes). Never through foreign mounts."""
        if not os.path.isdir(real) or os.path.islink(real):
            return {"bytes": None, "skipped": "fehlt"}
        fs = fstype_of(real, self.mountinfo)
        if unsafe_fs(fs):
            return {"bytes": None, "skipped": fs or "unknown file system"}
        rc, out, _ = self.run_read(["ionice", "-c3", "nice", "-n", "19", "du", "-sxb", "--", real], timeout=600)
        first = out.split()[0] if out.split() else ""
        if rc != 0 and not first.isdigit():
            return {"bytes": None, "skipped": "not readable"}
        return {"bytes": int(first) if first.isdigit() else None, "skipped": ""}


class StorageArea:
    id = "storage"
    label = "Storage"
    icon = "storage"
    order = AREA_ORDER["storage"]

    def __init__(self, deps):
        self.deps = deps
        x = deps.extra
        # E104/E110: no fixed locations of this machine (formerly /run/media/<user>/Spiele and /var/home)
        self.games_disk = x.get("games_disk") or paths.games_disk()
        self.internal = x.get("internal_disk") or os.path.realpath(paths.home())
        self._cache = TtlCache(5.0)
        self._steam = TtlCache(60.0)
        self.sizes = FolderSizes(deps.run_read, deps.scheduler,
                                 os.path.join(deps.paths.cache_dir, "folder-sizes.json"),
                                 on_done=lambda: deps.changed("storage.apps"),
                                 mountinfo=x.get("mountinfo", "/proc/self/mountinfo"))

    # --- Reading ---------------------------------------------------------------------------

    def volumes(self) -> list[dict]:
        def load():
            vols = []
            for key, label, path in (("internal", "Console storage", self.internal),
                                     ("games-disk", "Games location", self.games_disk)):
                # E104 took the personal folder instead of /var/home, which is never mounted itself: a comparison with
                # the mount point has since shown the console storage as "Not connected"
                v = read_volume(self.deps.run_read, path, own_mount=key == "games-disk")
                v.update(key=key, label=label)
                vols.append(v)
            return vols
        return self._cache.get("volumes", load)

    def _where(self, path: str) -> str:
        real = os.path.realpath(path)
        disk = os.path.realpath(self.games_disk)
        return "Games location" if real == disk or real.startswith(disk + os.sep) else "Console storage"

    def _call_list(self, name: str) -> list[dict] | None:
        fn = self.deps.extra.get(name)
        if not callable(fn):
            return None
        try:
            return [e for e in (fn() or []) if isinstance(e, dict) and e.get("id")]
        except Exception:  # noqa: BLE001
            log.exception("%s() raises", name)
            return []

    def _local_entries(self) -> list[dict]:
        local = self._call_list("local_entries")
        if local is None:
            local = [g for g in (self._call_list("games") or []) if g.get("source") == "local"]
        return local

    def pages(self) -> list[str]:
        return ["storage", "storage.apps", "storage.local"]

    def page(self, page_id: str) -> Page:
        if page_id == "storage":
            return Page(page_id, "Storage", self._main_rows())
        if page_id == "storage.apps":
            return Page(page_id, "Games and apps", self._apps_rows())
        if page_id == "storage.local":
            return Page(page_id, "Installed with this console", self._local_rows())
        raise KeyError(page_id)

    def _main_rows(self) -> list:
        rows = []
        for v in self.volumes():
            rid = f"storage.{v['key']}"
            if not v["mounted"]:
                rows.append(R.info(rid, v["label"], "Not connected", enabled=False))
                continue
            percent = round(100 * v["used"] / v["total"]) if v["total"] else 0
            rows.append(R.info(rid, v["label"], f"{fmt_bytes(v['free'])} free of {fmt_bytes(v['total'])}",
                               note=f"{percent} % used"))
        rows.append(R.link("storage.apps-page", "Games and apps", "storage.apps"))
        n = sum(1 for g in (self._call_list("games") or []) if g.get("path") and os.path.isdir(str(g["path"])))
        rows.append(R.action("storage.games", "Installed with this console",
                             value=f"{n} games" if n != 1 else "1 game",
                             hint="Shows the installed games per disk. Switch disks with LB and RB."))
        if self._cleanup() is not None:
            # E110: cleanup screen; only the existing ways delete there (trash bins)
            rows.append(R.action("storage.cleanup", "Free up space",
                                 hint="Shows trash folders, already installed archives, large downloads and other "
                                      "space hogs. Nothing is deleted without asking you."))
        return rows

    def _cleanup(self):
        """Service "Make space" (wiring_cleanup, E110), bound late; None without it (row dropped, E20)."""
        return R.late_part(self.deps.extra, "cleanup", log)

    def _apps_rows(self) -> list:
        x = self.deps.extra
        libs = self._steam.get("libs", lambda: steam_libraries(x.get("steam_roots") or ["~/.local/share/Steam"]))
        items = [dict(i, pending=False, skipped="") for i in self._steam.get("sizes", lambda: steam_sizes(libs))]
        for g in self._call_list("games") or []:
            path = g.get("path")
            if g.get("source") == "steam" or not path:
                continue
            s = self.sizes.get(str(path))
            items.append({"id": g["id"], "title": str(g.get("title") or g["id"]), "bytes": s["bytes"],
                          "path": str(path), "source": str(g.get("source") or ""),
                          "pending": s["pending"], "skipped": s["skipped"]})
        if not items:
            return [R.info("storage.apps.empty", "No games found.", enabled=False)]
        items.sort(key=lambda i: (-(i["bytes"] or 0), i["title"].casefold()))
        total = sum(i["bytes"] or 0 for i in items)
        rows = [R.info("storage.apps.total", "Total", fmt_bytes(total), note=f"{len(items)} entries")]
        names = {"steam": "Steam", "proton": "Proton", "native": "Linux", "switch": "Switch", "wiiu": "Wii U",
                 "local": "Installed", "app": "App"}
        for i in items:
            if i["bytes"] is not None:
                value = fmt_bytes(i["bytes"])
            elif i["pending"]:
                value = "Calculating …"
            else:
                value = "Unknown"
            src = names.get(i["source"], "")
            rows.append(R.info(f"storage.app:{i['id']}", i["title"], value,
                               note=" · ".join(p for p in (src, self._where(i["path"])) if p)))
        return rows

    def _local_rows(self) -> list:
        entries = self._local_entries()
        if not entries:
            return [R.info("storage.local.empty", "Nothing installed yet.", enabled=False,
                           hint="Games you installed from an archive appear here.")]
        can_delete = callable(self.deps.extra.get("delete_local"))
        rows = []
        for e in sorted(entries, key=lambda e: str(e.get("title") or "").casefold()):
            title = str(e.get("title") or e["id"])
            size = ""
            if e.get("path"):
                s = self.sizes.get(str(e["path"]))
                size = fmt_bytes(s["bytes"]) if s["bytes"] is not None else ("Calculating …" if s["pending"] else "")
            rows.append(R.confirm_action(
                f"storage.local.delete:{e['id']}", f"Delete {title}",
                title=f"Delete “{title}”?",
                text="The game and its files will be deleted from the console. The archive it was installed from "
                     "is kept.",
                ok="Delete", enabled=can_delete,
                note=size if can_delete else "Not available"))
        return rows

    # --- Writing -----------------------------------------------------------------------

    def set(self, row_id: str, value):
        raise SettingsError("This setting doesn't exist.")

    def action(self, row_id: str, value=None):
        if row_id == "storage.games":
            return {"ui": "storage-games"}
        if row_id == "storage.cleanup":
            if self._cleanup() is None:
                raise SettingsError("“Free up space” isn't available right now.")
            return {"ui": "cleanup"}
        head, _, entry_id = row_id.partition(":")
        if head != "storage.local.delete" or not entry_id:
            raise SettingsError("This action doesn't exist.")
        delete = self.deps.extra.get("delete_local")
        if not callable(delete):
            raise SettingsError("Deleting isn't available right now.")
        # Only entries the installer created itself: the ID must be in its list.
        entry = next((e for e in self._local_entries() if e["id"] == entry_id), None)
        if entry is None:
            raise SettingsError("This entry no longer exists.")
        delete(entry_id)
        if entry.get("path"):
            self.sizes.invalidate(str(entry["path"]))
        self._cache.drop()
        return {"message": f"“{entry.get('title') or entry_id}” was deleted.", "refresh": True}


def make_area(deps) -> StorageArea:
    return StorageArea(deps)
