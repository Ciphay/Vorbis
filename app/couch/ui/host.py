"""The two windows of Home and the bridge to their pages (blueprint 4.3).

  home     fullscreen, opaque, couch://app/index.html?role=home
  overlay  ARGB, transparent, as large as the root, …?role=overlay; sits as STEAM_OVERLAY
           above everything and is only shown through its opacity (the FocusManager does that)
  toast    ARGB, transparent, as large as the root, …?role=toast: notifications and hint cards, never any input; also tagged
           STEAM_OVERLAY (Gamescope composes several overlay windows: it shows above the overlay without being part of it)

Apart from the two WebViews there are no GTK widgets: the user's GTK theme affects everything GTK
draws itself. Verified parts come from docs/research/prototypes/uitech/skeleton.

Page -> Python: window.webkit.messageHandlers.couch.postMessage(JSON text {method, params})
                 -> Promise with JSON text {"ok": true, "result"} / {"ok": false, "error", "message"}
Python -> page: window.__couch.dispatch(event, payload)

WebKit and JSC objects (JSC.Context, JSC.Value, WebKit.ScriptMessageReply) are only touched by the
main thread, also when releasing them: JSC's context table is not thread-safe. On 2026-10-23
Home died in JSValueUnprotect because a worker thread with an old Future dropped the last
reference to the context of a reply (E99). That is why only numbers go to rpc (_pending).
"""
from __future__ import annotations

import functools
import itertools
import json
import mimetypes
import os
import threading
import time
import urllib.parse
from typing import Any, Callable

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Gdk", "4.0")
gi.require_version("GdkX11", "4.0")
gi.require_version("WebKit", "6.0")
gi.require_version("JavaScriptCore", "6.0")
gi.require_version("Soup", "3.0")
from gi.repository import Gdk, GdkX11, Gio, GLib, Gtk, Soup, WebKit  # noqa: E402
from gi.repository import JavaScriptCore as JSC  # noqa: E402

from .. import log, paths  # noqa: E402
from ..rpc import page_json  # noqa: E402
from . import DisplayError, require_display, require_gamescope_display  # noqa: E402,F401
from .crashwatch import CrashWatch  # noqa: E402

_log = log.get("ui")

ROLES = ("home", "overlay", "toast")
PAGE = "couch://app/index.html?role=%s"
BEAT_TIMEOUT = 15.0          # how long a page's heartbeat may stay absent
RANGE_MAX = 4 * 1024 * 1024  # largest piece of a Range response
FONT = "Noto Sans"

# What couch://art serves: images, sounds, fonts. The roots also contain Steam's
# configuration; that must not be readable through this scheme.
ART_TYPES = {
    ".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".png": "image/png", ".webp": "image/webp",
    ".gif": "image/gif", ".svg": "image/svg+xml", ".ico": "image/x-icon", ".bmp": "image/bmp",
    ".avif": "image/avif", ".tga": "image/x-tga",
    ".wav": "audio/wav", ".ogg": "audio/ogg", ".opus": "audio/ogg", ".mp3": "audio/mpeg",
    ".flac": "audio/flac",
    ".webm": "video/webm",          # start and standby videos (E130), only from registered folders
    ".woff2": "font/woff2", ".woff": "font/woff", ".ttf": "font/ttf", ".otf": "font/otf",
}
APP_TYPES = {
    **ART_TYPES, ".html": "text/html", ".css": "text/css", ".js": "text/javascript",
    ".mjs": "text/javascript", ".json": "application/json", ".txt": "text/plain",
}

CSS = """
window.couch-home { background: #000; }
window.couch-overlay, window.couch-overlay > * { background: transparent; box-shadow: none; }
.couch-web { background: #fff; border-radius: 22px; }
"""

# Spatial navigation inside the small web window (overlay of pages and purchases): the pad moves the focus between links, buttons and
# fields, Cross activates, the core opens the keyboard for text fields. Runs in the page's document, without depending on it.
WEB_JS = r"""
(function () {
  if (window.__vorbis) return;
  var SEL = 'a[href],button,input:not([type=hidden]),select,textarea,summary,[role=button],[role=link],[tabindex]:not([tabindex="-1"]),[onclick]';
  var cur = null;
  // O anel de foco do vorbis (base.css .is-focus::after): gradiente cônico girando, anel fino com folga. Um elemento só,
  // que segue o foco; sem o azul de antes.
  var style = document.createElement('style');
  style.textContent = '@property --vorbisa{syntax:"<angle>";inherits:false;initial-value:0deg}' +
    '@keyframes vorbisturn{to{--vorbisa:360deg}}' +
    '#__vorbisring{position:fixed;z-index:2147483647;pointer-events:none;box-sizing:border-box;padding:3px;opacity:0;transition:opacity .18s ease-out;' +
    'background:conic-gradient(from var(--vorbisa),#f2ddd2,#a9abc4,#ffffff,#a9abc4,#f2ddd2);' +
    '-webkit-mask:linear-gradient(#000 0 0) content-box,linear-gradient(#000 0 0);-webkit-mask-composite:xor;' +
    'mask:linear-gradient(#000 0 0) content-box exclude,linear-gradient(#000 0 0);animation:vorbisturn 4s linear infinite}';
  (document.head || document.documentElement).appendChild(style);
  var ring = document.createElement('div');
  ring.id = '__vorbisring';
  (document.body || document.documentElement).appendChild(ring);
  function follow() {
    if (cur && document.contains(cur)) {
      var r = cur.getBoundingClientRect(), gap = 5, rad = parseFloat(getComputedStyle(cur).borderTopLeftRadius) || 0;
      ring.style.left = (r.left - gap) + 'px'; ring.style.top = (r.top - gap) + 'px';
      ring.style.width = (r.width + 2 * gap) + 'px'; ring.style.height = (r.height + 2 * gap) + 'px';
      ring.style.borderRadius = Math.max(10, rad + gap) + 'px';
      ring.style.opacity = '1';
    } else { ring.style.opacity = '0'; }
    requestAnimationFrame(follow);
  }
  requestAnimationFrame(follow);
  function visible(el) {
    var r = el.getBoundingClientRect();
    if (r.width < 4 || r.height < 4 || el.disabled) return false;
    var cs = getComputedStyle(el);
    if (cs.visibility === 'hidden' || cs.display === 'none') return false;
    return r.bottom > 0 && r.right > 0 && r.top < innerHeight && r.left < innerWidth;
  }
  function items() { return Array.prototype.slice.call(document.querySelectorAll(SEL)).filter(visible); }
  function mid(r) { return { x: r.left + r.width / 2, y: r.top + r.height / 2 }; }
  function setCur(el) {
    cur = el;
    if (el) { try { el.scrollIntoView({ block: 'nearest', inline: 'nearest' }); } catch (e) {} }
  }
  function move(dir) {
    var list = items();
    if (!list.length) { window.scrollBy(0, dir === 'down' ? 300 : dir === 'up' ? -300 : 0); return 'scroll'; }
    if (!cur || list.indexOf(cur) < 0) {
      list.sort(function (a, b) { return a.getBoundingClientRect().top - b.getBoundingClientRect().top; });
      setCur(list[0]); return 'first';
    }
    var c = mid(cur.getBoundingClientRect()), best = null, bs = 1e12;
    list.forEach(function (el) {
      if (el === cur) return;
      var p = mid(el.getBoundingClientRect()), dx = p.x - c.x, dy = p.y - c.y;
      var ok = dir === 'down' ? dy > 4 : dir === 'up' ? dy < -4 : dir === 'right' ? dx > 4 : dx < -4;
      if (!ok) return;
      var vert = dir === 'down' || dir === 'up';
      var score = (vert ? Math.abs(dy) : Math.abs(dx)) + (vert ? Math.abs(dx) : Math.abs(dy)) * 2;
      if (score < bs) { bs = score; best = el; }
    });
    if (best) { setCur(best); return 'moved'; }
    window.scrollBy(0, dir === 'down' ? 240 : dir === 'up' ? -240 : 0);
    return 'edge';
  }
  function activate() {
    if (!cur) return { kind: 'none' };
    var t = cur.tagName, ty = (cur.type || '').toLowerCase();
    if (t === 'TEXTAREA' || (t === 'INPUT' && ['button', 'submit', 'checkbox', 'radio', 'reset', 'image', 'file', 'range', 'color'].indexOf(ty) < 0))
      return { kind: 'edit', value: cur.value || '', secret: ty === 'password', label: cur.getAttribute('aria-label') || cur.placeholder || cur.name || '' };
    if (t === 'SELECT') {
      var i = (cur.selectedIndex + 1) % cur.options.length;
      cur.selectedIndex = i;
      cur.dispatchEvent(new Event('input', { bubbles: true })); cur.dispatchEvent(new Event('change', { bubbles: true }));
      return { kind: 'select', value: cur.options[i] ? cur.options[i].text : '' };
    }
    cur.click();
    return { kind: 'click' };
  }
  function setText(v) {
    if (!cur) return;
    var setter = Object.getOwnPropertyDescriptor(Object.getPrototypeOf(cur), 'value');
    if (setter && setter.set) setter.set.call(cur, v); else cur.value = v;
    cur.dispatchEvent(new Event('input', { bubbles: true })); cur.dispatchEvent(new Event('change', { bubbles: true }));
  }
  window.__vorbis = { move: move, activate: activate, setText: setText, scroll: function (dy) { window.scrollBy(0, dy); } };
})();
"""


class UiHost:
    def __init__(self, gtk_app: Gtk.Application, rpc: Any,
                 root_size: Callable[[], tuple[int, int]] | None = None):
        self.gtk_app = gtk_app
        self.rpc = rpc
        self.root_size = root_size
        self.on_realize: Callable[[str, int], None] | None = None
        self.on_first_frame: Callable[[str], None] | None = None
        self.on_beat: Callable[[str], None] | None = None
        # fn(role, address, text): The page itself could not be loaded (app/web is missing or
        # broken). main then ends Home immediately instead of waiting for the ready deadline.
        self.on_page_failed: Callable[[str, str, str], None] | None = None
        # fn(role): The web process of this page keeps dying without the page beating in
        # between (CrashWatch). main then ends Home as a crash (fallback level).
        self.on_crash_loop: Callable[[str], None] | None = None
        # fn(role, reason) per entry: The page is reloaded because it no longer beat ("no-beat") or its
        # web process ended (value_nick from WebKit: "crashed", "exceeded-memory-limit" …). E132: If a
        # trailer was running, wiring_gameinfo discards it instead of leaving the page hanging again.
        self.on_page_reset: list[Callable[[str, str], None]] = []
        # E92: start animation? Only asked on the first load of Home in this process
        self.want_intro: Callable[[], bool] | None = None
        self.lang: Callable[[], str] | None = None             # language of the page (?lang=, i18n)
        self.crash_watch = CrashWatch()
        self._windows: dict[str, Gtk.Window] = {}
        self._views: dict[str, WebKit.WebView] = {}
        self._xids: dict[str, int] = {}
        self._frames = {role: 0 for role in ROLES}
        self._frames_since = time.monotonic()
        self._alive: dict[str, float] = {}           # last heartbeat or load start per role
        self._first: dict[str, int] = {role: 0 for role in ROLES}
        self._beating: set[str] = set()              # roles whose page has beaten since loading
        # Only for the pause before reloading, deliberately separate from CrashWatch: the pause grows
        # beyond 30 s even if the page beat briefly between two crashes (CrashWatch
        # forgets everything on a heartbeat and only counts the loop without life for the fallback level)
        self._crashes: dict[str, list[float]] = {role: [] for role in ROLES}
        # Open replies to the pages (E99): number -> (role, reply, value). Only the main thread
        # reads, fills and empties the table; rpc gets only the number (see the head of the file)
        self._pending: dict[int, tuple[str, Any, Any]] = {}
        self._tokens = itertools.count(1)
        self._main = threading.get_ident()
        self._warned_thread = False
        self.reloads = {role: 0 for role in ROLES}
        self._web_dir = ""
        self._ov: Gtk.Overlay | None = None          # container of the overlay window
        self.splash_on_home = False                  # the installer: the boot screen on top of Home until its first frame (couch/splash.py)
        self._splash: Any = None
        self._mini: Gtk.Widget | None = None          # the small web window (frame + WebView) or None
        self._mini_view: WebKit.WebView | None = None
        self._mini_net: WebKit.NetworkSession | None = None
        self._mini_url: Callable[[str], None] | None = None
        self._art_roots: list[str] = []
        self._started = False
        try:
            self.beat_timeout = float(os.environ.get("COUCH_BEAT_TIMEOUT", "")) \
                if paths.test_mode() else BEAT_TIMEOUT
        except ValueError:
            self.beat_timeout = BEAT_TIMEOUT
        rpc.register("sys.firstFrame", self._rpc_first_frame)
        rpc.register("sys.beat", self._rpc_beat)
        rpc.add_sink(self.emit)

    # ================================================================ Setup
    def start(self) -> None:
        require_display()
        self._web_dir = os.path.realpath(paths.web_dir())
        self._art_roots = paths.art_roots()
        # Without the page there is never a picture: fail right away (failed start after seconds) instead of
        # waiting three times for the supervisor's ready deadline with a black screen
        index = os.path.join(self._web_dir, "index.html")
        if not (os.path.isfile(index) and os.access(index, os.R_OK)):
            raise FileNotFoundError("The interface is missing or can't be read: %s" % index)

        self._context = WebKit.WebContext()
        # The handler runs in this process (without sandbox) and decides on the
        # allow-list; the web process itself does not see the user's files.
        self._context.register_uri_scheme("couch", self._on_uri)
        sm = self._context.get_security_manager()
        sm.register_uri_scheme_as_secure("couch")
        sm.register_uri_scheme_as_cors_enabled("couch")
        # Without its own session WebKit writes to ~/.local/share/python3 and ~/.cache/python3
        self._session = self._network_session()

        # Priority above USER: ~/.config/gtk-4.0/gtk.css (WhiteSur) would otherwise override our
        # rules, the overlay would be dark grey instead of transparent (08, pitfall 10).
        css = Gtk.CssProvider()
        css.load_from_string(CSS)
        Gtk.StyleContext.add_provider_for_display(Gdk.Display.get_default(), css,
                                                  Gtk.STYLE_PROVIDER_PRIORITY_USER + 100)
        for role in ROLES:
            self._make_window(role)
        self._started = True
        # Check every 2 s: a hanging Home page should be reloaded before the
        # supervisor ends the whole Home after 25 s without a heartbeat (15 s + 2 s + loading).
        interval = max(1, int(min(2.0, self.beat_timeout / 3)))
        GLib.timeout_add_seconds(interval, self._watch_beats)

    @staticmethod
    def _network_session() -> WebKit.NetworkSession:
        """Own session with the locations from paths. If the folders cannot be created (disk
        full, permissions), an ephemeral in-memory session: the page needs none of it, and
        an unimportant folder must never keep Home from starting."""
        try:
            os.makedirs(paths.webkit_data_dir(), mode=0o700, exist_ok=True)
            os.makedirs(paths.webkit_cache_dir(), mode=0o700, exist_ok=True)
            return WebKit.NetworkSession.new(paths.webkit_data_dir(), paths.webkit_cache_dir())
        except OSError as e:
            _log.warning("WebKit folder cannot be created (%s): ephemeral session without folder", e)
            return WebKit.NetworkSession.new_ephemeral()

    def _settings(self) -> WebKit.Settings:
        st = WebKit.Settings()
        st.set_hardware_acceleration_policy(WebKit.HardwareAccelerationPolicy.ALWAYS)
        st.set_enable_write_console_messages_to_stdout(True)    # messages of the page into home.log
        st.set_enable_developer_extras(paths.test_mode())
        st.set_media_playback_requires_user_gesture(False)      # pad buttons are not a "gesture"
        st.set_enable_page_cache(False)
        st.set_enable_smooth_scrolling(False)
        st.set_enable_back_forward_navigation_gestures(False)
        st.set_sans_serif_font_family(FONT)
        st.set_default_font_family(FONT)
        return st

    def _make_window(self, role: str) -> None:
        ucm = WebKit.UserContentManager()
        ucm.register_script_message_handler_with_reply("couch", None)
        ucm.connect("script-message-with-reply-received::couch", self._on_message, role)
        view = WebKit.WebView(
            web_context=self._context, user_content_manager=ucm, settings=self._settings(),
            network_session=self._session,
            website_policies=WebKit.WebsitePolicies(autoplay=WebKit.AutoplayPolicy.ALLOW))
        color = Gdk.RGBA()
        color.parse("rgba(0,0,0,0)" if role in ("overlay", "toast") else "#000")
        view.set_background_color(color)        # home: no white flash; overlay: alpha per pixel
        view.connect("web-process-terminated", self._on_terminated, role)
        view.connect("load-failed", self._on_load_failed, role)
        view.connect("decide-policy", self._on_policy)
        view.connect("context-menu", lambda *a: True)

        win = Gtk.ApplicationWindow(application=self.gtk_app,
                                    title={"home": "couch", "overlay": "couch-overlay"}.get(role, "couch-" + role))
        win.set_decorated(False)
        if role in ("overlay", "toast"):
            win.remove_css_class("background")  # otherwise the theme paints an opaque background
            win.add_css_class("couch-overlay")
            # Gamescope does not scale overlays and does not track them on size changes:
            # set the size of the root ourselves (resize() on every change).
            width, height = self._root_size()
            win.set_default_size(width, height)
        else:
            win.add_css_class("couch-home")
            win.fullscreen()                    # with an app ID Gamescope tracks fullscreen windows itself
        if role == "overlay":
            ov = Gtk.Overlay()                  # the small web window fits on top of the overlay page (web_open)
            ov.set_child(view)
            win.set_child(ov)
            self._ov = ov
        elif role == "home" and self.splash_on_home:
            from . import _splash_overlay
            win.set_child(_splash_overlay(self, view))
        else:
            win.set_child(view)
        win.connect("realize", self._on_realize, role)
        win.connect("close-request", lambda w: True)
        self._windows[role] = win
        self._views[role] = view
        win.present()
        self._load(role)

    def _root_size(self) -> tuple[int, int]:
        if self.root_size:
            try:
                w, h = self.root_size()
                if w > 0 and h > 0:
                    return int(w), int(h)
            except Exception:
                _log.exception("root_size")
        return 1920, 1080

    def _load(self, role: str) -> None:
        self._alive[role] = time.monotonic()
        self._beating.discard(role)
        uri = PAGE % role
        try:                                    # language of the page (strings.js, 2026-10-25)
            lang = self.lang() if self.lang is not None else "en"
        except Exception:
            lang = "en"
        uri += "&lang=" + lang
        if paths.test_mode() and os.environ.get("COUCH_TEST_SOUND") != "1":
            # Test runs must not make anything audible (the sounds would otherwise go to the real
            # speakers): with mute=1 the page creates no AudioContext at all.
            uri += "&mute=1"
        if role == "home" and self.reloads[role] == 0 and self.want_intro is not None:
            try:
                if self.want_intro():
                    uri += "&intro=1"
            except Exception:
                _log.exception("want_intro")
        self._views[role].load_uri(uri)


    # ================================================================ Small web window (pages and purchases of the game)
    def _mini_session(self) -> WebKit.NetworkSession:
        """The Vorbis browser session (same cookies: the Steam login is valid here). Outside it, a throwaway session."""
        if self._mini_net is None:
            try:
                data, cache = os.path.join(paths.data_dir(), "browser"), os.path.join(paths.cache_dir(), "browser")
                os.makedirs(data, mode=0o700, exist_ok=True)
                os.makedirs(cache, mode=0o700, exist_ok=True)
                self._mini_net = WebKit.NetworkSession.new(data, cache)
                self._mini_net.get_cookie_manager().set_persistent_storage(
                    os.path.join(data, "cookies.sqlite"), WebKit.CookiePersistentStorage.SQLITE)
            except OSError as e:
                _log.warning("Small web window: browser folders inaccessible (%s); throwaway session", e)
                self._mini_net = WebKit.NetworkSession.new_ephemeral()
        return self._mini_net

    def web_size(self) -> tuple[int, int]:
        """Size of the small window in pixels (the page layer draws the ring around it with the same size)."""
        width, height = self._root_size()
        return int(min(1500, width * 0.74)), int(min(900, height * 0.78))

    @staticmethod
    def _fade(widget: Gtk.Widget, start: float, end: float, ms: int, done: Callable[[], None] | None = None) -> None:
        t0 = time.monotonic()

        def tick() -> bool:
            t = min(1.0, (time.monotonic() - t0) * 1000.0 / ms)
            e = t * t * (3 - 2 * t)                 # smooth at both ends
            widget.set_opacity(start + (end - start) * e)
            if t >= 1.0:
                if done is not None:
                    done()
                return False
            return True
        widget.set_opacity(start)
        GLib.timeout_add(16, tick)

    def _add_cookies(self, cookies: Any, done: Callable[[], None]) -> None:
        """Puts the account cookies into the small window's session and then calls done (the page already opens logged in)."""
        items = [c for c in (cookies or []) if isinstance(c, dict) and c.get("name") and c.get("value")]
        if not items:
            done()
            return
        manager = self._mini_session().get_cookie_manager()
        left = [len(items)]

        def one(m: Any, res: Gio.AsyncResult) -> None:
            try:
                m.add_cookie_finish(res)
            except GLib.Error:
                pass
            left[0] -= 1
            if left[0] == 0:
                done()
        for c in items:
            try:
                cookie = Soup.Cookie.new(str(c["name"]), str(c["value"]), str(c.get("domain") or ".steampowered.com"),
                                         str(c.get("path") or "/"), 7 * 24 * 3600)
                cookie.set_secure(bool(c.get("secure", True)))
                cookie.set_http_only(bool(c.get("http_only")))
                manager.add_cookie(cookie, None, one)
            except (TypeError, ValueError):
                left[0] -= 1
        if left[0] <= 0:
            done()

    def web_open(self, url: str, on_url: Callable[[str], None] | None = None, cookies: Any = (),
                 on_escape: Callable[[], None] | None = None) -> bool:
        """Shows the page in a small window above the game (like the Steam overlay), with fade. on_url(address) receives the
        steam://… redirects that the page tries to open. cookies: the Steam web session of Aurelia (they go in before the
        page loads: no login). False if the overlay window does not exist yet. Main thread."""
        if self._ov is None or not self._started:
            return False
        self.web_close()
        ucm = WebKit.UserContentManager()
        ucm.add_script(WebKit.UserScript.new(WEB_JS, WebKit.UserContentInjectedFrames.TOP_FRAME,
                                             WebKit.UserScriptInjectionTime.START, None, None))
        view = WebKit.WebView(user_content_manager=ucm, network_session=self._mini_session(), settings=self._settings(),
                              website_policies=WebKit.WebsitePolicies(autoplay=WebKit.AutoplayPolicy.DENY))
        view.set_hexpand(True)
        view.set_vexpand(True)
        view.connect("decide-policy", self._mini_policy)
        view.connect("context-menu", lambda *a: True)
        width, height = self.web_size()
        box = Gtk.Box()
        box.add_css_class("couch-web")
        box.set_overflow(Gtk.Overflow.HIDDEN)
        box.set_halign(Gtk.Align.CENTER)
        box.set_valign(Gtk.Align.CENTER)
        box.set_size_request(width, height)
        box.append(view)
        self._ov.add_overlay(box)
        self._mini, self._mini_view, self._mini_url = box, view, on_url
        if on_escape is not None:                   # Circle in the pad's mouse mode is Escape: it closes the page
            key = Gtk.EventControllerKey()
            key.set_propagation_phase(Gtk.PropagationPhase.CAPTURE)
            key.connect("key-pressed", lambda _c, keyval, _code, _state: bool(keyval == Gdk.KEY_Escape and (on_escape() or True)))
            win = self._windows.get("overlay")
            if win is not None:
                win.add_controller(key)
                self._mini_key = (win, key)
        self._fade(box, 0.0, 1.0, 240)
        self._add_cookies(cookies, lambda: view.load_uri(url) if self._mini_view is view else None)
        return True

    def web_close(self) -> None:
        """Closes the small window with fade; the reference goes away right now, so a new one can open immediately."""
        box, view = self._mini, self._mini_view
        self._mini = self._mini_view = self._mini_url = None
        held = getattr(self, "_mini_key", None)
        self._mini_key = None
        if held is not None:
            try:
                held[0].remove_controller(held[1])
            except Exception:                       # noqa: BLE001
                pass
        if box is None:
            return

        def gone() -> None:
            if self._ov is not None:
                try:
                    self._ov.remove_overlay(box)
                except Exception:                   # noqa: BLE001
                    _log.exception("Small web window: remove")
            if view is not None:
                try:
                    view.terminate_web_process()
                except Exception:                   # noqa: BLE001
                    pass
        if box.get_visible() and box.get_opacity() > 0.02:
            self._fade(box, box.get_opacity(), 0.0, 180, gone)
        else:
            gone()

    def web_show(self, visible: bool) -> None:
        """Hides the small window while another view (keyboard) covers the area; comes back afterwards. Hidden, it makes no sound."""
        if self._mini is not None:
            self._mini.set_visible(bool(visible))
        if self._mini_view is not None:
            try:
                self._mini_view.set_is_muted(not visible)
            except Exception:                       # noqa: BLE001
                pass

    def set_role_muted(self, role: str, muted: bool) -> None:
        """Sound of a page (Home, overlay) on or off: a window that is not in sight is silent."""
        view = self._views.get(role)
        if view is not None:
            try:
                view.set_is_muted(bool(muted))
            except Exception:                       # noqa: BLE001
                _log.exception("Mute of %s", role)

    def web_active(self) -> bool:
        return self._mini_view is not None

    def web_call(self, expr: str, callback: Callable[[Any], None] | None = None) -> None:
        """Runs an expression of the page (window.__vorbis…) and returns the result as JSON (or None)."""
        view = self._mini_view
        if view is None:
            if callback:
                callback(None)
            return
        script = "JSON.stringify((function(){try{return %s}catch(e){return null}})())" % expr

        def done(v: WebKit.WebView, res: Gio.AsyncResult) -> None:
            out = None
            try:
                value = v.evaluate_javascript_finish(res)
                text = value.to_string()
                out = json.loads(text) if text else None
            except (GLib.Error, TypeError, ValueError):
                out = None
            if callback:
                callback(out)
        view.evaluate_javascript(script, -1, None, None, None, done)

    def _mini_policy(self, view: WebKit.WebView, decision: Any, kind: Any) -> bool:
        if kind not in (WebKit.PolicyDecisionType.NAVIGATION_ACTION, WebKit.PolicyDecisionType.NEW_WINDOW_ACTION):
            return False
        uri = decision.get_navigation_action().get_request().get_uri() or ""
        if uri.startswith("steam://"):
            decision.ignore()
            cb = self._mini_url
            if cb is not None:
                cb(uri)
            return True
        if kind == WebKit.PolicyDecisionType.NEW_WINDOW_ACTION and uri.startswith(("http://", "https://")):
            decision.ignore()
            view.load_uri(uri)
            return True
        return False

    # ================================================================ Window
    def _on_realize(self, win: Gtk.Window, role: str) -> None:
        surface = win.get_surface()
        xid = GdkX11.X11Surface.get_xid(surface) if isinstance(surface, GdkX11.X11Surface) else 0
        self._xids[role] = xid
        from .. import standalone
        if not xid and not standalone.wayland():
            _log.error("%s: no X11 window (GDK_BACKEND=%s)", role, os.environ.get("GDK_BACKEND"))
        # Counts the frames that GTK actually delivers (the page's rAF says nothing about that, 08 5.3)
        win.get_frame_clock().connect("after-paint", self._after_paint, role)
        # realize runs before fading in: the marking is on the server before Gamescope
        # sees the window for the first time (otherwise the overlay flashes up as a normal window).
        if (xid or standalone.wayland()) and self.on_realize:        # a Wayland window has no X id: the focus still marks the role
            try:
                self.on_realize(role, xid)
            except Exception:
                _log.exception("on_realize(%s)", role)

    def _after_paint(self, clock: Any, role: str) -> None:
        self._frames[role] += 1

    def xid(self, role: str) -> int:
        return self._xids.get(role, 0)

    def frames(self, reset: bool = False) -> dict:
        out: dict = dict(self._frames)
        out["seconds"] = round(time.monotonic() - self._frames_since, 3)
        if reset:
            self._frames = {role: 0 for role in ROLES}
            self._frames_since = time.monotonic()
        return out

    def set_role_visible(self, role: str, visible: bool, take_input: bool = True) -> None:
        """Shows or hides one of the windows. Gamescope does this with the opacity and the input focus of the overlay windows; a display
        server without its layers (the installer in cage, standalone.StandaloneFocus) maps and unmaps them instead. A window shown without
        input lets the pointer pass through (an empty input region)."""
        win = self._windows.get(role)
        if win is None:
            return
        if not visible:
            win.set_visible(False)
            return
        win.set_visible(True)
        surface = win.get_surface()
        if surface is not None:
            try:
                import cairo
                surface.set_input_region(None if take_input else cairo.Region())
            except ImportError:
                _log.warning("no cairo: a window shown without input still takes the pointer")
        if take_input:
            win.present()

    def resize(self, width: int | None = None, height: int | None = None) -> None:
        """The root has a new size (TV mode, jump to another connector)."""
        if width is None or height is None:
            width, height = self._root_size()
        if width <= 0 or height <= 0:
            return
        for role in ("overlay", "toast"):
            win = self._windows.get(role)
            if win is not None:
                _log.info("%s follows the root: %dx%d", role.capitalize(), width, height)
                win.set_default_size(int(width), int(height))

    # ================================================================ Bridge
    def _on_message(self, ucm: Any, value: Any, reply: Any, role: str) -> bool:
        try:
            message = json.loads(value.to_string() if value.is_string() else value.to_json(0))
        except Exception:
            message = None
        # reply stays valid until answered; this lets methods return a Future. reply and
        # value stay here in the main thread; any thread may hold and release the number.
        token = next(self._tokens)
        self._pending[token] = (role, reply, value)
        # This frame does not hold them either: a traceback can keep it alive in a cycle via f_back,
        # and the GC resolves that in the thread that triggers it (E99)
        del ucm, reply, value
        try:
            self.rpc.handle(role, message, functools.partial(self._answer, token))
        except Exception:
            _log.exception("Bridge: %r", message)
            self._answer(token, {"ok": False, "error": "BridgeError", "message": "That didn't work."})
        return True

    def _answer(self, token: int, obj: dict) -> None:
        """Reply to message token: at most once, always in the main thread (E99)."""
        if threading.get_ident() != self._main:
            # Safeguard: rpc already delivers replies in the main loop. Log once,
            # so that a future caller that does not do this does not slip through silently
            if not self._warned_thread:
                self._warned_thread = True
                _log.warning("Reply %d from thread %s, moved to the main thread",
                             token, threading.current_thread().name)
            GLib.idle_add(self._answer_later, token, obj, priority=GLib.PRIORITY_DEFAULT)
            return
        entry = self._pending.pop(token, None)
        if entry is None:
            return              # page reloaded or web process dead: nobody is waiting any more
        _role, reply, value = entry
        try:
            text = page_json(obj)
        except (TypeError, ValueError) as e:
            text = json.dumps({"ok": False, "error": "BadResult",
                               "message": "That didn't work.", "detail": str(e)})
        reply.return_value(JSC.Value.new_string(value.get_context(), text))

    def _answer_later(self, token: int, obj: dict) -> bool:
        self._answer(token, obj)
        return False

    def _drop_answers(self, role: str) -> None:
        """The page of this role is gone: discard its open replies here in the main thread.
        According to the WebKit source 2.54.1 (~_WebKitScriptMessageReply) the old page then gets
        undefined; unconfirmed with real WebKit. Without this the table would grow with every Future without
        a time limit that never finishes (osk.open, app.launch …)."""
        stale = [t for t, (r, _reply, _value) in self._pending.items() if r == role]
        for t in stale:
            del self._pending[t]
        if stale:
            _log.info("%s: %d open replies discarded", role, len(stale))

    def emit(self, role: str | None, event: str, payload: dict | None = None) -> None:
        if not self._started:
            return
        js = "window.__couch&&window.__couch.dispatch(%s,%s)" % (
            json.dumps(event), page_json({} if payload is None else payload))
        # Even without a callback WebKit creates a GTask with a JSC.Value for the result and frees it
        # in the main thread; the crash of 2026-10-23 showed up here, caused by _on_message
        for r in ((role,) if role in ROLES else ROLES):
            self._views[r].evaluate_javascript(js, -1, None, None, None, None)

    def eval(self, role: str, js: str, callback: Callable[[Any], None] | None = None) -> None:
        self.eval_full(role, js, (lambda ok, value: callback(value if ok else None)) if callback else None)

    def eval_full(self, role: str, js: str, callback: Callable[[bool, Any], None] | None = None,
                  asynchronous: bool = False) -> None:
        """callback(ok, value or error text). asynchronous: js is the body of an
        async function ("return await …"); evaluate_javascript cannot return Promises."""
        view = self._views[role]

        def done(v: WebKit.WebView, res: Gio.AsyncResult) -> None:
            try:
                value = (v.call_async_javascript_function_finish(res) if asynchronous
                         else v.evaluate_javascript_finish(res))
                out = None if value.is_undefined() else json.loads(value.to_json(0))
                ok = True
            except GLib.Error as e:
                ok, out = False, e.message
            except (TypeError, ValueError) as e:
                # to_json returns None for functions, symbols and cycles: even then there is exactly one reply
                ok, out = False, "The result can't be shown as JSON (%s)" % type(e).__name__
            if callback:
                callback(ok, out)
        if asynchronous:
            view.call_async_javascript_function(js, -1, None, None, None, None, done)
        else:
            view.evaluate_javascript(js, -1, None, None, None, done)

    def snapshot(self, role: str, path: str, callback: Callable[[bool], None] | None = None) -> None:
        """PNG of the WebView (only the page; with alpha for the overlay)."""
        def done(v: WebKit.WebView, res: Gio.AsyncResult) -> None:
            ok = False
            try:
                texture = v.get_snapshot_finish(res)
                ok = bool(texture.save_to_png(path))
            except GLib.Error as e:
                _log.warning("Snapshot %s: %s", role, e.message)
            if callback:
                callback(ok)
        options = (WebKit.SnapshotOptions.TRANSPARENT_BACKGROUND if role in ("overlay", "toast")
                   else WebKit.SnapshotOptions.NONE)
        self._views[role].get_snapshot(WebKit.SnapshotRegion.VISIBLE, options, None, done)

    def reload(self, role: str) -> None:
        self.reloads[role] += 1
        self._drop_answers(role)
        self._load(role)

    def crash(self, role: str) -> None:
        """Ends the web process of a page (only for testing the recovery)."""
        self._views[role].terminate_web_process()

    # ================================================================ Signs of life
    def _role_of(self, params: dict) -> str | None:
        role = params.get("_role")
        return role if role in ROLES else None

    def _rpc_first_frame(self, params: dict) -> dict:
        role = self._role_of(params)
        if role:
            self._alive[role] = time.monotonic()
            self._first[role] += 1
            _log.info("first frame: %s (%d.)", role, self._first[role])
            if role == "home":
                self._drop_splash()
            if self.on_first_frame:
                self.on_first_frame(role)
        return {}

    def _drop_splash(self) -> None:
        splash, self._splash = self._splash, None
        if splash is not None:
            splash.set_visible(False)

    def _rpc_beat(self, params: dict) -> dict:
        role = self._role_of(params)
        if role:
            self._alive[role] = time.monotonic()
            self._beating.add(role)
            self.crash_watch.beat(role)
            if self.on_beat:
                self.on_beat(role)
        return {}

    def first_frames(self) -> dict:
        return dict(self._first)

    def _watch_beats(self) -> bool:
        now = time.monotonic()
        for role in ROLES:
            if now - self._alive.get(role, now) <= self.beat_timeout:
                continue
            # Home is always reloaded (without a picture the console is dead). The overlay only
            # if its page has beaten once: a page that does not beat at all while hidden
            # would otherwise be reloaded every 15 s and lose its view.
            if role != "home" and role not in self._beating:
                continue
            _log.warning("%s: no heartbeat for %.0f s, web process is ended and the "
                         "page reloaded", role, now - self._alive[role])
            self._page_reset(role, "no-beat")
            self._restart_page(role)
        return True

    def _page_reset(self, role: str, reason: str) -> None:
        for fn in list(self.on_page_reset):
            try:
                fn(role, reason)
            except Exception:
                _log.exception("on_page_reset(%s, %s)", role, reason)

    def _restart_page(self, role: str) -> None:
        """A page without a heartbeat usually hangs in its web process (endless loop); that
        no longer accepts load_uri either. So end the process: web-process-terminated
        reloads with a fresh one without the supervisor having to end the whole Home."""
        before = self.reloads[role]
        asked = self._alive[role] = time.monotonic()
        try:
            self._views[role].terminate_web_process()
        except Exception:
            _log.exception("%s: web process could not be ended", role)
            self.reload(role)
            return

        def check() -> bool:
            # If the signal arrived (_on_terminated records the crash), it reloads itself, after several crashes
            # but only after up to 5 s: then do not reload again
            signalled = any(t >= asked for t in self._crashes[role])
            if self.reloads[role] == before and not signalled:    # the signal did not come: at least reload
                _log.warning("%s: no reload after ending the web process, reloading ourselves", role)
                self.reload(role)
            return False
        GLib.timeout_add(3000, check)

    def _on_terminated(self, view: WebKit.WebView, reason: Any, role: str) -> None:
        # Without reloading a black window would remain. The state lives in Python, the page
        # fetches it on load via sys.state. If the process keeps dying, the pause grows.
        now = time.monotonic()
        recent = [t for t in self._crashes[role] if now - t < 30.0] + [now]
        self._crashes[role] = recent
        delay = min(300 * 2 ** (len(recent) - 1), 5000)
        _log.error("%s: web process ended (%s), reloading in %d ms", role, reason.value_nick, delay)
        if reason.value_nick != "terminated-by-api":   # our own termination is already reported by _watch_beats
            self._page_reset(role, reason.value_nick)
        self._alive[role] = now
        self._drop_answers(role)
        if self.crash_watch.crashed(role) and self.on_crash_loop:
            # Dead again and again without ever beating: reloading does not help, the fallback level does
            try:
                self.on_crash_loop(role)
            except Exception:
                _log.exception("on_crash_loop(%s)", role)

        def again() -> bool:
            self.reload(role)
            return False
        GLib.timeout_add(delay, again)

    def _on_load_failed(self, view: WebKit.WebView, event: Any, uri: str, error: GLib.Error,
                        role: str) -> bool:
        _log.error("%s: loading failed: %s (%s)", role, uri, error.message)
        # Only the unambiguous case counts: our own couch:// service could not deliver
        # the page (file missing or outside, see _on_uri). An aborted load
        # (new load_uri in the middle of the old one, ended web process) is not a page error.
        try:
            missing = (error.matches(Gio.io_error_quark(), Gio.IOErrorEnum.NOT_FOUND)
                       or error.matches(Gio.io_error_quark(), Gio.IOErrorEnum.PERMISSION_DENIED))
        except Exception:
            missing = False
        if missing and (uri or "").startswith(PAGE.split("?")[0]) and self.on_page_failed:
            try:
                self.on_page_failed(role, uri, error.message)
            except Exception:
                _log.exception("on_page_failed(%s)", role)
        return False

    def _on_policy(self, view: WebKit.WebView, decision: Any, kind: Any) -> bool:
        # The UI stays at couch://; nothing navigates to the network or opens windows
        if kind in (WebKit.PolicyDecisionType.NAVIGATION_ACTION,
                    WebKit.PolicyDecisionType.NEW_WINDOW_ACTION):
            uri = decision.get_navigation_action().get_request().get_uri() or ""
            if not uri.startswith("couch://") and uri != "about:blank":
                _log.warning("Navigation refused: %s", uri)
                decision.ignore()
                return True
        return False

    # ================================================================ couch://
    def resolve_uri(self, uri: str) -> tuple[str, str]:
        """couch://address -> (file path, content type). Raises PermissionError/FileNotFoundError."""
        parts = urllib.parse.urlsplit(uri)
        path = urllib.parse.unquote(parts.path)
        if "\0" in path:
            raise PermissionError("invalid path")
        if parts.netloc == "app":
            full = os.path.realpath(os.path.join(self._web_dir, path.lstrip("/") or "index.html"))
            if not paths.is_under(full, [self._web_dir]) or full == self._web_dir:
                raise PermissionError("outside the interface")
            types = APP_TYPES
        elif parts.netloc == "files":
            # Images in the file explorer (E62): only in the explorer's locations, checked on every request
            from .. import files
            full = os.path.realpath(path)
            if not os.path.isabs(path) or not files.allowed(full):
                raise PermissionError("not in a File Explorer location")
            types = ART_TYPES
        elif parts.netloc == "art":
            full = os.path.realpath(path)
            if not os.path.isabs(path) or not paths.is_under(full, self._art_roots):
                raise PermissionError("not in the allowed image folders")
            types = ART_TYPES
        else:
            raise FileNotFoundError(parts.netloc)
        ext = os.path.splitext(full)[1].lower()
        ctype = types.get(ext)
        if ctype is None:
            if types is ART_TYPES:
                raise PermissionError("File type not allowed")
            ctype = mimetypes.guess_type(full)[0] or "application/octet-stream"
        if not os.path.isfile(full):
            raise FileNotFoundError(full)
        return full, ctype

    def _on_uri(self, request: Any) -> None:
        uri = request.get_uri()
        try:
            full, ctype = self.resolve_uri(uri)
            f = Gio.File.new_for_path(full)
            size = f.query_info("standard::size", Gio.FileQueryInfoFlags.NONE, None).get_size()
            headers = Soup.MessageHeaders.new(Soup.MessageHeadersType.RESPONSE)
            # couch://art is a foreign origin for the page (couch://app): without this
            # header fetch(), canvas and fonts fail.
            headers.append("Access-Control-Allow-Origin", "*")
            headers.append("Accept-Ranges", "bytes")
            # fetch() only sees these headers, not the type of the response itself
            text = ctype.startswith("text/") or ctype == "application/json"
            headers.append("Content-Type", ctype + "; charset=utf-8" if text else ctype)
            incoming = request.get_http_headers()
            rng = incoming.get_one("Range") if incoming else None
            if rng and rng.startswith("bytes="):
                # Media elements ask for "bytes=0-1445" and demand a 206 with exactly this piece.
                # WebKit always reads a stream to the end, so the piece comes from
                # memory (at most RANGE_MAX per response, the rest via the next request).
                first, _, last = rng[6:].split(",")[0].partition("-")
                start, end = 0, size - 1
                if first == "":
                    start = max(0, size - int(last))
                else:
                    start = int(first)
                    if last:
                        end = min(int(last), size - 1)
                if start > end or start >= size:
                    raise ValueError("Range not satisfiable: %s" % rng)
                end = min(end, start + RANGE_MAX - 1)
                with open(full, "rb") as fh:
                    fh.seek(start)
                    data = fh.read(end - start + 1)
                end = start + len(data) - 1
                stream = Gio.MemoryInputStream.new_from_bytes(GLib.Bytes.new(data))
                length, status = len(data), 206
                headers.append("Content-Range", "bytes %d-%d/%d" % (start, end, size))
            else:
                stream = f.read(None)       # only opens; WebKit reads the stream asynchronously
                length, status = size, 200
                art = urllib.parse.urlsplit(uri).netloc == "art"
                headers.append("Cache-Control", "max-age=600" if art else "no-cache")
            response = WebKit.URISchemeResponse.new(stream, length)
            response.set_content_type(ctype)
            response.set_status(status, None)
            response.set_http_headers(headers)
            request.finish_with_response(response)
        except Exception as e:
            _log.warning("couch:// refused: %s (%s: %s)", uri, type(e).__name__, e)
            code = Gio.IOErrorEnum.PERMISSION_DENIED if isinstance(e, PermissionError) \
                else Gio.IOErrorEnum.NOT_FOUND
            request.finish_error(GLib.Error.new_literal(Gio.io_error_quark(), str(e), int(code)))
