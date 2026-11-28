"""Control and observe Gamescope through X properties (python-xlib).

    gs = connect()                      # Server 0 = $DISPLAY, Server 1 = $STEAM_GAME_DISPLAY_0
    gs.set("GAMESCOPECTRL_BASELAYER_APPID", [app_id, HOME_APPID])
    gs.watch(lambda kind: ...)          # "focus" | "apps" | "size" | "baselayer" | "basewindow"

All control properties live on the root of server 0. Window properties
(STEAM_GAME, STEAM_OVERLAY, STEAM_INPUT_FOCUS, _NET_WM_WINDOW_OPACITY) on the window; if it is
on server 1, pass `server=1`: window IDs are not unique across the servers.

A display counts as Gamescope only if its root carries GAMESCOPE_XWAYLAND_SERVER_ID.
Steam also sets other GAMESCOPE_* properties on the KDE desktop; detecting it by those, the
home would write onto the user's desktop.

The X connections hang in the GLib main loop via their file descriptors, there is no
thread of their own. Callbacks come only when a value really changed: Gamescope
rewrites GAMESCOPE_FOCUSABLE_* several times per second with the same content (01, pitfalls).
"""
from __future__ import annotations

import glob
import os
import threading
import time
from typing import Callable

import gi

gi.require_version("GLib", "2.0")
from gi.repository import GLib  # noqa: E402
from Xlib import X, Xatom, display, error  # noqa: E402
from Xlib.ext import res as xres  # noqa: E402

from .. import log, xfix  # noqa: E402
from . import GamescopeError  # (reachable here under the fixed name)

try:                                    # GLib.unix_fd_add_full is deprecated in newer PyGObject
    gi.require_version("GLibUnix", "2.0")
    from gi.repository import GLibUnix
    _fd_add = GLibUnix.fd_add_full
except (ValueError, ImportError, AttributeError):
    _fd_add = GLib.unix_fd_add_full

_log = log.get("gs")

SERVER_ID = "GAMESCOPE_XWAYLAND_SERVER_ID"
# Root properties whose change watch() reports, and under which name
KINDS = {
    "GAMESCOPE_FOCUSED_APP": "focus",
    "GAMESCOPE_FOCUSED_APP_GFX": "focus",
    "GAMESCOPE_FOCUSABLE_APPS": "apps",
    "GAMESCOPE_FOCUSABLE_WINDOWS": "apps",
    "GAMESCOPECTRL_BASELAYER_APPID": "baselayer",
    "GAMESCOPECTRL_BASELAYER_WINDOW": "basewindow",
}
_X_ERRORS = (error.XError, error.ConnectionClosedError, OSError, RuntimeError)


def _plain(name: str) -> str:
    return name[:-2] if name.endswith(".0") else name


def _open(name: str):
    if name.startswith(":"):
        # Gamescope's Xwaylands are always local sockets. Without this pre-check
        # python-xlib still tries a TCP connection when the socket is missing.
        number = _plain(name)[1:]
        if not number.isdigit() or not os.path.exists("/tmp/.X11-unix/X" + number):
            raise GamescopeError("X display %s doesn't exist." % name)
    try:
        return xfix.repair(display.Display(name))
    except Exception as e:      # python-xlib raises very different exceptions depending on the situation
        raise GamescopeError("X display %s can't be reached: %s" % (name, e)) from e


def _root_value(d, name: str) -> int | None:
    prop = d.screen().root.get_full_property(d.intern_atom(name), X.AnyPropertyType)
    return int(prop.value[0]) if prop is not None and len(prop.value) else None


def connect(display_name: str | None = None, game_display: str | None = None) -> "Gamescope":
    """Connects to server 0 ($DISPLAY) and server 1. Server 1 comes from $STEAM_GAME_DISPLAY_0;
    if the variable is missing, it is searched for (find_game_display). GamescopeError if either is not a
    Gamescope.

    The real session exports only DISPLAY and GAMESCOPE_WAYLAND_DISPLAY: Gamescope sets STEAM_GAME_DISPLAY_0
    only for its own children, and the session's client is not one. Without the search
    all games would end up next to the home and overlay on server 0, and the game resolution would never take effect.
    """
    name0 = display_name or os.environ.get("DISPLAY") or ""
    if not name0:
        raise GamescopeError("DISPLAY isn't set.")
    if os.environ.get("COUCH_MODE") == "osinstall" and os.environ.get("COUCH_DISPLAY") == "cage":
        # the installer on the X server of cage (see ui.require_gamescope_display): no layers, no overlays, nothing to control
        from ..ui.fakes import FakeGamescope
        return FakeGamescope(use_x=True)
    name1 = game_display or os.environ.get("STEAM_GAME_DISPLAY_0") or ""
    if not name1:
        name1 = find_game_display(name0) or ""
        if name1:
            _log.info("Game server found: %s (Xwayland 1 of the Gamescope of %s)", name1, name0)
        else:
            _log.warning("no second Xwayland found for %s: games run next to the home "
                         "on server 0, the game resolution has no effect", name0)
            name1 = name0
    if _plain(name1) == _plain(name0):
        name1 = name0                           # ":1" and ":1.0" are the same server
    return Gamescope(name0, name1)


def pick_game_display(found: list[tuple[str, int, int]], name0: str) -> str | None:
    """From the result of discover(), choose the server 1 of the same Gamescope as name0.
    The comparison goes via GAMESCOPE_PID: other Gamescope instances may run next door
    (test runs), whose server 1 is not ours. Without an unambiguous PID nothing is guessed."""
    pid0 = next((pid for name, sid, pid in found if _plain(name) == _plain(name0) and sid == 0), 0)
    if not pid0:
        return None
    hits = [name for name, sid, pid in found
            if sid == 1 and pid == pid0 and _plain(name) != _plain(name0)]
    return hits[0] if len(hits) == 1 else None


def _xwayland_count(pid: int) -> int:
    """--xwayland-count from Gamescope's command line; 1 if nothing is given, 0 = unknown."""
    try:
        with open("/proc/%d/cmdline" % pid, "rb") as f:
            args = f.read().split(b"\0")
    except OSError:
        return 0
    for i, arg in enumerate(args):
        value = None
        if arg == b"--xwayland-count" and i + 1 < len(args):
            value = args[i + 1]
        elif arg.startswith(b"--xwayland-count="):
            value = arg.split(b"=", 1)[1]
        if value is not None:
            try:
                return max(1, int(value))
            except ValueError:
                return 0
    return 1


def _proc_stat(pid: int, proc_root: str = "/proc") -> tuple[str, int, int] | None:
    """(name, process group, session) from <proc>/<pid>/stat; None if the process does not exist."""
    try:
        with open(os.path.join(proc_root, str(pid), "stat"), encoding="utf-8", errors="replace") as f:
            raw = f.read()
        comm = raw[raw.index("(") + 1:raw.rindex(")")]
        rest = raw[raw.rindex(")") + 2:].split()
        return comm, int(rest[2]), int(rest[3])
    except (OSError, ValueError, IndexError):
        return None


def _gamescope_pid(name0: str) -> int:
    """GAMESCOPE_PID on the root of name0 (the own display); 0 if it is missing."""
    try:
        d = _open(name0)
        try:
            return _root_value(d, "GAMESCOPE_PID") or 0
        finally:
            d.close()
    except Exception:
        return 0


def own_displays(name0: str, gamescope_pid: int | None = None, proc_root: str = "/proc") -> list[str] | None:
    """The X servers of the Gamescope that name0 belongs to, without touching a foreign X socket:
    GAMESCOPE_PID on the root of name0, plus all "Xwayland" processes from the same session
    resp. process group (Gamescope starts them detached, they are no longer children) with the
    display from their command line ("Xwayland :2 -rootless …").
    None if this cannot be determined (name0 itself must be among them)."""
    pid = _gamescope_pid(name0) if gamescope_pid is None else gamescope_pid
    mine = _proc_stat(pid, proc_root) if pid else None
    if mine is None:
        return None
    _comm, pgrp, sid = mine
    found: list[str] = []
    try:
        names = os.listdir(proc_root)
    except OSError:
        return None
    for entry in names:
        if not entry.isdigit():
            continue
        st = _proc_stat(int(entry), proc_root)
        if st is None or not st[0].startswith("Xwayland") or (st[2] != sid and st[1] != pgrp):
            continue
        try:
            with open(os.path.join(proc_root, entry, "cmdline"), "rb") as f:
                args = f.read().split(b"\0")
        except OSError:
            continue
        for arg in args[1:]:
            text = arg.decode("ascii", "replace")
            if text.startswith(":") and text[1:].isdigit():
                found.append(text)
                break
    if _plain(name0) not in [_plain(n) for n in found]:
        return None                             # does not fit together: better claim nothing
    return sorted(set(found), key=lambda n: int(n[1:]))


def _probe_for(name0: str):
    """The search for find_game_display: only our own X servers. If those cannot be
    determined, in the real session all sockets are asked (as before; there are only
    Gamescope's there). Never in test mode: next door lies the X socket of the real desktop."""
    def probe() -> list[tuple[str, int, int]]:
        from .. import paths
        test = paths.test_mode()
        pid = _gamescope_pid(name0)
        names = own_displays(name0, gamescope_pid=pid) if pid else None
        if names is not None and not test and len(names) < _xwayland_count(pid):
            # Gamescope names more X servers than could be found via its session: do not
            # rely on half the list (otherwise the games would end up next to the home)
            _log.info("only %d of %d X servers of the Gamescope found: asking all X sockets",
                      len(names), _xwayland_count(pid))
            names = None
        if names is None:
            if test:
                _log.warning("X servers of the Gamescope of %s cannot be determined: in test mode "
                             "no foreign X socket is asked", name0)
                names = [name0]
            else:
                _log.info("X servers of the Gamescope of %s cannot be determined: asking all X sockets", name0)
        return discover(names=names)
    return probe


def find_game_display(name0: str, wait: float = 3.0, probe=None) -> str | None:
    """Looks for Xwayland 1 of the Gamescope that owns name0 as server 0. None if there is none.

    Only the X servers of this Gamescope are asked (own_displays), never foreign sockets under
    /tmp/.X11-unix. GAMESCOPE_XWAYLAND_SERVER_ID appears only shortly after startup on the
    root. If Gamescope's command line says there are several X servers, it is therefore asked again for up
    to wait seconds; otherwise one pass suffices. Blocks: call only at startup."""
    probe = probe or _probe_for(name0)
    end = time.monotonic() + max(0.0, wait)
    while True:
        found = probe()
        hit = pick_game_display(found, name0)
        if hit:
            return hit
        pid0 = next((pid for name, sid, pid in found
                     if _plain(name) == _plain(name0) and sid == 0), 0)
        if not pid0 or _xwayland_count(pid0) < 2 or time.monotonic() >= end:
            return None
        time.sleep(0.2)


def discover(timeout: float = 2.0, names: list[str] | None = None) -> list[tuple[str, int, int]]:
    """Gamescope Xwaylands: (display, server_id, gamescope_pid). names: ask only these displays;
    without it all sockets under /tmp/.X11-unix (for tools and tests). Read-only.
    Each probe runs in its own thread so that a hanging X server does not
    hold up the search."""
    found: list[tuple[str, int, int]] = []
    lock = threading.Lock()

    def probe(name: str) -> None:
        try:
            d = _open(name)                 # no socket, no attempt over TCP (as in connect)
            try:
                sid = _root_value(d, SERVER_ID)
                pid = _root_value(d, "GAMESCOPE_PID")
            finally:
                d.close()
            if sid is not None:
                with lock:
                    found.append((name, sid, pid or 0))
        except Exception:
            pass

    if names is None:
        names = [":" + os.path.basename(sock)[1:] for sock in sorted(glob.glob("/tmp/.X11-unix/X*"))]
    threads = []
    for name in names:
        t = threading.Thread(target=probe, args=(name,), daemon=True)
        t.start()
        threads.append(t)
    end = time.monotonic() + timeout
    for t in threads:
        t.join(max(0.0, end - time.monotonic()))
    with lock:
        return sorted(found, key=lambda e: (e[2], e[1]))


class Gamescope:
    """interfaces.Gamescope, plus a few extras for FocusManager and tests."""

    def __init__(self, name0: str, name1: str | None = None):
        name1 = name1 or name0
        self._names = [name0, name1]
        d0 = _open(name0)
        try:
            sid = _root_value(d0, SERVER_ID)
            if sid is None:
                raise GamescopeError("%s isn't a Gamescope Xwayland (%s is missing on the root window)." % (name0, SERVER_ID))
            if sid != 0:
                raise GamescopeError("%s is Gamescope server %d; server 0 is required." % (name0, sid))
            if name1 == name0:
                d1 = d0
            else:
                d1 = _open(name1)
                try:
                    sid1 = _root_value(d1, SERVER_ID)
                    if sid1 is None:
                        raise GamescopeError("%s isn't a Gamescope Xwayland (%s is missing on the root window)."
                                             % (name1, SERVER_ID))
                    pid0, pid1 = _root_value(d0, "GAMESCOPE_PID"), _root_value(d1, "GAMESCOPE_PID")
                    if sid1 == 0 or (pid0 and pid1 and pid0 != pid1):
                        raise GamescopeError("%s isn't a game server of the Gamescope on %s." % (name1, name0))
                except BaseException:
                    d1.close()
                    raise
        except BaseException:
            d0.close()
            raise
        self._conns = [d0] if d1 is d0 else [d0, d1]
        self._d = [d0, d1]
        self._roots = [d0.screen().root, d1.screen().root]
        self.has_game_server = d1 is not d0
        self.closed = False
        for d in self._conns:
            # Errors for windows that no longer exist arrive late; they
            # must not land on stderr and must not abort anything
            d.set_error_handler(self._on_x_error)
        self._callbacks: list[Callable[[str], None]] = []
        self._window_callbacks: list[Callable[[int, int], None]] = []
        self._cache: dict[str, tuple | None] = {}
        self._atoms: dict[int, str] | None = None      # atom -> name of the observed properties
        # before the first request: _fail/_lost already need them if the connection breaks right here
        self._sources: list[int] = []
        self._idle = 0
        self._draining = False
        try:
            self._size = self._query_size(0)
        except BaseException:
            self.close()
            raise

    # ------------------------------------------------------------ Grundlegendes
    @staticmethod
    def _on_x_error(err, _request=None) -> None:
        _log.debug("X error: %s", err)

    def _fail(self, e: Exception):
        if isinstance(e, (error.ConnectionClosedError, OSError)):
            self._lost()
            return GamescopeError("Lost the connection to Gamescope: %s" % e)
        return GamescopeError("X error: %s" % e)

    def _lost(self) -> None:
        if not self.closed:
            self.closed = True
            _log.error("Connection to Gamescope lost")
            self._unwatch()

    def _target(self, window: int | None, server: int):
        d = self._d[1 if server else 0]
        return d, (self._roots[1 if server else 0] if window is None else d.create_resource_object("window", window))

    def game_display(self) -> str:
        return self._names[1]

    def display_name(self) -> str:
        return self._names[0]

    def close(self) -> None:
        self.closed = True
        self._unwatch()
        for d in self._conns:
            try:
                d.close()
            except Exception:
                pass

    # ------------------------------------------------------------ lesen / schreiben
    def get(self, name: str, window: int | None = None, server: int = 0) -> list[int] | None:
        """Value of a property (CARDINAL/32 and similar) or None if it is missing."""
        if self.closed:
            raise GamescopeError("Lost the connection to Gamescope.")
        d, target = self._target(window, server)
        try:
            prop = target.get_full_property(d.intern_atom(name), X.AnyPropertyType)
        except error.XError:
            return None                         # the window no longer exists
        except _X_ERRORS as e:
            raise self._fail(e) from e
        finally:
            self._kick()
        if prop is None:
            return None
        try:
            return [int(v) for v in prop.value]
        except (TypeError, ValueError):         # Text-Eigenschaft in alter python-xlib-Fassung
            return [ord(c) for c in prop.value]

    def set(self, name: str, values: list[int], window: int | None = None, server: int = 0) -> None:
        if self.closed:
            raise GamescopeError("Lost the connection to Gamescope.")
        d, target = self._target(window, server)
        try:
            target.change_property(d.intern_atom(name), Xatom.CARDINAL, 32, [int(v) for v in values])
            d.flush()
        except _X_ERRORS as e:
            raise self._fail(e) from e

    def delete(self, name: str, window: int | None = None, server: int = 0) -> None:
        if self.closed:
            raise GamescopeError("Lost the connection to Gamescope.")
        d, target = self._target(window, server)
        try:
            target.delete_property(d.intern_atom(name))
            d.flush()
        except _X_ERRORS as e:
            raise self._fail(e) from e

    def sync(self, server: int | None = None) -> None:
        """Waits until the server has processed everything so far (before GTK maps
        a window: the marker must already be set then)."""
        conns = self._conns if server is None else [self._d[1 if server else 0]]
        try:
            for d in conns:
                d.sync()
        except _X_ERRORS as e:
            raise self._fail(e) from e
        finally:
            self._kick()

    # ------------------------------------------------------------ Feedback from Gamescope
    def _first(self, name: str) -> int:
        v = self.get(name)
        return v[0] if v else 0

    def focused_app(self) -> int:
        """App ID of the window with the input; 0 while the overlay has the input."""
        return self._first("GAMESCOPE_FOCUSED_APP")

    def focused_app_gfx(self) -> int:
        """App ID of the base layer; stays with the game even when the overlay is open."""
        return self._first("GAMESCOPE_FOCUSED_APP_GFX")

    def focusable_apps(self) -> list[int]:
        return self.get("GAMESCOPE_FOCUSABLE_APPS") or []

    def focusable_windows(self) -> list[tuple[int, int, int]]:
        """(xid, app_id, pid) across both servers. XIDs repeat between the servers."""
        v = self.get("GAMESCOPE_FOCUSABLE_WINDOWS") or []
        return [(v[i], v[i + 1], v[i + 2]) for i in range(0, len(v) - 2, 3)]

    def hdr_output_active(self) -> bool:
        return self._first("GAMESCOPE_HDR_OUTPUT_FEEDBACK") == 1

    def _query_size(self, server: int) -> tuple[int, int]:
        try:
            geo = self._roots[1 if server else 0].get_geometry()
        except _X_ERRORS as e:
            raise self._fail(e) from e
        return int(geo.width), int(geo.height)

    def root_size(self) -> tuple[int, int]:
        """Size of the root of server 0 = output size."""
        if self.closed:
            return self._size
        try:
            self._size = self._query_size(0)
        finally:
            self._kick()
        return self._size

    def game_root_size(self) -> tuple[int, int]:
        """Size of the root of server 1 = resolution at which games render."""
        try:
            return self._query_size(1)
        finally:
            self._kick()

    # ------------------------------------------------------------ Fenster
    def window_state(self, xid: int, server: int = 0) -> dict | None:
        """What the net needs to know for windows without an app ID. None if the window does not exist."""
        d, win = self._target(xid, server)
        try:
            attrs = win.get_attributes()
            tag = win.get_full_property(d.intern_atom("STEAM_GAME"), X.AnyPropertyType)
            pid = self._client_pid(d, win)
        except error.XError:
            return None
        except _X_ERRORS as e:
            raise self._fail(e) from e
        finally:
            self._kick()
        return {"viewable": attrs.map_state == X.IsViewable,
                "input_only": attrs.win_class == X.InputOnly,
                "override": bool(attrs.override_redirect),
                "steam_game": int(tag.value[0]) if tag is not None and len(tag.value) else None,
                "pid": pid}

    @staticmethod
    def _client_pid(d, win) -> int | None:
        # First XRes: the PID as the X server sees it (that is how Gamescope finds it too).
        # _NET_WM_PID is set by the program itself; in a Flatpak sandbox it holds the
        # PID from its own namespace.
        try:
            reply = d.res_query_client_ids([{"client": win.id, "mask": xres.LocalClientPIDMask}])
            for item in reply.ids:
                if item.spec.mask & xres.LocalClientPIDMask and item.value:
                    return int(item.value[0])
        except Exception:
            pass
        prop = win.get_full_property(d.intern_atom("_NET_WM_PID"), X.AnyPropertyType)
        return int(prop.value[0]) if prop is not None and len(prop.value) else None

    def resize_window(self, xid: int, width: int, height: int, server: int = 0) -> None:
        d, win = self._target(xid, server)
        try:
            win.configure(x=0, y=0, width=int(width), height=int(height))
            d.flush()
        except _X_ERRORS as e:
            raise self._fail(e) from e

    def nudge_window(self, xid: int, server: int = 0) -> bool:
        """Makes Gamescope re-read the window's size (one pixel less, then back). Some games
        (Dark Souls III) change the size without Gamescope noticing; it then considers the window
        unusable (1x1) and does not list it among the focusable windows. False if the window does not exist."""
        d, win = self._target(xid, server)
        try:
            geo = win.get_geometry()
            if geo.width < 2 or geo.height < 2:
                return False
            win.configure(width=geo.width - 1, height=geo.height - 1)
            d.sync()
            win.configure(width=geo.width, height=geo.height)
            d.flush()
        except error.XError:
            return False
        except _X_ERRORS as e:
            raise self._fail(e) from e
        return True

    # ------------------------------------------------------------ beobachten
    def watch(self, callback: Callable[[str], None]) -> None:
        """callback(art) with art in "focus" | "apps" | "size" | "baselayer" | "basewindow"; only on
        changed values, always from the main loop."""
        self._callbacks.append(callback)
        self._ensure_watch()

    def watch_windows(self, callback: Callable[[int, int], None]) -> None:
        """callback(server, xid) for every newly mapped window (both servers)."""
        self._window_callbacks.append(callback)
        self._ensure_watch()

    def _snapshot(self, name: str) -> tuple | None:
        v = self.get(name)
        return tuple(v) if v is not None else None

    def _ensure_watch(self) -> None:
        if self._sources or self.closed:
            return
        try:
            for i, d in enumerate(self._conns):
                mask = X.SubstructureNotifyMask | X.StructureNotifyMask
                if i == 0:
                    mask |= X.PropertyChangeMask
                d.screen().root.change_attributes(event_mask=mask)
                d.flush()
        except _X_ERRORS as e:
            raise self._fail(e) from e
        for name in KINDS:
            self._cache[name] = self._snapshot(name)
        cond = GLib.IOCondition.IN | GLib.IOCondition.HUP | GLib.IOCondition.ERR
        for index, d in enumerate(self._conns):
            self._sources.append(_fd_add(GLib.PRIORITY_DEFAULT, d.fileno(), cond, self._on_fd, index))
        self._kick()

    def _unwatch(self) -> None:
        for sid in self._sources:
            if sid:
                GLib.source_remove(sid)
        self._sources = []
        if self._idle:
            GLib.source_remove(self._idle)
            self._idle = 0

    def _kick(self) -> None:
        # Every request with a reply incidentally reads pending events into the queue
        # of python-xlib; the file descriptor then no longer signals. So check, with the
        # priority of the file descriptor: idle jobs often waited 3 to 5 s on the TV (loopwatch)
        if self._sources and not self._idle and not self._draining:
            self._idle = GLib.idle_add(self._on_idle, priority=GLib.PRIORITY_DEFAULT)

    def _on_idle(self) -> bool:
        self._idle = 0
        self._drain()
        return False

    def _on_fd(self, _fd, condition, index) -> bool:
        if condition & (GLib.IOCondition.HUP | GLib.IOCondition.ERR):
            self._sources[index] = 0            # this source ends itself with the return value
            self._lost()
            return False
        try:
            self._drain()
        except Exception:               # otherwise GLib would drop the source and no event would arrive any more
            _log.exception("Gamescope events")
        return bool(self._sources)

    def _drain(self) -> None:
        if self._draining or self.closed:
            return
        kinds: list[str] = []
        maps: list[tuple[int, int]] = []
        self._draining = True
        try:
            while True:
                touched, resized = self._collect(maps)
                if not touched and not resized:
                    break
                if resized:
                    size = self._query_size(0)
                    if size != self._size:
                        self._size = size
                        if "size" not in kinds:
                            kinds.append("size")
                for name in touched:
                    value = self._snapshot(name)
                    if value == self._cache.get(name):
                        continue
                    self._cache[name] = value
                    kind = KINDS.get(name)
                    if kind and kind not in kinds:
                        kinds.append(kind)
        except GamescopeError:
            return
        except _X_ERRORS as e:
            self._fail(e)
            return
        finally:
            self._draining = False
        # Callbacks only after draining: they may read and write themselves
        for kind in kinds:
            for cb in list(self._callbacks):
                self._call(cb, kind)
        for server, xid in maps:
            for cb in list(self._window_callbacks):
                self._call(cb, server, xid)

    def _collect(self, maps: list) -> tuple[list[str], bool]:
        """Fetches all pending events: changed properties (names), size changes."""
        touched: list[str] = []
        resized = False
        for index, d in enumerate(self._conns):
            root = d.screen().root
            while d.pending_events():
                e = d.next_event()
                if e.type == X.PropertyNotify and index == 0 and e.window == root:
                    # The root reports every property (including counters that change constantly):
                    # only look up here, reading happens later and only what is observed
                    if self._atoms is None:
                        self._atoms = {d.intern_atom(n): n for n in KINDS}
                    name = self._atoms.get(e.atom)
                    if name and name not in touched:
                        touched.append(name)
                elif e.type == X.ConfigureNotify and index == 0 and e.window == root:
                    resized = True
                elif e.type == X.MapNotify and e.event == root and self._window_callbacks:
                    server = 1 if (d is self._d[1] and self.has_game_server) else 0
                    maps.append((server, e.window.id))
        return touched, resized

    @staticmethod
    def _call(cb, *args) -> None:
        try:
            cb(*args)
        except Exception:
            _log.exception("Observer %r", cb)
