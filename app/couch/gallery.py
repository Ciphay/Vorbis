"""Media gallery (E120) and custom Home background (E121).

Request 2026-10-27: the screenshots (capture.py) as a gallery of their own, as on the console, and the user's own
image or a slideshow as the Home background. This module holds what touches the disk; the page lives in
web/js/screens/gallery.js and web/js/components/backdrop.js, registration is in wiring_gallery.py.

Sources (only these two folders, never subfolders):
    screenshots  the screenshot folder (capture.folder): "<title> <YYYY-MM-DD HH-MM-SS>.png",
                 title and time are in the file name (parse_name)
    wallpapers   “Wallpapers” in the XDG pictures folder (or "Wallpapers" if the pictures folder is
                 the English "Pictures"), found the same way capture.folder finds its folder; created only
                 on request (Settings > Home screen > open the “Wallpapers” folder)
Only a real file (no symlink) with an image extension directly inside one of the folders is accepted (checked).

Thumbnails and background versions live in the cache <cache>/gallery (Cache): JPEG,
small (640x360, for the grid) or at most 2560x1440 (background: the page would otherwise decode a 4K PNG
again on every change, E121). The name contains path, mtime and size of the original: if it changes,
a new file is created. The folder carries a marker; only single own files are deleted there
(t-, b-, .tmp-), never recursively (SAFETY 13). Delivery goes through couch://art (wiring_gallery registers the
folder as a root before the first window), the images themselves at full size through couch://files as in
the file explorer (ui/host.py checks files.allowed on every request).

Deleting (delete) only into the trash and only via textedit.default_trash (Gio trash, in test mode
the one inside the cage): the same path as the file explorer, no deletion of its own.

PIL is only loaded at the first thumbnail. Everything using PIL blocks (100 to 400 ms per 4K PNG):
call only from the dedicated worker thread (wiring_gallery, lane "couch-gallery").
"""
from __future__ import annotations

import hashlib
import os
import re
import stat
import threading
import time
import urllib.parse
from typing import Any, Callable

from . import capture, log, paths

_log = log.get("gallery")

SCREENSHOTS = "screenshots"
WALLPAPERS = "wallpapers"
SOURCES = (SCREENSHOTS, WALLPAPERS)
EXTS = (".png", ".jpg", ".jpeg", ".webp")
MAX_ITEMS = 5000                    # the gallery lists at most this many images per folder
MAX_BYTES = 80 * 1024 * 1024        # larger files get no thumbnail
MAX_PIXELS = 60_000_000             # 8K has 33 million; above that it is no longer a screenshot
THUMB_BOX = (640, 360)              # grid: at most about 600 pixels wide in 4K
BACKDROP_BOX = (2560, 1440)         # background: it is dimmed and slightly enlarged anyway
THUMB_QUALITY, BACKDROP_QUALITY = 82, 88
RECIPE = 1                          # part of every derivative's name: bump it when a recipe changes
THUMB_PREFIX, BACKDROP_PREFIX, TMP_PREFIX = "t-", "b-", ".tmp-"
OWN_PREFIXES = (THUMB_PREFIX, BACKDROP_PREFIX, TMP_PREFIX)
KEEP = {THUMB_PREFIX: 3000, BACKDROP_PREFIX: 40}     # this many are kept, the oldest go first
MARKER = ".couch-gallery"
CACHE_SUB = "gallery"

# Hintergrund des Home (E121): ui.background, ui.background_image, ui.background_slides, ui.background_interval
MODES = ("game", "image", "slideshow")
SLIDES = ("all", WALLPAPERS, SCREENSHOTS)
INTERVALS = (30, 60, 300, 900)
DEFAULTS = {"ui.background": "game", "ui.background_image": "", "ui.background_slides": "all",
            "ui.background_interval": 60}

TEXT_GONE = "This picture no longer exists."
TEXT_OUTSIDE = "This picture isn't in the Media Gallery."
TEXT_TRASHED = "Moved to Trash: %s"
TEXT_BACKGROUND = "The picture is now the Home background."

# "Hollow Knight 2026-10-21 13-05-12.png", for the same second "... 13-05-12 (2).png" (capture.take)
_NAME = re.compile(r"^(?P<title>.+?) (?P<date>\d{4}-\d{2}-\d{2}) (?P<time>\d{2}-\d{2}-\d{2})(?: \(\d+\))?$")


# ---------------------------------------------------------------- Folders and names
def wallpaper_folder() -> str:
    """The "Wallpapers" folder inside the pictures folder (test mode: inside the cage, like capture.folder). Creates nothing.
    An existing German "Hintergründe" folder from earlier versions keeps being used."""
    pictures = paths.user_dir_at("PICTURES", missing="de")
    legacy = os.path.join(pictures, "Hintergründe")
    return legacy if os.path.isdir(legacy) else os.path.join(pictures, "Wallpapers")


def folder_of(source: str) -> str:
    return capture.folder() if source == SCREENSHOTS else wallpaper_folder()


def ensure_wallpaper_folder() -> str:
    """On explicit request: create the "Wallpapers" folder (mkdir only). Returns the path."""
    folder = wallpaper_folder()
    os.makedirs(folder, exist_ok=True)
    return folder


def parse_name(name: str) -> tuple[str, float | None]:
    """Title and capture time from a console-made file name; otherwise ("", None)."""
    stem = os.path.splitext(name)[0]
    m = _NAME.match(stem)
    if not m:
        return "", None
    try:
        when = time.mktime(time.strptime(m.group("date") + " " + m.group("time"), "%Y-%m-%d %H-%M-%S"))
    except (ValueError, OverflowError):
        return "", None
    return m.group("title").strip(), when


def key_of(path: str) -> str:
    """Short identifier of an image for the page (it survives translation, a path does not necessarily)."""
    return hashlib.sha1(os.path.realpath(path).encode("utf-8", "surrogateescape")).hexdigest()[:16]


def files_url(path: str) -> str:
    """Image at full size, as the file explorer shows it (wiring_files.image)."""
    return "couch://files" + urllib.parse.quote(os.path.abspath(path))


def checked(path: Any, sources: tuple = SOURCES) -> tuple[str, str, os.stat_result] | None:
    """(path, source, stat) if path is a real image file directly inside one of the folders; otherwise None.
    Symlinks do not count (lstat), nor do subfolders and hidden files."""
    if not isinstance(path, str) or not os.path.isabs(path) or "\0" in path:
        return None
    path = os.path.normpath(path)
    name = os.path.basename(path)
    if not name or name.startswith(".") or not name.lower().endswith(EXTS):
        return None
    try:
        st = os.lstat(path)
    except OSError:
        return None
    if not stat.S_ISREG(st.st_mode):
        return None
    parent = os.path.realpath(os.path.dirname(path))
    for source in sources:
        if source in SOURCES and parent == os.path.realpath(folder_of(source)):
            return path, source, st
    return None


def _items_of(source: str, limit: int = MAX_ITEMS) -> tuple[list[dict], bool]:
    folder = folder_of(source)
    try:
        names = os.listdir(folder)
    except OSError:
        return [], False
    out: list[dict] = []
    for name in names:
        if name.startswith(".") or not name.lower().endswith(EXTS):
            continue
        try:
            name.encode("utf-8")
        except UnicodeEncodeError:
            continue                    # name is not UTF-8 (old archive): otherwise the whole list would fail
        path = os.path.join(folder, name)
        try:
            st = os.lstat(path)
        except OSError:
            continue
        if not stat.S_ISREG(st.st_mode):
            continue
        title, when = parse_name(name) if source == SCREENSHOTS else (os.path.splitext(name)[0], None)
        out.append({"path": path, "name": name, "title": title, "time": int(when if when is not None else st.st_mtime),
                    "size": st.st_size, "source": source, "key": key_of(path), "_st": st})
    out.sort(key=lambda i: (-i["time"], i["name"]))
    return out[:limit], len(out) > limit


def list_images(sources: tuple = (SCREENSHOTS,), cache: "Cache | None" = None) -> dict:
    """Images of the sources, newest first. With cache: already existing thumbnails are included
    (thumb), otherwise None (the page asks for them via gallery.thumbs). Read-only."""
    items: list[dict] = []
    truncated = False
    for source in sources:
        if source not in SOURCES:
            continue
        got, cut = _items_of(source)
        items += got
        truncated = truncated or cut
    items.sort(key=lambda i: (-i["time"], i["name"]))
    for item in items:
        st = item.pop("_st")
        item["url"] = files_url(item["path"])
        item["thumb"] = cache.cached(THUMB_PREFIX, item["path"], st) if cache is not None else None
    return {"ok": True, "items": items, "truncated": truncated,
            "folders": {s: folder_of(s) for s in SOURCES}}


def slide_sources(choice: Any) -> tuple:
    return {WALLPAPERS: (WALLPAPERS,), SCREENSHOTS: (SCREENSHOTS,)}.get(choice, (WALLPAPERS, SCREENSHOTS))


def count(sources: tuple) -> int:
    return sum(len(_items_of(s)[0]) for s in sources if s in SOURCES)


# ---------------------------------------------------------------- Background settings
def _cfg(config: Any, key: str) -> Any:
    try:
        return config.get(key, DEFAULTS[key])
    except Exception:  # noqa: BLE001 - a broken setting counts as the default
        return DEFAULTS[key]


def mode_of(config: Any) -> str:
    value = _cfg(config, "ui.background")
    return value if value in MODES else "game"


def interval_of(config: Any) -> int:
    value = _cfg(config, "ui.background_interval")
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return DEFAULTS["ui.background_interval"]
    return min(INTERVALS, key=lambda v: abs(v - value))


def slides_of(config: Any) -> str:
    value = _cfg(config, "ui.background_slides")
    return value if value in SLIDES else "all"


def image_of(config: Any) -> str:
    value = _cfg(config, "ui.background_image")
    return value if isinstance(value, str) else ""


def ui_background(config: Any) -> dict:
    """sys.state.background for the page: no file access (runs on every change in the main loop).
    key changes with the chosen image; the page then fetches the image via gallery.backdrop."""
    image = image_of(config)
    return {"mode": mode_of(config), "interval": interval_of(config), "slides": slides_of(config),
            "key": key_of(image) if image else ""}


_MONTHS_EN = ("Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec")


def describe(path: str, lang: str = "de") -> str:
    """Short description of the chosen image for the settings row. The date follows the language: the
    translation at the bridge does not recognise "21.10.2026" (it used to show up like that in English)."""
    title, when = parse_name(os.path.basename(path))
    if title and when is not None:
        t = time.localtime(when)
        day = "%s %d, %d" % (_MONTHS_EN[t.tm_mon - 1], t.tm_mday, t.tm_year) if lang == "en" else \
            time.strftime("%d.%m.%Y", t)
        return "%s · %s" % (title, day)
    return os.path.splitext(os.path.basename(path))[0]


# ---------------------------------------------------------------- Cache
def _digest(text: str) -> str:
    return hashlib.sha1(text.encode("utf-8", "surrogateescape")).hexdigest()[:24]


class Cache:
    """Thumbnails (t-) and background versions (b-) in a dedicated, marked folder. make()
    blocks (PIL); cached() only reads. A lock keeps two threads from building the same file."""

    def __init__(self, folder: str | None = None,
                 art_url: Callable[[str], str] | None = None):
        self.folder = folder or os.path.join(paths.cache_dir(), CACHE_SUB)
        self._lock = threading.Lock()
        self._art_url = art_url or (lambda p: "couch://art/" + urllib.parse.quote(os.path.abspath(p), safe=""))

    def ensure(self) -> bool:
        """Create the folder and marker. False = unusable (a symlink in its place, no space)."""
        try:
            if os.path.islink(self.folder):
                return False
            os.makedirs(self.folder, exist_ok=True)
            marker = os.path.join(self.folder, MARKER)
            if not os.path.isfile(marker):
                with open(marker, "w", encoding="utf-8") as f:
                    f.write("Thumbnails of the Media Gallery (Vorbis OS). The contents may be deleted.\n")
            return True
        except OSError as e:
            _log.warning("Media gallery: cache %s cannot be created: %s", self.folder, e)
            return False

    def name(self, prefix: str, path: str, st: os.stat_result) -> str:
        return "%s%s.jpg" % (prefix, _digest("%d|%s|%s|%d|%d" % (RECIPE, prefix, os.path.realpath(path),
                                                                  st.st_mtime_ns, st.st_size)))

    def cached(self, prefix: str, path: str, st: os.stat_result) -> str | None:
        out = os.path.join(self.folder, self.name(prefix, path, st))
        return self._art_url(out) if os.path.isfile(out) else None

    def thumb(self, path: str) -> str | None:
        return self.make(THUMB_PREFIX, path)

    def backdrop(self, path: str) -> str | None:
        return self.make(BACKDROP_PREFIX, path)

    def make(self, prefix: str, path: str) -> str | None:
        """couch://art address of the derivative, or None (not an image, too large, broken). BLOCKING."""
        hit = checked(path)
        if hit is None:
            return None
        path, _source, st = hit
        if not 0 < st.st_size <= MAX_BYTES:
            return None
        out = os.path.join(self.folder, self.name(prefix, path, st))
        with self._lock:
            if os.path.isfile(out):
                try:
                    os.utime(out)               # last used: survives pruning longer
                except OSError:
                    pass
                return self._art_url(out)
            if not self.ensure():
                return None
            try:
                img = render(path, THUMB_BOX if prefix == THUMB_PREFIX else BACKDROP_BOX, crop=prefix == THUMB_PREFIX)
                self._save(img, out, THUMB_QUALITY if prefix == THUMB_PREFIX else BACKDROP_QUALITY)
            except Exception as e:  # noqa: BLE001 - not an image, broken, too large: then no derivative
                _log.info("Media gallery: no %s for %s (%s)", "thumbnail" if prefix == THUMB_PREFIX
                          else "background", os.path.basename(path), e)
                return None
            self.prune(prefix)
        return self._art_url(out)

    def _save(self, img: Any, out: str, quality: int) -> None:
        tmp = os.path.join(self.folder, "%s%d-%d-%s" % (TMP_PREFIX, os.getpid(), threading.get_ident(),
                                                        os.path.basename(out)))
        try:
            img.save(tmp, "JPEG", quality=quality)
            os.replace(tmp, out)
        finally:
            self._remove_own(os.path.basename(tmp))

    def forget(self, path: str, st: os.stat_result) -> int:
        """Remove the derivatives of an image (before deleting the original). Returns how many were removed."""
        return sum(self._remove_own(self.name(p, path, st)) for p in (THUMB_PREFIX, BACKDROP_PREFIX))

    def prune(self, prefix: str) -> None:
        """Keeps the folder small: beyond KEEP the longest-unused go first (one by one)."""
        try:
            names = os.listdir(self.folder)
        except OSError:
            return
        aged = []
        now = time.time()
        for name in names:
            full = os.path.join(self.folder, name)
            try:
                mtime = os.lstat(full).st_mtime
            except OSError:
                continue
            if name.startswith(prefix):
                aged.append((mtime, name))
            elif name.startswith(TMP_PREFIX) and now - mtime > 600:
                self._remove_own(name)          # leftover temporary file (crash while saving)
        aged.sort()
        for _mtime, name in aged[:max(0, len(aged) - KEEP.get(prefix, 0))]:
            self._remove_own(name)

    def _remove_own(self, name: str) -> int:
        """The only place that deletes here: exactly one own file directly inside the marked folder.
        Refuses foreign names, subfolders and a folder that is itself a symlink."""
        if not name or os.sep in name or name in (".", "..") or not name.startswith(OWN_PREFIXES):
            return 0
        if os.path.islink(self.folder) or not os.path.isfile(os.path.join(self.folder, MARKER)):
            return 0
        full = os.path.join(self.folder, name)
        try:
            if stat.S_ISDIR(os.lstat(full).st_mode):
                return 0
            os.unlink(full)
            return 1
        except OSError:
            return 0


def render(path: str, box: tuple[int, int], crop: bool) -> Any:
    """Image as RGB at the size for box. crop: exactly box (centre, like object-fit: cover); otherwise only
    cropped to 16:9 and at most box-sized, never enlarged. BLOCKING."""
    from PIL import Image, ImageOps
    bw, bh = box
    with Image.open(path) as im:
        w, h = im.size
        if w < 1 or h < 1 or w * h > MAX_PIXELS:
            raise ValueError("%dx%d" % (w, h))
        if im.format == "JPEG":
            im.draft("RGB", (bw, bh))           # decode the JPEG already downscaled (stays >= box)
        im = ImageOps.exif_transpose(im)        # phone photos would otherwise be sideways
        if im.mode in ("RGBA", "LA", "P", "PA"):
            rgba = im.convert("RGBA")
            flat = Image.new("RGB", rgba.size, (0, 0, 0))
            flat.paste(rgba, mask=rgba.getchannel("A"))
            im = flat
        elif im.mode != "RGB":
            im = im.convert("RGB")
        w, h = im.size
        # crop area in the aspect ratio of box, centred
        ratio = bw / bh
        cw, ch = (w, w / ratio) if w / h < ratio else (h * ratio, h)
        x0, y0 = (w - cw) / 2, (h - ch) / 2
        area = (x0, y0, x0 + cw, y0 + ch)
        if crop:
            size = (bw, bh)
        else:
            scale = min(1.0, bw / cw)
            size = (max(1, round(cw * scale)), max(1, round(ch * scale)))
        return im.resize(size, Image.LANCZOS, box=area, reducing_gap=2.0)


# ---------------------------------------------------------------- Service
class Gallery:
    """What the RPC methods do (wiring_gallery). config: get/set; trash(path) puts a file into the
    trash (default textedit.default_trash). Everything blocks: call from worker threads."""

    def __init__(self, config: Any, cache: Cache | None = None, trash: Callable[[str], None] | None = None):
        self.config = config
        self.cache = cache or Cache()
        self._trash = trash

    def list(self, sources: Any = None, game: str | None = None, limit: int | None = None, keep_all: bool = False) -> dict:
        """game: only the screenshots of this game (title as in the file name, capture.clean_title, case-
        insensitive); with keep_all all images stay and out["game"] only names the title (the
        gallery opens with this filter). limit: at most this many, newest first."""
        wanted = tuple(s for s in (sources or [SCREENSHOTS]) if s in SOURCES) or (SCREENSHOTS,)
        out = list_images(wanted, self.cache)
        if game:
            name = capture.clean_title(game)
            out["game"] = name
            if not keep_all:
                out["items"] = [i for i in out["items"] if i["source"] == SCREENSHOTS
                                and i["title"].casefold() == name.casefold()]
        if limit:
            out["truncated"] = out["truncated"] or len(out["items"]) > limit
            out["items"] = out["items"][:limit]
        image = image_of(self.config)
        out["current"] = key_of(image) if image and mode_of(self.config) == "image" else ""
        return out

    def thumbs(self, paths_: Any, limit: int = 12) -> dict:
        got: dict[str, str | None] = {}
        for p in (paths_ if isinstance(paths_, list) else [])[:limit]:
            if isinstance(p, str):
                got[p] = self.cache.thumb(p)
        return {"thumbs": got}

    def delete(self, path: Any) -> dict:
        hit = checked(path)
        if hit is None:
            exists = isinstance(path, str) and os.path.lexists(path)
            return {"ok": False, "message": TEXT_OUTSIDE if exists else TEXT_GONE}
        path, _source, st = hit
        self.cache.forget(path, st)
        trash = self._trash
        if trash is None:
            from .textedit import default_trash
            trash = default_trash
        try:
            trash(path)
        except (OSError, ValueError) as e:
            message = str(e) if isinstance(e, ValueError) else "Couldn't move to Trash: %s" % (e.strerror or e)
            return {"ok": False, "message": message}
        _log.info("Media gallery: %s moved to the trash", os.path.basename(path))
        if image_of(self.config) and os.path.realpath(image_of(self.config)) == os.path.realpath(path):
            self.config.set("ui.background_image", "")      # the background then shows game images again
        return {"ok": True, "message": TEXT_TRASHED % os.path.basename(path)}

    def set_background(self, path: Any) -> dict:
        hit = checked(path)
        if hit is None:
            return {"ok": False, "message": TEXT_GONE}
        self.config.set("ui.background_image", hit[0])
        self.config.set("ui.background", "image")
        return {"ok": True, "message": TEXT_BACKGROUND}

    def backdrop(self, after: Any = "") -> dict:
        """Image for the Home background: with "custom image" the chosen one, with "slideshow" the one after
        `after` (identifier of the one shown). url None = game images as before. BLOCKING (PIL)."""
        mode = mode_of(self.config)
        base = {"mode": mode, "interval": interval_of(self.config), "url": None, "key": ""}
        if mode == "image":
            image = image_of(self.config)
            url = self.cache.backdrop(image) if image else None
            return {**base, "url": url, "key": key_of(image) if url else ""}
        if mode != "slideshow":
            return base
        items = list_images(slide_sources(slides_of(self.config)))["items"]
        # Fixed, shuffled order (by a hash of the name): without saved state every
        # image comes up once before any repeats
        items.sort(key=lambda i: _digest(i["name"]))
        keys = [i["key"] for i in items]
        start = keys.index(after) + 1 if isinstance(after, str) and after in keys else 0
        for step in range(min(len(items), 5)):             # skip broken images, do not search forever
            item = items[(start + step) % len(items)]
            url = self.cache.backdrop(item["path"])
            if url:
                return {**base, "url": url, "key": item["key"], "count": len(items)}
        return {**base, "count": len(items)}
