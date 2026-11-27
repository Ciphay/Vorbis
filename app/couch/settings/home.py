"""Settings › Home screen: design (E113), background (E121), animated background (E33),
time format, covers and backgrounds from the network (E34).

Background (E121, gallery.py): game images (as before), a custom image or a slideshow from the
screenshots and the “Wallpapers” folder in the Pictures folder. The image is chosen on screen in the
media gallery (screen gallery with params.pick = "background"); the rows below depend on the choice.

Startup animation (E130): Own (E103) · Video · Off (ui.intro, ui.intro_style), plus the sleep-mode video (ui.suspend_video).
The videos come from steamdeckrepo.com, chosen on screen boot-videos {kind}; downloading and the state for the page
are handled by wiring_videos.py, here only the storage details are read and, on request, the user's own files removed.

This holds only what the UI implements itself or what concerns the tile images. The
UI sounds are under “Sound” (audio.ui_sounds, audio.ui_volume): every row exists
exactly once (E22).

What the core plugs in (deps.extra, optional):
    "fetch_all_art"()    Load covers and backgrounds for all entries in the background;
                         -> {"started": bool, "total": int, "message": str}. If the callback is missing,
                         the row is locked.
    "art_sources"()      State of the image sources (wiring_art.sources_state): [{"name",
                         "available", "resting_s", …}]. If SteamGridDB is resting after failures, the
                         key row says so (E99). If the callback is missing, only “Saved” is shown.

The SteamGridDB key (library.sgdb_key) never leaves this module: the row only shows whether
one is entered, and the value appears in no message and no log.
"""
from __future__ import annotations

import logging
import os
import re

from .. import bootvideos, gallery, i18n, paths, themes
from .rows import (AREA_ORDER, Page, SettingsError, action, call_or_raise, confirm_action, link, option, select,
                   text, toggle)

log = logging.getLogger("couch.settings.home")


def _video_folder() -> str:
    """E130: storage of the videos (like wiring_videos.folder; here only read and remove details, never the network)."""
    return os.path.join(paths.data_dir(), "videos")


def _video_note(meta: dict | None) -> str:
    """"Title · 9 s" of the stored video, otherwise “No video chosen”."""
    if not meta:
        return NO_VIDEO
    seconds = meta.get("duration") or 0
    return "%s · %d s" % (meta.get("title") or meta.get("id") or "Video", round(seconds)) if seconds else \
        (meta.get("title") or "Video")

AREA_ID = "home"

DEFAULTS: dict = {
    "ui.theme": "",
    "ui.background": "game",
    "ui.background_image": "",
    "ui.background_slides": "all",
    "ui.background_interval": 60,
    "ui.live_background": True,
    "ui.intro": True,
    "ui.intro_style": "own",           # E130: startup animation “Built-in” | "Video" (steamdeckrepo.com)
    "ui.suspend_video": "off",         # E130: sleep-mode video “Off” | "Video"
    "ui.clock_24h": True,
    "library.fetch_art": True,
    "library.sgdb_key": "",
    # E126: widget bar on the home screen, one switch per widget (wiring_widgets.KEYS)
    "ui.widget_storage": True,
    "ui.widget_trophies": True,
    "ui.widget_deals": True,
    "ui.widget_recent": True,
}

SGDB_HINT = ("For games that aren't on Steam. You can get the key for free in your SteamGridDB account.")
# SteamGridDB is resting (artfetch: key rejected, too many requests or several failures in a row)
SGDB_RESTING_NOTE = "Entered · Paused, %s left"
SGDB_RESTING_HINT = ("SteamGridDB didn't respond last time or rejected the key. The Vorbis OS will ask again in "
                     "about %s.")
# SteamGridDB issues 32 hex characters; a bit generous, but never spaces or control characters
_KEY = re.compile(r"^[A-Za-z0-9_-]{16,128}$")

THEME_HINT = ("Changes the colors of the whole interface. Custom themes: put a .css file with colors from "
              "tokens.css into the folder ~/.config/couch/themes.")
THEME_STANDARD = "Default"
THEME_OWN = "Custom theme"

# Background (E121): values like gallery.MODES, SLIDES, INTERVALS
BACKGROUND_CHOICES = (("game", "Game pictures"), ("image", "Custom picture"), ("slideshow", "Slideshow"))
BACKGROUND_HINT = ("Game pictures: the picture of the selected game. A custom picture and the slideshow always "
                   "apply, even when a game is selected.")
SLIDES_CHOICES = (("all", "Wallpapers and screenshots"), ("wallpapers", "Wallpapers only"),
                  ("screenshots", "Screenshots only"))
INTERVAL_CHOICES = ((30, "Every 30 seconds"), (60, "Every minute"), (300, "Every 5 minutes"), (900, "Every 15 minutes"))
PICK_HINT = "From your screenshots or the “Wallpapers” folder in your Pictures folder."
FOLDER_HINT = "Copy your own pictures here, for example from a USB stick with the file explorer."
NO_IMAGE = "No picture chosen"
IMAGE_GONE = "Picture missing"

# Switches: row -> (key, label, explanation)
_TOGGLES = {
    "home.live_background": (
        "ui.live_background", "Animated background",
        "The Home background moves gently. It stays still while a game is running."),
    # E130: built as a choice Own · Video · Off (_intro_rows), here only the place in the order and the explanation
    "home.intro": (
        "ui.intro", "Startup animation",
        "At power-on and after the Vorbis OS restarts, the logo appears with sound. Any button skips it."),
    "home.clock_24h": (
        "ui.clock_24h", "24-hour clock",
        "Off: The clock shows the time in 12-hour format."),
    "home.fetch_art": (
        "library.fetch_art", "Download artwork automatically",
        "Missing covers and backgrounds are downloaded in the background."),
}

# Startup animation and sleep-mode video (E130, bootvideos.py, wiring_videos.py): videos from steamdeckrepo.com, chosen on
# screen boot-videos {kind}; the rows below depend on the choice
INTRO_CHOICES = (("own", "Built-in"), ("video", "Video"), ("off", "Off"))
INTRO_VIDEO_HINT = ("Built-in: the Vorbis OS logo with sound. Video: a boot video from the steamdeckrepo.com "
                    "collection. Any button skips it.")
SUSPEND_CHOICES = (("off", "Off"), ("video", "Video"))
SUSPEND_HINT = ("A short video from the steamdeckrepo.com collection before you choose sleep mode in the power "
                "menu. Never when the console goes to sleep on a timer.")
VIDEO_PICK_HINT = "Community videos from steamdeckrepo.com; the rights belong to their creators."
NO_VIDEO = "No video chosen"
VIDEO_REMOVE_TEXT = "The file will be deleted. You can choose another video at any time."
_VIDEO_ROWS = {"home.intro": "boot", "home.intro_video": "boot", "home.intro_video_remove": "boot",
               "home.suspend_video": "suspend", "home.suspend_video_pick": "suspend",
               "home.suspend_video_remove": "suspend"}

# Home screen bar at the bottom (E126): subpage "Widgets", row -> (key, label, explanation)
WIDGETS_PAGE = "home.widgets"
WIDGETS_HINT = "Cards at the very bottom of the Home screen, below the hub. Press down to get there."
_WIDGETS = {
    "home.widget_storage": ("ui.widget_storage", "Storage",
                            "Free space on the games drive. Cross opens “Free up space”."),
    "home.widget_trophies": ("ui.widget_trophies", "Trophies",
                             "Your trophies from all Steam games. Cross opens the overview."),
    "home.widget_deals": ("ui.widget_deals", "Wishlist deals",
                          "How many games on your Steam wishlist are on sale right now. Cross opens the store."),
    "home.widget_recent": ("ui.widget_recent", "Last played",
                           "Your latest games. Cross starts the game or brings it to the front."),
}


class HomeArea:
    id = AREA_ID
    label = "Home screen"
    icon = "home"
    order = AREA_ORDER.get(AREA_ID, 80)

    def __init__(self, deps):
        self.config = deps.config
        self.extra = getattr(deps, "extra", None) or {}

    def pages(self) -> list[str]:
        return [AREA_ID, WIDGETS_PAGE]

    def _cfg(self, key: str):
        return self.config.get(key, DEFAULTS[key])

    def _has_key(self) -> bool:
        value = self._cfg("library.sgdb_key")
        return isinstance(value, str) and bool(value.strip())

    def _sgdb_resting(self) -> int:
        """Seconds that SteamGridDB still rests after failures; 0 = ready or unknown (E99)."""
        fn = self.extra.get("art_sources")
        if not callable(fn):
            return 0
        try:
            for source in fn() or []:
                if isinstance(source, dict) and source.get("name") == "sgdb":
                    rest = source.get("resting_s")
                    ok = isinstance(rest, (int, float)) and not isinstance(rest, bool)
                    return int(rest) if ok and rest > 0 else 0
        except Exception:  # noqa: BLE001 - the page stands even without this information
            log.exception("State of the image sources")
        return 0

    def page(self, page_id: str) -> Page:
        if page_id == WIDGETS_PAGE:
            return self._widgets_page()
        if page_id != AREA_ID:
            raise KeyError(page_id)
        can_fetch = callable(self.extra.get("fetch_all_art"))
        has_key = self._has_key()
        key_note, key_hint = ("Saved" if has_key else "Not saved"), SGDB_HINT
        resting = self._sgdb_resting() if has_key else 0
        if resting:
            minutes = -(-resting // 60)                 # rounded up: never "0 Minuten"
            key_note = SGDB_RESTING_NOTE % ("%d Min." % minutes)
            key_hint += " " + SGDB_RESTING_HINT % ("1 minute" if minutes == 1 else "%d minutes" % minutes)
        rows = [self._theme_row()]
        rows += self._background_rows()
        for row_id, (key, label, hint) in _TOGGLES.items():
            # E130: the startup animation as a choice including video rows in their place
            rows += self._intro_rows() if row_id == "home.intro" else [
                toggle(row_id, label, self._cfg(key), hint=hint, default=DEFAULTS[key])]
        rows.append(self._widgets_link())
        rows += [
            action("home.fetch_all_art", "Download covers and backgrounds",
                   enabled=can_fetch, note="" if can_fetch else "Not available",
                   hint="Downloads artwork for all games and apps now. Your own images are kept."),
            # value stays empty: the key never goes back to the UI
            text("home.sgdb_key", "SteamGridDB key", "", secret=True, note=key_note, hint=key_hint),
        ]
        return Page(AREA_ID, self.label, rows)

    def _theme_row(self):
        current = str(self._cfg("ui.theme") or "")
        options = [option("", THEME_STANDARD)]
        options += [option(key, name) for key, (name, _) in themes.BUILTIN.items()]
        options += [option(themes.FILE_PREFIX + name, name, note=THEME_OWN) for name in themes.user_themes()]
        if not any(o["value"] == current for o in options):
            current = ""                                # deleted custom design: the default applies again
        return select("home.theme", "Theme", current, options, hint=THEME_HINT, default=DEFAULTS["ui.theme"])

    def _background_rows(self) -> list:
        """Background (E121): the choice and, depending on it, image or slideshow and the folder."""
        mode = gallery.mode_of(self.config)
        rows = [select("home.background", "Background", mode, [option(v, l) for v, l in BACKGROUND_CHOICES],
                       hint=BACKGROUND_HINT, default=DEFAULTS["ui.background"])]
        if mode == "image":
            image = gallery.image_of(self.config)
            hit = gallery.checked(image) if image else None
            note = gallery.describe(hit[0], i18n.language(self.config)) if hit else (IMAGE_GONE if image else NO_IMAGE)
            rows.append(action("home.background_pick", "Choose picture", note=note, hint=PICK_HINT))
        elif mode == "slideshow":
            slides = gallery.slides_of(self.config)
            n = gallery.count(gallery.slide_sources(slides))
            rows.append(select("home.background_slides", "Slideshow pictures", slides,
                               [option(v, l) for v, l in SLIDES_CHOICES], default=DEFAULTS["ui.background_slides"],
                               note="No pictures" if not n else "1 picture" if n == 1 else "%d pictures" % n))
            rows.append(select("home.background_interval", "Next picture", gallery.interval_of(self.config),
                               [option(v, l) for v, l in INTERVAL_CHOICES], default=DEFAULTS["ui.background_interval"]))
        if mode != "game":
            folder = os.path.basename(gallery.wallpaper_folder())
            rows.append(action("home.background_folder", "Open the “%s” folder" % folder, hint=FOLDER_HINT))
        return rows

    def _set_background(self, row_id: str, value):
        if row_id == "home.background":
            if value not in gallery.MODES:
                raise SettingsError("This background doesn't exist.")
            self.config.set("ui.background", value)
            out = {"refresh": True}
            if value == "image" and gallery.checked(gallery.image_of(self.config)) is None:
                out.update(ui="gallery", params={"pick": "background"})     # pick an image right away
            return out
        if row_id == "home.background_slides":
            if value not in gallery.SLIDES:
                raise SettingsError("This choice doesn't exist.")
            self.config.set("ui.background_slides", value)
            return {"refresh": True}
        if isinstance(value, bool) or value not in gallery.INTERVALS:
            raise SettingsError("This interval doesn't exist.")
        self.config.set("ui.background_interval", int(value))
        return None

    def set(self, row_id: str, value):
        if row_id in ("home.background", "home.background_slides", "home.background_interval"):
            return self._set_background(row_id, value)
        if row_id == "home.theme":
            if not themes.valid(value):
                raise SettingsError("This theme doesn't exist (anymore).")
            self.config.set("ui.theme", str(value or ""))
            return None
        if row_id in ("home.intro", "home.suspend_video"):
            return self._set_video_choice(row_id, value)        # E130
        if row_id in _TOGGLES:
            self.config.set(_TOGGLES[row_id][0], bool(value))
            return None
        if row_id in _WIDGETS:
            self.config.set(_WIDGETS[row_id][0], bool(value))
            return None
        if row_id == "home.sgdb_key":
            return self._set_key(value)
        raise SettingsError("This setting can't be changed.")

    def _set_key(self, value) -> dict:
        key = "".join(str(value or "").split())         # spaces and line endings from typing
        if not key:
            # empty input = remove the key
            had = self._has_key()
            self.config.set("library.sgdb_key", "")
            return {"message": "The key was removed." if had else "No key entered.",
                    "refresh": True}
        if not _KEY.match(key):
            # never return or log the input itself
            raise SettingsError("That doesn't look like a SteamGridDB key.")
        self.config.set("library.sgdb_key", key)
        return {"message": "The key is saved.", "refresh": True}

    def action(self, row_id: str, value=None):
        if row_id == "home.background_pick":
            return {"ui": "gallery", "params": {"pick": "background"}}
        if row_id == "home.background_folder":
            try:
                folder = gallery.ensure_wallpaper_folder()
            except OSError as e:
                raise SettingsError("The folder couldn't be created.") from e
            return {"ui": "explorer", "params": {"start": folder}}
        if row_id == "home.fetch_all_art":
            fn = self.extra.get("fetch_all_art")
            if not callable(fn):
                raise SettingsError("That's not available right now.")
            result = call_or_raise(fn)
            result = result if isinstance(result, dict) else {}
            message = str(result.get("message") or "")
            if not message:
                total = result.get("total")
                if result.get("started") is False:
                    message = "There's nothing to download right now."
                elif isinstance(total, int) and not isinstance(total, bool) and total > 0:
                    message = "Downloading images for %d entries." % total
                else:
                    message = "Downloading images."
            return {"message": message}
        if row_id == "home.sgdb_key":
            # Text rows may also send their input as an action (contract in rows.py)
            return self._set_key(value)
        if row_id in ("home.intro_video", "home.suspend_video_pick"):
            return {"ui": "boot-videos", "params": {"kind": _VIDEO_ROWS[row_id]}}     # E130: choice on screen
        if row_id in ("home.intro_video_remove", "home.suspend_video_remove"):
            return self._remove_video(_VIDEO_ROWS[row_id])
        raise SettingsError("This action doesn't exist.")

    # ------------------------------------------------------------ startup animation and sleep-mode video (E130)
    def _intro_style(self) -> str:
        if self._cfg("ui.intro") is False:
            return "off"
        style = self._cfg("ui.intro_style")
        return style if style in ("own", "video") else "own"

    def _intro_rows(self) -> list:
        """Startup animation: Own · Video · Off; with "Video" the chosen video (choice on screen, remove).
        Below that the sleep-mode video: Off · Video, likewise."""
        style = self._intro_style()
        rows = [select("home.intro", "Startup animation", style, [option(v, l) for v, l in INTRO_CHOICES],
                       hint=INTRO_VIDEO_HINT, default="own")]
        boot = bootvideos.Repo(_video_folder(), "", base=None).meta("boot")
        if style == "video":
            rows.append(action("home.intro_video", "Boot video", note=_video_note(boot), hint=VIDEO_PICK_HINT))
            if boot:
                rows.append(confirm_action("home.intro_video_remove", "Remove boot video", "Remove boot video?",
                                           VIDEO_REMOVE_TEXT, ok="Remove"))
        on = self._cfg("ui.suspend_video") == "video"
        rows.append(select("home.suspend_video", "Sleep video", "video" if on else "off",
                           [option(v, l) for v, l in SUSPEND_CHOICES], hint=SUSPEND_HINT,
                           default=DEFAULTS["ui.suspend_video"]))
        if on:
            sleep = bootvideos.Repo(_video_folder(), "", base=None).meta("suspend")
            rows.append(action("home.suspend_video_pick", "Video before sleep", note=_video_note(sleep),
                               hint=VIDEO_PICK_HINT))
            if sleep:
                rows.append(confirm_action("home.suspend_video_remove", "Remove sleep video",
                                           "Remove sleep video?", VIDEO_REMOVE_TEXT, ok="Remove"))
        return rows

    def _set_video_choice(self, row_id: str, value):
        """Choice of the startup animation or the sleep-mode video. "Video" without a stored video opens the
        choice on screen right away (like “Custom picture” for the background)."""
        kind = _VIDEO_ROWS[row_id]
        if kind == "boot":
            if value not in ("own", "video", "off"):
                raise SettingsError("That start animation doesn't exist.")
            self.config.set("ui.intro", value != "off")
            if value != "off":
                self.config.set("ui.intro_style", value)
        else:
            if value not in ("off", "video"):
                raise SettingsError("This choice doesn't exist.")
            self.config.set("ui.suspend_video", value)
        out = {"refresh": True}
        if value == "video" and bootvideos.Repo(_video_folder(), "", base=None).meta(kind) is None:
            out.update(ui="boot-videos", params={"kind": kind})
        return out

    def _remove_video(self, kind: str) -> dict:
        gone = bootvideos.Repo(_video_folder(), "", base=None).remove(kind)
        if kind == "boot":
            self.config.set("ui.intro_style", "own")
        else:
            self.config.set("ui.suspend_video", "off")
        message = ("The boot video was removed." if kind == "boot" else "The sleep video was removed.") \
            if gone else "No video is saved."
        return {"message": message, "refresh": True}

    # ------------------------------------------------------------ Widgets (E126)
    def _widgets_link(self):
        on = sum(1 for key, _label, _hint in _WIDGETS.values() if self._cfg(key))
        note = "All on" if on == len(_WIDGETS) else "All off" if not on else "%d of %d on" % (on, len(_WIDGETS))
        return link(WIDGETS_PAGE, "Widgets", WIDGETS_PAGE, note=note, hint=WIDGETS_HINT)

    def _widgets_page(self) -> Page:
        rows = [toggle(row_id, label, self._cfg(key), hint=hint, default=DEFAULTS[key])
                for row_id, (key, label, hint) in _WIDGETS.items()]
        return Page(WIDGETS_PAGE, "Widgets", rows)


def make_area(deps) -> HomeArea:
    return HomeArea(deps)
