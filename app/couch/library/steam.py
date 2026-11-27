"""Source "steam": installed Steam games, read from disk without asking the client.

Read-only, blocking (disk; about 30 ms on the development machine without the FSR scan).

Files read (layout: docs/research/02-steam-integration.md, section 5):
  config/libraryfolders.vdf                      library folders (including unmounted ones)
  <library>/steamapps/appmanifest_<id>.acf       name, installdir, StateFlags, size, LastPlayed
  appcache/appinfo.vdf                           type (Game/Tool/…), image names
  userdata/<account>/config/localconfig.vdf      ONLY apps/<id>/LastPlayed and Playtime
  config/config.vdf                              ONLY CompatToolMapping/<id>/name
  config/loginusers.vdf                          ONLY PersonaName, RememberPassword, AllowAutoLogin,
                                                 WantsOfflineMode, MostRecent, Timestamp
  userdata/<account>/config/shortcuts.vdf        shortcut_art() (images, last played) and
                                                 load_shortcuts() (entries per blueprint E25)
  userdata/<account>/config/cloudstorage/cloud-storage-namespace-1.json
                                                 ONLY the "Favorites" collection (favorite_ids, E99)
  appcache/librarycache/<id>/, userdata/<account>/config/grid/    images

config.vdf and localconfig.vdf contain login data. Only the named fields are pulled out of the
parsed tree immediately and the rest is discarded; parser error messages (they
quote the broken line) never go into a warning.

Result per game:
  Entry(id="steam:<appid>", kind="game", source="steam", badge="STEAM", installed=StateFlags&4,
        available=library mounted and game folder present, last_played, playtime (seconds),
        tags=["fsr4"] | ["fsr4-upgrade"] | ["fsr4-needs-cachyos"] | [],
        detail={appid, install_dir, library, compat_tool ("" = Steam's default), size_on_disk,
                steam_art {cover, wide, hero, logo, icon -> path, only existing ones}, type,
                state_flags, update_pending, native_linux, run_url, fsr {verdict, detail, version},
                library_assets {library_capsule, library_capsule_2x, … -> name in librarycache; only
                if appinfo names any}, steam_favorite (only if in Steam's "Favorites")})

Foreign games that exist only as a Steam shortcut (E25) are delivered by load_shortcuts(ctx, others):
  Entry(id="steam:shortcut:<appid>", kind="game", source="steam", badge="STEAM",
        available=start file present, last_played from the shortcut,
        detail={shortcut: True, shortcut_appid, gameid ("<64 bit>" as text), run_url
                ("steam://rungameid/<gameid>"), exe, args, start_dir, game_dir, compat_tool,
                steam_art {…from the grid folder}, collections, fsr, steam_favorite?})
  Deliberately without detail["appid"]: a shortcut's number is not an app number of the store.
"""
from __future__ import annotations

import json
import os
import re
import struct

import vdf

from . import fsr as fsr_mod
from .model import Entry, source_title
from .sources import clean_text, err_text, same_path, sort_title, title_key, to_int

STEAMID64_BASE = 76561197960265728
# appinfo common/type values that qualify as a tile (tools, runtimes, DLC, music, video do not)
PLAYABLE_TYPES = {"game", "demo", "application", "beta", "mod"}
# Only for emergencies without a readable appinfo.vdf: what is certainly not a game
_TOOL_NAME = re.compile(r"^(proton\b|steam linux runtime|steamworks common|steamvr$|steam controller)", re.I)
_IMAGE_EXT = (".png", ".jpg", ".jpeg", ".webp")
_ICON_EXT = _IMAGE_EXT + (".ico",)

MAGIC_V29 = 0x07564429      # keys as numbers in a table at the end of the file
MAGIC_V28 = 0x07564428      # older clients: keys as text


# ---------------------------------------------------------------- kleine VDF-Helfer

def ci(d, *path, default=None):
    """Descend without regard to case (Steam writes keys inconsistently)."""
    for key in path:
        if not isinstance(d, dict):
            return default
        hit = next((k for k in d if isinstance(k, str) and k.lower() == key.lower()), None)
        if hit is None:
            return default
        d = d[hit]
    return d


def _load_text_vdf(path: str) -> dict:
    with open(path, encoding="utf-8", errors="replace") as fh:
        data = vdf.load(fh)
    return data if isinstance(data, dict) else {}


def supports_fsr4(tool: str) -> bool:
    """Can this compatibility tool do PROTON_FSR4_UPGRADE? Only Proton-CachyOS is verified;
    Valve's Proton does not contain the string FSR4 (02, section 5.5)."""
    return "cachyos" in (tool or "").lower()


# ---------------------------------------------------------------- appinfo.vdf

def _cstr(buf: bytes, pos: int):
    end = buf.index(b"\0", pos)
    return buf[pos:end].decode("utf-8", "replace"), end + 1


def _parse_kv(buf: bytes, pos: int, keys, depth: int = 0):
    """Binary VDF from pos. keys=None: keys are stored as text (v28)."""
    if depth > 64:
        raise ValueError("zu tief verschachtelt")
    out = {}
    while True:
        t = buf[pos]
        pos += 1
        if t == 0x08:
            return out, pos
        if keys is None:
            key, pos = _cstr(buf, pos)
        else:
            (idx,) = struct.unpack_from("<I", buf, pos)
            pos += 4
            key = keys[idx]
        if t == 0x00:
            out[key], pos = _parse_kv(buf, pos, keys, depth + 1)
        elif t == 0x01:
            out[key], pos = _cstr(buf, pos)
        elif t == 0x02:
            (out[key],) = struct.unpack_from("<i", buf, pos)
            pos += 4
        elif t == 0x07:
            (out[key],) = struct.unpack_from("<Q", buf, pos)
            pos += 8
        elif t == 0x0A:
            # int64; the reader in art.py knows it too (E99: otherwise the whole app block was dropped)
            (out[key],) = struct.unpack_from("<q", buf, pos)
            pos += 8
        elif t == 0x03:
            (out[key],) = struct.unpack_from("<f", buf, pos)
            pos += 4
        else:
            raise ValueError("unknown VDF type %#x" % t)


def load_appinfo(path: str, only=None) -> dict:
    """Reads appcache/appinfo.vdf: {appid: {"appinfo": {...}, "change_number": n}}. Blocking.

    Layout v29: uint32 magic, uint32 universe, int64 offset of the key table; per app
    uint32 appid (0 = end), uint32 size, uint32 info_state, uint32 last_updated, uint64 token,
    20 bytes sha1, uint32 change_number, 20 bytes sha1, binary VDF. Table: uint32 count, then
    null-terminated strings.

    only: evaluate only these app IDs. Raises OSError/ValueError on an unreadable header; a single
    broken app block is skipped (Steam rewrites the file while running).
    """
    with open(path, "rb") as fh:
        buf = fh.read()
    try:
        magic, _universe = struct.unpack_from("<II", buf, 0)
        pos = 8
        keys = None
        if magic == MAGIC_V29:
            (table_off,) = struct.unpack_from("<q", buf, pos)
            pos += 8
            (count,) = struct.unpack_from("<I", buf, table_off)
            if count > 5_000_000:
                raise ValueError("Key table implausible")
            p = table_off + 4
            keys = []
            for _ in range(count):
                s, p = _cstr(buf, p)
                keys.append(s)
        elif magic != MAGIC_V28:
            raise ValueError("unknown format %#x" % magic)
    except (struct.error, IndexError) as e:
        raise ValueError("Header unreadable") from e
    apps = {}
    while True:
        try:
            (appid,) = struct.unpack_from("<I", buf, pos)
            if appid == 0:
                break
            (size,) = struct.unpack_from("<I", buf, pos + 4)
        except struct.error:
            break                                    # truncated file: take what is there
        body = pos + 8                               # size counts from here
        if only is None or appid in only:
            try:
                (change,) = struct.unpack_from("<I", buf, body + 36)
                data, _ = _parse_kv(buf, body + 60, keys)
                info = data.get("appinfo", data)
                if isinstance(info, dict):
                    apps[appid] = {"appinfo": info, "change_number": change}
            except (struct.error, IndexError, ValueError, RecursionError):
                pass
        if size <= 0:
            break
        pos = body + size
    return apps


def library_assets(appinfo: dict, lang: str = "german") -> dict:
    """File names of the library images from common/library_assets_full, relative to
    appcache/librarycache/<appid>/: {"library_capsule": "<hash>/library_capsule.jpg",
    "library_capsule_2x": …, …}. The double-size versions (image2x) as <art>_2x: the
    image fetch uses them for the logo and as a fallback (art.py reads them from detail.library_assets)."""
    full = ci(appinfo, "common", "library_assets_full", default={})
    out = {}
    for kind, entry in (full.items() if isinstance(full, dict) else []):
        for size_key, suffix in (("image", ""), ("image2x", "_2x")):
            imgs = ci(entry, size_key) if isinstance(entry, dict) else None
            if isinstance(imgs, dict) and imgs:
                name = imgs.get(lang) or imgs.get("english") or next(iter(imgs.values()))
                if isinstance(name, str):
                    out[kind + suffix] = name
    return out


# ---------------------------------------------------------------- Konto, Bibliotheken

def _login_user(ctx):
    """(steamid64, fields) of the most recently logged-in account from loginusers.vdf, or (None, {})."""
    try:
        users = ci(_load_text_vdf(os.path.join(ctx.steam_root, "config/loginusers.vdf")), "users", default={})
    except Exception:
        return None, {}
    best = None
    for sid, rec in (users.items() if isinstance(users, dict) else []):
        if not isinstance(rec, dict) or not str(sid).isdigit():
            continue
        rank = (to_int(ci(rec, "MostRecent")), to_int(ci(rec, "Timestamp")))
        if best is None or rank > best[0]:
            best = (rank, int(sid), rec)
    return (best[1], best[2]) if best else (None, {})


def account_id(ctx) -> int | None:
    """Account number (folder name under userdata): loginusers.vdf, otherwise the newest userdata folder."""
    try:
        from . import aurelia as _aurelia
        mine = _aurelia.account()
    except Exception:
        mine = None
    if mine and int(mine["steam_id"]) > STEAMID64_BASE:
        return int(mine["steam_id"]) - STEAMID64_BASE
    sid, _rec = _login_user(ctx)
    if sid and sid > STEAMID64_BASE:
        acct = sid - STEAMID64_BASE
        if os.path.isdir(os.path.join(ctx.steam_root, "userdata", str(acct))):
            return acct
    best = None
    try:
        names = os.listdir(os.path.join(ctx.steam_root, "userdata"))
    except OSError:
        return None
    for name in names:
        if not name.isdigit() or name == "0":
            continue
        try:
            mtime = os.stat(os.path.join(ctx.steam_root, "userdata", name, "config/localconfig.vdf")).st_mtime
        except OSError:
            mtime = 0.0
        if best is None or mtime > best[0]:
            best = (mtime, int(name))
    return best[1] if best else None


def steam_account(ctx) -> dict:
    """For Settings › Connected accounts: the account Aurelia uses. Blocking (one small file). Only harmless fields:

    {"name": "User", "logged_in_hint": True, "logged_in": True, "offline_mode": False,
     "account_id": 12345678, "last_login": 1791915366.0}
    logged_in is the same value under the name the settings page expects.
    Without an Aurelia session: name "", logged_in False, account_id None, last_login None.
    """
    try:
        from . import aurelia as _aurelia
        acct = _aurelia.account()
    except Exception:
        acct = None
    if acct:
        # The account Aurelia uses (its own session, without the Steam client): the one that downloads, plays and syncs
        sid = int(acct["steam_id"])
        return {
            "name": clean_text(acct.get("persona_name") or acct.get("account_name") or ""),
            "logged_in_hint": True, "logged_in": True, "offline_mode": False,
            "account_id": (sid - STEAMID64_BASE) if sid > STEAMID64_BASE else None,
            "last_login": None, "via": "aurelia",
        }
    return {"name": "", "logged_in_hint": False, "logged_in": False, "offline_mode": False, "account_id": None,
            "last_login": None}


def library_folders(ctx) -> list[dict]:
    """[{"path", "mounted": bool, "apps": {appid: bytes}}] from libraryfolders.vdf, without duplicates."""
    libs, seen = [], set()

    def add(path, apps):
        if not isinstance(path, str) or not path:
            return
        key = os.path.realpath(path)
        if key in seen:
            return
        seen.add(key)
        sizes = {}
        for k, v in (apps.items() if isinstance(apps, dict) else []):
            if str(k).isdigit():
                sizes[int(k)] = to_int(v)
        libs.append({"path": path, "mounted": os.path.isdir(os.path.join(path, "steamapps")), "apps": sizes})

    for rel in ("config/libraryfolders.vdf", "steamapps/libraryfolders.vdf"):
        path = os.path.join(ctx.steam_root, rel)
        if not os.path.isfile(path):
            continue
        try:
            folders = ci(_load_text_vdf(path), "libraryfolders", default=None)
            if not isinstance(folders, dict):        # vdf also reads garbage as an empty document
                raise ValueError("no libraryfolders section")
        except Exception as e:
            ctx.warn("steam: %s not readable (%s)" % (rel, err_text(e)))
            continue
        for _idx, rec in sorted(folders.items(), key=lambda kv: str(kv[0])) if isinstance(folders, dict) else []:
            if isinstance(rec, dict):
                add(ci(rec, "path"), ci(rec, "apps", default={}))
        if libs:
            break
    add(ctx.steam_root, {})                           # the main library counts even without the list
    return libs


def _playtimes(ctx, acct) -> dict:
    """{appid: (last_played, minutes)} from localconfig.vdf. Only these two fields leave the function."""
    if acct is None:
        return {}
    path = os.path.join(ctx.steam_root, "userdata", str(acct), "config/localconfig.vdf")
    try:
        tree = _load_text_vdf(path)
    except FileNotFoundError:
        return {}
    except Exception as e:
        ctx.warn("steam: localconfig.vdf not readable (%s); play times only from the appmanifest files" % err_text(e))
        return {}
    if ci(tree, "UserLocalConfigStore") is None:
        ctx.warn("steam: localconfig.vdf doesn't have the expected content; play times only from the appmanifest files")
    apps = ci(tree, "UserLocalConfigStore", "Software", "Valve", "Steam", "apps", default={})
    out = {}
    for appid, rec in (apps.items() if isinstance(apps, dict) else []):
        if str(appid).isdigit() and isinstance(rec, dict):
            out[int(appid)] = (to_int(ci(rec, "LastPlayed")), to_int(ci(rec, "Playtime")))
    del tree, apps
    return out


def _compat_tools(ctx) -> dict:
    """{appid or 0: tool name} from config.vdf (only CompatToolMapping/<id>/name)."""
    path = os.path.join(ctx.steam_root, "config/config.vdf")
    try:
        tree = _load_text_vdf(path)
    except FileNotFoundError:
        return {}
    except Exception as e:
        ctx.warn("steam: config.vdf not readable (%s); Proton mapping unknown" % err_text(e))
        return {}
    if ci(tree, "InstallConfigStore") is None:
        ctx.warn("steam: config.vdf has no expected content; Proton assignment unknown")
    out = _compat_names(tree)
    del tree
    return out


def _compat_names(tree) -> dict:
    """{appid or 0: tool name} from the config.vdf tree; only CompatToolMapping/<id>/name leaves it."""
    mapping = ci(tree, "InstallConfigStore", "Software", "Valve", "Steam", "CompatToolMapping", default={})
    out = {}
    for appid, rec in (mapping.items() if isinstance(mapping, dict) else []):
        name = ci(rec, "name")
        if str(appid).isdigit() and isinstance(name, str) and name:
            out[int(appid)] = name
    return out


def compat_tool_mapping(steam_root: str) -> dict:
    """{appid or 0: tool name} from <steam_root>/config/config.vdf, only CompatToolMapping/<id>/name
    (E102: a Proton version that Steam assigns to a game is not removed). If the file is missing: {}.
    Unreadable or without the expected structure: OSError or ValueError without the parser's message (it quotes
    lines, and config.vdf contains login data); the caller counts that as in use."""
    path = os.path.join(steam_root, "config/config.vdf")
    try:
        tree = _load_text_vdf(path)
    except FileNotFoundError:
        return {}
    except OSError as e:
        raise OSError(e.errno, "config.vdf not readable") from None
    except Exception as e:
        raise ValueError("config.vdf not readable (%s)" % type(e).__name__) from None
    if ci(tree, "InstallConfigStore") is None:
        raise ValueError("config.vdf has no expected content")
    out = _compat_names(tree)
    del tree
    return out


# ---------------------------------------------------------------- Sammlung “Favorites” (E99)

FAVORITES_KEY = "user-collections.favorite"


def favorite_ids(ctx, acct=None) -> set[int]:
    """App numbers in Steam's "Favorites" collection (Steam games and shortcuts, unsigned).
    Read-only; the format is undocumented: list of [key, {value: JSON text, …}],
    the value {"id": "favorite", "added": [...], "removed": [...]}. Errors: empty set, silently.
    Remembered on the context, re-read only when the file changed."""
    acct = account_id(ctx) if acct is None else acct
    if acct is None:
        return set()
    path = os.path.join(ctx.steam_root, "userdata", str(acct), "config/cloudstorage/cloud-storage-namespace-1.json")
    try:
        st = os.stat(path)
    except OSError:
        return set()
    stamp = (path, st.st_mtime_ns, st.st_size)
    cached = getattr(ctx, "_favorites_cache", None)
    if cached and cached[0] == stamp:
        return set(cached[1])
    found: set[int] = set()
    try:
        with open(path, encoding="utf-8", errors="replace") as fh:
            data = json.load(fh)
        for item in (data if isinstance(data, list) else []):
            if not (isinstance(item, list) and len(item) == 2 and item[0] == FAVORITES_KEY
                    and isinstance(item[1], dict)) or item[1].get("is_deleted"):
                continue
            value = json.loads(item[1].get("value") or "{}")
            if isinstance(value, dict):
                removed = {to_int(v) & 0xFFFFFFFF for v in value.get("removed") or [] if to_int(v)}
                found = {to_int(v) & 0xFFFFFFFF for v in value.get("added") or [] if to_int(v)} - removed
    except (OSError, ValueError, TypeError, RecursionError):
        found = set()
    try:
        ctx._favorites_cache = (stamp, frozenset(found))
    except AttributeError:
        pass
    return found


# ---------------------------------------------------------------- Bilder

def _grid_index(ctx, acct) -> dict:
    """Files in the grid folder by stem: {"3208209731p": path, "3208209731_hero": path, …}."""
    index: dict[str, str] = {}
    if acct is None:
        return index
    grid = os.path.join(ctx.steam_root, "userdata", str(acct), "config/grid")
    try:
        names = sorted(os.listdir(grid))
    except OSError:
        return index
    for name in names:
        stem, ext = os.path.splitext(name)
        if ext.lower() in _ICON_EXT and (stem not in index or ext.lower() == ".png"):
            index[stem] = os.path.join(grid, name)
    return index


def _grid_art(index: dict, appid: int) -> dict:
    out = {}
    for kind, stem in (("cover", "%dp" % appid), ("wide", "%d" % appid), ("hero", "%d_hero" % appid),
                       ("logo", "%d_logo" % appid), ("icon", "%d_icon" % appid)):
        path = index.get(stem)
        if path and (kind == "icon" or path.lower().endswith(_IMAGE_EXT)):
            out[kind] = path
    return out


def _cache_art(ctx, appid: int, assets: dict, icon_hash: str = "") -> dict:
    """Images from appcache/librarycache/<appid>/: first the name from appinfo, then old and new patterns."""
    base = os.path.join(ctx.steam_root, "appcache/librarycache", str(appid))
    files: dict[str, str] = {}                       # relativer Pfad klein -> echter Pfad
    try:
        for name in sorted(os.listdir(base)):
            full = os.path.join(base, name)
            if os.path.isdir(full):
                try:
                    for sub in sorted(os.listdir(full)):
                        files[("%s/%s" % (name, sub)).lower()] = os.path.join(full, sub)
                except OSError:
                    pass
            else:
                files[name.lower()] = full
    except OSError:
        return {}

    def pick(asset_key, *names):
        named = assets.get(asset_key)
        if isinstance(named, str) and named.lower() in files:
            return files[named.lower()]
        for want in names:
            if want in files:
                return files[want]
            hit = next((p for rel, p in files.items() if rel.endswith("/" + want)), None)
            if hit:
                return hit
        return None

    out = {
        "cover": pick("library_capsule", "library_600x900.jpg", "library_capsule.jpg"),
        "wide": pick("library_header", "library_header.jpg", "header.jpg"),
        "hero": pick("library_hero", "library_hero.jpg"),
        "logo": pick("library_logo", "logo.png"),
        "icon": files.get(("%s.jpg" % icon_hash).lower()) if icon_hash else None,
    }
    if not out["icon"]:                              # 32x32-Symbol: <sha1>.jpg direkt im App-Ordner
        out["icon"] = next((p for rel, p in files.items()
                            if "/" not in rel and re.fullmatch(r"[0-9a-f]{40}\.jpg", rel)), None)
    return {k: v for k, v in out.items() if v}


# ---------------------------------------------------------------- Quelle

def _manifests(ctx, libs) -> dict:
    """{appid: (library, AppState)} of all appmanifest_<id>.acf in the mounted libraries."""
    found: dict[int, tuple] = {}
    for lib in libs:
        if not lib["mounted"]:
            continue
        steamapps = os.path.join(lib["path"], "steamapps")
        try:
            names = sorted(os.listdir(steamapps))
        except OSError as e:
            ctx.warn("steam: %s not readable (%s)" % (steamapps, err_text(e)))
            continue
        for name in names:
            m = re.fullmatch(r"appmanifest_(\d+)\.acf", name)       # leftovers like *.acf.123.tmp not
            if not m:
                continue
            try:
                state = ci(_load_text_vdf(os.path.join(steamapps, name)), "AppState", default=None)
                if not isinstance(state, dict):
                    raise ValueError("no AppState")
            except Exception as e:
                ctx.warn("steam: %s not readable (%s), skipped" % (name, err_text(e)))
                continue
            appid = int(m.group(1))
            old = found.get(appid)
            # The same app in two libraries (leftover of a move): the complete one wins
            if old is None or (to_int(ci(state, "StateFlags")) & 4 and not to_int(ci(old[1], "StateFlags")) & 4):
                found[appid] = (lib, state)
    return found


def _install_dir(lib: dict, name) -> str:
    """Game folder under steamapps/common; "" for an empty or odd name (otherwise the
    FSR scan would search the whole common folder with all games)."""
    name = str(name or "").strip()
    if not name or name in (".", "..") or "/" in name or "\\" in name:
        return ""
    return os.path.join(lib["path"], "steamapps/common", name)


def load(ctx) -> list[Entry]:
    """Installed, playable Steam apps. Blocking; does not raise, problems go to ctx.warnings."""
    if not os.path.isdir(ctx.steam_root):
        ctx.warn("steam: Steam folder missing (%s)" % ctx.steam_root)
        return []
    libs = library_folders(ctx)
    manifests = _manifests(ctx, libs)
    offline: dict[int, tuple] = {}                   # apps in unmounted libraries
    for lib in libs:
        if not lib["mounted"]:
            for appid, size in lib["apps"].items():
                if appid not in manifests:
                    offline.setdefault(appid, (lib, size))

    info, typed = {}, True
    appinfo_path = os.path.join(ctx.steam_root, "appcache/appinfo.vdf")
    try:
        info = load_appinfo(appinfo_path, only=set(manifests) | set(offline))
    except Exception as e:
        typed = False
        ctx.warn("steam: appinfo.vdf not readable (%s); tools are recognized by name only" % err_text(e))

    acct = account_id(ctx)
    played = _playtimes(ctx, acct)
    compat = _compat_tools(ctx)
    grid = _grid_index(ctx, acct)
    favorites = favorite_ids(ctx, acct)
    out: list[Entry] = []

    def build(appid, lib, name, typ, install_dir, mounted, flags, size, manifest_last, ai):
        last, minutes = played.get(appid, (0, 0))
        last = last or manifest_last
        tool = compat.get(appid) or compat.get(0) or ""
        available = mounted and bool(install_dir) and os.path.isdir(install_dir)
        # If the folder is missing (disk gone), the scanner returns its last known result.
        scan = ctx.fsr.scan(install_dir) if install_dir else None
        tags = fsr_mod.tags_for(scan)
        if tags and not supports_fsr4(tool):
            tags = ["fsr4-needs-cachyos"]            # game could do FSR 4, the configured Proton cannot
        assets = library_assets(ai)
        art = _cache_art(ctx, appid, assets, str(ci(ai, "common", "icon", default="") or ""))
        art.update(_grid_art(grid, appid))           # the user's own images take precedence
        oslist = str(ci(ai, "common", "oslist", default="") or "")
        title = clean_text(name, "App %d" % appid)
        # For art.py (E99): read appinfo only here; without a name art.py searches appinfo.vdf itself
        extra = {"library_assets": assets} if assets else {}
        if appid in favorites:
            extra["steam_favorite"] = True
        return Entry(
            id="steam:%d" % appid, title=title, kind="game", source="steam", badge="STEAM",
            sort_title=sort_title(title), available=available, installed=bool(flags & 4),
            tags=tags, last_played=float(last) if last else None, playtime=max(0, minutes) * 60,
            detail={
                "appid": appid, "install_dir": install_dir, "library": lib["path"],
                "compat_tool": tool, "size_on_disk": size, "steam_art": art,
                "type": typ, "state_flags": flags, "update_pending": bool(flags & 2),
                "native_linux": "linux" in [p.strip() for p in oslist.split(",")],
                "run_url": "steam://rungameid/%d" % appid,
                "fsr": fsr_mod.summary(scan), **extra,
            })

    for appid, (lib, state) in sorted(manifests.items()):
        ai = info.get(appid, {}).get("appinfo", {})
        name = ci(ai, "common", "name") or ci(state, "name") or ""
        typ = str(ci(ai, "common", "type", default="") or "").lower()
        if typ:
            if typ not in PLAYABLE_TYPES:
                continue
        elif _TOOL_NAME.search(str(name)):
            continue
        elif typed and info:
            ctx.warn("steam: app %d not in appinfo.vdf; added as a game" % appid)
        install_dir = _install_dir(lib, ci(state, "installdir"))
        try:
            out.append(build(appid, lib, name, typ, install_dir, True, to_int(ci(state, "StateFlags")),
                             to_int(ci(state, "SizeOnDisk")), to_int(ci(state, "LastPlayed")), ai))
        except Exception as e:
            ctx.warn("steam: app %d skipped (%s)" % (appid, err_text(e)))

    missing_libs = set()
    for appid, (lib, size) in sorted(offline.items()):
        ai = info.get(appid, {}).get("appinfo", {})
        typ = str(ci(ai, "common", "type", default="") or "").lower()
        name = ci(ai, "common", "name")
        if typ not in PLAYABLE_TYPES or not name:
            continue                                 # without type and name, better no entry
        install_dir = _install_dir(lib, ci(ai, "config", "installdir"))
        try:
            out.append(build(appid, lib, name, typ, install_dir, False, 4, size, 0, ai))
            missing_libs.add(lib["path"])
        except Exception as e:
            ctx.warn("steam: app %d skipped (%s)" % (appid, err_text(e)))
    for path in sorted(missing_libs):
        ctx.warn("steam: library %s is not mounted; its games are marked as unavailable" % path)
    return out


# ---------------------------------------------------------------- Shortcuts (images only)

def _mtime_ns(path: str) -> int:
    try:
        return os.stat(path).st_mtime_ns
    except OSError:
        return 0


def _unquote(value) -> str:
    value = value if isinstance(value, str) else ""
    value = value.strip()
    if len(value) >= 2 and value[0] == value[-1] == '"':
        value = value[1:-1]
    return value


def shortcut_art(ctx) -> list[dict]:
    """Non-Steam shortcuts with their images from the grid folder. Blocking.

    Image source and "last played" for the emulator and Lutris games; which of them becomes an own
    entry is decided by load_shortcuts(). The list is remembered on the context and only re-read
    when shortcuts.vdf or the grid folder change; callers do not modify it.
    Return value per shortcut:
      {"name": "The Legend of Zelda: Tears of the Kingdom", "exe": "/home/user/.local/bin/eden-launch",
       "args": "totk", "appid": 3208209731, "last_played": 1791820527.0 | None,
       "grid": {"cover": path|None, "wide": …, "hero": …, "logo": …, "icon": …},
       "start_dir": "/home/user/.local/bin/", "hidden": False, "collections": ["Lutris"],
       "flatpak": ""}
    """
    acct = account_id(ctx)
    if acct is None:
        return []
    path = os.path.join(ctx.steam_root, "userdata", str(acct), "config/shortcuts.vdf")
    # Several sources ask in the same run: only re-read when the file or grid folder changes
    try:
        st = os.stat(path)
        stamp = (path, st.st_mtime_ns, st.st_size, _mtime_ns(os.path.join(os.path.dirname(path), "grid")))
    except OSError:
        return []
    cached = getattr(ctx, "_shortcut_cache", None)
    if cached and cached[0] == stamp:
        return cached[1]
    try:
        with open(path, "rb") as fh:
            data = vdf.binary_load(fh)
    except FileNotFoundError:
        return []
    except Exception as e:
        ctx.warn("steam: shortcuts.vdf not readable (%s); no images from shortcuts" % err_text(e))
        return []
    grid = _grid_index(ctx, acct)
    shortcuts = ci(data, "shortcuts", default={})
    out = []
    for _idx, sc in (shortcuts.items() if isinstance(shortcuts, dict) else []):
        if not isinstance(sc, dict):
            continue
        appid = to_int(ci(sc, "appid")) & 0xFFFFFFFF          # stored signed in the file
        art = dict.fromkeys(("cover", "wide", "hero", "logo", "icon"))
        art.update(_grid_art(grid, appid))
        icon = _unquote(ci(sc, "icon"))
        if not art["icon"] and icon.lower().endswith(_ICON_EXT) and os.path.isfile(icon):
            art["icon"] = icon
        last = to_int(ci(sc, "LastPlayTime"))
        tags = ci(sc, "tags", default={})
        out.append({"name": clean_text(ci(sc, "AppName")), "exe": _unquote(ci(sc, "Exe")),
                    "args": ci(sc, "LaunchOptions") if isinstance(ci(sc, "LaunchOptions"), str) else "",
                    "appid": appid, "grid": art, "last_played": float(last) if last > 0 else None,
                    "start_dir": _unquote(ci(sc, "StartDir")), "hidden": to_int(ci(sc, "IsHidden")) != 0,
                    "collections": [clean_text(v) for v in tags.values() if isinstance(v, str)]
                    if isinstance(tags, dict) else [],
                    "flatpak": clean_text(ci(sc, "FlatpakAppID"))})
    try:
        ctx._shortcut_cache = (stamp, out)
    except AttributeError:
        pass
    return out


def _shortcut_matches(entry: Entry, shortcuts: list[dict]) -> list[dict]:
    """All shortcuts that belong to an entry, the surest match first:
    Lutris slug or number in the call, the same exe (realpath), same title. The title is the
    source's: Steam does not know the own name (E90; the image thread asks with renamed
    entries, E99)."""
    d = entry.detail
    slug, lutris_id = d.get("slug"), d.get("lutris_id")
    exe = d.get("exe_path") or d.get("exe") or ""
    key = title_key(source_title(entry))
    by_call, by_exe, by_name = [], [], []
    for s in shortcuts:
        base, args = os.path.basename(s["exe"]), s["args"].strip()
        if slug and ((base == "lutris-steam-launch" and args == slug) or (
                base == "lutris" and args in ("lutris:rungame/%s" % slug, "lutris:rungameid/%s" % lutris_id))):
            by_call.append(s)
        elif exe and os.path.isabs(exe) and os.path.isabs(s["exe"]) and not args and same_path(s["exe"], exe):
            by_exe.append(s)
        elif key and title_key(s["name"]) == key:
            by_name.append(s)
    return by_call + by_exe + by_name


def match_shortcut(entry: Entry, shortcuts: list[dict]) -> dict | None:
    """The shortcut whose images fit a library entry, or None. Pure, fast.
    Shortcuts without any images do not count."""
    return next((s for s in _shortcut_matches(entry, shortcuts) if any(s["grid"].values())), None)


def apply_shortcut_favorites(entries: list[Entry], shortcuts: list[dict], favorites: set[int]) -> int:
    """Lutris, emulator and archive games whose Steam shortcut is in Steam's "Favorites"
    get detail.steam_favorite (E99). Pure, fast. Returns: number of marked entries."""
    if not favorites:
        return 0
    marked = 0
    for entry in entries:
        if entry.source not in ("proton", "native", "switch", "wiiu", "local"):
            continue
        if any(s["appid"] in favorites for s in _shortcut_matches(entry, shortcuts)):
            entry.detail["steam_favorite"] = True
            marked += 1
    return marked


def apply_shortcut_last_played(entries: list[Entry], shortcuts: list[dict]) -> int:
    """Takes over "last played" from the shortcuts through which emulator and Lutris games
    were previously started (nobody else knows that). Changes only last_played, and only upwards.
    Returns: number of changed entries. Pure, fast."""
    changed = 0
    for entry in entries:
        if entry.source not in ("proton", "native", "switch", "wiiu", "local"):
            continue
        stamps = [s["last_played"] for s in _shortcut_matches(entry, shortcuts) if s.get("last_played")]
        if stamps and max(stamps) > (entry.last_played or 0):
            entry.last_played = max(stamps)
            changed += 1
    return changed


# ---------------------------------------------------------------- Shortcuts as entries (E25)

SHORTCUT_PREFIX = "steam:shortcut:"
SHORTCUT_FLAG = 0x02000000          # lower half of a shortcut's game ID

# Reasons why a shortcut does NOT become an entry of its own (shortcut_exclusion)
EXCLUDE_EMPTY = "empty"             # without a name or without a program
EXCLUDE_HIDDEN = "hidden"           # in Steam ausgeblendet
EXCLUDE_DESKTOP = "desktop"         # nested-desktop: the "Desktop" app exists for that
EXCLUDE_OWN_APP = "own-app"         # unsere eigenen Apps (YouTube, Kodi, Browser, EmuDeck, Steam, couch)
EXCLUDE_EMULATOR = "emulator"       # emulator launcher: the games come from the emulator source
EXCLUDE_LUTRIS = "lutris"           # call of a Lutris game: would start Lutris (E134: the games are imported)
EXCLUDE_ASSIGNED = "assigned"       # already belongs to another entry (call, exe, title)
EXCLUDE_SYSTEM = "system-tool"      # program of the system (file manager …), not a game

_DESKTOP_STARTERS = {"nested-desktop", "steamos-nested-desktop", "couch-desktop"}
_OWN_PROGRAMS = {"steam", "steam.sh", "couch-session", "couch-home", "couch-desktop", "emudeck.appimage"}
_LUTRIS_PROGRAMS = {"lutris", "lutris-steam-launch", "lutris-wrapper"}
_LUTRIS_FLATPAK = "net.lutris.Lutris"
# Emulators and their tools, recognised at the start of the program or Flatpak name
_EMULATOR_NAMES = (
    "eden", "cemu", "yuzu", "suyu", "sudachi", "citron", "torzu", "ryujinx", "ryubing", "dolphin-emu",
    "primehack", "rpcs3", "retroarch", "pcsx2", "ppsspp", "duckstation", "citra", "lime3ds", "azahar",
    "melonds", "xemu", "xenia", "mame", "mgba", "flycast", "shadps4", "vita3k", "scummvm", "es-de",
    "emulationstation", "steam-rom-manager", "srm", "emudeck", "bigpemu", "ares", "simple64", "rmg",
)
_EMULATOR_FLATPAK = re.compile(
    r"(?i)(^|\.)(eden|cemu|yuzu|suyu|ryujinx|dolphin[-_]?emu|primehack|rpcs3|retroarch|pcsx2|ppsspp|"
    r"duckstation|citra|lime3ds|azahar|melonds|xemu|xenia|mame|mgba|flycast|shadps4|vita3k|scummvm|"
    r"es[-_]de|steam[-_]rom[-_]manager|emudeck|rmg|ares)$")
_SYSTEM_DIRS = ("/usr/bin/", "/usr/sbin/", "/bin/", "/sbin/", "/usr/libexec/", "/usr/local/bin/",
                "/usr/lib/", "/usr/lib64/")
# Wrappers behind which the actual program stands in the launch options
_WRAPPERS = {"env", "bash", "sh", "python", "python3", "gamemoderun", "mangohud", "gamescope",
             "umu-run", "wine", "proton", "flatpak"}


def shortcut_gameid(appid: int) -> int:
    """The number for steam://rungameid/… of a shortcut: (appid << 32) | 0x02000000."""
    return ((int(appid) & 0xFFFFFFFF) << 32) | SHORTCUT_FLAG


def _program(sc: dict) -> str:
    return os.path.basename(sc.get("exe") or "").lower()


def _flatpak_ids(sc: dict) -> list[str]:
    """Flatpak IDs that this shortcut starts (field FlatpakAppID or "flatpak run <id>")."""
    ids = [sc["flatpak"]] if sc.get("flatpak") else []
    if _program(sc) == "flatpak":
        words = (sc.get("args") or "").split()
        if "run" in words:
            ids += [w for w in words[words.index("run") + 1:] if not w.startswith("-") and w.count(".") >= 2]
    return ids


def _is_emulator_name(name: str) -> bool:
    name = name.lower()
    if name.endswith((".exe", ".bat")):
        return False            # a Windows game may be called "Ares.exe"; emulators never here
    name = re.sub(r"\.(appimage|sh)$", "", name)
    return any(name == n or name.startswith((n + "-", n + "_", n + ".")) for n in _EMULATOR_NAMES)


def _lutris_call(sc: dict) -> bool:
    return (_program(sc) in _LUTRIS_PROGRAMS or "lutris:rungame" in (sc.get("args") or "")
            or _LUTRIS_FLATPAK in _flatpak_ids(sc))


def shortcut_exclusion(ctx, sc: dict, others=()) -> str | None:
    """Why this shortcut does not become an entry of its own (one of the EXCLUDE_ IDs), or None.

    others: the entries of all other sources of this run. Pure except for realpath when comparing
    two program paths. The rules are in blueprint E25; in addition there are shortcuts hidden in Steam
    and programs of the system (/usr/bin/dolphin is not a game).
    """
    from . import apps as apps_mod
    from . import imported as imported_mod   # helpers for the imported Lutris games (E134)
    exe = sc.get("exe") or ""
    prog = _program(sc)
    if not sc.get("name") or not exe:
        return EXCLUDE_EMPTY
    if sc.get("hidden"):
        return EXCLUDE_HIDDEN
    if prog in _DESKTOP_STARTERS:
        return EXCLUDE_DESKTOP
    flatpaks = _flatpak_ids(sc)
    # only the first four fields (id, title, kind, target): the table may grow at the back (E105)
    # E139: apps with their own switch (Discord) count as their own only when switched on; when off it stays a shortcut as it was
    own_flatpaks = {a[3] for a in apps_mod.APPS if a[2] == "flatpak" and apps_mod.switched_on(ctx, a[0])}
    own_paths = [os.path.join(ctx.home, a[3]) for a in apps_mod.APPS if a[2] == "appimage"]
    # E140: detected Flatpaks (library/flatpaks.py) already have an entry of their own
    own_flatpaks |= {str(e.detail.get("flatpak")) for e in others if getattr(e, "source", "") == "flatpak"}
    app_dir = getattr(ctx, "app_dir", "") or ""
    if prog in _OWN_PROGRAMS or any(f in own_flatpaks for f in flatpaks) \
            or any(os.path.isabs(exe) and same_path(exe, p) for p in own_paths) \
            or (app_dir and os.path.isabs(exe) and os.path.realpath(exe).startswith(
                os.path.realpath(app_dir).rstrip(os.sep) + os.sep)):
        return EXCLUDE_OWN_APP
    if prog in imported_mod.EMULATOR_STARTERS or _is_emulator_name(prog) \
            or any(_EMULATOR_FLATPAK.search(f) for f in flatpaks) \
            or "/Emulation/tools/" in exe or "/Emulation/roms/" in (sc.get("args") or ""):
        return EXCLUDE_EMULATOR
    if _lutris_call(sc):
        return EXCLUDE_LUTRIS
    for entry in others:
        if getattr(entry, "id", "").startswith(SHORTCUT_PREFIX):
            continue
        if entry.source in ("switch", "wiiu"):
            # launcher and ROM in the call: belongs to the emulator game
            starter, rom = entry.detail.get("starter"), entry.detail.get("rom")
            if rom and rom in (sc.get("args") or ""):
                return EXCLUDE_ASSIGNED
            if starter and os.path.isabs(exe) and os.path.isabs(str(starter)) and same_path(exe, starter):
                return EXCLUDE_EMULATOR
        if _shortcut_matches(entry, [sc]):
            return EXCLUDE_ASSIGNED
    if os.path.isabs(exe) and exe.startswith(_SYSTEM_DIRS) and prog not in _WRAPPERS:
        return EXCLUDE_SYSTEM
    return None


def load_shortcuts(ctx, others=()) -> list[Entry]:
    """Shortcuts that belong to no other entry, as entries (E25). Blocking
    (shortcuts.vdf, config.vdf, the FSR scan per Windows game); does not raise.

    others: entries of the other sources (sources.run_source gives those of the current run)."""
    from . import imported as imported_mod   # helpers for the imported Lutris games (E134)
    shortcuts = shortcut_art(ctx)
    if not shortcuts:
        return []
    others = list(others)
    favorites = favorite_ids(ctx)
    compat = None
    mounts = None
    out: list[Entry] = []
    seen: set[int] = set()
    for sc in shortcuts:
        try:
            if sc["appid"] in seen or shortcut_exclusion(ctx, sc, others):
                continue
            seen.add(sc["appid"])
            if compat is None:
                compat = _compat_tools(ctx)
                mounts = ctx.fsr.mounts()
            exe, start_dir = sc["exe"], sc.get("start_dir") or ""
            windows = exe.lower().endswith((".exe", ".bat", ".msi"))
            # Steam keeps the mapping under the unsigned number of the shortcut
            tool = compat.get(sc["appid"]) or (compat.get(0) if windows else "") or ""
            game_dir = ""
            if os.path.isabs(exe):
                game_dir = imported_mod.game_root(exe, start_dir if os.path.isabs(start_dir) else "",
                                                  mounts, ctx.home)
                if game_dir.startswith(_SYSTEM_DIRS) or same_path(game_dir, ctx.home):
                    game_dir = ""
            scan = ctx.fsr.scan(game_dir) if (windows and game_dir) else None
            tags = fsr_mod.tags_for(scan)
            if tags and not supports_fsr4(tool):
                tags = ["fsr4-needs-cachyos"]
            gameid = shortcut_gameid(sc["appid"])
            title = clean_text(sc["name"], "Shortcut %d" % sc["appid"])
            out.append(Entry(
                id="%s%d" % (SHORTCUT_PREFIX, sc["appid"]), title=title, kind="game", source="steam",
                badge="STEAM", sort_title=sort_title(title),
                available=os.path.exists(exe) if os.path.isabs(exe) else True, installed=True,
                tags=tags, last_played=sc.get("last_played"),
                detail={
                    "shortcut": True, "shortcut_appid": sc["appid"], "gameid": str(gameid),
                    "run_url": "steam://rungameid/%d" % gameid, "exe": exe, "args": sc.get("args") or "",
                    "start_dir": start_dir, "game_dir": game_dir, "compat_tool": tool,
                    "steam_art": {k: v for k, v in sc["grid"].items() if v},
                    "collections": list(sc.get("collections") or []), "fsr": fsr_mod.summary(scan),
                    **({"steam_favorite": True} if sc["appid"] in favorites else {}),
                }))
        except Exception as e:
            ctx.warn("shortcuts: shortcut %s skipped (%s)" % (sc.get("appid"), err_text(e)))
    return out
