"""GTK 4 window of the browser, built on WebKit (E59). Started via app/bin/couch-browser.

Environment (set by the launcher, launch/apps.py):
    COUCH_BROWSER_HOME        Start page (otherwise start.html next to it)
    COUCH_BROWSER_SEARCH      Search address with %s (otherwise address.DEFAULT_SEARCH)
    COUCH_BROWSER_DOWNLOADS   List of downloads the Home handles (otherwise <state>/downloads.json)
    COUCH_BROWSER_REQUESTS    Folder for download requests to the Home (otherwise <state>/download-requests)
    COUCH_BROWSER_DOWNLOAD_DIR  Download destination (otherwise the download folder, paths.download_dir)
    COUCH_BROWSER_LOCAL_DOWNLOADS  List of downloads WebKit fetches itself (otherwise browser-downloads.json
                              next to the Home's list)
    COUCH_BROWSER_SIZE        "WxH" instead of the screen size (tests)
    COUCH_BROWSER_OPEN        Address loaded instead of the start page (Store: buy, sign in)
    COUCH_BROWSER_CLOSE_AFTER "steam-txn" (game purchase: closes on reaching steam://close/…) | "steam-login": after sign-in
                              the browser closes itself (Store, E69); also arrives with the request ("close").
    COUCH_BROWSER_OPEN_FILE   Request {url, at, close} from the Home to the running browser (otherwise
                              <state>/browser-open.json, paths.browser_open_file); read every 2 s
    COUCH_OSK_SOCK            Input for on-screen keyboard text (otherwise <run>/osk-browser.sock)
"""
from __future__ import annotations

import json
import os
import re
import signal
import sys
import time

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Gdk", "4.0")
gi.require_version("Soup", "3.0")
gi.require_version("WebKit", "6.0")
from gi.repository import Gdk, Gio, GLib, Gtk, Soup, WebKit  # noqa: E402

from .. import i18n, log, oskdirect, paths, system  # noqa: E402
from . import adblock, address, bookmarks, downloads, popups  # noqa: E402
from .prefs import Prefs, ZOOM_MAX, ZOOM_MIN, render_start  # noqa: E402
from ..store import steam_account  # noqa: E402


_log = log.get("browser")
# Language of the UI controls (2026-10-25): COUCH_LANG from startup (launch/apps.py, i18n.language)
LANG = os.environ.get("COUCH_LANG", "de")


def _t(text: str) -> str:
    return i18n.t(text, LANG)


ZOOM_STEP = 0.1
MEMORY_LIMIT_MB = 2048             # per page process; above that WebKit clears its caches
# E138: no separate page process per website. With process swapping WebKit kept every visited page as its
# own process (300–600 MB) in the pool: after 8 pages 13 processes and 2.7 GB instead of 3 and 0.7 GB,
# with the same load times (measured 2026-10-28, 4K)
FEATURES_OFF = ("ProcessSwapOnCrossSiteNavigation",)
TOAST_MS = 4500
CRASH_LIMIT = 3                    # how often per minute the browser reloads a crashed page
POPUP_WAIT_MS = 10000              # how long a page's window may stay blank (E89)
SINK_MS = 5000                     # how long the dummy window of a blocked pop-up lives
BLOCKED_OFFER_S = 15               # how long the bar offers a blocked pop-up

CSS = """
* { font-family: "Noto Sans", sans-serif; }
window.couch-browser { background: #0b0c10; }
.bar { background: #15171d; padding: 10px 18px; }
.bar button { min-width: 56px; min-height: 56px; padding: 0; border-radius: 28px; background: #23262e;
              color: #e9ecf2; border: none; box-shadow: none; }
.bar button:hover { background: #3a4150; }
.bar button:disabled { color: #50545e; background: #1b1d23; }
.bar button image { -gtk-icon-size: 28px; }
.bar entry { min-height: 56px; font-size: 22px; border-radius: 28px; padding: 0 24px; background: #23262e;
             color: #ffffff; border: 2px solid transparent; box-shadow: none; }
.bar entry:focus-within { border-color: #3d8bfd; background: #1c2333; }
.zoom { font-size: 19px; color: #a9afbd; min-width: 76px; }
.dl { font-size: 20px; color: #8fc3ff; padding: 0 8px; }
progressbar.loading trough { min-height: 4px; background: transparent; border: none; }
progressbar.loading progress { min-height: 4px; background: #3d8bfd; border: none; }
.toast { background: rgba(21, 23, 29, 0.94); color: #ffffff; font-size: 22px; padding: 16px 28px;
         border-radius: 18px; margin-bottom: 48px; }
popover.menu > contents { background: #1b1e26; border-radius: 20px; padding: 14px; }
.menu button { min-height: 58px; font-size: 22px; padding: 0 22px; border-radius: 14px; background: #262a34;
               color: #eef1f6; border: none; box-shadow: none; }
.menu button:hover { background: #3a4150; }
.menu button.danger { color: #ffb4b4; }
.menu .favrow label { font-size: 21px; color: #eef1f6; }
.menu .favrow button { min-width: 58px; padding: 0; }
.menu .title { font-size: 19px; color: #9aa1b0; margin: 4px 6px 8px 6px; }
.bar button.wide { padding: 0 22px; font-size: 19px; background: #3a2f1c; color: #ffd38a; }
.popup { background: #15171d; border: 3px solid #3d8bfd; border-radius: 18px; }
.popup-head { padding: 8px 10px 8px 24px; }
.popup-head label { font-size: 20px; color: #c9cfdb; }
.popup-head button { min-height: 52px; padding: 0 24px; font-size: 20px; border-radius: 26px; background: #23262e;
                     color: #ffffff; border: none; box-shadow: none; }
.popup-head button:hover { background: #3a4150; }
"""


def _features_off(settings, names) -> None:
    """Turns off WebKit features this WebKit version knows; unknown names are ignored."""
    features = WebKit.Settings.get_all_features()
    for i in range(features.get_length()):
        feature = features.get(i)
        if feature.get_identifier() in names:
            settings.set_feature_enabled(feature, False)


def _env_path(name: str, default: str) -> str:
    value = os.environ.get(name, "")
    return value if value else default


def download_dir() -> str:
    # same place as the Home (E99): in test mode in the cage, not in the real ~/Downloads
    return os.environ.get("COUCH_BROWSER_DOWNLOAD_DIR") or paths.download_dir()







class Browser:
    def __init__(self, app: Gtk.Application):
        self.app = app
        data = os.path.join(paths.data_dir(), "browser")
        cache = os.path.join(paths.cache_dir(), "browser")
        for d in (data, cache):
            os.makedirs(d, exist_ok=True)
        # Defaults from the console settings apply only until something is chosen in the menu
        self.close_after = os.environ.get("COUCH_BROWSER_CLOSE_AFTER", "")   # Store-Anmeldung (E69)
        self.prefs = Prefs(os.path.join(data, "prefs.json"), os.environ.get("COUCH_BROWSER_HOME", ""),
                           os.environ.get("COUCH_BROWSER_SEARCH", ""))
        self.start_file = os.path.join(data, "start.html")
        self.bookmarks_file = os.path.join(data, "bookmarks.html")
        self.bookmark_count = self.write_bookmarks()
        self.write_start()
        # Own folder next to the cache (which WebKit's network process manages). For
        # compiling, WebKit needs a valid TMPDIR, otherwise "Internal I/O error" (seen in a trial run)
        self.filter_store = WebKit.UserContentFilterStore.new(os.path.join(paths.cache_dir(), "browser-filters"))
        self.filter = None
        self._filter_source = None
        self.dl_dir = download_dir()
        self.dl_list = _env_path("COUCH_BROWSER_DOWNLOADS", paths.downloads_file())
        self.requests = _env_path("COUCH_BROWSER_REQUESTS", paths.download_requests_dir())
        self.handed: dict = {}                     # downloads the Home takes over
        self.local: dict = {}                      # downloads WebKit fetches itself (blob:, POST …) -> entry
        # E99: they also appear in the Control Center (the Home reads the file); before, only a toast
        self.local_log = downloads.LocalLog(_env_path(
            "COUCH_BROWSER_LOCAL_DOWNLOADS", os.path.join(os.path.dirname(self.dl_list), downloads.LOCAL_FILE)))
        self.lang = os.environ.get("LANG", "").split(".")[0].replace("_", "-")
        self.crashes: list[float] = []
        self._toast_timer = 0

        self.session = WebKit.NetworkSession.new(data, cache)
        self.session.get_cookie_manager().set_persistent_storage(
            os.path.join(data, "cookies.sqlite"), WebKit.CookiePersistentStorage.SQLITE)
        self.session.connect("download-started", self.on_download)
        self.import_steam_cookies()                 # a conta do Aurelia, se o Home a deixou (sem login na Steam)
        # Memory (E61): if a page process grows beyond MEMORY_LIMIT_MB, WebKit clears its
        # caches; it keeps no prepared pages for "Back" (page cache)
        pressure = WebKit.MemoryPressureSettings.new()
        pressure.set_memory_limit(MEMORY_LIMIT_MB)
        self.context = WebKit.WebContext(memory_pressure_settings=pressure)
        self.view = WebKit.WebView(web_context=self.context, network_session=self.session)
        st = self.view.get_settings()
        st.set_enable_page_cache(False)
        st.set_enable_developer_extras(False)
        st.set_javascript_can_open_windows_automatically(False)
        st.set_enable_smooth_scrolling(True)
        st.set_media_playback_requires_user_gesture(False)
        st.set_enable_back_forward_navigation_gestures(False)
        _features_off(st, FEATURES_OFF)
        self.view.set_zoom_level(self.prefs.zoom)
        self.apply_adblock()
        self.view.set_vexpand(True)
        self.view.set_hexpand(True)
        for name, fn in (("notify::uri", self.on_uri), ("notify::estimated-progress", self.on_progress),
                         ("load-changed", self.on_load),
                         ("decide-policy", self.on_policy),
                         ("create", self.on_create), ("permission-request", self.on_permission),
                         ("enter-fullscreen", self.on_fullscreen), ("leave-fullscreen", self.on_unfullscreen),
                         ("web-process-terminated", self.on_crash), ("close", lambda *_: None)):
            self.view.connect(name, fn)

        self.win = Gtk.ApplicationWindow(application=app, title="Browser")
        self.win.add_css_class("couch-browser")
        self.win.set_decorated(False)
        self._size_window()
        self.bar = self._bar()
        self.progress = Gtk.ProgressBar()
        self.progress.add_css_class("loading")
        self.progress.set_visible(False)
        self.toast = Gtk.Label(halign=Gtk.Align.CENTER, valign=Gtk.Align.END, wrap=True, max_width_chars=70)
        self.toast.add_css_class("toast")
        self.toast.set_visible(False)
        self.toast.set_can_target(False)
        stage = Gtk.Overlay()
        self.stage = stage
        self.popup = None               # window a page opens with window.open (sign-ins)
        self.popup_frame = None         # its frame above the page, only once it is shown (E89)
        self.popup_uri = ""
        self.popup_allowed = False
        self.popup_ready = False
        self._popup_timer = 0
        self.blocked_uri = ""
        self._blocked_timer = 0
        self._blocked_at = 0.0
        self._sinks: list = []
        stage.set_child(self.view)
        stage.add_overlay(self.toast)
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
        box.append(self.bar)
        box.append(self.progress)
        box.append(stage)
        self.win.set_child(box)

        keys = Gtk.EventControllerKey()
        keys.set_propagation_phase(Gtk.PropagationPhase.CAPTURE)
        keys.connect("key-pressed", self.on_key)
        self.win.add_controller(keys)
        clicks = Gtk.GestureClick(button=0)          # Maustasten 8/9 (L1/R1 in padmouse)
        clicks.set_propagation_phase(Gtk.PropagationPhase.CAPTURE)
        clicks.connect("pressed", self.on_click)
        self.win.add_controller(clicks)
        self.win.connect("close-request", lambda *_: self.quit() or True)

        self.update_buttons()
        self.update_downloads()
        self.osk = None
        try:                                    # on-screen keyboard text directly (oskdirect)
            self.osk = oskdirect.Server(_env_path("COUCH_OSK_SOCK", paths.osk_socket("browser")), self.osk_text)
        except OSError as e:
            _log.warning("On-screen keyboard input: %s", e)
        self.view.load_uri(os.environ.get("COUCH_BROWSER_OPEN") or self.home_uri)
        self.win.present()
        self.win.fullscreen()
        self.view.grab_focus()

    # ------------------------------------------------------------ Aufbau
    def _size_window(self) -> None:
        size = os.environ.get("COUCH_BROWSER_SIZE", "")
        try:
            w, h = (int(v) for v in size.lower().split("x"))
        except ValueError:
            w = h = 0
        if w <= 0 or h <= 0:
            display = Gdk.Display.get_default()
            monitors = display.get_monitors() if display else None
            mon = monitors.get_item(0) if monitors is not None and monitors.get_n_items() else None
            geo = mon.get_geometry() if mon else None
            w, h = (geo.width, geo.height) if geo else (1920, 1080)
        self.win.set_default_size(w, h)

    def _button(self, icon: str, tip: str, fn) -> Gtk.Button:
        b = Gtk.Button.new_from_icon_name(icon)
        b.set_tooltip_text(_t(tip))
        b.set_focus_on_click(False)
        b.connect("clicked", lambda *_: fn())
        return b

    def _bar(self) -> Gtk.Box:
        bar = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=10)
        bar.add_css_class("bar")
        self.back = self._button("go-previous-symbolic", "Back (L1)", self.go_back)
        self.fwd = self._button("go-next-symbolic", "Vor (R1)", self.go_forward)
        self.reload = self._button("view-refresh-symbolic", "Reload", self.reload_or_stop)
        self.homeb = self._button("go-home-symbolic", "Home page", self.go_home)
        self.marks = self._button("user-bookmarks-symbolic", "Bookmarks", self.open_bookmarks)
        self.entry = Gtk.Entry(hexpand=True, placeholder_text="Search or enter address")
        self.entry.set_input_purpose(Gtk.InputPurpose.URL)
        self.entry.connect("activate", self.on_go)
        focus = Gtk.EventControllerFocus()
        focus.connect("enter", lambda *_: GLib.idle_add(self._select_all))
        self.entry.add_controller(focus)
        self.zoom_out = self._button("zoom-out-symbolic", "Zoom out", lambda: self.zoom(-ZOOM_STEP))
        self.zoom_label = Gtk.Label()
        self.zoom_label.add_css_class("zoom")
        self.zoom_in = self._button("zoom-in-symbolic", "Zoom in", lambda: self.zoom(+ZOOM_STEP))
        self.dl_label = Gtk.Label()
        self.dl_label.add_css_class("dl")
        self.menu_button = Gtk.MenuButton(icon_name="open-menu-symbolic", tooltip_text="Menu")
        self.menu_button.set_focus_on_click(False)
        self.menu = self._menu()
        self.menu_button.set_popover(self.menu)
        # Open the blocked pop-up after all (E89): appears only briefly after blocking
        self.blocked_btn = Gtk.Button(label=_t("Open pop-up"))
        self.blocked_btn.add_css_class("wide")
        self.blocked_btn.set_focus_on_click(False)
        self.blocked_btn.set_visible(False)
        self.blocked_btn.connect("clicked", lambda *_: self.open_blocked())
        for w in (self.back, self.fwd, self.reload, self.homeb, self.marks, self.entry, self.blocked_btn, self.dl_label,
                  self.zoom_out, self.zoom_label, self.zoom_in, self.menu_button):
            bar.append(w)
        self._zoom_text()
        return bar

    def _select_all(self) -> bool:
        self.entry.select_region(0, -1)
        return False

    # ------------------------------------------------------------ Optionen (E61)
    @property
    def home_uri(self) -> str:
        return self.prefs.home or GLib.filename_to_uri(self.start_file, None)

    @property
    def search(self) -> str:
        return self.prefs.search_pattern()

    def write_start(self) -> None:
        marks = (GLib.filename_to_uri(self.bookmarks_file, None), self.bookmark_count)
        try:
            tmp = self.start_file + ".neu"
            with open(tmp, "w", encoding="utf-8") as f:
                f.write(render_start(self.prefs, marks, _t))
            os.replace(tmp, self.start_file)
        except OSError as e:
            _log.warning("Start page not writable: %s", e)

    def write_bookmarks(self) -> int:
        """Bookmarks from Chrome (Google account) as a page (E89); returns their count."""
        book = bookmarks.load(paths.home())
        try:
            tmp = self.bookmarks_file + ".neu"
            with open(tmp, "w", encoding="utf-8") as f:
                f.write(bookmarks.render(book, _t))
            os.replace(tmp, self.bookmarks_file)
        except OSError as e:
            _log.warning("Bookmarks not writable: %s", e)
        return book["count"]

    def open_bookmarks(self) -> None:
        count = self.write_bookmarks()             # fresh: Chrome may have synced in the meantime
        if count != self.bookmark_count:
            self.bookmark_count = count
            self.write_start()
        self.view.load_uri(GLib.filename_to_uri(self.bookmarks_file, None))
        self.view.grab_focus()

    def changed(self) -> None:
        """Options saved, start page new; if the browser is showing it right now, reload."""
        self.prefs.save()
        self.write_start()
        if (self.view.get_uri() or "") == GLib.filename_to_uri(self.start_file, None):
            self.view.reload()

    def apply_adblock(self) -> None:
        ucm = self.view.get_user_content_manager()
        if not self.prefs.adblock:
            ucm.remove_all_filters()
            return
        if self.filter is not None:
            ucm.add_filter(self.filter)
            return

        def saved(store, result) -> None:
            self._filter_source = None
            try:
                self.filter = store.save_finish(result)
            except GLib.Error as e:
                _log.error("Ad blocker could not be compiled: %s", e.message)
                return
            if self.prefs.adblock:
                ucm.add_filter(self.filter)

        def loaded(store, result) -> None:
            try:
                self.filter = store.load_finish(result)
            except GLib.Error:
                # Hold on to the rules until WebKit is done: it reads them in the background, and
                # a freed buffer ended in the browser as "Internal I/O error"
                self._filter_source = GLib.Bytes.new(adblock.rules_json().encode())
                store.save(adblock.IDENTIFIER, self._filter_source, None, saved)
                return
            if self.prefs.adblock:
                ucm.add_filter(self.filter)
        self.filter_store.load(adblock.IDENTIFIER, None, loaded)

    # ------------------------------------------------------------ Menu
    def _menu(self) -> Gtk.Popover:
        pop = Gtk.Popover()
        pop.add_css_class("menu")
        self.menu_stack = Gtk.Stack()
        self.menu_stack.set_vhomogeneous(False)      # as tall as the shown page, not as the longest
        self.menu_stack.set_hhomogeneous(False)
        pop.set_child(self.menu_stack)
        pop.connect("show", lambda *_: self._fill_menu())
        return pop

    def _menu_button(self, text: str, fn, css: str = "") -> Gtk.Button:
        b = Gtk.Button(label=_t(text))
        b.set_focus_on_click(False)
        if css:
            b.add_css_class(css)
        b.get_child().set_xalign(0)
        b.connect("clicked", lambda *_: fn())
        return b

    def _fill_menu(self, page: str = "main") -> None:
        for child in list(self.menu_stack):
            self.menu_stack.remove(child)
        uri = self.view.get_uri() or ""
        web = uri.startswith(("http://", "https://"))
        main = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8)
        if web and self.prefs.is_favorite(uri):
            main.append(self._menu_button("★  Remove from Favorites", self.menu_unfavorite))
        elif web:
            main.append(self._menu_button("☆  Add to Favorites", self.menu_favorite))
        main.append(self._menu_button("Edit Favorites …", lambda: self._fill_menu("favs")))
        if web and self.prefs.home != uri:
            main.append(self._menu_button("Set this page as start page", self.menu_set_home))
        if self.prefs.home:
            main.append(self._menu_button("Start page: Favorites tiles", self.menu_reset_home))
        main.append(self._menu_button("Search with: %s" % self.prefs.search_name(), self.menu_next_search))
        main.append(self._menu_button("Ad blocker: %s" % ("an" if self.prefs.adblock else "aus"), self.menu_adblock))
        main.append(self._menu_button("Clear browsing data …", lambda: self._fill_menu("clear"), "danger"))
        self.menu_stack.add_named(main, "main")

        favs = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8)
        title = Gtk.Label(label=_t("Favorites (order on Home)"), xalign=0)
        title.add_css_class("title")
        favs.append(title)
        if not self.prefs.favorites:
            favs.append(Gtk.Label(label=_t("No favorites yet."), xalign=0))
        for fav in self.prefs.favorites:
            row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
            row.add_css_class("favrow")
            label = Gtk.Label(label=fav["title"], xalign=0, hexpand=True, ellipsize=3, max_width_chars=28)
            row.append(label)
            row.append(self._button("go-up-symbolic", "Move up", lambda u=fav["url"]: self.menu_move(u)))
            row.append(self._button("user-trash-symbolic", "Remove", lambda u=fav["url"]: self.menu_remove(u)))
            favs.append(row)
        favs.append(self._menu_button("‹  Back", lambda: self._fill_menu("main")))
        self.menu_stack.add_named(favs, "favs")

        clear = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8)
        note = Gtk.Label(label=_t("Clear history, cookies, sign-ins and cache?"), xalign=0, wrap=True,
                         max_width_chars=34)
        note.add_css_class("title")
        clear.append(note)
        clear.append(self._menu_button("Delete", self.menu_clear, "danger"))
        clear.append(self._menu_button("Cancel", lambda: self._fill_menu("main")))
        self.menu_stack.add_named(clear, "clear")
        self.menu_stack.set_visible_child_name(page)

    def menu_favorite(self) -> None:
        uri = self.view.get_uri() or ""
        if self.prefs.add_favorite(uri, self.view.get_title() or ""):
            self.changed()
            self.show_toast("Added to Favorites.")
        self.menu.popdown()

    def menu_unfavorite(self) -> None:
        if self.prefs.remove_favorite(self.view.get_uri() or ""):
            self.changed()
            self.show_toast("Removed from Favorites.")
        self.menu.popdown()

    def menu_move(self, url: str) -> None:
        if self.prefs.move_favorite(url, -1):
            self.changed()
        self._fill_menu("favs")

    def menu_remove(self, url: str) -> None:
        if self.prefs.remove_favorite(url):
            self.changed()
        self._fill_menu("favs")

    def menu_set_home(self) -> None:
        if self.prefs.set_home(self.view.get_uri() or ""):
            self.changed()
            self.show_toast("Start page set.")
        self.menu.popdown()

    def menu_reset_home(self) -> None:
        self.prefs.reset_home()
        self.changed()
        self.show_toast("Start page: your Favorites.")
        self.menu.popdown()

    def menu_next_search(self) -> None:
        self.prefs.next_search()
        self.changed()
        self._fill_menu("main")

    def menu_adblock(self) -> None:
        self.prefs.adblock = not self.prefs.adblock
        self.prefs.save()
        self.apply_adblock()
        self.view.reload()
        self._fill_menu("main")

    def menu_clear(self) -> None:
        manager = self.session.get_website_data_manager()

        def done(mgr, result) -> None:
            try:
                mgr.clear_finish(result)
                self.show_toast("Browsing data cleared.")
            except GLib.Error as e:
                self.show_toast("Couldn't delete: %s" % e.message)
        manager.clear(WebKit.WebsiteDataTypes.ALL, 0, None, done)
        self.menu.popdown()

    # ------------------------------------------------------------ Bedienung
    def go_back(self) -> None:
        if self.popup_frame is not None:           # back (L1) first closes the page's window
            self.close_popup()
        elif self.view.can_go_back():
            self.view.go_back()

    def go_forward(self) -> None:
        if self.view.can_go_forward():
            self.view.go_forward()

    def go_home(self) -> None:
        self.view.load_uri(self.home_uri)
        self.view.grab_focus()

    def reload_or_stop(self) -> None:
        if self.view.is_loading():
            self.view.stop_loading()
        else:
            self.view.reload()

    def on_go(self, *_a) -> None:
        uri = address.to_uri(self.entry.get_text(), self.search)
        if uri:
            self.view.load_uri(uri)
            self.view.grab_focus()

    def zoom(self, step: float) -> None:
        z = round(min(ZOOM_MAX, max(ZOOM_MIN, self.view.get_zoom_level() + step)), 2)
        self.view.set_zoom_level(z)
        self.prefs.zoom = z
        self.prefs.save()
        self._zoom_text()

    def _zoom_text(self) -> None:
        self.zoom_label.set_text("%d %%" % round(self.view.get_zoom_level() * 100))

    def on_key(self, _ctl, keyval, _code, state) -> bool:
        if keyval == Gdk.KEY_Escape and self.popup_frame is not None:
            # circle closes the shown sign-in window, not the page (like go_back; a window not yet
            # shown, E89, stays and does not swallow the key)
            self.close_popup()
            return True
        ctrl = bool(state & Gdk.ModifierType.CONTROL_MASK)
        alt = bool(state & Gdk.ModifierType.ALT_MASK)
        if keyval == Gdk.KEY_Escape and self.entry.has_focus():
            self.on_uri()
            self.view.grab_focus()
            return True
        if keyval == Gdk.KEY_F5 or (ctrl and keyval in (Gdk.KEY_r, Gdk.KEY_R)):
            self.view.reload()
            return True
        if ctrl and keyval in (Gdk.KEY_l, Gdk.KEY_L):
            self.entry.grab_focus()
            return True
        if alt and keyval == Gdk.KEY_Left:
            self.go_back()
            return True
        if alt and keyval == Gdk.KEY_Right:
            self.go_forward()
            return True
        if ctrl and keyval in (Gdk.KEY_plus, Gdk.KEY_equal, Gdk.KEY_KP_Add):
            self.zoom(+ZOOM_STEP)
            return True
        if ctrl and keyval in (Gdk.KEY_minus, Gdk.KEY_KP_Subtract):
            self.zoom(-ZOOM_STEP)
            return True
        return False

    def on_click(self, gesture, _n, _x, _y) -> None:
        button = gesture.get_current_button()
        if button == 8:
            self.go_back()
        elif button == 9:
            self.go_forward()
        else:
            return
        gesture.set_state(Gtk.EventSequenceState.CLAIMED)

    # ------------------------------------------------------------ Seite
    def on_uri(self, *_a) -> None:
        if not self.entry.has_focus():
            self.entry.set_text(address.shown(self.view.get_uri() or ""))
        self.update_buttons()

    def on_progress(self, *_a) -> None:
        self.progress.set_fraction(self.view.get_estimated_progress())

    def on_load(self, _view, event) -> None:
        loading = event != WebKit.LoadEvent.FINISHED
        uri = self.view.get_uri() or ""
        if not loading and self.close_after == "steam-login":
            # Signed in, even if Steam does not pass the marker through in redir: any store page
            # other than the sign-in counts as done
            uri = self.view.get_uri() or ""
            if uri.startswith("https://store.steampowered.com/") and "/login" not in uri:
                self.login_done()
                return
        self.progress.set_visible(loading)
        self.reload.set_icon_name("process-stop-symbolic" if loading else "view-refresh-symbolic")
        self.reload.set_tooltip_text(_t("Stop loading" if loading else "Reload"))
        self.update_buttons()





    def update_buttons(self) -> None:
        self.back.set_sensitive(self.popup_frame is not None or self.view.can_go_back())
        self.fwd.set_sensitive(self.view.can_go_forward())






    def login_done(self, delay_ms: int = 300) -> None:
        """Sign-in for the Store done: browser closes, the Home shows the Store again (E69)."""
        _log.info("Sign-in done (%s), browser closing", self.close_after or "Store")
        self.close_after = ""
        GLib.timeout_add(delay_ms, self.quit)

    def take_steam_txn(self, uri: str) -> None:
        """Purchase of a game (close_after "steam-txn"): the Steam approval page ends in steam://close/authorize…
        (approved) or steam://close/cancel… (cancelled). The result goes to steam-txn.json, from where the Home picks it up and passes it
        on to Aurelia; the browser closes."""
        try:
            tmp = paths.steam_txn_file() + ".neu"
            with open(tmp, "w", encoding="utf-8") as fh:
                json.dump({"url": uri, "at": time.time()}, fh)
            os.replace(tmp, paths.steam_txn_file())
        except OSError as e:
            _log.warning("Purchase: the result could not be written: %s", e)
        self.login_done(300)

    def on_policy(self, _view, decision, kind) -> bool:
        if kind == WebKit.PolicyDecisionType.NAVIGATION_ACTION:
            uri = decision.get_navigation_action().get_request().get_uri() or ""
            if steam_account.LOGIN_DONE in uri and uri.startswith("https://store.steampowered.com/"):
                decision.ignore()
                self.login_done()
                return True
            if self.close_after == "steam-txn" and uri.startswith("steam://close/"):
                decision.ignore()
                self.take_steam_txn(uri)
                return True
        if kind == WebKit.PolicyDecisionType.NEW_WINDOW_ACTION:
            action = decision.get_navigation_action()
            uri = action.get_request().get_uri() or ""
            if self.close_after == "steam-txn" and uri.startswith("steam://close/"):
                decision.ignore()
                self.take_steam_txn(uri)
                return True
            if action.get_navigation_type() != WebKit.NavigationType.LINK_CLICKED:
                # Window opened by a page (window.open, e.g. "Sign in with Steam/Google"
                # at GOG): it needs the connection to its page (window.opener), otherwise
                # the sign-in never comes back. So a real window above the page; whether it is
                # shown is decided by on_create (E89)
                decision.use()
                return True
            # Links with target=_blank: in the same window, unless they lead to advertising
            decision.ignore()
            if self.prefs.adblock and adblock.is_ad(uri):
                self.popup_blocked(uri)
            elif uri:
                self.view.load_uri(uri)
            return True
        if kind == WebKit.PolicyDecisionType.RESPONSE and not decision.is_mime_type_supported():
            decision.download()
            return True
        return False

    # ------------------------------------------------------------ Page window (E89)
    # Until E88 every window lay above the page immediately. Ad windows stayed blank or were
    # blocked, but still covered the page and took every click (request 2026-10-21). Now
    # popups.verdict judges: only the same page or a sign-in is shown, with a frame and
    # "Close"; an empty window waits invisibly for its address and is gone after
    # POPUP_WAIT_MS. Circle, L1 and the Back button close it.
    def on_create(self, view, action):
        """New window of a page (window.open): above the page, connected to it."""
        uri = (action.get_request().get_uri() if action else "") or ""
        verdict = popups.verdict(uri, view.get_uri() or "")
        if verdict == popups.BLOCK:
            self.popup_blocked(uri)
            return self._sink(view)
        if self.popup is not None:
            self.close_popup()
        popup = WebKit.WebView(related_view=view)
        popup.set_vexpand(True)
        popup.set_hexpand(True)
        popup.connect("ready-to-show", self.on_popup_ready)
        popup.connect("close", lambda w: self.close_popup(w))
        popup.connect("decide-policy", self.on_popup_policy)
        popup.connect("create", self.on_create)            # a window within the window: replaces it
        self.popup = popup
        self.popup_uri = uri
        self.popup_allowed = verdict == popups.ALLOW
        self.popup_ready = False
        self._popup_timer = GLib.timeout_add(POPUP_WAIT_MS, self._popup_timeout, popup)
        _log.info("Page window opened (%s): %s", verdict, uri[:80])
        return popup

    def _sink(self, view):
        """Blocked pop-up: an invisible window that loads nothing. Ad scripts like to put a
        transparent layer over the page that disappears only when window.open returns a window;
        without a window the page stayed dead (request 2026-10-21, reproduced)."""
        sink = WebKit.WebView(related_view=view)
        sink.connect("decide-policy", lambda _w, decision, _k: decision.ignore() or True)
        sink.connect("create", lambda *_a: None)
        self._sinks.append(sink)
        GLib.timeout_add(SINK_MS, self._drop_sink, sink)
        return sink

    def _drop_sink(self, sink) -> bool:
        if sink in self._sinks:
            self._sinks.remove(sink)
        return False

    def on_popup_ready(self, popup) -> None:
        if popup is self.popup:
            self.popup_ready = True
            if self.popup_allowed:
                self.show_popup()

    def show_popup(self) -> None:
        popup = self.popup
        if popup is None or self.popup_frame is not None:
            return
        frame = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
        frame.add_css_class("popup")
        frame.set_overflow(Gtk.Overflow.HIDDEN)    # WebKit initially draws larger than its space
        for side in ("top", "bottom", "start", "end"):
            getattr(frame, "set_margin_" + side)(28)
        head = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=12)
        head.add_css_class("popup-head")
        label = Gtk.Label(xalign=0, hexpand=True, ellipsize=3)
        close = Gtk.Button(label=_t("Close (Circle)"))
        close.set_focus_on_click(False)
        close.connect("clicked", lambda *_: self.close_popup(popup))
        head.append(label)
        head.append(close)
        frame.append(head)
        frame.append(popup)

        def title(*_a) -> None:
            host = popups.site(popup.get_uri() or self.popup_uri) or "a page"
            label.set_text(_t("%s window" % host))
        popup.connect("notify::uri", title)
        title()
        self.popup_frame = frame
        self.stage.add_overlay(frame)
        popup.grab_focus()
        self.update_buttons()

    def _popup_timeout(self, popup) -> bool:
        if popup is self.popup:
            self._popup_timer = 0
            if self.popup_frame is None:
                _log.info("Page window stayed empty: closed")
                self.close_popup(popup)
        return False

    def close_popup(self, popup=None) -> None:
        popup = popup or self.popup
        if popup is None or popup is not self.popup:
            return
        if self._popup_timer:
            GLib.source_remove(self._popup_timer)
            self._popup_timer = 0
        frame, self.popup_frame, self.popup = self.popup_frame, None, None
        if frame is not None:
            self.stage.remove_overlay(frame)
            frame.remove(popup)
        self.view.grab_focus()
        self.update_buttons()

    def on_popup_policy(self, popup, decision, kind) -> bool:
        """Sign-ins that end in the window itself (GOG sometimes redirects there). A window
        that may not be shown yet is judged by its first address (E89)."""
        if kind == WebKit.PolicyDecisionType.NAVIGATION_ACTION:
            uri = decision.get_navigation_action().get_request().get_uri() or ""
            if steam_account.LOGIN_DONE in uri:
                decision.ignore()
                self.close_popup(popup)
                self.view.load_uri(uri)                     # the main page intercepts it (on_policy)
                return True
            if popup is self.popup and not self.popup_allowed:
                verdict = popups.verdict(uri, self.view.get_uri() or "")
                if verdict == popups.BLOCK:
                    decision.ignore()
                    self.close_popup(popup)
                    self.popup_blocked(uri)
                    return True
                if verdict == popups.ALLOW:
                    self.popup_allowed = True
                    self.popup_uri = uri
                    if self.popup_ready:
                        self.show_popup()
        if kind == WebKit.PolicyDecisionType.RESPONSE and not decision.is_mime_type_supported():
            # As in the main view (E59, E99): anything that cannot be rendered becomes a download. WebKit's
            # default only loaded responses with "attachment" and otherwise left an empty window standing.
            # The download belongs to the shared session (on_download); the window closes.
            decision.download()
            main = getattr(decision, "is_main_frame_main_resource", None)
            if main is None or main():
                GLib.idle_add(lambda: self.close_popup(popup) or False)
            return True
        return False

    def popup_blocked(self, uri: str) -> None:
        """Notice, at most every 3 s (ad scripts try it on every click); the bar offers foreign
        pages for BLOCKED_OFFER_S more seconds to open, ads not."""
        _log.info("Pop-up blocked: %s", uri[:80])
        ad = adblock.is_ad(uri) or not uri.startswith(("http://", "https://"))
        now = time.monotonic()
        if now - self._blocked_at > 3:
            self.show_toast("Ad pop-up blocked." if ad else
                            "Pop-up from %s blocked. Use “Open pop-up” at the top if you need it."
                            % (popups.site(uri) or "a page"))
        self._blocked_at = now
        if ad:
            return
        self.blocked_uri = uri
        self.blocked_btn.set_tooltip_text(address.shown(uri)[:120])
        self.blocked_btn.set_visible(True)
        if self._blocked_timer:
            GLib.source_remove(self._blocked_timer)
        self._blocked_timer = GLib.timeout_add_seconds(BLOCKED_OFFER_S, self._hide_blocked)

    def _hide_blocked(self) -> bool:
        self._blocked_timer = 0
        self.blocked_btn.set_visible(False)
        return False

    def open_blocked(self) -> None:
        """Show the blocked pop-up after all: as a page in the browser (back leads to the old one)."""
        uri, self.blocked_uri = self.blocked_uri, ""
        if self._blocked_timer:
            GLib.source_remove(self._blocked_timer)
        self._hide_blocked()
        if uri:
            self.view.load_uri(uri)
            self.view.grab_focus()

    def on_permission(self, _view, request) -> bool:
        request.deny()                  # location, camera, notifications … not on the console
        return True

    def on_fullscreen(self, *_a) -> bool:
        self.bar.set_visible(False)
        self.progress.set_visible(False)
        return False

    def on_unfullscreen(self, *_a) -> bool:
        self.bar.set_visible(True)
        return False

    def on_crash(self, _view, reason) -> None:
        now = time.monotonic()
        self.crashes = [t for t in self.crashes if now - t < 60] + [now]
        _log.warning("Web process ended (%s)", reason)
        if len(self.crashes) <= CRASH_LIMIT:
            self.show_toast("The page crashed and is reloading.")
            GLib.timeout_add(800, lambda: self.view.reload() and False)
        else:
            self.show_toast("The page keeps crashing. Reload it with the arrow at the top.")

    def show_toast(self, text: str) -> None:
        self.toast.set_text(_t(text))
        self.toast.set_visible(True)
        if self._toast_timer:
            GLib.source_remove(self._toast_timer)
        self._toast_timer = GLib.timeout_add(TOAST_MS, self._hide_toast)

    def _hide_toast(self) -> bool:
        self._toast_timer = 0
        self.toast.set_visible(False)
        return False

    # ------------------------------------------------------------ Downloads
    # E60: the Home fetches http(s) downloads (pause, resume, survives restarts). The browser
    # cancels its own download right away and writes a request with address, name and the
    # headers the server expects (cookies, referer, user agent). What the Home cannot fetch
    # (blob:, data:, form POST), WebKit still downloads itself into the download folder as before.
    def on_download(self, _session, download) -> None:
        download.connect("decide-destination", self.on_decide)
        download.connect("failed", self.on_failed)
        download.connect("finished", self.on_finished)

    def on_decide(self, download, suggested: str) -> bool:
        request = download.get_request()
        uri = request.get_uri() if request is not None else ""
        method = (request.get_http_method() or "GET") if request is not None else "GET"
        name = downloads.safe_name(suggested or "")
        if uri.startswith(("http://", "https://")) and method.upper() == "GET":
            self.handed[download] = name
            download.cancel()
            self._hand_over(uri, name)
            return True
        try:
            os.makedirs(self.dl_dir, exist_ok=True)
        except OSError as e:
            _log.warning("Download folder %s: %s", self.dl_dir, e)
        path = downloads.unique_path(self.dl_dir, name)
        download.set_allow_overwrite(False)
        download.set_destination(path)
        response = download.get_response()
        total = response.get_content_length() if response is not None else 0
        self.local[download] = self.local_log.add(os.path.basename(path), path, total)
        download.connect("received-data", self.on_received)
        self.show_toast("Download: %s\nYou can see it in the Control Center under Downloads (PS button)." % os.path.basename(path))
        return True

    def on_received(self, download, _length) -> None:
        item_id = self.local.get(download)
        if item_id is not None:
            response = download.get_response()
            self.local_log.progress(item_id, download.get_received_data_length(),
                                    response.get_content_length() if response is not None else 0)

    def _hand_over(self, uri: str, name: str) -> None:
        headers = {"User-Agent": self.view.get_settings().get_user_agent() or ""}
        page = self.view.get_uri() or ""
        if page.startswith(("http://", "https://")):
            headers["Referer"] = page
        if self.lang:
            headers["Accept-Language"] = self.lang

        def got(manager, result) -> None:
            try:
                cookies = manager.get_cookies_finish(result) or []
                jar = "; ".join("%s=%s" % (c.get_name(), c.get_value()) for c in cookies)
                if jar:
                    headers["Cookie"] = jar
            except GLib.Error as e:
                _log.warning("Cookies for the download: %s", e.message)
            try:
                downloads.write_request(self.requests, uri, name, {k: v for k, v in headers.items() if v})
                self.show_toast("Download: %s\nThe console is downloading it; pause and resume in the Control "
                                "Center under Downloads (PS button)." % name)
            except OSError as e:
                _log.error("Download request not writable: %s", e)
                self.show_toast("The download couldn't be handed over to the console.")
        self.session.get_cookie_manager().get_cookies(uri, None, got)

    def on_failed(self, download, error) -> None:
        if self.handed.pop(download, None) is not None:
            return                                      # deliberately cancelled: the Home fetches it
        item_id = self.local.pop(download, None)        # "finished" still follows afterwards: then not here any more
        if item_id is None:
            return
        cancelled = error is not None and error.matches(WebKit.download_error_quark(),
                                                        WebKit.DownloadError.CANCELLED_BY_USER)
        message = "" if error is None else getattr(error, "message", "") or ""
        item = self.local_log.get(item_id)
        self.local_log.end(item_id, "cancelled" if cancelled else "failed",
                           downloads.TEXT_CLOSED if cancelled else message)
        if not cancelled:
            self.show_toast("Download failed: %s" % (item["name"] if item else ""))

    def on_finished(self, download) -> None:
        self.handed.pop(download, None)
        item_id = self.local.pop(download, None)
        if item_id is not None:
            dest = download.get_destination() or ""
            path = GLib.filename_from_uri(dest)[0] if dest.startswith("file:") else dest
            self.local_log.progress(item_id, download.get_received_data_length())
            self.local_log.end(item_id, "done", path=path if os.path.isabs(path or "") else "")
            self.show_toast("Download complete: %s" % os.path.basename(path or dest))

    def import_steam_cookies(self) -> None:
        """The cookies of the Steam web session that the Home left behind (steamweb.write_file, delivered by Aurelia): they enter the
        browser's session and the file disappears. With them the user does not log in to Steam here."""
        try:
            with open(paths.steam_cookies_file(), encoding="utf-8") as fh:
                data = json.load(fh)
            os.unlink(paths.steam_cookies_file())
        except (OSError, ValueError):
            return
        manager = self.session.get_cookie_manager()
        for c in (data.get("cookies") if isinstance(data, dict) else None) or []:
            try:
                cookie = Soup.Cookie.new(str(c["name"]), str(c["value"]), str(c.get("domain") or ".steampowered.com"),
                                         str(c.get("path") or "/"), 7 * 24 * 3600)
                cookie.set_secure(bool(c.get("secure", True)))
                cookie.set_http_only(bool(c.get("http_only")))
                manager.add_cookie(cookie, None, None, None)
            except (KeyError, TypeError, ValueError):
                continue
        _log.info("Steam web session imported from Aurelia")

    def _take_open_request(self) -> None:
        """Address from the Home (Store, E68): open once, then the request is gone."""
        self.import_steam_cookies()
        path = _env_path("COUCH_BROWSER_OPEN_FILE", paths.browser_open_file())
        try:
            with open(path, encoding="utf-8") as fh:
                data = json.load(fh)
            os.unlink(path)
        except (OSError, ValueError):
            return
        if not isinstance(data, dict):
            return                          # an exception here ended the timer (_poll_downloads) forever
        url = str(data.get("url") or "")
        try:
            fresh = time.time() - float(data.get("at") or 0) < 120
        except (TypeError, ValueError):
            fresh = False
        if fresh and url.startswith("https://"):
            self.close_after = str(data.get("close") or "")
            self.view.load_uri(url)

    def _poll_downloads(self) -> bool:
        """Display at the top: how many downloads the Home is currently fetching (from its list). On the side:
        addresses the Home wants opened."""
        self._take_open_request()
        items = downloads.read(self.dl_list)
        n = sum(1 for i in items if i.get("state") in ("queued", "running")) + len(self.local)
        self.dl_label.set_visible(n > 0)
        self.dl_label.set_text("⬇ %d" % n)
        self.dl_label.set_tooltip_text(_t("Downloads are running. You can see them in the console under Downloads."))
        return True

    def update_downloads(self) -> None:
        self._poll_downloads()
        GLib.timeout_add_seconds(2, self._poll_downloads)   # once; runs as long as the browser runs

    # ------------------------------------------------------------ Ende
    def osk_text(self, text: str) -> None:
        """Insert on-screen keyboard text where the focus is: address bar, page or window
        of the page (sign-in). On the page like paste (InsertText in the frame with the focus)."""
        focus = self.win.get_focus()
        if focus is not None and (focus is self.entry or focus.is_ancestor(self.entry)):
            self.entry.delete_selection()
            pos = self.entry.insert_text(text, self.entry.get_position())
            self.entry.set_position(pos)
            return
        view = focus
        while view is not None and not isinstance(view, WebKit.WebView):
            view = view.get_parent()
        (view or self.popup or self.view).execute_editing_command_with_argument("InsertText", text)

    def quit(self) -> bool:
        if self.osk is not None:
            self.osk.close()
            self.osk = None
        # What WebKit downloads itself ends with the browser (also via the PS button, SIGTERM): as
        # "cancelled" in the list, otherwise it would stay in the Control Center forever as running (E99)
        self.local_log.close_running()
        for download in list(self.local):
            try:
                download.cancel()
            except Exception:
                pass
        self.app.quit()
        return False


def main(argv: list[str] | None = None) -> int:
    log.setup()                      # stderr: the AppManager writes it to apps/app_browser.log
    app = Gtk.Application(application_id="org.couch.Browser", flags=Gio.ApplicationFlags.NON_UNIQUE)
    holder: dict = {}

    def activate(gtk_app) -> None:
        provider = Gtk.CssProvider()
        provider.load_from_string(CSS)
        # Above the user's style file (~/.config/gtk-4.0/gtk.css, e.g. WhiteSur, priority
        # USER): otherwise buttons and address bar would stay small as on the desktop
        Gtk.StyleContext.add_provider_for_display(Gdk.Display.get_default(), provider,
                                                  Gtk.STYLE_PROVIDER_PRIORITY_USER + 1)
        settings = Gtk.Settings.get_default()
        if settings is not None:
            settings.set_property("gtk-application-prefer-dark-theme", True)
        holder["b"] = Browser(gtk_app)

    def stop() -> bool:
        b = holder.get("b")
        if b is not None:
            b.quit()
        else:
            app.quit()
        return False

    app.connect("activate", activate)
    for sig in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP):
        GLib.unix_signal_add(GLib.PRIORITY_DEFAULT, sig, stop)
    return app.run([sys.argv[0]] if argv is None else argv)
