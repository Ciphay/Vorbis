"""Messages from Discord as a Vorbis OS notification (E139): read along, never be a notification service ourselves.

In the game-mode session the name org.freedesktop.Notifications belongs to Steam's steam_notif_daemon (seen 2026-10-29).
The launcher therefore does not take it over, but opens its own second connection to the session bus and makes it
an observer with org.freedesktop.DBus.Monitoring.BecomeMonitor, only for these calls (MATCH_RULES):

  org.freedesktop.Notifications.Notify                 (app_name, replaces_id, icon, summary, body, actions, hints, …);
                                                        Discord by name or by the sender's .flatpak-info
  org.freedesktop.portal.Notification.AddNotification  (id, notification) – from the Flatpak via the portal; which app,
                                                        is told by the sender's .flatpak-info (process via the bus)
  org.freedesktop.impl.portal.Notification.AddNotification  (app_id, id, notification) – the portal to its backend

Checked on the TV (2026-10-29, notify-send from the Discord sandbox, same libnotify as Discord): The game-mode session's
portal has no Notification interface, libnotify falls back to Notify, and the sandbox blocks that
unless Discord's finish-args allow it. Therefore bin/couch-discord-prep enters, before every Discord start, the
permission org.freedesktop.Notifications=talk in Discord's Flatpak overrides (launch/apps._discord); then every
message arrives as Notify at Steam's service, and the sender is Discord's D-Bus proxy (it carries the .flatpak-info).
The portal paths remain for sessions with a backend. If the same message arrives by two paths, Dedupe shows it once.

An observer must not send anything (otherwise the bus disconnects it): the filter does not pass calls and signals on to GDBus
(otherwise GDBus would reply with "UnknownMethod"), only the reply to BecomeMonitor. It runs in GDBus's thread, copies
only the fields and puts them in a queue; evaluation happens in its own thread (for the portal it asks, over a
normal connection, for the sender's process). The GLib main loop touches none of it. Foreign
notifications are discarded immediately and never stored or logged.

The evaluation (from_notify, from_portal, clean, Dedupe) can be tested without D-Bus; Monitor is the thin Gio layer.
"""
from __future__ import annotations

import html
import logging
import queue
import re
import threading
import time
from typing import Any, Callable

from . import FLATPAK, TITLE

log = logging.getLogger("couch.discord")

NOTIFY_IFACE = "org.freedesktop.Notifications"
PORTAL_IFACE = "org.freedesktop.portal.Notification"
IMPL_IFACE = "org.freedesktop.impl.portal.Notification"
MATCH_RULES = (
    "type='method_call',interface='%s',member='Notify'" % NOTIFY_IFACE,
    "type='method_call',interface='%s',member='AddNotification'" % PORTAL_IFACE,
    "type='method_call',interface='%s',member='AddNotification'" % IMPL_IFACE,
)
NAMES = frozenset({"discord", FLATPAK.lower(), FLATPAK.lower() + ".desktop"})
MAX_TITLE, MAX_BODY = 80, 240
DEDUPE_S = 5.0                      # the same message on two paths (portal, backend) counts once
BURST, BURST_S = 8, 60.0            # no more pop-ups per minute: the rest is only in the list

_TAG = re.compile(r"<[^>]{0,400}>")
_SPACE = re.compile(r"[ \t\r\f\v]+")


def clean(text: Any, limit: int) -> str:
    """Text of a notification without markup (b, i, u, a, img per the specification), entities resolved, shortened."""
    text = _TAG.sub("", str(text or ""))
    text = html.unescape(text)
    text = "".join(ch for ch in text if ch in "\n" or ch.isprintable())
    lines = [_SPACE.sub(" ", line).strip() for line in text.split("\n")]
    text = "\n".join(line for line in lines if line)
    return text if len(text) <= limit else text[:limit - 1].rstrip() + "…"


def is_discord(*names: Any) -> bool:
    return any(isinstance(n, str) and n.strip().lower() in NAMES for n in names)


def _note(summary: Any, body: Any, via: str) -> dict | None:
    title = clean(summary, MAX_TITLE)
    text = clean(body, MAX_BODY)
    if not title and not text:
        return None
    return {"title": title or TITLE, "body": text, "via": via}


def from_notify(args: Any, app_id: str = "") -> dict | None:
    """Notify (s app_name, u replaces_id, s app_icon, s summary, s body, as actions, a{sv} hints, i timeout);
    app_id is the Flatpak ID of the sender, if already known (otherwise only name and desktop-entry count)."""
    if not isinstance(args, (tuple, list)) or len(args) < 7:
        return None
    hints = args[6] if isinstance(args[6], dict) else {}
    if not is_discord(args[0], hints.get("desktop-entry"), app_id):
        return None
    return _note(args[3], args[4], "notify")


def _portal_text(notification: Any) -> tuple:
    n = notification if isinstance(notification, dict) else {}
    return n.get("title"), n.get("markup-body") or n.get("body")


def from_impl(args: Any) -> dict | None:
    """Backend des Portals: AddNotification (s app_id, s id, a{sv} notification)."""
    if not isinstance(args, (tuple, list)) or len(args) < 3 or not is_discord(args[0]):
        return None
    return _note(*_portal_text(args[2]), "portal")


def from_portal(args: Any, app_id: str) -> dict | None:
    """Portal: AddNotification (s id, a{sv} notification); app_id is the Flatpak ID of the sender."""
    if not isinstance(args, (tuple, list)) or len(args) < 2 or not is_discord(app_id):
        return None
    return _note(*_portal_text(args[1]), "portal")


def flatpak_app_of(pid: int, proc: str = "/proc") -> str:
    """Flatpak ID of a process from its /.flatpak-info (the D-Bus proxy of a sandbox has
    it too); "" without. Read only."""
    try:
        with open("%s/%d/root/.flatpak-info" % (proc, int(pid)), encoding="utf-8", errors="replace") as f:
            text = f.read(16384)
    except (OSError, ValueError):
        return ""
    section = ""
    for line in text.splitlines():
        line = line.strip()
        if line.startswith("["):
            section = line
        elif section == "[Application]" and line.startswith("name="):
            return line[5:].strip()
    return ""


class Dedupe:
    """What has already been shown (title and text) and how many pop-ups were just running."""

    def __init__(self, clock: Callable[[], float] = time.monotonic):
        self._clock = clock
        self._seen: dict[tuple, float] = {}
        self._shown: list[float] = []

    def take(self, note: dict) -> str | None:
        """None = already shown (discard); "toast" = pop up; "list" = only into the list (too many)."""
        now = self._clock()
        self._seen = {k: t for k, t in self._seen.items() if now - t < DEDUPE_S}
        key = (note.get("title"), note.get("body"))
        if key in self._seen:
            return None
        self._seen[key] = now
        self._shown = [t for t in self._shown if now - t < BURST_S]
        if len(self._shown) >= BURST:
            return "list"
        self._shown.append(now)
        return "toast"


class Monitor:
    """Observer on the session bus. on_note(note, how) runs in its own thread (how as in Dedupe.take).
    start() and stop() return immediately; the connection setup runs in the thread."""

    def __init__(self, on_note: Callable[[dict, str], None], *, address: str | None = None,
                 clock: Callable[[], float] = time.monotonic):
        self._on_note = on_note
        self._address = address               # None = the environment's session bus
        self._dedupe = Dedupe(clock)
        self._queue: queue.Queue = queue.Queue(maxsize=200)
        self._conn: Any = None
        self._filter_id = 0
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self.state = "off"                    # off | starting | on | failed (for the settings page)

    # ------------------------------------------------------------ outside
    def start(self) -> None:
        if self._thread is not None:
            return
        # Own queue and marker per run: an old thread that is still cleaning up after stop() does not take anything from the new one
        self._stop, self._queue = threading.Event(), queue.Queue(maxsize=200)
        self.state = "starting"
        self._thread = threading.Thread(target=self._run, args=(self._stop, self._queue), name="discord-notes",
                                        daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        try:
            self._queue.put_nowait(None)
        except queue.Full:
            pass
        conn, self._conn = self._conn, None
        if conn is not None:
            try:
                if self._filter_id:
                    conn.remove_filter(self._filter_id)
                conn.close(None, None, None)        # without waiting
            except Exception:  # noqa: BLE001
                log.exception("Discord: closing observer")
        self._filter_id = 0
        self._thread = None
        self.state = "off"

    def feed(self, interface: str, sender: str, args: Any) -> None:
        """An observed message (from the filter or from tests)."""
        try:
            self._queue.put_nowait((interface, sender, args))
        except queue.Full:
            pass                                # flood: better to lose than to stall the main loop or GDBus

    # ------------------------------------------------------------ Thread
    def _run(self, stop: threading.Event, items: queue.Queue) -> None:
        if not self._connect(stop):
            if not stop.is_set():
                self.state = "failed"
            return
        if not stop.is_set():
            self.state = "on"
        while not stop.is_set():
            item = items.get()
            if item is None or stop.is_set():
                break
            try:
                self._handle(*item)
            except Exception:  # noqa: BLE001
                log.exception("Discord: evaluate notification")

    def _handle(self, interface: str, sender: str, args: Any) -> None:
        if interface == NOTIFY_IFACE:
            # Name first, otherwise the sender (the sandbox's D-Bus proxy carries Discord's .flatpak-info)
            note = from_notify(args) or from_notify(args, self._sender_app(sender))
        elif interface == IMPL_IFACE:
            note = from_impl(args)
        elif interface == PORTAL_IFACE:
            note = from_portal(args, self._sender_app(sender))
        else:
            note = None
        if note is None:
            return
        how = self._dedupe.take(note)
        if how is not None:
            self._on_note(note, how)

    def _sender_app(self, sender: str) -> str:
        """Flatpak ID of the sender (process via org.freedesktop.DBus, then /.flatpak-info)."""
        if not sender:
            return ""
        own = None                              # own connection to the bus from address (test mode), is closed again
        try:
            from gi.repository import Gio, GLib
            if self._address is None:
                bus = Gio.bus_get_sync(Gio.BusType.SESSION, None)
            else:
                bus = own = Gio.DBusConnection.new_for_address_sync(self._address, _flags(Gio), None, None)
            reply = bus.call_sync("org.freedesktop.DBus", "/org/freedesktop/DBus", "org.freedesktop.DBus",
                                  "GetConnectionUnixProcessID", GLib.Variant("(s)", (sender,)),
                                  GLib.VariantType.new("(u)"), Gio.DBusCallFlags.NONE, 2000, None)
            return flatpak_app_of(int(reply.unpack()[0]))
        except Exception as e:  # noqa: BLE001
            log.info("Discord: sender %s unknown: %s", sender, e)
            return ""
        finally:
            if own is not None:
                try:
                    own.close_sync(None)
                except Exception:  # noqa: BLE001
                    pass

    def _connect(self, stop: threading.Event) -> bool:
        conn = None
        try:
            import gi
            gi.require_version("Gio", "2.0")
            from gi.repository import Gio, GLib
            address = self._address or Gio.dbus_address_get_for_bus_sync(Gio.BusType.SESSION, None)
            conn = Gio.DBusConnection.new_for_address_sync(address, _flags(Gio), None, None)
            # The filter first: from the reply to BecomeMonitor on the calls arrive, and GDBus must not answer any
            # of them itself
            self._filter_id = conn.add_filter(self._filter, None)
            conn.call_sync("org.freedesktop.DBus", "/org/freedesktop/DBus", "org.freedesktop.DBus.Monitoring",
                           "BecomeMonitor", GLib.Variant("(asu)", (list(MATCH_RULES), 0)), None,
                           Gio.DBusCallFlags.NONE, 5000, None)
        except Exception as e:  # noqa: BLE001
            log.warning("Discord: cannot read notifications along: %s", e)
            if conn is not None:
                # The connection already existed (including the filter), only BecomeMonitor failed: do not leave it open
                self._filter_id = 0
                try:
                    conn.close(None, None, None)
                except Exception:  # noqa: BLE001
                    log.exception("Discord: closing observer")
            return False
        if stop.is_set():
            conn.close(None, None, None)
            return False
        self._conn = conn
        log.info("Discord: reading notifications along")
        return True

    def _filter(self, _conn: Any, message: Any, incoming: bool, _data: Any = None) -> Any:
        """In GDBus's thread: only copy. Calls and signals do not pass on (otherwise GDBus would reply)."""
        try:
            from gi.repository import Gio
            if not incoming:
                return message
            kind = message.get_message_type()
            if kind not in (Gio.DBusMessageType.METHOD_CALL, Gio.DBusMessageType.SIGNAL):
                return message                  # reply to BecomeMonitor
            if kind == Gio.DBusMessageType.METHOD_CALL and not self._stop.is_set():
                body = message.get_body()
                self.feed(message.get_interface() or "", message.get_sender() or "",
                          body.unpack() if body is not None else ())
        except Exception:  # noqa: BLE001
            log.exception("Discord: Filter")
        return None


def _flags(Gio: Any) -> Any:
    return Gio.DBusConnectionFlags.AUTHENTICATION_CLIENT | Gio.DBusConnectionFlags.MESSAGE_BUS_CONNECTION
