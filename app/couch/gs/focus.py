"""FocusManager: who is in front, overlay state, session settings (plan 4.4, E2, E6, E12).
Focus only goes through GAMESCOPECTRL_BASELAYER_APPID on the root of server 0: the list
[front, HOME]. Gamescope shows the first app in the list that has a window; if the window
of the front one disappears (it is closed or terminates), Home appears with nothing more needed
(plan 4.5: "The app terminates: Gamescope shows Home on its own"). The windows of Home and the
overlay therefore stay shown at all times.

Background apps are deliberately NOT in the list. They are usually paused there; if
they were, after closing the front app Gamescope would show their frozen image, while
Home still thinks the app being closed is in front and the controller is dead (finding of the testers of
2026-10-14). A background app only returns to the front via set_foreground.
"""
from __future__ import annotations


from typing import Callable

import gi

gi.require_version("GLib", "2.0")
from gi.repository import GLib  # noqa: E402

from .. import APP_ID_BASE, HOME_APPID, log  # noqa: E402
from . import GamescopeError  # noqa: E402

_log = log.get("focus")

APP_ID_MAX = 0x7FFFFFFF
STEAM_CLIENT_APPID = 769
HIDDEN_APPID = 0x7EFFFFFE
REVEAL_AFTER_S = 60
WINE_HELPERS = frozenset({"explorer.exe", "xalia.exe", "tabtip.exe", "conhost.exe", "services.exe", "winedevice.exe",
                          "plugplay.exe", "svchost.exe", "rpcss.exe", "start.exe"})
LAUNCHER_PROGRAMS = frozenset({
    "upc.exe", "ubisoftconnect.exe", "ubisoftgamelauncher.exe", "ubisoftgamelauncher64.exe", "uplaywebcore.exe", "ubisoftextension.exe",
    "uplayservice.exe", "ubisoftconnecthelper.exe",
    "battle.net.exe", "agent.exe", "blizzarderror.exe",
    "rockstarservice.exe", "socialclubhelper.exe", "launcherpatcher.exe",
    "eadesktop.exe", "eabackgroundservice.exe", "origin.exe", "originwebhelperservice.exe", "eaconnect_microsoft.exe",
    "epicgameslauncher.exe", "epicwebhelper.exe",
    "galaxyclient.exe", "galaxyclienthelper.exe", "galaxycommunication.exe",
    "steam.exe", "steamwebhelper.exe", "steamservice.exe",
})
SETUP_HELPERS = frozenset({"vc_redist.x64.exe", "vc_redist.x86.exe", "vcredist_x64.exe", "vcredist_x86.exe",
                           "dxsetup.exe", "dxwebsetup.exe", "winedbg.exe", "crashpad_handler.exe"})
OPAQUE = 0xFFFFFFFF
MODES = ("hidden", "passive", "active")
SETTLE_SECONDS = 3.0
NET_DELAY_MS = 200
NET_RECHECK_MS = 2000
REWRITE_LIMIT, REWRITE_WINDOW = 5, 10.0
RESOLUTIONS = {"720p": (1280, 720), "1080p": (1920, 1080), "1440p": (2560, 1440), "2160p": (3840, 2160)}


NUDGE_AFTER_MS = 2000
NUDGE_TRIES = 8


def is_app_id(value: int) -> bool:
    """An app ID assigned by us (E3)?"""
    return APP_ID_BASE < value <= APP_ID_MAX


def parse_resolution(text, native: tuple[int, int]) -> tuple[int, int]:
    """"native" | "1440p" | "1080p" (also "720p", "2160p", "WxH") -> width, height.
    More than the output allows does not exist (no supersampling): then native."""
    size = None
    if isinstance(text, str):
        size = RESOLUTIONS.get(text.strip().lower())
        if size is None and "x" in text:
            try:
                w, h = (int(v) for v in text.lower().split("x", 1))
                size = (w, h) if w >= 320 and h >= 200 else None
            except ValueError:
                size = None
    if size is None or size[0] > native[0] or size[1] > native[1]:
        return native
    return size


class FocusManager:
    def __init__(self, gs, config, settle_seconds: float = SETTLE_SECONDS):
        self._gs = gs
        self._cfg = config
        self._settle = settle_seconds
        self.overlay_mode = "hidden"
        self.requested: int | None = None
        self._foreground: int | None = None
        self._mru: list[int] = []
        self._xid = {"home": 0, "overlay": 0, "toast": 0}
        self._toast_on = False
        self._listeners: list[Callable[[], None]] = []
        self.hide_windows: Callable[[int], tuple] | None = None
        self.on_launcher: Callable[[int, bool], None] | None = None
        self._hidden: dict[int, dict] = {}
        self._app_options: dict[int, dict] = {}
        self._started = False
        self._settle_timer = 0
        self._blur_fade = 0
        self._net_timer = 0
        self._net_pending: set[int] = set()
        self._rewrites: list[float] = []
        self._rewrite_muted = False
        self._window_takes: list[float] = []
        self._window_muted = False

    @property
    def foreground(self) -> int | None:
        """Our app ID on the base layer, None = Home. Stays on the game, even while
        the overlay has the input (GAMESCOPE_FOCUSED_APP is then empty)."""
        return self._foreground

    def on_change(self, fn: Callable[[], None]) -> None:
        self._listeners.append(fn)

    def tag_window(self, role: str, xid: int) -> None:
        """Marks a window of our own before it is shown (UiHost.on_realize)."""
        if role == "home":
            self._xid["home"] = xid
            self._gs.set("STEAM_GAME", [HOME_APPID], window=xid)
        elif role == "overlay":
            self._xid["overlay"] = xid
            self._gs.set("STEAM_OVERLAY", [1], window=xid)
            self._apply_overlay(blur=False)
        elif role == "toast":
            self._xid["toast"] = xid
            self._gs.set("STEAM_OVERLAY", [1], window=xid)
            self._gs.set("STEAM_INPUT_FOCUS", [0], window=xid)
            self._gs.set("_NET_WM_WINDOW_OPACITY", [0], window=xid)
        else:
            raise ValueError("unknown role: %r" % (role,))
        sync = getattr(self._gs, "sync", None)
        if sync:
            sync(0)

    def _toast_opacity(self) -> int:
        return OPAQUE - 1 if self.overlay_mode != "hidden" else OPAQUE

    def _set_toast_opacity(self) -> None:
        xid = self._xid["toast"]
        if xid:
            _log.info("TOASTDBG toast opacity %s (overlay %s)", self._toast_opacity(), self.overlay_mode)
            self._gs.set("_NET_WM_WINDOW_OPACITY", [self._toast_opacity()], window=xid)

    def toast_visible(self, on: bool) -> None:
        """Shows or hides the notification layer (its own window, so the overlay's mode, blur and input stay as they are)."""
        xid = self._xid["toast"]
        self._toast_on = bool(on and xid)
        _log.info("TOASTDBG toast_visible %s (overlay %s)", on, self.overlay_mode)
        if xid:
            self._gs.set("_NET_WM_WINDOW_OPACITY", [self._toast_opacity() if on else 0], window=xid)
            if on:
                self._gs.set("STEAM_OVERLAY", [1], window=xid)

    def start(self) -> None:
        """Observers connected, write the list [HOME], set the session settings."""
        if not self._started:
            self._started = True
            self._gs.watch(self._on_gs)
            watch_windows = getattr(self._gs, "watch_windows", None)
            if watch_windows:
                watch_windows(self._on_map)
            self._cfg.on_change("display.", self._on_config)
        if self._gs.get("GAMESCOPECTRL_BASELAYER_WINDOW") is not None:
            self._gs.delete("GAMESCOPECTRL_BASELAYER_WINDOW")
        self.requested = None
        self._rewrites.clear()
        self._rewrite_muted = False
        self._window_takes.clear()
        self._window_muted = False
        self._write_list()
        self._apply_blur()
        self._refresh_foreground(notify=False)
        self.apply_session_defaults()
        self._hdr_at_start()

    def set_foreground(self, app_id: int | None) -> None:
        if app_id == HOME_APPID or not app_id:
            app_id = None
        self.requested = app_id
        if app_id is not None:
            if app_id in self._mru:
                self._mru.remove(app_id)
            self._mru.insert(0, app_id)
            del self._mru[32:]
        self._rewrites.clear()
        self._rewrite_muted = False
        self._window_takes.clear()
        self._window_muted = False
        self._write_list()
        self._foreign_window()
        self._apply_resolution()

    def overlay(self, mode: str) -> None:
        if mode not in MODES:
            raise ValueError("Overlay state %r doesn't exist" % (mode,))
        changed = mode != self.overlay_mode
        self.overlay_mode = mode
        self._apply_overlay()
        if changed:
            self._notify()

    def apply_session_defaults(self) -> None:
        """At start-up and 3 s after every change of the root size (Gamescope jumps between other
        connections on HDMI glitches; server 1 does not follow the output on its own)."""
        self._set_if("GAMESCOPE_HDR_ITM_ENABLE", [0])
        self._apply_resolution()

    def set_app_options(self, app_id: int, fps_limit: int | None = None,
                        resolution: str | None = None) -> None:
        """Per-app values (from the library item's options). resolution None = the
        display.game_resolution setting applies. fps_limit is only remembered: the per-game limit
        is applied by couch.perf (PerfService.apply_for_app, E23), no longer by this service."""
        self._app_options[app_id] = {"fps_limit": fps_limit, "resolution": resolution}
        while len(self._app_options) > 64:
            self._app_options.pop(next(iter(self._app_options)))
        self._apply_resolution()

    def set_hdr(self, on: bool) -> None:
        """HDR output at run time (E12). If the screen follows, shows
        gs.hdr_output_active(); the on-screen confirmation is up to whoever calls this."""
        self._gs.set("GAMESCOPE_DISPLAY_HDR_ENABLED", [1 if on else 0])

    pending: tuple = ()

    def set_pending(self, app_ids: tuple) -> None:
        """Apps that are still starting: behind the front app and Home in the list, so their window is known to Gamescope
        (focusable, "visible" arrives) even while another screen is in front, without ever being shown ahead of it."""
        ids = tuple(a for a in app_ids if a and a != HOME_APPID)
        if ids != self.pending:
            self.pending = ids
            self._write_list()

    def _desired(self) -> list[int]:
        rest = [a for a in self.pending if a != self.requested]
        if self.requested is None:
            return [HOME_APPID] + rest
        return [self.requested, HOME_APPID] + rest

    def _write_list(self) -> bool:
        want = self._desired()
        if self._gs.get("GAMESCOPECTRL_BASELAYER_APPID") == want:
            return False
        self._gs.set("GAMESCOPECTRL_BASELAYER_APPID", want)
        return True

    def _foreign_write(self) -> None:
        want = self._desired()
        have = self._gs.get("GAMESCOPECTRL_BASELAYER_APPID")
        if have == want or self._rewrite_muted:
            return
        now = GLib.get_monotonic_time() / 1e6
        self._rewrites = [t for t in self._rewrites if now - t < REWRITE_WINDOW]
        if len(self._rewrites) >= REWRITE_LIMIT:
            self._rewrite_muted = True
            _log.error("Focus list keeps being overwritten by someone else (%s), giving way", have)
            return
        self._rewrites.append(now)
        _log.warning("Focus list changed externally: %s instead of %s, rewriting", have, want)
        self._gs.set("GAMESCOPECTRL_BASELAYER_APPID", want)

    def _foreign_window(self) -> None:
        """Steam in Big Picture (E98, 2026-10-23) forces its window with GAMESCOPECTRL_BASELAYER_WINDOW
        and thereby beats the list: neither PS nor PS + Options got back, and after
        Steam ended its last image stayed. Revert, but here too without continuous fire."""
        have = self._gs.get("GAMESCOPECTRL_BASELAYER_WINDOW")
        if have is None or self._window_muted:
            return
        now = GLib.get_monotonic_time() / 1e6
        self._window_takes = [t for t in self._window_takes if now - t < REWRITE_WINDOW]
        if len(self._window_takes) >= REWRITE_LIMIT:
            self._window_muted = True
            _log.error("Window %s keeps being forced, giving way", have)
            return
        self._window_takes.append(now)
        _log.warning("Externally forced window %s (GAMESCOPECTRL_BASELAYER_WINDOW) taken back", have)
        self._gs.delete("GAMESCOPECTRL_BASELAYER_WINDOW")

    def _guard(fn):                             # noqa: N805
        def wrapper(self, *args):
            try:
                return fn(self, *args)
            except GamescopeError as e:
                _log.error("%s: %s", fn.__name__, e)
                return False
        return wrapper

    @_guard
    def _on_gs(self, kind: str) -> None:
        if kind == "focus":
            self._refresh_foreground()
        elif kind == "apps":
            self._write_list()
        elif kind == "baselayer":
            self._foreign_write()
        elif kind == "basewindow":
            self._foreign_window()
        elif kind == "size":
            self._follow_size()
            if self._settle_timer:
                GLib.source_remove(self._settle_timer)
            self._settle_timer = GLib.timeout_add(max(1, int(self._settle * 1000)), self._on_settled)

    @_guard
    def _on_settled(self) -> bool:
        self._settle_timer = 0
        self.apply_session_defaults()
        return False

    def _on_config(self, key: str, _value) -> None:
        try:
            if key == "display.game_resolution":
                self._apply_resolution()
            elif key == "display.overlay_blur":
                self._apply_blur()
        except GamescopeError as e:
            _log.error("Setting %s: %s", key, e)

    def _refresh_foreground(self, notify: bool = True) -> None:
        gfx = self._gs.get("GAMESCOPE_FOCUSED_APP_GFX")
        app = gfx[0] if gfx else self._gs.focused_app()
        new = None if app in (0, HOME_APPID) else app
        if new == self._foreground:
            return
        self._foreground = new
        if notify:
            self._notify()

    def _notify(self) -> None:
        for fn in list(self._listeners):
            try:
                fn()
            except Exception:
                _log.exception("Observer %r", fn)

    def _apply_overlay(self, blur: bool = True) -> None:
        xid = self._xid["overlay"]
        if xid:
            shown = self.overlay_mode != "hidden"
            grab = self.overlay_mode == "active"
            if shown:
                if self._toast_on:
                    self._set_toast_opacity()
                self._gs.set("_NET_WM_WINDOW_OPACITY", [OPAQUE], window=xid)
                self._gs.set("STEAM_INPUT_FOCUS", [1 if grab else 0], window=xid)
                if self._toast_on:
                    self._gs.set("STEAM_OVERLAY", [1], window=xid)
            else:
                self._gs.set("STEAM_INPUT_FOCUS", [0], window=xid)
                self._gs.set("_NET_WM_WINDOW_OPACITY", [0], window=xid)
                if self._toast_on:
                    self._set_toast_opacity()
        if blur:
            self._apply_blur()

    def _ramp_blur(self, r0: int, r1: int, ms: int) -> None:
        """Animates the blur radius from r0 to r1 in ms milliseconds, with a smooth curve (Gamescope only switches the mode on or
        off; the radius can be animated). Cancelled by _stop_blur_fade."""
        self._stop_blur_fade()
        self._blur_to = r1
        steps = max(2, ms // 16)
        state = {"i": 0}

        def tick() -> bool:
            state["i"] += 1
            t = min(1.0, state["i"] / steps)
            eased = t * t * (3 - 2 * t)
            try:
                self._gs.set("GAMESCOPE_BLUR_RADIUS", [max(0, round(r0 + (r1 - r0) * eased))])
            except Exception:
                self._blur_fade = 0
                return False
            if t >= 1.0:
                self._blur_fade = 0
                return False
            return True

        self._blur_fade = GLib.timeout_add(16, tick)

    def fade_blur(self, ms: int = 180) -> None:
        """Closing animation: the blur radius drops to 0. Cancelled if the overlay opens again."""
        try:
            if self._blur_fade or self._gs.get("GAMESCOPE_BLUR_MODE") != [2]:
                return
            r0 = int((self._gs.get("GAMESCOPE_BLUR_RADIUS") or [0])[0])
        except Exception:
            return
        if r0 > 0:
            self._ramp_blur(r0, 0, ms)

    def refresh_blur(self) -> None:
        """Blur according to the current mode (a view beneath the one that closed stays active)."""
        self._apply_blur()

    def _stop_blur_fade(self) -> None:
        if self._blur_fade:
            GLib.source_remove(self._blur_fade)
            self._blur_fade = 0

    BLUR_IN_MS = 300

    def _apply_blur(self) -> None:
        on = self.overlay_mode == "active" and bool(self._cfg.get("display.overlay_blur", True))
        if on:
            height = self._gs.root_size()[1]
            target = max(8, round(height / 36))
            if self._blur_fade and getattr(self, "_blur_to", None) == target:
                return
            self._stop_blur_fade()
            have = self._gs.get("GAMESCOPE_BLUR_MODE")
            if have != [2]:
                self._gs.set("GAMESCOPE_BLUR_RADIUS", [1])
                self._gs.set("GAMESCOPE_BLUR_MODE", [2])
                self._ramp_blur(1, target, self.BLUR_IN_MS)
                return
            cur = (self._gs.get("GAMESCOPE_BLUR_RADIUS") or [target])[0]
            if cur != target:
                self._ramp_blur(int(cur), target, max(80, int(self.BLUR_IN_MS * abs(target - cur) / target)))
            return
        self._stop_blur_fade()
        self._set_if("GAMESCOPE_BLUR_MODE", [0], absent=[0])

    def _follow_size(self) -> None:
        xid = self._xid["overlay"]
        resize = getattr(self._gs, "resize_window", None)
        if xid and resize:
            width, height = self._gs.root_size()
            resize(xid, width, height)

    def _set_if(self, name: str, values: list[int], absent: list[int] | None = None) -> None:
        """Writes only in case of a difference. absent: value that an absent property corresponds to."""
        have = self._gs.get(name)
        if have == values or (have is None and absent == values):
            return
        self._gs.set(name, values)

    def _apply_resolution(self) -> None:
        if not getattr(self._gs, "has_game_server", True):
            return
        native = self._gs.root_size()
        app = self.requested if self.requested is not None else (self._mru[0] if self._mru else None)
        text = self._app_options.get(app, {}).get("resolution") if app is not None else None
        if text is None:
            text = self._cfg.get("display.game_resolution", "native")
        target = parse_resolution(text, native)
        current = getattr(self._gs, "game_root_size", None)
        if current is not None and tuple(current()) == target:
            return
        self._gs.set("GAMESCOPE_XWAYLAND_MODE_CONTROL", [1, target[0], target[1], 0])

    def _hdr_at_start(self) -> None:
        want = bool(self._cfg.get("display.hdr", False)) and bool(self._cfg.get("display.hdr_confirmed", False))
        have = self._gs.get("GAMESCOPE_DISPLAY_HDR_ENABLED")
        if want and have != [1]:
            self.set_hdr(True)
        elif not want and have and have[0] != 0:
            self.set_hdr(False)

    def _on_map(self, server: int, xid: int) -> None:
        if server != (1 if getattr(self._gs, "has_game_server", True) else 0):
            return
        self._net_pending.add(xid)
        if not self._net_timer:
            self._net_timer = GLib.timeout_add(NET_DELAY_MS, self._net_check)
        GLib.timeout_add(NET_RECHECK_MS, self._recheck, xid)

    def _recheck(self, xid: int) -> bool:
        self._net_pending.add(xid)
        if not self._net_timer:
            self._net_timer = GLib.timeout_add(NET_DELAY_MS, self._net_check)
        return False

    @staticmethod
    def _own_reaper(pid: int):
        """Our reaper furthest up the parent chain, above Steam's own reaper, and only if it
        is a console Steam game (couch-aurelia-game, E57). Otherwise None: a Steam in the
        desktop app does not belong to the "Desktop" app."""
        from ..proc import tree
        cur = pid
        for _ in range(16):
            found = tree.find_reaper(cur)
            if found is None:
                return None
            if is_app_id(found[1]):
                try:
                    with open("/proc/%d/cmdline" % found[0], "rb") as fh:
                        return found if b"couch-aurelia-game" in fh.read() else None
                except OSError:
                    return None
            cur = found[0]
        return None

    @staticmethod
    def _reaper_by_game_id(pid: int):
        """Our reaper of the console Steam game whose Steam ID the process carries (SteamGameId), for games the
        Aurelia daemon spawns itself: they are not below our reaper in the parent chain."""
        from ..proc import tree
        try:
            with open("/proc/%d/environ" % pid, "rb") as fh:
                env = dict(kv.split(b"=", 1) for kv in fh.read().split(b"\0") if b"=" in kv)
        except OSError:
            return None
        game = env.get(b"SteamGameId", b"").decode("ascii", "replace")
        if not game.isdigit():
            return None
        snap = tree.snapshot()
        for rpid, info in snap.items():
            app_id = tree.reaper_app_id(rpid) if info.comm == tree.REAPER_COMM else None
            if app_id is None or not is_app_id(app_id):
                continue
            for d in tree.descendants(rpid, snap):
                args = tree.cmdline(d)
                if len(args) > 2 and args[1].endswith("couch-aurelia-game") and args[2] == game:
                    return rpid, app_id
        return None

    @_guard
    def _net_check(self) -> bool:
        """Windows that, going through the reaper, received no app ID, but by their PID and
        parent chain belong to one of our reapers, get STEAM_GAME afterwards.
        Also game windows to which Steam (overlay) gives the game's number, although the game runs as a
        console app (E57): otherwise Gamescope does not assign the window to our app, Home
        stays in front and only the game is heard (2026-10-19, Worms Revolution)."""
        from ..proc import tree
        self._net_timer = 0
        pending, self._net_pending = self._net_pending, set()
        server = 1 if getattr(self._gs, "has_game_server", True) else 0
        listed = self._gs.focusable_windows()
        for xid in pending:
            state = self._gs.window_state(xid, server=server)
            if not state or not state["viewable"] or state["input_only"]:
                continue
            pid = state["pid"]
            if not pid:
                continue
            tag = state["steam_game"]
            if self._hide_launcher(xid, pid, tag, server):
                continue
            if tag:
                if is_app_id(tag) or tag == STEAM_CLIENT_APPID:
                    continue
                steam = tree.find_reaper(pid)
                own = self._own_reaper(steam[0]) if steam and steam[1] == tag and not is_app_id(steam[1]) else None
                if own is not None:
                    _log.info("Window 0x%x (PID %d) carries Steam's number %d, setting STEAM_GAME=%d", xid, pid, tag, own[1])
                    self._gs.set("STEAM_GAME", [own[1]], window=xid, server=server)
                continue
            if any(x == xid and is_app_id(app) and p == pid for x, app, p in listed):
                continue
            found = tree.find_reaper(pid)
            if found is not None and not is_app_id(found[1]):
                found = self._own_reaper(found[0])
            if found is None or not is_app_id(found[1]):
                found = self._reaper_by_game_id(pid)
            if found is None or not is_app_id(found[1]):
                continue
            _log.info("Window 0x%x (PID %d) without app ID, setting STEAM_GAME=%d", xid, pid, found[1])
            self._gs.set("STEAM_GAME", [found[1]], window=xid, server=server)
            GLib.timeout_add(NUDGE_AFTER_MS, self._nudge, xid, server, 0)
        return False

    @_guard
    def _nudge(self, xid: int, server: int, tries: int) -> bool:
        """Gamescope does not list a window with a stale size (1x1) among the focusable ones; have the size
        re-read until it shows up (Dark Souls III stays invisible otherwise, 2026-11-20)."""
        nudge = getattr(self._gs, "nudge_window", None)
        if nudge is None or any(x == xid for x, _app, _pid in self._gs.focusable_windows()):
            return False
        if nudge(xid, server):
            _log.info("Window 0x%x missing among the focusable ones: having the size re-read (%d)", xid, tries + 1)
        if tries + 1 < NUDGE_TRIES:
            GLib.timeout_add(NUDGE_AFTER_MS, self._nudge, xid, server, tries + 1)
        return False

    def _hide_launcher(self, xid: int, pid: int, tag: int, server: int) -> bool:
        """Windows of a launcher (Battle.net, Ubisoft Connect, Rockstar) while a game is starting through it
        (spec.hide_windows, E94): they get a number that no app has and stay
        invisible; the loading screen is seen until the game shows a window of its own."""
        if tag == HIDDEN_APPID or self.hide_windows is None:
            return tag == HIDDEN_APPID
        from ..proc import tree
        app_id = tag if tag and is_app_id(tag) else None
        if app_id is None:
            found = tree.find_reaper(pid)
            app_id = found[1] if found is not None and is_app_id(found[1]) else None
        if app_id is None:
            return False
        try:
            names = self.hide_windows(app_id) or ()
        except Exception:
            _log.exception("hide_windows")
            return False
        if not names:
            return False
        try:
            with open("/proc/%d/cmdline" % pid, "rb") as fh:
                argv0 = fh.read().split(b"\0")[0].decode("utf-8", "replace")
        except OSError:
            return False
        program = argv0.replace("\\", "/").rsplit("/", 1)[-1].lower()
        if app_id not in self._hidden and len(self._hidden) >= 16:
            self._hidden.pop(next(iter(self._hidden)))
        state = self._hidden.setdefault(app_id, {"xids": {}, "game": False, "revealed": False})
        setup = program in SETUP_HELPERS
        if program not in names and program not in WINE_HELPERS and not setup:
            if not state["game"]:
                state["game"] = True
                self._launcher_event(app_id, False)
            return False
        if state["revealed"]:
            return False
        if setup and state["game"]:
            return False
        if not state["xids"] and not state["game"]:
            GLib.timeout_add_seconds(REVEAL_AFTER_S, self._reveal_launcher, app_id)
        state["xids"][xid] = server
        _log.info("Window 0x%x (%s) belongs to the launcher, stays hidden", xid, program)
        self._gs.set("STEAM_GAME", [HIDDEN_APPID], window=xid, server=server)
        return True

    @_guard
    def _reveal_launcher(self, app_id: int) -> bool:
        """After REVEAL_AFTER_S without a game window: the hidden windows get the number of the app."""
        state = self._hidden.get(app_id)
        if state is None or state["game"] or state["revealed"]:
            return False
        state["revealed"] = True
        _log.info("App %d: no game window after %d s, launcher becomes visible", app_id, REVEAL_AFTER_S)
        for xid, server in state["xids"].items():
            try:
                self._gs.set("STEAM_GAME", [app_id], window=xid, server=server)
            except GamescopeError as e:
                _log.debug("Window 0x%x: %s", xid, e)
        self._launcher_event(app_id, True)
        return False

    def _launcher_event(self, app_id: int, revealed: bool) -> None:
        if self.on_launcher is not None:
            try:
                self.on_launcher(app_id, revealed)
            except Exception:
                _log.exception("on_launcher")

    def waits_for_game(self, app_id: int) -> bool:
        """Does the app start a game through a launcher whose windows are still hidden? Then
        a window in Gamescope's list does not yet count as "the app has arrived" (the loading screen stays)."""
        if self.hide_windows is None:
            return False
        try:
            if not self.hide_windows(app_id):
                return False
        except Exception:
            return False
        state = self._hidden.get(app_id)
        return not (state and (state["game"] or state["revealed"]))

    def game_window_pids(self, app_id: int) -> list[int]:
        """Process numbers of the windows of this app that belong to the game itself: not the launcher's (spec.hide_windows), not Wine's
        helpers or setup programs. What the window's own process does is what tells whether the game is alive."""
        from ..proc import tree
        try:
            windows = [pid for _xid, app, pid in self._gs.focusable_windows() if app == app_id and pid]
        except GamescopeError:
            return []
        names = set(LAUNCHER_PROGRAMS)
        if self.hide_windows is not None:
            try:
                names |= set(self.hide_windows(app_id) or ())
            except Exception:
                _log.exception("hide_windows")
        out = []
        for pid in dict.fromkeys(windows):
            argv = tree.cmdline(pid)
            if not argv:
                continue
            program = argv[0].replace("\\", "/").rsplit("/", 1)[-1].lower()
            if program in names or program in WINE_HELPERS or program in SETUP_HELPERS:
                continue
            out.append(pid)
        return out

    def game_seen(self, app_id: int) -> bool | None:
        """Has the game of a launcher start-up already shown a window of its own (E99)? None if for
        this app there was no hidden launcher (no launcher game, start before a restart of Home).
        The shell does not pause a launcher game while this is False (launcher revealed), and
        waits, after the game, without confirmation, for the post-processing."""
        state = self._hidden.get(app_id)
        return None if state is None else bool(state["game"])

    del _guard
