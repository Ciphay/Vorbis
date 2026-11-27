"""Library images: where they come from and what is derived from them.

The UI gets ``entry.art = {"tile", "cover", "hero", "logo", "icon"}`` per entry with
addresses ``couch://art/<url-encoded absolute path>`` or ``None``:

    tile   square 512x512 (tile row, grid)              always present
    cover  portrait, at most 640x960 (for the grid)     always present
    cover_full  the same cover at the best size (up to 1440x2160); without a larger source = cover
    hero   16:9 background, 1920 to 3840 wide           always for games, None for apps
    logo   cut-out logo (PNG, trimmed)                  or None -> set the title as text
    icon   klein (bis 256)                                immer vorhanden

Order of the sources, the first with a usable hit wins per image kind:
  1. the user's own choice         <data_dir>/art/<id>/user-<art>.png|jpg
  2. own cache                     <data_dir>/art/<id>/fetch-<art>.*  (from the network, artfetch.py:
                                    Steam, Microsoft Store, GOG, Epic, Battle.net, Nintendo,
                                    SteamGridDB)
  3. Steam's grid folder           via shortcuts.vdf (name, launch command) or the app ID
  4. Steam's librarycache          file names from appinfo (library_assets_full), otherwise patterns
  5. emulator sources              Wii U: meta/iconTex.tga, meta/bootTvTex.tga next to the game
  6. taken over from Lutris (E134) <data_dir>/lutris-import/<slug>/cover|banner|icon.*: the images that the
                                    import copied from Lutris once (detail.imported_art); Lutris'
                                    own folders are never read by the resolver
  7. generated placeholder         placeholder.py

Derived images (tile crop, blurred background, TGA/ICO -> PNG, trimmed
logo) are stored as ``d-<art>-<hash>.jpg|png`` in the entry's folder. The hash contains source, mtime
and size: if the source changes, a new file is created and the old one is removed.

Foreign files (Steam, emulators) and the imported images are only read. Deleting happens exclusively via
``ArtResolver._remove_own_file``: single files in the own, marked folder, never recursive.

No GLib loop, no window. ``resolve`` blocks briefly (warm < 20 ms per entry, cold
0.1–1 s because of the derivations), ``fetch`` blocks for a long time (network): both belong in a thread.

Check:  PYTHONPATH=app COUCH_TEST_ROOT=<scratch> python3 -m couch.library.art --report
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import stat
import struct
import sys
import threading
import time
import unicodedata
from dataclasses import dataclass, field
from urllib.parse import quote, unquote

from PIL import Image, ImageChops, ImageDraw, ImageEnhance, ImageFilter, ImageOps, ImageStat

from .. import jsontext
from . import placeholder
from .model import source_title

KINDS = ("tile", "cover", "hero", "logo", "icon")
# What resolve() delivers: the image kinds plus the cover at full size
OUT_KINDS = KINDS + ("cover_full",)
# Image services whose backgrounds already carry the game's title in the picture (seen on
# real responses on 2026-10-14: Microsoft Store SuperHeroArt of Alan Wake 2, Nintendo images of
# Zelda and Mario Kart). The page then hides logo or title in the hub (art.hero_titled).
TITLED_HERO_SOURCES = frozenset({"msstore", "nintendo"})
FETCH_META = "fetch.json"                 # memo of artfetch: where each loaded image comes from
URL_PREFIX = "couch://art/"
# Part of the hash of every derivation: count up when a recipe changes
RECIPE = 15
MARKER = ".couch-art"
IMPORTED_DIR = "lutris-import"           # in <data_dir>: imported images (imported.ART_DIR, E134)
MEMO_FILE = "memo.json"
DERIVED_PREFIX = "d-"
USER_PREFIX = "user-"
FETCH_PREFIX = "fetch-"
TMP_PREFIX = ".tmp-"
THUMB_PREFIX = "thumb-"
# Only files with these name prefixes are touched by the delete function
OWN_PREFIXES = (DERIVED_PREFIX, FETCH_PREFIX, USER_PREFIX, TMP_PREFIX, THUMB_PREFIX, MEMO_FILE, "fetch.json")
# Preview images for "Choose match" and "Change image": a separate folder next to the entries
PREVIEW_DIR = "_vorschau"
PREVIEW_SIDE = 320
PREVIEW_KEEP = 400                 # this many preview images are kept, the oldest go first
PREVIEW_MAX_PIXELS = 60_000_000
CHOICES_FILE = "choices.json"      # manually chosen matches; survives "Reload images"

TILE_SIZE = 512
COVER_SIZE = (600, 900)
COVER_UI_BOX = (640, 960)          # the cover is not shown larger in the grid, even in 4K
COVER_FULL_BOX = (1440, 2160)
HERO_MIN_W, HERO_MAX_W = 1920, 3840
HERO_BG = (11, 12, 18)    # #0b0c12 = --c-bg in web/css/tokens.css
HERO_KEEP = 0.84          # minimum fraction of the width of a wide hero that the 16:9 background shows (at most 16 % cropped)
LOGO_BOX = (1280, 480)             # in the hub at most about 530x150 reference pixels, double that in 4K
ICON_MAX = 256
USER_MAX_BYTES = 40 * 1024 * 1024

BROWSER_EXT = (".jpg", ".jpeg", ".png", ".webp")
PC_SOURCES = ("steam", "proton", "native", "local", "flatpak")    # flatpak: detected games (E140)
EMU_SOURCES = ("switch", "wiiu")
BADGES = {"steam": "STEAM", "proton": "PROTON", "native": "LINUX", "switch": "SWITCH", "wiiu": "WII U"}

# Other names of the same image kind (Steam prototype: capsule; Steam/Lutris source: wide, coverart, banner)
_ART_ALIASES = {"capsule": "cover", "coverart": "cover", "wide": "header", "banner": "header"}

# Apps: own line icon and the names under which the program installs an icon itself
APP_STYLE = {
    "steam": ("steam", ("steam",)),
    "youtube": ("play", ("rocks.shy.VacuumTube",)),
    "kodi": ("film", ("tv.kodi.Kodi",)),
    "browser": ("globe", ("com.google.Chrome",)),
    "desktop": ("desktop", ()),
    "emudeck": ("handheld", ()),
    "claude": ("terminal", ()),
    "bazaar": ("apps", ("io.github.kolunmi.Bazaar",)),            # E140: icon from /usr/share/icons
}

def art_url(path) -> str | None:
    """Address for the UI. Everything except letters/digits/_.-~ is encoded (including '/')."""
    if not path:
        return None
    return URL_PREFIX + quote(os.path.abspath(os.fspath(path)), safe="")


def art_path(url) -> str | None:
    """Inverse of art_url (for the couch:// handler). None if it is not such an address."""
    if not isinstance(url, str) or not url.startswith(URL_PREFIX):
        return None
    path = unquote(url[len(URL_PREFIX):].split("?", 1)[0].split("#", 1)[0])
    return path if path.startswith("/") else None


def safe_id(entry_id: str) -> str:
    """Folder name for a library ID: readable, without special characters, unique through the hash."""
    readable = re.sub(r"[^A-Za-z0-9.-]+", "_", entry_id).strip("._")[:60] or "eintrag"
    return "%s-%s" % (readable, hashlib.sha1(entry_id.encode("utf-8")).hexdigest()[:8])


def _norm(text: str) -> str:
    # Remove characters like ™ first: NFKD would turn them into the letters "TM"
    text = re.sub(r"[™®©℠]", "", text or "").replace("&", " and ")
    text = unicodedata.normalize("NFKD", text)
    text = "".join(c for c in text if not unicodedata.combining(c))
    return re.sub(r"[^a-z0-9]+", " ", text.lower()).strip()


def _digest(text: str) -> str:
    return hashlib.sha1(text.encode("utf-8", "surrogateescape")).hexdigest()[:12]


def _home(*parts: str) -> str:
    return os.path.join(os.path.expanduser("~"), *parts)


# ====================================================================== Umgebung

@dataclass
class ArtContext:
    """What the core passes in. For standalone runs: ``ArtContext.from_env()``."""
    data_dir: str
    cache_dir: str
    config: object = None                         # Config protocol (get/set/on_change) or None
    steam_roots: tuple = field(default_factory=lambda: (_home(".local/share/Steam"),))
    imported_dir: str = ""                        # empty = <data_dir>/lutris-import (imported images, E134)
    app_icon_roots: tuple = field(default_factory=lambda: (
        "/var/lib/flatpak/exports/share/icons", _home(".local/share/flatpak/exports/share/icons"),
        "/usr/share/icons"))
    online: object = None                         # function -> bool for the network fetch
    fetcher: object = None                        # ready-made artfetch.ArtFetcher (otherwise one is created)
    fetch_sources: object = "all"                 # sources of the self-created fetcher (artsources.ORDER)
    browse_roots: object = None                   # list or function -> list: preview() exists only below them
    log: object = None                            # function(text)

    @classmethod
    def from_env(cls, env=None, **overrides) -> "ArtContext":
        """Locations like couch/paths.py: COUCH_TEST_ROOT redirects data and cache to the test folder."""
        env = os.environ if env is None else env
        root = env.get("COUCH_TEST_ROOT")
        if root:
            data, cache = os.path.join(root, "data"), os.path.join(root, "cache")
        else:
            data = os.path.join(env.get("XDG_DATA_HOME") or _home(".local/share"), "couch")
            cache = os.path.join(env.get("XDG_CACHE_HOME") or _home(".cache"), "couch")
        return cls(data_dir=data, cache_dir=cache, **overrides)


def _ctx_get(ctx, name: str, default=None):
    """Value from the context; ``paths`` may come as a sub-object (ctx.paths.data_dir)."""
    for holder in (ctx, getattr(ctx, "paths", None)):
        if holder is None:
            continue
        value = holder.get(name) if isinstance(holder, dict) else getattr(holder, name, None)
        if value is not None:
            return value
    return default


# ====================================================================== Reading Steam

class _AppInfo:
    """Image names from Steam's appcache/appinfo.vdf (only common/library_assets_full). Read-only."""

    MAGIC_V29 = 0x07564429
    MAGIC_V28 = 0x07564428

    def __init__(self, path: str):
        self.path = path
        self._stamp = None
        self._keys = None
        self._offsets = {}
        self._assets = {}

    def assets(self, appid: int, lang: str = "german") -> dict:
        """{"library_capsule": "hash/library_capsule.jpg", "library_hero_2x": …} or {}."""
        try:
            self._refresh()
            if appid not in self._assets:
                self._assets[appid] = self._read(appid, lang)
            return self._assets[appid]
        except (OSError, ValueError, struct.error, IndexError, KeyError, RecursionError):
            return {}

    def _refresh(self) -> None:
        st = os.stat(self.path)
        stamp = (st.st_mtime_ns, st.st_size)
        if stamp == self._stamp:
            return
        with open(self.path, "rb") as f:
            buf = f.read()
        magic, _universe = struct.unpack_from("<II", buf, 0)
        pos, keys = 8, None
        if magic == self.MAGIC_V29:
            (table_off,) = struct.unpack_from("<q", buf, pos)
            pos += 8
            (count,) = struct.unpack_from("<I", buf, table_off)
            p, keys = table_off + 4, []
            for _ in range(count):
                end = buf.index(b"\0", p)
                keys.append(buf[p:end].decode("utf-8", "replace"))
                p = end + 1
        elif magic != self.MAGIC_V28:
            raise ValueError("appinfo.vdf: unknown format %#x" % magic)
        offsets = {}
        while pos + 8 <= len(buf):
            appid, size = struct.unpack_from("<II", buf, pos)
            if appid == 0:
                break
            # after the size: state, time, token, SHA1, change number, SHA1 = 60 bytes, then the VDF
            offsets[appid] = (pos + 8 + 60, size - 60)
            pos += 8 + size
        self._stamp, self._keys, self._offsets, self._assets = stamp, keys, offsets, {}

    def _read(self, appid: int, lang: str) -> dict:
        if appid not in self._offsets:
            return {}
        off, size = self._offsets[appid]
        with open(self.path, "rb") as f:
            f.seek(off)
            buf = f.read(size)
        data, _ = self._parse(buf, 0, 0)
        info = data.get("appinfo", data)
        # Check types: a text in place of a block otherwise threw AttributeError past the catch in assets()
        common = info.get("common") if isinstance(info, dict) else None
        full = common.get("library_assets_full") if isinstance(common, dict) else None
        out = {}
        for kind, entry in (full.items() if isinstance(full, dict) else ()):
            if not isinstance(entry, dict):
                continue
            for size_key, suffix in (("image", ""), ("image2x", "_2x")):
                imgs = entry.get(size_key)
                if isinstance(imgs, dict) and imgs:
                    name = imgs.get(lang) or imgs.get("english") or next(iter(imgs.values()))
                    if isinstance(name, str):
                        out[kind + suffix] = name
        return out

    def _parse(self, buf: bytes, pos: int, depth: int):
        if depth > 40:
            raise ValueError("appinfo.vdf: zu tief verschachtelt")
        out = {}
        while True:
            t = buf[pos]
            pos += 1
            if t == 0x08:
                return out, pos
            if self._keys is None:
                end = buf.index(b"\0", pos)
                key, pos = buf[pos:end].decode("utf-8", "replace"), end + 1
            else:
                (idx,) = struct.unpack_from("<I", buf, pos)
                pos += 4
                key = self._keys[idx]
            if t == 0x00:
                out[key], pos = self._parse(buf, pos, depth + 1)
            elif t == 0x01:
                end = buf.index(b"\0", pos)
                out[key], pos = buf[pos:end].decode("utf-8", "replace"), end + 1
            elif t in (0x02, 0x03):
                pos += 4
            elif t in (0x07, 0x0A):
                pos += 8
            else:
                raise ValueError("appinfo.vdf: unknown type %#x" % t)


class _SteamFiles:
    """Steam's images and shortcuts from disk. Writes nothing, does not ask the client."""

    GRID_NAME = re.compile(r"^(\d{1,10})(p|_hero|_logo|_icon)?\.(png|jpe?g|webp|ico|tga)$", re.I)
    GRID_KIND = {"": "header", "p": "cover", "_hero": "hero", "_logo": "logo", "_icon": "icon"}
    CACHE_NAMES = {
        "cover": ("library_capsule", ("library_600x900.jpg", "library_capsule.jpg")),
        "hero": ("library_hero", ("library_hero.jpg",)),
        "logo": ("library_logo", ("logo.png",)),
        "header": ("library_header", ("library_header.jpg", "header.jpg")),
    }

    def __init__(self, roots, cache_roots=None):
        self.roots = [r for r in roots if r]
        # Where appcache/librarycache lives; by default the same folders. With the Aurelia, only the one it feeds
        self.cache_roots = self.roots if cache_roots is None else [r for r in cache_roots if r]
        self._lock = threading.RLock()
        self._grid = {}            # folder -> (stamp, {id: {art: path}})
        self._shortcuts = {}       # file -> (stamp, [shortcut])
        self._appinfo = {}

    def _userdata_dirs(self) -> list:
        out = []
        for root in self.roots:
            base = os.path.join(root, "userdata")
            try:
                names = sorted(os.listdir(base))
            except OSError:
                continue
            out.extend(os.path.join(base, n, "config") for n in names if n.isdigit() and n != "0")
        return out

    def grid_dirs(self) -> list:
        return [os.path.join(d, "grid") for d in self._userdata_dirs()]

    def library_cache_dirs(self) -> list:
        return [os.path.join(r, "appcache", "librarycache") for r in self.cache_roots]

    def grid_art(self, ids) -> dict:
        """Images from the grid folder for app or shortcut IDs: {art: path}, first ID wins."""
        out = {}
        with self._lock:
            for folder in self.grid_dirs():
                index = self._grid_index(folder)
                for ident in ids:
                    for kind, path in index.get(int(ident), {}).items():
                        out.setdefault(kind, path)
        return out

    def _grid_index(self, folder: str) -> dict:
        try:
            st = os.stat(folder)
        except OSError:
            return {}
        stamp = st.st_mtime_ns
        cached = self._grid.get(folder)
        if cached and cached[0] == stamp:
            return cached[1]
        index = {}
        try:
            names = sorted(os.listdir(folder))
        except OSError:
            names = []
        for name in names:
            m = self.GRID_NAME.match(name)
            if not m:
                continue                              # among others <id>.json (logo position) and 64-bit names
            kind = self.GRID_KIND[(m.group(2) or "").lower()]
            index.setdefault(int(m.group(1)), {}).setdefault(kind, os.path.join(folder, name))
        self._grid[folder] = (stamp, index)
        return index

    def shortcuts(self) -> list:
        """Non-Steam shortcuts: [{"appid", "name", "norm", "exe", "options"}]."""
        out = []
        with self._lock:
            for conf in self._userdata_dirs():
                out.extend(self._read_shortcuts(os.path.join(conf, "shortcuts.vdf")))
        return out

    def _read_shortcuts(self, path: str) -> list:
        try:
            st = os.stat(path)
        except OSError:
            return []
        stamp = (st.st_mtime_ns, st.st_size)
        cached = self._shortcuts.get(path)
        if cached and cached[0] == stamp:
            return cached[1]
        items = []
        try:
            import vdf
            with open(path, "rb") as f:
                data = vdf.binary_load(f)
            raw = next((v for k, v in data.items() if k.lower() == "shortcuts"), {})
            for sc in raw.values():
                if not isinstance(sc, dict):
                    continue
                low = {k.lower(): v for k, v in sc.items()}
                name = str(low.get("appname") or "")
                exe = str(low.get("exe") or "").strip().strip('"')
                items.append({
                    "appid": int(low.get("appid") or 0) & 0xFFFFFFFF,   # is signed in the file
                    "name": name, "norm": _norm(name), "exe": exe,
                    "options": str(low.get("launchoptions") or ""),
                })
        except Exception:                             # broken file or missing module: then simply without
            items = []
        self._shortcuts[path] = (stamp, items)
        return items

    def assets(self, appid: int) -> dict:
        """Image names per appinfo, otherwise {}."""
        with self._lock:
            for root in self.roots:
                path = os.path.join(root, "appcache", "appinfo.vdf")
                reader = self._appinfo.get(path)
                if reader is None:
                    reader = self._appinfo[path] = _AppInfo(path)
                found = reader.assets(appid)
                if found:
                    return found
        return {}

    def library_cache(self, appid: int, assets: dict | None = None) -> dict:
        """Images from appcache/librarycache/<appid>/: {art: path}."""
        out = {}
        for base in self.library_cache_dirs():
            folder = os.path.join(base, str(int(appid)))
            top, nested = [], []
            try:
                with os.scandir(folder) as it:
                    for e in it:
                        if e.is_dir(follow_symlinks=False):
                            try:
                                with os.scandir(e.path) as sub:
                                    nested.extend((s.name, s.path, s.stat().st_mtime_ns) for s in sub if s.is_file())
                            except OSError:
                                pass
                        elif e.is_file():
                            top.append((e.name, e.path))
            except OSError:
                continue
            for kind, (info_key, fallbacks) in self.CACHE_NAMES.items():
                if kind in out:
                    continue
                wanted = (assets or {}).get(info_key)
                if wanted and os.path.isfile(os.path.join(folder, wanted)):
                    out[kind] = os.path.join(folder, wanted)
                    continue
                for name in fallbacks:
                    hit = next((p for n, p in top if n == name), None)
                    if not hit:
                        # several checksum folders = old and new version: take the youngest
                        newest = sorted((m, p) for n, p, m in nested if n == name)
                        hit = newest[-1][1] if newest else None
                    if hit:
                        out[kind] = hit
                        break
            if "icon" not in out:
                icon = next((p for n, p in top if re.fullmatch(r"[0-9a-f]{40}\.jpg", n)), None)
                if icon:
                    out["icon"] = icon
        return out


# ====================================================================== Derivations (pure, PIL)

def _open(path: str) -> Image.Image:
    """Load the image completely; the file is closed again afterwards (ICO and TGA otherwise keep it open)."""
    with open(path, "rb") as f:
        im = Image.open(f)
        im.load()
    return im


def _rgb(im: Image.Image, background=(14, 16, 20)) -> Image.Image:
    """Without transparency, on a dark ground."""
    if im.mode in ("RGBA", "LA") or (im.mode == "P" and "transparency" in im.info):
        im = im.convert("RGBA")
        base = Image.new("RGB", im.size, background)
        base.paste(im, mask=im.getchannel("A"))
        return base
    return im.convert("RGB")


def _backdrop(im: Image.Image, size, brightness: float = 0.55, blur: float = 0.035) -> Image.Image:
    """Image-filling, blurred and darkened version as the ground for a small image."""
    w, h = size
    small = ImageOps.fit(im, (max(16, w // 8), max(16, h // 8)), Image.BILINEAR, centering=(0.5, 0.4))
    small = small.filter(ImageFilter.GaussianBlur(max(1.5, blur * max(small.size) * 2)))
    small = ImageEnhance.Brightness(ImageEnhance.Color(small).enhance(1.2)).enhance(brightness)
    return placeholder.smooth_upscale(small, size, noise=0.6)


def _paste_sharp(base: Image.Image, img: Image.Image, center) -> None:
    """Puts the sharp image with a soft shadow onto the ground."""
    x, y = round(center[0] - img.width / 2), round(center[1] - img.height / 2)
    if img.width < base.width or img.height < base.height:
        shade = Image.new("L", base.size, 0)
        ImageDraw.Draw(shade).rectangle((x, y + 6, x + img.width, y + img.height + 6), fill=150)
        shade = shade.filter(ImageFilter.GaussianBlur(14))
        base.paste((0, 0, 0), mask=shade)
    base.paste(img, (x, y))


def crop_offset(im: Image.Image) -> float:
    """Position of the square window along the long side: 0 = start, 0.5 = middle, 1 = end.

    A rigidly centered crop often cuts into the lettering of portrait covers (it is
    usually at the top or bottom). So move the window to where most edges are
    (text is rich in edges), do not cut through an edge-rich row, and when in doubt
    take the middle.
    """
    w, h = im.size
    if abs(w - h) <= 2:
        return 0.5
    portrait = h >= w
    n = 96
    gray = im.convert("L")
    gray = gray.resize((max(8, round(n * w / h)), n) if portrait else (n, max(8, round(n * h / w))), Image.BILINEAR)
    edges = gray.filter(ImageFilter.FIND_EDGES)
    edges = edges.crop((1, 1, edges.width - 1, edges.height - 1))       # the image border itself counts as an edge
    strip = edges.resize((1, edges.height) if portrait else (edges.width, 1), Image.BOX)
    rows = list(strip.tobytes())
    count = len(rows)
    win = round(count * min(w, h) / max(w, h))
    span = count - win
    total = float(sum(rows))
    if span <= 0 or total <= 0:
        return 0.5
    mean = total / count
    best, best_at = None, span / 2
    for at in range(span + 1):
        inside = sum(rows[at:at + win]) / total
        cut = 0.0
        for edge in (at, at + win):
            if 0 < edge < count:
                band = rows[max(0, edge - 3):min(count, edge + 3)]
                cut += sum(band) / len(band)
        value = inside - 0.10 * cut / (2 * mean) - 0.04 * abs(at - span / 2) / (span / 2)
        if best is None or value > best:
            best, best_at = value, at
    return best_at / span


def make_tile_crop(im: Image.Image, size: int = TILE_SIZE) -> Image.Image:
    """Square crop: centered, unless a lettering would be cut into by it (crop_offset)."""
    src = _rgb(im)
    at = crop_offset(src)
    centering = (0.5, at) if src.height >= src.width else (at, 0.5)
    return ImageOps.fit(src, (size, size), Image.LANCZOS, centering=centering)


def make_composite(im: Image.Image, size, max_upscale: float = 2.0, center=(0.5, 0.5)) -> Image.Image:
    """Source that is too small or wrongly shaped: blurred ground, the image sharp on it."""
    w, h = size
    src = _rgb(im)
    base = _backdrop(src, size)
    scale = min(w / src.width, h / src.height, max_upscale)
    sharp = src.resize((max(1, round(src.width * scale)), max(1, round(src.height * scale))), Image.LANCZOS)
    _paste_sharp(base, sharp, (w * center[0], h * center[1]))
    return base


def hero_crop_width(size) -> int:
    """Width of the centered 16:9 crop of a source (the measure of its sharpness on the TV)."""
    w, h = size
    return min(w, round(h * 16 / 9))


def _hero_blur_backdrop(scaled: Image.Image, out_w: int, out_h: int) -> Image.Image:
    """Behind the wide hero: the hero itself stretched to the screen height and heavily blurred (the colors at top and bottom follow those
    of the hero, without stripes), which darkens only slightly (up to ~35 % of the interface's background tone) at the screen edges, keeping the hero's color."""
    small = scaled.resize((max(8, out_w // 40), max(8, out_h // 40)), Image.BOX)
    blur = small.resize((out_w, out_h), Image.BICUBIC).filter(ImageFilter.GaussianBlur(max(6.0, out_w / 24)))
    blur = ImageEnhance.Brightness(ImageEnhance.Color(blur).enhance(1.1)).enhance(0.9)
    ramp = Image.linear_gradient("L").resize((out_w, out_h))                     # 0 at the top -> 255 at the bottom
    edge = ImageChops.lighter(ImageOps.invert(ramp), ramp)                       # 255 nas bordas, 0 no meio
    edge = edge.point(lambda v: 0 if v < 190 else min(255, round((v - 190) * 255 / 65)))   # only the ~25 % of each edge
    edge = edge.point(lambda v: round(90 * (v / 255) ** 2 * (3 - 2 * v / 255)))           # smooths; at most ~35 % of the background tone
    return Image.composite(Image.new("RGB", (out_w, out_h), HERO_BG), blur, edge)


def make_hero_sharp(im: Image.Image) -> Image.Image:
    """16:9 background from a real hero: crop, at least 1920 wide, slightly blurred.

    A 1920x620 hero would be enlarged three and a half times in 4K. So scale up once
    cleanly here and blur so far that blocks and edges of the source are not noticeable.
    """
    src = _rgb(im)
    cw = hero_crop_width(src.size)
    if cw / src.width < HERO_KEEP:
        # Very wide hero (Steam's 3.1:1): a 16:9 crop would lose more than 40 % of the sides. Here at most 16 % cropped:
        # the hero fills the center and the top and bottom edges fade to the interface's background tone
        cw = round(src.width * HERO_KEEP)
        out_w = max(HERO_MIN_W, min(HERO_MAX_W, cw))
        out_w -= out_w % 16
        out_h = out_w * 9 // 16
        scale = out_w / cw
        sw, sh = round(src.width * scale), round(src.height * scale)
        scaled = src.resize((sw, sh), Image.LANCZOS).crop(((sw - out_w) // 2, 0, (sw - out_w) // 2 + out_w, sh))
        top = round((out_h - sh) * 0.35)
        out = _hero_blur_backdrop(scaled, out_w, out_h)
        fade = max(8, round(sh * 0.32))                           # wide fade at the top and bottom edges
        mask = Image.new("L", (out_w, sh), 255)
        draw = ImageDraw.Draw(mask)
        for k in range(fade):
            t = (k + 1) / fade
            level = round(255 * t * t * (3 - 2 * t))
            draw.line((0, k, out_w, k), fill=level)
            draw.line((0, sh - 1 - k, out_w, sh - 1 - k), fill=level)
        out.paste(scaled, (0, top), mask)
        to_4k = HERO_MAX_W / cw
        if to_4k > 2.0:
            out = out.filter(ImageFilter.GaussianBlur(min(3.0, 0.9 * (to_4k - 2.0)) * out_w / 1920))
        return out
    out_w = max(HERO_MIN_W, min(HERO_MAX_W, cw))
    out_w -= out_w % 16
    out = ImageOps.fit(src, (out_w, out_w * 9 // 16), Image.LANCZOS, centering=(0.5, 0.35))
    to_4k = HERO_MAX_W / cw
    if to_4k > 2.0:
        out = out.filter(ImageFilter.GaussianBlur(min(3.0, 0.9 * (to_4k - 2.0)) * out_w / 1920))
    return out


def make_hero_ambient(im: Image.Image, size=(HERO_MIN_W, 1080)) -> Image.Image:
    """Background from small material (cover, header, icon): only the color mood now.

    So heavily blurred that no lettering is readable any more (half-readable lettering looks
    broken), and brought to a fixed, dark base brightness: a white cover must not
    make the screen gray, white lettering must stay readable on it.
    """
    small = ImageOps.fit(_rgb(im), (64, 36), Image.BILINEAR, centering=(0.5, 0.35))
    small = small.filter(ImageFilter.GaussianBlur(5.0))         # entspricht rund 300 px in 4K
    small = ImageEnhance.Color(small).enhance(1.3)
    mean = sum(ImageStat.Stat(small.convert("L")).mean) or 1.0
    small = ImageEnhance.Brightness(small).enhance(max(0.22, min(1.0, 52.0 / mean)))
    return placeholder.smooth_upscale(small, size, noise=1.2)


def make_logo(im: Image.Image, box=LOGO_BOX) -> Image.Image | None:
    """Trim a logo to its visible part and shrink it. None = not suitable as a logo."""
    if im.mode != "RGBA":
        if im.mode in ("LA", "PA") or "transparency" in im.info:
            im = im.convert("RGBA")
        else:
            return None                               # an opaque image would be a box over the background
    alpha = im.getchannel("A")
    low, high = alpha.getextrema()
    if low > 250 or high < 16:
        return None
    bbox = alpha.point(lambda a: 255 if a > 10 else 0).getbbox()
    if not bbox:
        return None
    # narrow margin, so that a soft glow around the logo is not cut off hard
    pad = max(2, round(0.006 * max(bbox[2] - bbox[0], bbox[3] - bbox[1])))
    bbox = (max(0, bbox[0] - pad), max(0, bbox[1] - pad), min(im.width, bbox[2] + pad), min(im.height, bbox[3] + pad))
    out = im.crop(bbox)
    out.thumbnail(box, Image.LANCZOS)
    return out


def make_icon(im: Image.Image, max_side: int = ICON_MAX) -> Image.Image:
    out = im.convert("RGBA")
    out.thumbnail((max_side, max_side), Image.LANCZOS)
    return out


def load_program_icon(path: str, size: int = 512) -> Image.Image | None:
    """Load an icon installed by the program (PNG directly, SVG via GdkPixbuf without display)."""
    try:
        if not path.lower().endswith((".svg", ".svgz")):
            return _open(path).convert("RGBA")
        import warnings
        with warnings.catch_warnings():
            warnings.simplefilter("ignore")           # gi reports its own deprecations on first load
            import gi
            gi.require_version("GdkPixbuf", "2.0")
            from gi.repository import GdkPixbuf
        pb = GdkPixbuf.Pixbuf.new_from_file_at_scale(path, size, size, True)
        mode = "RGBA" if pb.get_has_alpha() else "RGB"
        im = Image.frombuffer(mode, (pb.get_width(), pb.get_height()), pb.get_pixels(), "raw", mode,
                              pb.get_rowstride(), 1)
        return im.convert("RGBA")
    except Exception:                                 # missing loader, broken file: then the own icon
        return None


# ====================================================================== Resolver

@dataclass(frozen=True)
class Candidate:
    """A found image file: kind of source, origin, stamp."""
    kind: str        # tile | cover | hero | background | header | logo | icon
    source: str      # user | cache | steam-grid | steam-cache | emulator | imported (from Lutris, E134) | flatpak (E140)
    path: str
    mtime_ns: int
    size: int


@dataclass
class Choice:
    """What was chosen for an image kind (goes into the memo and the report)."""
    kind: str
    source: str              # like Candidate.source, plus placeholder | app-icon | app-symbol | none
    mode: str                # direct | crop | composite | sharp | ambient | trim | convert | mini | placeholder | app | none
    src: str | None = None   # Vorlage
    out: str | None = None   # finished file (with direct = source)
    dims: tuple | None = None
    good: bool = False       # good enough: no reason to look for better on the network
    pending: bool = False    # only in trial run: file would only be created


class ArtError(Exception):
    """Error on own choice or cleanup. message is a German sentence for the UI."""

    def __init__(self, message: str):
        super().__init__(message)
        self.message = message


class ArtResolver:
    """Resolves the images of an entry. See the module header.

    ctx: ArtContext or an object with data_dir, cache_dir (also as ctx.paths.*), optional
    config, steam_roots, imported_dir, app_icon_roots, online, fetcher, log.
    """

    def __init__(self, ctx):
        self.ctx = ctx
        if not _ctx_get(ctx, "data_dir") or not _ctx_get(ctx, "cache_dir"):
            raise ValueError("ArtResolver needs data_dir and cache_dir")
        # Resolved paths (/home is a symlink to /var/home): so that all addresses look the same,
        # no matter in which spelling a source delivers its paths
        self.data_dir = os.path.realpath(os.fspath(_ctx_get(ctx, "data_dir")))
        self.cache_dir = os.path.realpath(os.fspath(_ctx_get(ctx, "cache_dir")))
        self.art_root = os.path.join(self.data_dir, "art")
        self.config = _ctx_get(ctx, "config")
        default = ArtContext(self.data_dir, self.cache_dir)
        # E134: the images copied once from Lutris (library/lutris_import.copy_art); Lutris itself never
        self.imported_dir = os.path.realpath(os.fspath(_ctx_get(ctx, "imported_dir", "")
                                                       or os.path.join(self.data_dir, IMPORTED_DIR)))
        self.app_icon_roots = tuple(_ctx_get(ctx, "app_icon_roots", default.app_icon_roots))
        # Nothing from the original Steam client (grid folder, librarycache, appinfo.vdf, shortcuts.vdf): the images are the ones Aurelia's list
        # carries (kept in its own folder, in Steam's layout) and what is fetched from the network
        cache_roots: tuple = ()
        try:
            from . import aurelia as _aurelia
            if _aurelia.backend_wanted(ctx):
                cache_roots = (_aurelia.art_root(ctx),)
        except Exception:
            pass
        self.steam = _SteamFiles((), cache_roots)
        self._log = _ctx_get(ctx, "log") or (lambda text: None)
        self._fetcher = _ctx_get(ctx, "fetcher")
        self._online = _ctx_get(ctx, "online")
        self._fetch_sources = _ctx_get(ctx, "fetch_sources", "all")
        self._browse_roots = _ctx_get(ctx, "browse_roots")
        self._build_lock = threading.RLock()
        self._probe_cache = {}
        self._choices = {}                 # entry.id -> {art: Choice} from the last resolve
        self.stats = {"warm": 0, "cold": 0, "derived": 0, "removed": 0}

    # ------------------------------------------------------------------ public

    def resolve(self, entry, steam_shortcut_art=None, dry_run: bool = False) -> dict:
        """Images of an entry: {"tile", "cover", "cover_full", "hero", "logo", "icon"} ->
        couch://art/… | None. cover is the version for the grid (at most 640x960), cover_full
        the same image at the best size.

        Local sources only. BLOCKING: warm (memo matches) a few stat calls, cold the
        missing derivations are created with PIL (0.1–1 s). May run for all entries one after another,
        but not in the main loop.

        steam_shortcut_art: None = look for the shortcut yourself (shortcuts.vdf + grid folder);
        a dict {"cover"|"capsule", "header"|"wide", "hero", "logo", "icon": path|None} = take exactly
        these images as the "Steam grid" source. Also fits the result of
        steam.match_shortcut(entry, shortcuts) (dict with "grid") or its ["grid"].
        An empty dict means: no shortcut, and do not look for one yourself either.
        dry_run: write nothing, only plan (for the report).
        """
        choices = self._resolve(entry, steam_shortcut_art, dry_run)
        out = {kind: art_url(choices[kind].out) if choices[kind].out else None for kind in OUT_KINDS}
        # Two flags for the page (not addresses): generated placeholders carry brand and title
        # in the image already, the page then puts no brand of its own over it; a background with
        # lettering needs no logo over it
        out["generated"] = [kind for kind in OUT_KINDS
                            if choices[kind].out and choices[kind].source == "placeholder"]
        out["hero_titled"] = self._hero_titled(entry, choices["hero"])
        return out

    def _hero_titled(self, entry, choice) -> bool:
        """Does the background come from a service whose images carry the lettering? Only for
        loaded images (source cache, file fetch-<art>) and only according to the fetch's memo."""
        if choice is None or choice.source != "cache" or not choice.src or choice.mode == "ambient":
            return False
        name = os.path.basename(choice.src)
        if not name.startswith(FETCH_PREFIX):
            return False
        kind = os.path.splitext(name[len(FETCH_PREFIX):])[0]
        try:
            with open(os.path.join(self.entry_dir(entry.id), FETCH_META), encoding="utf-8") as f:
                meta = json.load(f)
            origin = (meta.get("origin") or {}).get(kind) or {}
        except (OSError, ValueError, AttributeError):
            return False
        return isinstance(origin, dict) and origin.get("source") in TITLED_HERO_SOURCES

    def describe(self, entry, steam_shortcut_art=None, dry_run: bool = False) -> dict:
        """Like resolve, but verbose: {art: {"source", "mode", "src", "file", "dims", "good", "pending"}}."""
        choices = self._resolve(entry, steam_shortcut_art, dry_run)
        return {k: {"source": c.source, "mode": c.mode, "src": c.src, "file": c.out,
                    "dims": list(c.dims) if c.dims else None, "good": c.good, "pending": c.pending}
                for k, c in choices.items()}

    def wants_fetch(self, entry) -> bool:
        """Is a network fetch worthwhile? Fast (only memo and artfetch.json), no network."""
        if not self._fetchable(entry):
            return False
        fetcher = self._get_fetcher()
        system = self._system(entry)
        if not fetcher.enabled() or not fetcher.is_online() or fetcher.blocked(entry.id, system) > 0:
            return False
        missing = self.missing_kinds(entry)
        # The "new source" exception (E97) applies only to one that carries a missing image kind (E99)
        if not missing or fetcher.blocked(entry.id, system, missing) > 0:
            return False
        # only if a responsible source carries at least one of the missing image kinds
        return any(set(missing) & set(src.kinds) for src in fetcher.sources_for(self._system(entry)))

    def missing_kinds(self, entry) -> list:
        """Image kinds for which only a stopgap exists: subset of ["cover", "hero", "logo", "tile"].

        "tile" only for Switch and Wii U games, as long as the tile is a crop of the
        cover (Nintendo has the square version)."""
        choices = self._choices.get(entry.id) or self._resolve(entry, None, False)
        out = [k for k in ("cover", "hero") if not choices[k].good]
        if choices["logo"].out is None:
            out.append("logo")
        if self._system(entry) and choices["tile"].source not in ("user", "cache"):
            out.append("tile")
        return out

    def fetch(self, entry, kinds=None, force: bool = False) -> bool:
        """Fetch better images from the network. BLOCKING (several requests, seconds to minutes).

        The sources are tried in turn (PC: Steam, Microsoft Store, GOG, Epic,
        SteamGridDB; Switch and Wii U: Nintendo, SteamGridDB); per image kind the first with
        a sufficiently large image wins. Only a safe match is accepted. If the user
        chose a match by hand (fetch_candidate), exactly that one is loaded again.
        Return True = new files are in the cache; afterwards call ``resolve(entry)`` again
        and notify the UI. False = nothing fetched (off, no network,
        lockout period, no safe match, error).
        """
        return bool(self.fetch_detail(entry, kinds, force).get("ok"))

    def fetch_detail(self, entry, kinds=None, force: bool = False) -> dict:
        """Like fetch, with the fetcher's full result: {"ok", "status", "reason", "files",
        "source", "sources", "tried", "name", "score", "appid"}. BLOCKING."""
        blank = {"ok": False, "status": "skip", "reason": "", "files": {}, "source": "", "name": "", "score": 0.0}
        if not self._fetchable(entry):
            return {**blank, "reason": "not a game"}
        fetcher = self._get_fetcher()
        if not fetcher.sources_for(self._system(entry)):
            return {**blank, "reason": "no source for this kind of entry"}
        kinds = tuple(kinds) if kinds else tuple(self.missing_kinds(entry))
        if not kinds and not fetcher.choice(entry.id):
            return {**blank, "reason": "Images are fine"}
        dest = self._ensure_entry_dir(entry.id)
        if dest is None:
            return {**blank, "status": "error", "reason": "Cache not usable"}
        return fetcher.fetch_entry(entry.id, self._query(entry), dest, kinds, have=self._have(entry), force=force)

    def candidates(self, entry, query: str | None = None) -> list:
        """Candidates for "Choose match". BLOCKING (network, a few seconds).

        query replaces the entry's search terms (own search). Return per candidate:
        {"source", "label", "ref", "name", "thumb": couch://art/… | None, "kinds": [..],
        "score": float, "safe": bool}; the safe match of a source comes first. The
        preview images are already in the cache: the UI needs no network.
        Empty list = off, no network or nothing found."""
        if not self._fetchable(entry):
            return []
        folder = self._preview_dir()
        rows = self._get_fetcher().candidates(entry.id, self._query(entry), query, thumb_dir=folder)
        for row in rows:
            row["thumb"] = art_url(row["thumb"]) if row.get("thumb") else None
        self._prune_previews()
        return rows

    def fetch_candidate(self, entry, candidate: dict) -> bool:
        """Take over one candidate from ``candidates``. BLOCKING. The choice is remembered per entry
        and also applies after "Reload images" (clear_cache + fetch), until clear_choice
        takes it back. True = new files are in the cache."""
        return bool(self.fetch_candidate_detail(entry, candidate).get("ok"))

    def fetch_candidate_detail(self, entry, candidate: dict) -> dict:
        blank = {"ok": False, "status": "skip", "reason": "", "files": {}, "source": "", "name": "", "score": 0.0}
        if not self._fetchable(entry) or not isinstance(candidate, dict):
            return {**blank, "reason": "not a game"}
        dest = self._ensure_entry_dir(entry.id)
        if dest is None:
            return {**blank, "status": "error", "reason": "Cache not usable"}
        return self._get_fetcher().fetch_candidate(entry.id, candidate, dest)

    def choice(self, entry_id: str) -> dict | None:
        """The match chosen by hand: {"source", "ref", "name", "time"} or None. Fast."""
        got = self._get_fetcher().choice(entry_id)
        return {k: got.get(k) for k in ("source", "ref", "name", "time")} if got else None

    def clear_choice(self, entry_id: str) -> bool:
        """Take back the remembered match choice (afterwards fetch searches by itself again)."""
        return self._get_fetcher().forget_choice(entry_id)

    def forget_fetch(self, entry_id: str) -> None:
        """Delete only the note in artfetch.json (lockout period after "no match"), loaded images
        and a remembered match choice stay: after a rename (E90/E99) the next fetch searches
        with the new name. Writes artfetch.json: call in the images thread."""
        try:
            self._get_fetcher().forget(entry_id)
        except OSError as exc:
            self._log("art: note for %s not deleted: %s" % (entry_id, exc))

    def preview(self, path: str) -> str | None:
        """Small preview image of an own file for the image selection: couch://art/… or None.

        Only for files under the browse roots (ctx.browse_roots), only real images according to
        PIL, at most 40 MB. BLOCKING (10 to 200 ms per image; a second call is warm)."""
        try:
            if not path or not os.path.isabs(str(path)):
                return None
            real = os.path.realpath(str(path))
            roots = self._browse_roots() if callable(self._browse_roots) else (self._browse_roots or ())
            if not any(real.startswith(os.path.realpath(str(r)).rstrip(os.sep) + os.sep) for r in roots):
                return None
            st = os.stat(real)
            if not stat.S_ISREG(st.st_mode) or not 0 < st.st_size <= USER_MAX_BYTES:
                return None
            folder = self._preview_dir()
            if folder is None:
                return None
            name = "%s%s.jpg" % (THUMB_PREFIX, _digest("%s|%d|%d" % (real, st.st_mtime_ns, st.st_size)))
            out = os.path.join(folder, name)
            if os.path.isfile(out):
                return art_url(out)
            with Image.open(real) as probe:
                w, h = probe.size
                if w < 1 or h < 1 or w * h > PREVIEW_MAX_PIXELS:
                    return None
                probe.verify()
            with open(real, "rb") as f:
                im = Image.open(f)
                im.draft("RGB", (PREVIEW_SIDE * 2, PREVIEW_SIDE * 2))
                small = _rgb(im)
                small.thumbnail((PREVIEW_SIDE, PREVIEW_SIDE), Image.LANCZOS)
            placeholder.save_image(small, out, quality=85)
            self._prune_previews()
            return art_url(out)
        except Exception:                             # no image, no access, broken: then no preview
            return None

    def set_user_art(self, entry_id: str, kind: str, source_path: str) -> str:
        """Take over an image file chosen by the user (copy into the cache). BLOCKING.

        kind: tile | cover | hero | logo | icon. JPEG and PNG are copied unchanged, others
        (WebP, TGA, BMP, ICO …) become PNG. Return: path of the copy. ArtError with German text.
        """
        if kind not in KINDS:
            raise ArtError("This image type doesn't exist.")
        try:
            size = os.path.getsize(source_path)
            if size > USER_MAX_BYTES:
                raise ArtError("The image is too large (40 MB max).")
            with Image.open(source_path) as probe:
                fmt = probe.format
                probe.verify()
        except ArtError:
            raise
        except Exception:
            raise ArtError("The file isn't a readable image.") from None
        folder = self._ensure_entry_dir(entry_id)
        if folder is None:
            raise ArtError("The image folder can't be used.")
        ext = {"JPEG": ".jpg", "PNG": ".png"}.get(fmt, ".png")
        final = os.path.join(folder, USER_PREFIX + kind + ext)
        tmp = os.path.join(folder, "%s%d-user-%s" % (TMP_PREFIX, os.getpid(), kind))
        try:
            if fmt in ("JPEG", "PNG"):
                with open(source_path, "rb") as src, open(tmp, "wb") as dst:
                    while True:
                        block = src.read(1 << 20)
                        if not block:
                            break
                        dst.write(block)
            else:
                _open(source_path).convert("RGBA").save(tmp, "PNG")
            os.replace(tmp, final)
        except OSError:
            raise ArtError("The image couldn't be saved.") from None
        finally:
            self._remove_own_file(folder, os.path.basename(tmp))
        for other in (".jpg", ".png", ".jpeg", ".webp"):
            if other != ext:
                self._remove_own_file(folder, USER_PREFIX + kind + other)
        return final

    def clear_user_art(self, entry_id: str, kind: str | None = None) -> int:
        """Take back own choice (one image kind or all). Return: number of removed files."""
        folder = self.entry_dir(entry_id)
        removed = 0
        for name in self._listdir(folder):
            if name.startswith(USER_PREFIX) and (kind is None or name.startswith(USER_PREFIX + kind + ".")):
                removed += self._remove_own_file(folder, name)
        return removed

    def clear_cache(self, entry_id: str, include_user: bool = False, reset_fetch: bool = True) -> int:
        """Abgeleitete und heruntergeladene Bilder eines Eintrags entfernen.

        The user's own choice stays (except include_user). reset_fetch also deletes the
        note in artfetch.json, so that a new fetch is allowed immediately.
        Return: number of removed files. Removes only single files in the entry's folder.
        """
        folder = self.entry_dir(entry_id)
        removed = 0
        with self._build_lock:
            for name in self._listdir(folder):
                if name.startswith(USER_PREFIX) and not include_user:
                    continue
                removed += self._remove_own_file(folder, name)
            self._choices.pop(entry_id, None)
            try:
                if not os.path.islink(folder):
                    os.rmdir(folder)                  # only if empty; never recursive
            except OSError:
                pass
        if reset_fetch:
            try:
                self._get_fetcher().forget(entry_id)
            except OSError:
                pass
        return removed

    def art_roots(self) -> list:
        """Folders from which resolve() passes files on unchanged (for paths.art_roots()).

        All are under <data_dir>/art, the Steam roots and the folder of the imported images (E134). Images
        from elsewhere (icon folder, game folder) are never reported directly, but converted.
        """
        roots = [self.art_root, self.imported_dir]
        roots += self.steam.grid_dirs() + self.steam.library_cache_dirs()
        seen, out = set(), []
        for root in roots:
            real = os.path.realpath(root)
            if real not in seen:
                seen.add(real)
                out.append(real)
        return out

    def _servable(self, path: str) -> bool:
        real = os.path.realpath(path)
        for root in [self.art_root, self.imported_dir] + list(self.steam.roots):
            base = os.path.realpath(root).rstrip(os.sep) + os.sep
            if real.startswith(base):
                return True
        return False

    def entry_dir(self, entry_id: str) -> str:
        return os.path.join(self.art_root, safe_id(entry_id))

    # ------------------------------------------------------------------ Ablauf

    def _resolve(self, entry, shortcut_art, dry_run: bool) -> dict:
        folder = self.entry_dir(entry.id)
        cands, extra_key = self._candidates(entry, shortcut_art, folder)
        key = self._memo_key(entry, cands, extra_key)
        memo = self._load_memo(folder)
        if memo and memo.get("key") != key and not getattr(entry, "available", True) \
                and getattr(entry, "source", "") != "steam":
            # Volume missing: the sources are just not there right now. Keep the last good state
            # (not for Steam: there the images come from local files, not from a missing volume)
            key = memo.get("key")
        if memo and memo.get("key") == key:
            choices = self._choices_from_memo(memo)
            if choices and all(c.out is None or os.path.isfile(c.out) for c in choices.values()):
                self.stats["warm"] += 1
                self._choices[entry.id] = choices
                return choices
        with self._build_lock:
            self.stats["cold"] += 1
            usable = folder if (dry_run or self._ensure_entry_dir(entry.id)) else None
            choices = self._build(entry, cands, usable, dry_run)
            if not dry_run and usable:
                self._cleanup(folder, choices)
                self._save_memo(folder, key, choices)
            if not dry_run:
                self._choices[entry.id] = choices
        return choices

    def _memo_key(self, entry, cands, extra_key: str) -> str:
        parts = [str(RECIPE), str(placeholder.RECIPE), entry.id, entry.title or "", self._badge(entry),
                 getattr(entry, "kind", "game"), getattr(entry, "source", ""), extra_key]
        parts += ["%s|%s|%s|%d|%d" % (c.kind, c.source, c.path, c.mtime_ns, c.size) for c in cands]
        return hashlib.sha1("\n".join(parts).encode("utf-8", "surrogateescape")).hexdigest()

    def _load_memo(self, folder: str) -> dict | None:
        try:
            with open(os.path.join(folder, MEMO_FILE), encoding="utf-8") as f:
                memo = json.load(f)
            return memo if isinstance(memo, dict) else None
        except (OSError, ValueError):
            return None

    def _save_memo(self, folder: str, key: str, choices: dict) -> None:
        data = {"key": key, "choices": {k: [c.source, c.mode, c.src, c.out, c.dims, c.good] for k, c in choices.items()}}
        tmp = os.path.join(folder, "%s%d-memo" % (TMP_PREFIX, os.getpid()))
        try:
            with open(tmp, "w", encoding="utf-8") as f:
                f.write(jsontext.dumps(data))
            os.replace(tmp, os.path.join(folder, MEMO_FILE))
        except OSError as exc:
            self._log("art: note not written: %s" % exc)

    @staticmethod
    def _choices_from_memo(memo: dict) -> dict | None:
        try:
            out = {}
            for kind in OUT_KINDS:
                source, mode, src, dest, dims, good = memo["choices"][kind]
                out[kind] = Choice(kind, source, mode, src, dest, tuple(dims) if dims else None, bool(good))
            return out
        except (KeyError, TypeError, ValueError):
            return None

    # ------------------------------------------------------------------ Collecting sources

    def _candidates(self, entry, shortcut_art, folder: str):
        """All existing sources in the order of the sources. Only stat calls, no decoding."""
        out, seen = [], set()

        def add(kind, source, path):
            if not path or not isinstance(path, str):
                return
            path = os.path.realpath(path)             # one spelling per file; symlinks count as their target
            if (kind, path) in seen:
                return
            seen.add((kind, path))
            try:
                st = os.stat(path)
            except OSError:
                return
            if stat.S_ISREG(st.st_mode) and st.st_size > 0:
                out.append(Candidate(kind, source, path, st.st_mtime_ns, st.st_size))

        own = set(self._listdir(folder)) if not os.path.islink(folder) else set()
        for kind in KINDS:                                              # 1. own choice
            for ext in (".png", ".jpg", ".jpeg", ".webp"):
                if USER_PREFIX + kind + ext in own:
                    add(kind, "user", os.path.join(folder, USER_PREFIX + kind + ext))
        for kind in ("tile", "cover", "hero", "background", "header", "logo", "icon"):   # 2. Zwischenspeicher
            for ext in (".jpg", ".png"):
                if FETCH_PREFIX + kind + ext in own:
                    add(kind, "cache", os.path.join(folder, FETCH_PREFIX + kind + ext))
        if getattr(entry, "kind", "game") == "app":
            symbol, icon = self._app_style(entry)
            stamp = ""
            if icon:
                try:
                    st = os.stat(icon)
                    stamp = "%s|%d|%d" % (icon, st.st_mtime_ns, st.st_size)
                except OSError:
                    stamp = ""
            return out, "app|%s|%s" % (symbol, stamp)

        appid = self._steam_appid(entry)
        if shortcut_art is not None:                                    # 3. Steam grid
            given = dict(shortcut_art)
            given = dict(given["grid"]) if isinstance(given.get("grid"), dict) else given
            grid = {_ART_ALIASES.get(k, k): v for k, v in given.items()}
        elif appid:
            grid = self.steam.grid_art([appid])
        else:
            grid = self.steam.grid_art(self._shortcut_ids(entry))
        for kind in ("cover", "header", "hero", "logo", "icon"):
            add(kind, "steam-grid", grid.get(kind))
        if appid:                                                       # 4. librarycache
            cache = self.steam.library_cache(appid, self._steam_assets(entry, appid))
            for kind in ("cover", "header", "hero", "logo", "icon"):
                add(kind, "steam-cache", cache.get(kind))
            # What the Steam source has already found (detail.steam_art) counts as the same source
            hint = self._detail(entry, "steam_art")
            for key, path in (hint.items() if isinstance(hint, dict) else ()):
                if _ART_ALIASES.get(key, key) in ("cover", "header", "hero", "logo", "icon"):
                    add(_ART_ALIASES.get(key, key), "steam-cache", path)
        if getattr(entry, "source", "") == "flatpak":                  # E140: icon of a Flatpak game
            add("icon", "flatpak", self._detail(entry, "icon_png"))
        meta = self._wiiu_meta_dir(entry)                               # 5. emulator sources
        if meta:
            add("icon", "emulator", os.path.join(meta, "iconTex.tga"))
            add("background", "emulator", os.path.join(meta, "bootTvTex.tga"))
        slug = self._lutris_slug(entry)                                 # 6. taken over from Lutris (E134)
        if slug:
            from .imported import art_folder
            folder = os.path.join(self.imported_dir, art_folder(slug))
            for kind, name in (("cover", "cover"), ("header", "banner")):
                for ext in (".jpg", ".png"):
                    add(kind, "imported", os.path.join(folder, name + ext))
            add("icon", "imported", os.path.join(folder, "icon.png"))
        # What the import copied (detail.imported_art), only from the own folder: an old path in
        # Lutris' folders (detail.lutris_art from library-cache.json from before E134) is never read
        hint = self._detail(entry, "imported_art")
        base = self.imported_dir.rstrip(os.sep) + os.sep
        for key, path in (hint.items() if isinstance(hint, dict) else ()):
            kind = _ART_ALIASES.get(key, key)
            if kind in ("cover", "header", "icon") and isinstance(path, str) \
                    and os.path.realpath(path).startswith(base):
                add(kind, "imported", path)
        return out, ""

    @staticmethod
    def _detail(entry, *names):
        detail = getattr(entry, "detail", None) or {}
        for name in names:
            value = detail.get(name)
            if value not in (None, ""):
                return value
        return None

    def _store_appid(self, entry) -> int | None:
        """App ID in the Steam store. Shortcuts (steam:shortcut:<id>) have their own number,
        which the store does not know: for them, as for any foreign game, the title is searched."""
        m = re.fullmatch(r"steam:(\d+)", entry.id)
        value = int(m.group(1)) if m else None
        return value if value is not None and value < 2 ** 31 else None   # Aurelia shortcuts (id >= 2**31): search by title

    def _system(self, entry) -> str | None:
        source = getattr(entry, "source", "")
        return source if source in EMU_SOURCES else None

    def _query(self, entry) -> dict:
        """What the sources need to know about the entry: search terms, system, Steam number."""
        from .artsources import match
        names = [entry.title]
        if source_title(entry) != entry.title:           # renamed (E90): the old name searches too
            names.append(source_title(entry))
        folder = self._detail(entry, "game_dir", "install_dir")
        if folder and not self._system(entry):
            names.append(os.path.basename(str(folder).rstrip(os.sep)))
        rom = self._detail(entry, "rom")
        if rom and self._system(entry) == "switch":
            names.append(os.path.splitext(os.path.basename(str(rom)))[0])
        slug = self._lutris_slug(entry)
        if slug:
            names.append(slug.replace("-", " "))
        # Folder and ROM names in broken encoding: as a search term they made requests fail
        from .sources import clean_text
        names = [clean_text(n) for n in names]
        query = {"title": entry.title or "", "terms": match.search_terms(*names), "system": self._system(entry),
                 "appid": self._store_appid(entry), "extra_names": None}
        if query["appid"]:
            # Names of the double-size versions from Steam's appinfo: for the logo (which GetItems does not
            # name) and as a replacement if the store returns nothing for this app
            assets = self._steam_assets(entry, query["appid"])
            query["extra_names"] = {
                kind: [n for n in (assets.get(key + "_2x"), assets.get(key)) if n]
                for kind, key in (("logo", "library_logo"), ("cover", "library_capsule"), ("hero", "library_hero"))}
        return query

    def _have(self, entry) -> dict:
        """Size of the sources that are already chosen locally: smaller ones from the network do not replace them."""
        choices = self._choices.get(entry.id) or {}
        return {kind: tuple(c.dims) for kind, c in choices.items()
                if kind in ("cover", "hero", "logo") and c.dims and c.source not in ("placeholder", "none")
                and (kind != "hero" or c.mode != "ambient")}

    def _steam_appid(self, entry) -> int | None:
        if getattr(entry, "source", "") != "steam" and not entry.id.startswith("steam:"):
            return None
        m = re.fullmatch(r"steam:(\d+)", entry.id)
        value = m.group(1) if m else self._detail(entry, "appid")
        try:
            number = int(value) if value is not None else None
        except (TypeError, ValueError):
            return None
        return number if number is not None and number < 2 ** 31 else None

    def _steam_assets(self, entry, appid: int) -> dict:
        given = self._detail(entry, "library_assets")
        return given if isinstance(given, dict) else self.steam.assets(appid)

    def _lutris_slug(self, entry) -> str | None:
        if entry.id.startswith("lutris:"):
            return entry.id.split(":", 1)[1] or None
        slug = self._detail(entry, "slug", "lutris_slug")
        return str(slug) if slug else None

    def _wiiu_meta_dir(self, entry) -> str | None:
        if getattr(entry, "source", "") != "wiiu":
            return None
        base = self._detail(entry, "game_dir")
        if not base:
            rom = self._detail(entry, "rom", "file", "path", "rom_path")
            if not rom:
                return None
            rom = str(rom)
            base = rom if os.path.isdir(rom) else os.path.dirname(rom)
            if os.path.basename(base) == "code":       # <game>/code/<name>.rpx
                base = os.path.dirname(base)
        meta = os.path.join(str(base), "meta")
        return meta if os.path.isdir(meta) else None

    def _shortcut_ids(self, entry) -> list:
        """IDs of the Steam shortcuts that belong to this entry: safe matches first.

        Safe = launch command matches (lutris-steam-launch <slug>, lutris:rungameid/<id>, ROM path,
        same exe). Otherwise only the exactly same name after normalization counts.
        """
        title = _norm(source_title(entry))      # Steam knows the source's name, not the own one (E90)
        slug = self._lutris_slug(entry)
        lutris_id = self._detail(entry, "lutris_id", "pga_id")
        rom = self._detail(entry, "rom", "file", "path", "rom_path")
        exe = self._detail(entry, "exe_path", "exe")
        exe_real = os.path.realpath(str(exe)) if exe and os.path.isabs(str(exe)) else None
        strong, by_name = [], []
        for sc in self.steam.shortcuts():
            opts = sc["options"]
            words = opts.split()
            hit = False
            if slug and os.path.basename(sc["exe"]) == "lutris-steam-launch" and words[:1] == [slug]:
                hit = True
            elif slug and re.search(r"lutris:rungame/%s(?![\w-])" % re.escape(slug), opts):
                hit = True
            elif lutris_id is not None and re.search(r"lutris:rungameid/%s(?!\d)" % re.escape(str(lutris_id)), opts):
                hit = True
            elif rom and str(rom) in opts:
                hit = True
            elif exe_real and sc["exe"] and os.path.realpath(sc["exe"]) == exe_real:
                hit = True
            if hit:
                strong.append(sc["appid"])
            elif title and sc["norm"] == title:
                by_name.append(sc["appid"])
        return strong + by_name

    def _app_style(self, entry):
        """(icon name, path of the icon installed by the program or None)."""
        key = self._detail(entry, "app") or (entry.id.split(":", 1)[1] if ":" in entry.id else entry.id)
        symbol, names = APP_STYLE.get(str(key), ("apps", ()))
        symbol = self._detail(entry, "symbol") or symbol
        # E140: detected Flatpaks bring their best icon as a path (library/flatpaks.find_icons)
        found = self._detail(entry, "icon")
        if isinstance(found, str) and os.path.isabs(found) and os.path.isfile(found):
            return symbol, found
        given = self._detail(entry, "icon_name", "flatpak", "app_id")
        if given:
            names = tuple(given) if isinstance(given, (list, tuple)) else (str(given),)
        for name in names:
            for root in self.app_icon_roots:
                for sub, ext in (("512x512", ".png"), ("256x256", ".png"), ("scalable", ".svg"), ("128x128", ".png")):
                    path = os.path.join(root, "hicolor", sub, "apps", name + ext)
                    if os.path.isfile(path):
                        return symbol, path
        return symbol, None

    def _badge(self, entry) -> str:
        return getattr(entry, "badge", "") or BADGES.get(getattr(entry, "source", ""), "")

    # ------------------------------------------------------------------ Selection and derivation

    def _probe(self, cand: Candidate):
        """(width, height) of the source or None if it cannot be opened. Reads only the header."""
        key = (cand.path, cand.mtime_ns, cand.size)
        if key not in self._probe_cache:
            try:
                with Image.open(cand.path) as im:
                    self._probe_cache[key] = im.size
            except Exception:                         # PIL raises different things depending on the damage
                self._probe_cache[key] = None
            if len(self._probe_cache) > 4000:
                self._probe_cache.clear()
        return self._probe_cache[key]

    def _derive(self, folder, kind, mode, cand, ext, make, dry_run, extra: str = "", quality: int = 92) -> str | None:
        """Creates (if necessary) the derivation of a source. Return path or None on failure."""
        if folder is None:
            return None
        # Hash from recipe, source, mtime and size: if the source changes, a new file is created
        ident = "|".join((str(RECIPE), kind, mode, cand.path, str(cand.mtime_ns), str(cand.size), extra))
        out = os.path.join(folder, "%s%s-%s%s" % (DERIVED_PREFIX, kind, _digest(ident), ext))
        if os.path.isfile(out) or dry_run:
            return out
        try:
            img = make(_open(cand.path))
            if img is None:
                return None
            placeholder.save_image(img, out, quality=quality)
            self.stats["derived"] += 1
            return out
        except Exception as exc:                      # a broken source must not hold up the library
            self._log("art: deriving %s from %s failed: %s" % (kind, cand.path, exc))
            return None

    def _generated(self, folder, kind, ident: str, ext, make, dry_run) -> str | None:
        """Creates (if necessary) an image without a source (placeholder, app tile)."""
        if folder is None:
            return None
        digest = _digest("%d|%d|%s|%s" % (RECIPE, placeholder.RECIPE, kind, ident))
        out = os.path.join(folder, "%s%s-%s%s" % (DERIVED_PREFIX, kind, digest, ext))
        if os.path.isfile(out) or dry_run:
            return out
        try:
            make(out)
            self.stats["derived"] += 1
            return out
        except Exception as exc:
            self._log("art: placeholder %s failed: %s" % (kind, exc))
            return None

    def _build(self, entry, cands, folder, dry_run: bool) -> dict:
        sized = [(c, self._probe(c)) for c in cands]
        sized = [(c, d) for c, d in sized if d and min(d) >= 16]
        is_app = getattr(entry, "kind", "game") == "app"
        choices = {}

        def done(kind, source, mode, src, out, dims, good=False):
            pending = bool(dry_run and out and mode != "direct" and not os.path.isfile(out))
            choices[kind] = Choice(kind, source, mode, src, out, dims, good, pending)
            return True

        def of(*kinds):
            return [(c, d) for c, d in sized if c.kind in kinds]

        def direct_ok(c):
            # Deliver unchanged only from the folders that couch://art knows (art_roots);
            # everything else (icon folder, game folder) is converted into the cache.
            return c.path.lower().endswith(BROWSER_EXT) and self._servable(c.path)

        def recode_cover(im):
            src = _rgb(im)
            big = src.width > COVER_SIZE[0] or src.height > COVER_SIZE[1]
            return ImageOps.fit(src, COVER_SIZE, Image.LANCZOS) if big else src

        def shrink(box):
            def make(im):
                src = _rgb(im)
                src.thumbnail(box, Image.LANCZOS)
                return src
            return make

        # ---------------- cover (for the grid) and cover_full (best size)
        def build_cover():
            for c, (w, h) in of("cover"):
                if w >= 200 and 0.5 <= w / h <= 0.85:
                    good = w >= 500
                    if w > COVER_UI_BOX[0] or h > COVER_UI_BOX[1]:
                        # Large source: the grid gets a reduced version (46 covers at
                        # full size would be over 500 MB in the WebView), the large one stays alongside
                        small = self._derive(folder, "cover", "small", c, ".jpg", shrink(COVER_UI_BOX), dry_run,
                                             quality=90)
                        if not small:
                            continue
                        fits = w <= COVER_FULL_BOX[0] and h <= COVER_FULL_BOX[1]
                        full = c.path if (fits and direct_ok(c)) else self._derive(
                            folder, "cover_full", "fit", c, ".jpg", shrink(COVER_FULL_BOX), dry_run, quality=90)
                        done("cover", c.source, "small", c.path, small, (w, h), good)
                        return done("cover_full", c.source, "direct" if full == c.path else "fit", c.path,
                                    full or small, (w, h), good)
                    if direct_ok(c):
                        return done("cover", c.source, "direct", c.path, c.path, (w, h), good)
                    out = self._derive(folder, "cover", "convert", c, ".jpg", recode_cover, dry_run)
                    if out:
                        return done("cover", c.source, "convert", c.path, out, (w, h), good)
            if is_app:
                return False
            for c, (w, h) in of("cover", "header", "background", "hero", "tile", "icon"):
                if min(w, h) >= 64:
                    grow = 3.2 if c.kind == "icon" else 2.0
                    out = self._derive(folder, "cover", "composite", c, ".jpg",
                                       lambda im, grow=grow: make_composite(im, COVER_SIZE, grow, center=(0.5, 0.42)),
                                       dry_run)
                    if out:
                        return done("cover", c.source, "composite", c.path, out, (w, h))
            return False

        # ---------------- tile
        def build_tile():
            for c, (w, h) in of("tile"):
                square = 0.97 <= w / h <= 1.03
                if direct_ok(c) and square and 256 <= w <= 640:
                    return done("tile", c.source, "direct", c.path, c.path, (w, h), True)
                # square source: only shrink, cut nothing (2160x2160 from the
                # Microsoft Store, 1000x1000 from Nintendo)
                out = self._derive(folder, "tile", "square" if square else "crop", c, ".jpg", make_tile_crop, dry_run)
                if out:
                    return done("tile", c.source, "square" if square else "crop", c.path, out, (w, h), True)
            if is_app:
                return False
            options = []
            for c, (w, h) in of("cover"):
                # Crop only if it fills the focus tile (336 px in 4K) without heavy upscaling
                options.append((c, (w, h), "crop" if min(w, h) >= 240 else "composite"))
            for c, (w, h) in of("header"):
                options.append((c, (w, h), "composite"))        # the logo sits in the middle: do not crop
            for c, (w, h) in of("background", "hero"):
                options.append((c, (w, h), "crop" if h >= 240 else "composite"))
            for c, (w, h) in of("icon"):
                options.append((c, (w, h), "composite"))
            for c, (w, h), mode in options:
                if min(w, h) < 64:
                    continue
                grow = 2.75 if c.kind == "icon" else 2.0     # icons would otherwise be tiny as stamps
                make = make_tile_crop if mode == "crop" else (
                    lambda im, grow=grow: make_composite(im, (TILE_SIZE, TILE_SIZE), max_upscale=grow))
                out = self._derive(folder, "tile", mode, c, ".jpg", make, dry_run)
                if out:
                    return done("tile", c.source, mode, c.path, out, (w, h), mode == "crop")
            return False

        # ---------------- hero
        def build_hero():
            for c, (w, h) in of("hero", "background"):
                cw = hero_crop_width((w, h))
                if cw < 1000:
                    continue
                good = cw >= 1900
                if (c.path.lower().endswith((".jpg", ".jpeg", ".webp")) and self._servable(c.path)
                        and HERO_MIN_W <= w <= HERO_MAX_W and abs(w / h - 16 / 9) < 0.05):
                    return done("hero", c.source, "direct", c.path, c.path, (w, h), good)
                out = self._derive(folder, "hero", "sharp", c, ".jpg", make_hero_sharp, dry_run, quality=88)
                if out:
                    return done("hero", c.source, "sharp", c.path, out, (w, h), good)
            if is_app:
                return False
            for c, (w, h) in of("hero", "background", "cover", "header", "tile", "icon"):
                if min(w, h) < 64:
                    continue
                out = self._derive(folder, "hero", "ambient", c, ".jpg", make_hero_ambient, dry_run, quality=88)
                if out:
                    return done("hero", c.source, "ambient", c.path, out, (w, h))
            return False

        # ---------------- logo
        def build_logo():
            for c, (w, h) in of("logo"):
                if w < 160:
                    continue
                out = self._derive(folder, "logo", "trim", c, ".png", make_logo, dry_run)
                if out:
                    return done("logo", c.source, "trim", c.path, out, (w, h), True)
            return False

        # ---------------- icon
        def build_icon():
            for c, (w, h) in of("icon"):
                if min(w, h) < 64:
                    continue                          # Steam's 32x32 icon is no good for 160 px
                if c.path.lower().endswith((".png", ".jpg", ".jpeg")) and max(w, h) <= 512 and self._servable(c.path):
                    return done("icon", c.source, "direct", c.path, c.path, (w, h), True)
                out = self._derive(folder, "icon", "convert", c, ".png", make_icon, dry_run)
                if out:
                    return done("icon", c.source, "convert", c.path, out, (w, h), True)
            return False

        title, badge = entry.title or "", self._badge(entry)
        if not build_cover():
            if is_app:
                self._build_app(entry, "cover", folder, dry_run, done)
            else:
                out = self._generated(folder, "cover", "ph|%s|%s" % (title, badge), ".jpg",
                                      lambda p: placeholder.make_cover(title, badge, p), dry_run)
                done("cover", "placeholder" if out else "none", "placeholder" if out else "none", None, out, None)
        if not build_tile():
            if is_app:
                self._build_app(entry, "tile", folder, dry_run, done)
            else:
                out = self._generated(folder, "tile", "ph|%s|%s" % (title, badge), ".jpg",
                                      lambda p: placeholder.make_tile(title, badge, p), dry_run)
                done("tile", "placeholder" if out else "none", "placeholder" if out else "none", None, out, None)
        if not build_hero():
            if is_app:
                done("hero", "none", "none", None, None, None, True)     # Apps: calm default background
            else:
                out = self._generated(folder, "hero", "ph|%s" % title, ".jpg",
                                      lambda p: placeholder.make_hero(title, p), dry_run)
                done("hero", "placeholder" if out else "none", "placeholder" if out else "none", None, out, None)
        if not build_logo():
            done("logo", "none", "none", None, None, None)
        if not build_icon():
            tile = choices["tile"]
            out = None
            if tile.out:
                # Small version of the tile; tied to the tile's name, so it renews itself with it
                def mini(path, src=tile.out):
                    placeholder.save_image(_rgb(_open(src)).resize((192, 192), Image.LANCZOS), path, quality=92)
                out = self._generated(folder, "icon", "mini|" + os.path.basename(tile.out), ".jpg", mini, dry_run)
            done("icon", tile.source if out else "none", "mini" if out else "none", tile.out if out else None, out, None)
        if "cover_full" not in choices:
            c = choices["cover"]
            choices["cover_full"] = Choice("cover_full", c.source, c.mode, c.src, c.out, c.dims, c.good, c.pending)
        return choices

    def _build_app(self, entry, kind, folder, dry_run, done) -> None:
        """App tile or cover: the program's icon, otherwise the own line icon."""
        symbol, icon_path = self._app_style(entry)
        title = entry.title or ""
        stamp = ""
        if icon_path:
            try:
                st = os.stat(icon_path)
                stamp = "%s|%d|%d" % (os.path.realpath(icon_path), st.st_mtime_ns, st.st_size)
            except OSError:
                icon_path = None
        used = {"icon": bool(icon_path)}

        def make(path):
            icon = load_program_icon(icon_path) if icon_path else None
            used["icon"] = icon is not None
            if kind == "cover":
                placeholder.make_app_cover(symbol, title, path, icon)
            else:
                placeholder.make_app_tile(symbol, title, path, icon)

        out = self._generated(folder, kind, "app|%s|%s|%s" % (symbol, title, stamp), ".jpg", make, dry_run)
        source = ("app-icon" if used["icon"] else "app-symbol") if out else "none"
        done(kind, source, "app" if out else "none", icon_path if used["icon"] else None, out, None, bool(out))

    # ------------------------------------------------------------------ own folder

    def _listdir(self, folder: str) -> list:
        try:
            return os.listdir(folder)
        except OSError:
            return []

    def _ensure_entry_dir(self, entry_id: str) -> str | None:
        """Creates the entry's folder (and the mark in the images folder). None = not usable."""
        folder = self.entry_dir(entry_id)
        try:
            os.makedirs(self.art_root, exist_ok=True)
            marker = os.path.join(self.art_root, MARKER)
            if not os.path.isfile(marker):
                with open(marker, "w", encoding="utf-8") as f:
                    f.write("Image cache of couch. The contents may be deleted.\n")
            if os.path.islink(folder):
                return None                           # a symlink at this place is not ours
            os.makedirs(folder, exist_ok=True)
            return folder
        except OSError as exc:
            self._log("art: can't create folder %s: %s" % (folder, exc))
            return None

    def _remove_own_file(self, folder: str, name: str) -> int:
        """The only delete function: exactly one own file in an entry's folder.

        Refuses everything else: foreign names, subfolders, folders outside the marked
        images folder, entry folders that are themselves a symlink. A symlink in the folder is
        removed as a symlink, its target stays. Return 1 = removed, 0 = not.
        """
        if not name or os.sep in name or name in (".", "..") or not name.startswith(OWN_PREFIXES):
            return 0
        folder = os.path.abspath(folder)
        if os.path.dirname(folder) != os.path.abspath(self.art_root) or os.path.islink(folder):
            return 0
        if os.path.realpath(os.path.dirname(folder)) != os.path.realpath(self.art_root):
            return 0
        if not os.path.isfile(os.path.join(self.art_root, MARKER)):
            return 0
        path = os.path.join(folder, name)
        try:
            st = os.lstat(path)
            if stat.S_ISDIR(st.st_mode):
                return 0
            os.unlink(path)
            self.stats["removed"] += 1
            return 1
        except OSError:
            return 0

    def _cleanup(self, folder: str, choices: dict) -> None:
        """Remove old derivations of this entry; leftover temporary files too."""
        keep = {os.path.basename(c.out) for c in choices.values() if c.out}
        now = time.time()
        for name in self._listdir(folder):
            if name.startswith(DERIVED_PREFIX) and name not in keep:
                self._remove_own_file(folder, name)
            elif name.startswith(TMP_PREFIX):
                try:
                    if now - os.lstat(os.path.join(folder, name)).st_mtime > 600:
                        self._remove_own_file(folder, name)
                except OSError:
                    pass

    # ------------------------------------------------------------------ Netz

    def _fetchable(self, entry) -> bool:
        return (getattr(entry, "kind", "game") == "game"
                and getattr(entry, "source", "") in PC_SOURCES + EMU_SOURCES)

    def _get_fetcher(self):
        if self._fetcher is None:
            from .artfetch import ArtFetcher
            self._fetcher = ArtFetcher(self.cache_dir, self.config, online=self._online, log=self._log,
                                       sources=self._fetch_sources, image_interval=0.3,
                                       choices_path=os.path.join(self.art_root, CHOICES_FILE))
        return self._fetcher

    def cancel(self) -> None:
        """Home ends: a running fetch aborts at the next request."""
        if self._fetcher is not None and hasattr(self._fetcher, "cancel"):
            self._fetcher.cancel()

    # ------------------------------------------------------------------ Vorschaubilder

    def _preview_dir(self) -> str | None:
        """Folder of the preview images (with the mark of the images folder). None = not usable."""
        folder = os.path.join(self.art_root, PREVIEW_DIR)
        try:
            os.makedirs(self.art_root, exist_ok=True)
            marker = os.path.join(self.art_root, MARKER)
            if not os.path.isfile(marker):
                with open(marker, "w", encoding="utf-8") as f:
                    f.write("Image cache of couch. The contents may be deleted.\n")
            if os.path.islink(folder):
                return None
            os.makedirs(folder, exist_ok=True)
            return folder
        except OSError as exc:
            self._log("art: can't create folder %s: %s" % (folder, exc))
            return None

    def _prune_previews(self) -> None:
        """Keeps the preview folder small: the oldest images go first (individually, never recursive)."""
        folder = os.path.join(self.art_root, PREVIEW_DIR)
        aged = []
        for name in self._listdir(folder):
            if name.startswith(THUMB_PREFIX):
                try:
                    aged.append((os.lstat(os.path.join(folder, name)).st_mtime, name))
                except OSError:
                    pass
        aged.sort()
        for _mtime, name in aged[:max(0, len(aged) - PREVIEW_KEEP)]:
            self._remove_own_file(folder, name)


# ====================================================================== Report (command line)

def _report_entries() -> list:
    """Entries for the report: the library's sources (couch.library.sources) against the real
    machine, with the same IDs and thus the same image folders as in Home. Raises if they cannot
    be read (E99: no separate reader any more that formed other IDs for emulator games)."""
    from . import sources
    # home explicitly: otherwise the context would read the dummy tree under COUCH_TEST_ROOT.
    # cache_dir stays empty, the sources then write nothing.
    entries, _warnings, _timings = sources.load_all(sources.SourceContext(home=os.path.expanduser("~")))
    return list(entries)


def report(resolver: ArtResolver, entries: list, dry_run: bool = False) -> dict:
    """Resolves all entries and counts where which image comes from. BLOCKING."""
    rows, counts, timing = [], {k: {} for k in KINDS}, []
    for entry in entries:
        started = time.monotonic()
        info = resolver.describe(entry, dry_run=dry_run)
        timing.append(time.monotonic() - started)
        for kind in KINDS:
            c = info[kind]
            label = c["source"] if c["mode"] in ("direct", "none", "placeholder", "app") else "%s (%s)" % (c["source"], c["mode"])
            counts[kind][label] = counts[kind].get(label, 0) + 1
        rows.append({"id": entry.id, "title": entry.title, "source": getattr(entry, "source", ""), "art": info,
                     "fetch": resolver.missing_kinds(entry) if (not dry_run and resolver._fetchable(entry)) else []})
    return {"rows": rows, "counts": counts, "seconds": timing}


def main(argv=None) -> int:
    import argparse
    ap = argparse.ArgumentParser(prog="python3 -m couch.library.art",
                                 description="Shows, for each entry of the real library, where each image would come from.")
    ap.add_argument("--report", action="store_true", help="print report")
    ap.add_argument("--json", action="store_true", help="maschinenlesbar")
    ap.add_argument("--dry-run", action="store_true", help="don't write anything to the cache")
    args = ap.parse_args(argv)
    if not args.report:
        ap.print_help()
        return 2
    ctx = ArtContext.from_env()
    dry = args.dry_run
    if not os.environ.get("COUCH_TEST_ROOT") and not dry:
        # Without a test folder never write to the real cache: only plan then
        dry = True
        print("Note: COUCH_TEST_ROOT is not set, nothing is written (like --dry-run).", file=sys.stderr)
    resolver = ArtResolver(ctx)
    try:
        entries = _report_entries()
    except Exception as exc:
        print("Error: The library's sources cannot be read (%s: %s)." % (type(exc).__name__, exc),
              file=sys.stderr)
        return 1
    origin = "couch.library.sources"
    result = report(resolver, entries, dry_run=dry)
    if args.json:
        json.dump({"entries_from": origin, "data_dir": ctx.data_dir, **result}, sys.stdout, ensure_ascii=False, indent=1)
        print()
        return 0
    print("Entries: %d (%s)   Cache: %s%s" % (len(entries), origin, resolver.art_root,
                                                          "   [dry run, nothing written]" if dry else ""))
    for row in result["rows"]:
        print("\n%s   [%s, %s]" % (row["title"], row["id"], row["source"]))
        for kind in KINDS:
            c = row["art"][kind]
            dims = "%dx%d" % tuple(c["dims"]) if c["dims"] else "-"
            name = os.path.basename(c["src"] or c["file"] or "") or "-"
            flag = "" if c["good"] or kind in ("tile", "icon") else "   (Behelf)"
            print("   %-6s %-13s %-11s %-10s %s%s" % (kind, c["source"], c["mode"], dims, name, flag))
        if row["fetch"]:
            print("   Network fetch worthwhile for: %s" % ", ".join(row["fetch"]))
    print("\nSummary (image kind: source = count)")
    for kind in KINDS:
        parts = ", ".join("%s = %d" % kv for kv in sorted(result["counts"][kind].items(), key=lambda kv: -kv[1]))
        print("   %-6s %s" % (kind, parts))
    secs = result["seconds"]
    if secs:
        print("\nTime per entry: mean %.1f ms, longest %.1f ms, total %.2f s   (warm %d, cold %d, created %d)"
              % (1000 * sum(secs) / len(secs), 1000 * max(secs), sum(secs), resolver.stats["warm"],
                 resolver.stats["cold"], resolver.stats["derived"]))
    return 0


if __name__ == "__main__":
    sys.exit(main())
