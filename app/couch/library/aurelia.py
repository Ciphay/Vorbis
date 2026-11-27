"""Source "steam" via Aurelia: the installed games that Aurelia shows (``aurelia --json list --installed``),
not the ones the library of the installed Steam shows. Read-only, blocking (about 1 s).

Without Aurelia (not installed, test mode, failure or session not connected) there are no Steam games: the
installed Steam client is not detected or read any more.

Entries: the same as steam.load (Entry id="steam:<appid>", badge "STEAM", same keys in detail),
so that launch, covers, FSR and backups work without change. What Aurelia does not report
(last played) comes from Vorbis's own history (index.record_play); covers come from the Steam cache, if
it exists, otherwise from art.py by app number.
"""
from __future__ import annotations

import json
import os
import subprocess

from . import fsr as fsr_mod
from .model import Entry
from .sources import clean_text, err_text, sort_title, to_int
from . import steam as steam_lib

LIST_TIMEOUT_S = 60.0
FAVORITES = ("favorite", "favorites", "favoritos", "favoriten")


def backend_wanted(ctx=None) -> bool:
    """Is Aurelia the source of this library? Only if a usable Aurelia exists."""
    from ..launch import aurelia_binary
    return bool(aurelia_binary(None))


def list_installed(only_installed: bool = True) -> list[dict]:
    """The JSON list from Aurelia (installed only, or all). Raises OSError/ValueError/subprocess.SubprocessError on failure."""
    from ..launch import aurelia_binary
    exe = aurelia_binary(None)
    if not exe:
        raise OSError("aurelia not found")
    from ..launch import aurelia_env
    done = subprocess.run([exe, "--json", "list"] + (["--installed"] if only_installed else []), stdin=subprocess.DEVNULL, env=aurelia_env(), capture_output=True,
                          text=True, timeout=LIST_TIMEOUT_S)
    if done.returncode != 0:
        raise ValueError("aurelia list: %s" % (done.stdout or done.stderr).strip()[:200])
    data = json.loads(done.stdout or "[]")
    if not isinstance(data, list):
        raise ValueError("aurelia list: reply without a list")
    return data


_CACHE: dict = {}
ACCOUNT_TTL_S = 300.0
LIBRARIES_TTL_S = 60.0


def _run_json(args: list[str], timeout: float = 30.0):
    """aurelia --json <args>: the JSON object of the output, or None on failure."""
    from ..launch import aurelia_binary
    exe = aurelia_binary(None)
    if not exe:
        return None
    try:
        from ..launch import aurelia_env
        done = subprocess.run([exe, "--json"] + args, stdin=subprocess.DEVNULL, env=aurelia_env(), capture_output=True, text=True,
                              timeout=timeout)
        if done.returncode != 0:
            return None
        return json.loads(done.stdout or "null")
    except (OSError, ValueError, subprocess.SubprocessError):
        return None


def _cached(key: str, ttl: float, args: list[str]):
    import time
    now = time.monotonic()
    hit = _CACHE.get(key)
    if hit and now - hit[0] < ttl:
        return hit[1]
    data = _run_json(args)
    if data is not None:
        _CACHE[key] = (now, data)
        return data
    return hit[1] if hit else None


def account():
    """`aurelia account` (cached for 5 min): {"account_name", "persona_name", "steam_id", ...} or None."""
    if not backend_wanted():
        return None
    data = _cached("account", ACCOUNT_TTL_S, ["account"])
    return data if isinstance(data, dict) and data.get("steam_id") else None


def libraries():
    """`aurelia libraries` (cached for 1 min): [{"path", "free_bytes"}] or None."""
    if not backend_wanted():
        return None
    data = _cached("libraries", LIBRARIES_TTL_S, ["libraries"])
    items = data.get("libraries") if isinstance(data, dict) else None
    return [x for x in items if isinstance(x, dict) and x.get("path")] if isinstance(items, list) else None


def _library_of(install_dir: str) -> str:
    """<library>/steamapps/common/<game> -> <library>; otherwise the folder above the game."""
    parent = os.path.dirname(install_dir.rstrip("/"))
    if os.path.basename(parent) == "common" and os.path.basename(os.path.dirname(parent)) == "steamapps":
        return os.path.dirname(os.path.dirname(parent))
    return parent


ART_FILES = {"capsule": "library_600x900.jpg", "header": "header.jpg", "hero": "library_hero.jpg", "logo": "logo.png"}
ART_TIMEOUT_S = 8.0
ART_MAX_BYTES = 12 * 1024 * 1024


def compat_tools(ctx=None) -> dict:
    """{appid or 0: Proton name} from Aurelia's own config (proton_version, and forced_proton_version per game); 0 is the default for all games.
    Not Steam's config.vdf: the games are not run by the Steam client."""
    base = os.environ.get("XDG_CONFIG_HOME") or os.path.join(os.path.expanduser("~"), ".config")
    try:
        with open(os.path.join(base, "Aurelia", "config.json"), encoding="utf-8") as fh:
            cfg = json.load(fh)
    except (OSError, ValueError):
        return {}
    out: dict = {}
    default = str((cfg or {}).get("proton_version") or "")
    if default:
        out[0] = default
    games = (cfg or {}).get("game_configs")
    for key, rec in (games.items() if isinstance(games, dict) else []):
        forced = rec.get("forced_proton_version") if isinstance(rec, dict) else None
        if str(key).isdigit() and isinstance(forced, str) and forced:
            out[int(key)] = forced
    return out


def art_root(ctx) -> str:
    """Folder in Steam format (appcache/librarycache/<id>/) that Aurelia fills with the images of the list."""
    from .art import _ctx_get
    base = _ctx_get(ctx, "cache_dir")
    return os.path.join(os.fspath(base), "aurelia-steamroot") if base else ""


def sync_art(ctx, games: list) -> None:
    """Downloads into the folder above the images (`assets` of the list) that are still missing. Failures just leave the image out."""
    import urllib.request
    from concurrent.futures import ThreadPoolExecutor
    root = art_root(ctx)
    if not root or os.environ.get("COUCH_TEST_ROOT") and not os.environ.get("COUCH_AURELIA_ART"):
        return
    jobs = []
    for g in games:
        app, assets = g.get("app_id"), g.get("assets") or {}
        for key, name in ART_FILES.items():
            url = assets.get(key)
            dest = os.path.join(root, "appcache", "librarycache", str(app), name)
            if app and isinstance(url, str) and url.startswith("https://") and not os.path.isfile(dest):
                jobs.append((url, dest))

    def get(job):
        url, dest = job
        try:
            req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
            with urllib.request.urlopen(req, timeout=ART_TIMEOUT_S) as r:
                data = r.read(ART_MAX_BYTES + 1)
            if not data or len(data) > ART_MAX_BYTES:
                return
            os.makedirs(os.path.dirname(dest), exist_ok=True)
            tmp = dest + ".part"
            with open(tmp, "wb") as f:
                f.write(data)
            os.replace(tmp, dest)
        except (OSError, ValueError):
            pass

    if jobs:
        with ThreadPoolExecutor(max_workers=6) as pool:
            list(pool.map(get, jobs))


def _size_on_disk(lib: str, appid: int) -> int:
    """Installed size, from the game's appmanifest (SizeOnDisk): `aurelia list` does not report it. 0 if there is none."""
    import re
    try:
        with open(os.path.join(lib, "steamapps", "appmanifest_%d.acf" % appid), encoding="utf-8", errors="replace") as fh:
            m = re.search(r'"SizeOnDisk"\s+"(\d+)"', fh.read(65536))
    except OSError:
        return 0
    return int(m.group(1)) if m else 0


def load(ctx) -> list[Entry]:
    """Installed games according to Aurelia. Without Aurelia there are no Steam games (the Steam client is not read)."""
    if not backend_wanted(ctx):
        return []
    try:
        games = list_installed(only_installed=False)    # also the purchased and not yet installed ones
    except Exception as e:
        ctx.warn("steam: aurelia list failed (%s)" % err_text(e))
        return []

    try:
        sync_art(ctx, games)
    except Exception:
        pass

    compat = compat_tools(ctx)
    shortcuts = {}
    for sc in (_run_json(["shortcut", "list"], timeout=15.0) or []):
        try:
            shortcuts[int(sc["app_id"])] = sc
        except (KeyError, TypeError, ValueError):
            continue
    out: list[Entry] = []
    for g in games:
        try:
            appid = int(g["app_id"])
            installed = bool(g.get("is_installed"))
            if not installed and not g.get("is_owned"):
                continue
            install_dir = str(g.get("install_path") or "")
            lib = _library_of(install_dir) if install_dir else ""
            tool = compat.get(appid) or compat.get(0) or ""
            available = bool(install_dir) and os.path.isdir(install_dir)
            scan = ctx.fsr.scan(install_dir) if install_dir else None
            tags = fsr_mod.tags_for(scan)
            if tags and not steam_lib.supports_fsr4(tool):
                tags = ["fsr4-needs-cachyos"]
            if not installed:
                tags = ["aurelia-install"]      # the page shows "Install" (store.install) instead of "Play"
            art: dict = {}                  # covers: art.py fetches them from the network (artfetch), not from the installed Steam's cache
            title = clean_text(g.get("name"), "App %d" % appid)
            minutes = to_int(g.get("playtime_forever_minutes"))
            update = bool(g.get("update_available") or g.get("update_queued"))
            extra = {}
            if any(str(c).strip().lower() in FAVORITES for c in (g.get("collections") or [])):
                extra["steam_favorite"] = True
            out.append(Entry(
                id="steam:%d" % appid, title=title, kind="game", source="steam", badge="STEAM",
                sort_title=sort_title(title), available=available and installed, installed=installed,
                tags=tags, last_played=None, playtime=max(0, minutes) * 60,
                detail={
                    "appid": appid, "install_dir": install_dir, "library": lib, "compat_tool": tool,
                    "size_on_disk": _size_on_disk(lib, appid) if installed and lib else 0, "steam_art": art, "type": "game", "state_flags": 4 | (2 if update else 0),
                    "update_pending": update, "branch": str(g.get("active_branch") or "public"), "native_linux": g.get("platform") == "linux",
                    "run_url": "steam://rungameid/%d" % appid, "fsr": fsr_mod.summary(scan),
                    "aurelia": True, **extra,
                    **({"shortcut": True, "exe": str(shortcuts[appid].get("exe") or ""), "launch_args": shortcuts[appid].get("args") or [],
                        "prefix": os.path.join(str(shortcuts[appid].get("compat_data") or ""), "pfx") if shortcuts[appid].get("compat_data") else ""}
                       if appid in shortcuts else {}),
                }))
        except Exception as e:
            ctx.warn("steam: app %s skipped (%s)" % (g.get("app_id"), err_text(e)))
    return out
