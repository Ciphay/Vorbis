"""Install Steam games without showing Steam (blueprint E68).

On start Steam reads the entries steamapps/appmanifest_<id>.acf of its libraries. An
entry with StateFlags 1026 (update required) for a game you own makes Steam load the game
by itself on the next start, without a window and without asking (checked on 2026-10-19 with
"Proton BattlEye Runtime": Steam started invisibly, done after 100 s).
Therefore: write entries only while NO Steam is running (SAFETY.md: Steam files only while
Steam is closed), then start Steam invisibly (couch-steam-game --download). Steam itself writes
the progress into the entry (BytesDownloaded/BytesToDownload, then Staged).
Cancelling moves the entry, partial download and created game folder into the trash.
"""
from __future__ import annotations

import os
import re
import shutil

from .. import files
from ..library import steam as steam_lib

FULLY_INSTALLED = 4
UPDATE_REQUIRED = 2
UPDATE_STARTED = 1024
NEW_STATE = UPDATE_REQUIRED | UPDATE_STARTED            # 1026: Steam loads on the next start
SKIP_FS = ("ntfs", "ntfs3", "fuseblk", "vfat", "exfat", "msdos")   # Steam games there cause trouble


def libraries(ctx) -> list[dict]:
    """Libraries that may be installed into: [{path, free, fs}] (mounted, writable,
    no NTFS/FAT)."""
    out = []
    try:
        from ..library import aurelia as _aurelia
        mine = _aurelia.libraries()
    except Exception:
        mine = None
    if mine:
        # The install folders that Aurelia knows (includes those that the installed Steam does not list)
        for lib in mine:
            path = lib["path"]
            fs = files.fs_type(path)
            if not os.path.isdir(path) or not os.access(path, os.W_OK) or fs in SKIP_FS:
                continue
            try:
                free = int(lib.get("free_bytes")) if lib.get("free_bytes") is not None else shutil.disk_usage(path).free
            except (OSError, ValueError):
                continue
            out.append({"path": path, "free": free, "fs": fs})
        if out:
            return out
    for lib in steam_lib.library_folders(ctx):
        path = lib["path"]
        steamapps = os.path.join(path, "steamapps")
        if not lib["mounted"] or not os.access(steamapps, os.W_OK):
            continue
        fs = files.fs_type(path)            # resolves the path itself (mountinfo, like the file explorer)
        if fs in SKIP_FS:
            continue
        try:
            free = shutil.disk_usage(path).free
        except OSError:
            continue
        out.append({"path": path, "free": free, "fs": fs})
    return out


def pick_library(libs: list[dict], wanted: str = "", games_disk: str = "") -> dict | None:
    """Chosen library, otherwise the one on the games disk, otherwise the one with the most space."""
    for lib in libs:
        if wanted and os.path.realpath(lib["path"]) == os.path.realpath(wanted):
            return lib
    if games_disk:
        for lib in libs:
            if lib["path"].startswith(games_disk.rstrip("/") + "/") or lib["path"] == games_disk:
                return lib
    return max(libs, key=lambda lib: lib["free"]) if libs else None


def manifests(ctx) -> dict:
    """{appid: {"lib", "path", "flags", "done", "total", "dl_done", "dl_total", "result", "installdir", "name"}}.
    done/total count loading and unpacking (staging) together, for percent and stall; dl_done/dl_total
    only the loading, for amount and speed under Downloads (E99: otherwise "20 GB of 90 GB" for 50 GB)."""
    out = {}
    for appid, (lib, state) in steam_lib._manifests(ctx, steam_lib.library_folders(ctx)).items():
        def num(key):
            return steam_lib.to_int(steam_lib.ci(state, key))
        total = num("BytesToDownload") + num("BytesToStage")
        done = num("BytesDownloaded") + num("BytesStaged")
        out[appid] = {"lib": lib["path"], "path": os.path.join(lib["path"], "steamapps", "appmanifest_%d.acf" % appid),
                      "flags": num("StateFlags"), "done": done, "total": total, "result": num("UpdateResult"),
                      "dl_done": num("BytesDownloaded"), "dl_total": num("BytesToDownload"),
                      "installdir": str(steam_lib.ci(state, "installdir", default="") or ""),
                      "name": str(steam_lib.ci(state, "name", default="") or "")}
    return out


def installed(info: dict | None) -> bool:
    """Fully loaded, nothing open anymore (end of a download)."""
    return bool(info) and info["flags"] & FULLY_INSTALLED and not info["flags"] & (UPDATE_REQUIRED | UPDATE_STARTED)


def present(info: dict | None) -> bool:
    """Installed and playable, also with an open update (StateFlags 6), as the library sees it
    (library/steam.py: flags & 4). The store then shows “Play”, never “Install” (E99)."""
    return bool(info) and bool(info["flags"] & FULLY_INSTALLED)


def update_pending(info: dict | None) -> bool:
    return present(info) and bool(info["flags"] & UPDATE_REQUIRED)


def install_dir_name(ctx, appid: int, name: str) -> str:
    """Folder name under steamapps/common: from the name without characters that disturb in folder names (Aurelia decides the real one;
    the Steam client's appinfo.vdf is not read)."""
    clean = re.sub(r"[^\w .,'()&+-]", "", name or "", flags=re.U).strip(" .")
    return clean or "app_%d" % appid


def installed_bytes(lib_path: str, appid: int) -> int:
    """Space the game already occupies in this library (what an interrupted download left): the appmanifest names the folder under
    steamapps/common, and the disk usage counts allocated blocks, not the length of files that were sized up front. 0 if there is none."""
    steamapps = os.path.join(lib_path, "steamapps")
    try:
        tree = steam_lib._load_text_vdf(os.path.join(steamapps, "appmanifest_%d.acf" % appid))
        installdir = str(steam_lib.ci(tree, "AppState", "installdir", default="") or "")
    except Exception:  # noqa: BLE001
        return 0
    if not installdir or "/" in installdir or installdir in (".", ".."):
        return 0
    total, stack = 0, [os.path.join(steamapps, "common", installdir)]
    while stack:
        try:
            with os.scandir(stack.pop()) as it:
                for e in it:
                    try:
                        if e.is_dir(follow_symlinks=False):
                            stack.append(e.path)
                        elif e.is_file(follow_symlinks=False):
                            total += e.stat(follow_symlinks=False).st_blocks * 512
                    except OSError:
                        continue
        except OSError:
            continue
    return total


def manifest_text(appid: int, name: str, installdir: str, owner: int | None) -> str:
    def q(value) -> str:
        return '"%s"' % str(value).replace("\\", "").replace('"', "")
    rows = [("appid", appid), ("Universe", 1), ("name", name), ("StateFlags", NEW_STATE), ("installdir", installdir),
            ("LastUpdated", 0), ("SizeOnDisk", 0), ("buildid", 0)]
    if owner:
        rows.append(("LastOwner", owner))
    rows += [("BytesToDownload", 0), ("BytesDownloaded", 0), ("AutoUpdateBehavior", 0),
             ("AllowOtherDownloadsWhileRunning", 0), ("ScheduledAutoUpdate", 0)]
    return '"AppState"\n{\n' + "".join("\t%s\t\t%s\n" % (q(k), q(v)) for k, v in rows) + "}\n"


def write_manifest(lib_path: str, appid: int, name: str, installdir: str, owner: int | None = None) -> str:
    """Create a new entry (never overwrite). Call ONLY if no Steam is running."""
    path = os.path.join(lib_path, "steamapps", "appmanifest_%d.acf" % appid)
    if os.path.lexists(path):
        raise FileExistsError(path)
    tmp = path + ".couch-neu"
    try:
        with open(tmp, "w", encoding="utf-8") as fh:
            fh.write(manifest_text(appid, name, installdir, owner))
        os.link(tmp, path)      # fails if it exists in the meantime; never overwritten
    finally:
        try:
            os.unlink(tmp)      # only the own intermediate file, even if link fails
        except FileNotFoundError:
            pass
    return path


def leftovers(info: dict, appid: int, uninstall: bool = False) -> list[str]:
    """What a cancelled download leaves behind: entry, steamapps/downloading/<id> and the
    game folder, as long as the game was never fully installed. If it is installed (bit 4, e.g. with
    an open update), entry and game folder stay in place, only the partial download goes (E99: otherwise
    Steam and the library forgot an installed game). uninstall: also entry and game folder
    of a finished game and its shader cache. compatdata (Proton prefix with the
    savegames) always stays in place."""
    steamapps = os.path.join(info["lib"], "steamapps")
    keep_game = not uninstall and bool(info["flags"] & FULLY_INSTALLED)
    out = [] if keep_game else [info["path"]]
    extra = ["downloading", "temp"] + (["shadercache"] if uninstall else [])
    for path in (os.path.join(steamapps, name, str(appid)) for name in extra):
        if os.path.lexists(path):
            out.append(path)
    if info["installdir"] and "/" not in info["installdir"] and info["installdir"] not in (".", ".."):
        game = os.path.join(steamapps, "common", info["installdir"])
        if os.path.lexists(game) and not keep_game:
            out.append(game)
    return out


def owned_games(ctx, owned: set) -> list[tuple[int, str]]:
    """[(appid, name)] of the games (no DLC or tools) among the own apps, by name, from Aurelia's list (`aurelia list`)."""
    if not owned:
        return []
    from . import aurelia_downloads as ad
    out = []
    for g in ad.owned_games():
        appid = g.get("app_id")
        name = steam_lib.clean_text(g.get("name") or "", "")
        if appid in owned and name:
            out.append((int(appid), name))
    return sorted(out, key=lambda t: t[1].casefold())


def app_name(ctx, appid: int) -> str:
    """Name from Aurelia's list ("" without): for own games that the shop no longer carries (E99)."""
    from . import aurelia_downloads as ad
    for g in ad.owned_games():
        if g.get("app_id") == appid:
            return steam_lib.clean_text(g.get("name") or "", "")
    return ""


def percent(info: dict) -> int:
    if not info or info["total"] <= 0:
        return 0
    return max(0, min(100, int(info["done"] * 100 / info["total"])))
