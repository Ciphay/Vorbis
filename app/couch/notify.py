"""Notifications: a short in-memory list and the "toast" event for the pop-up.
For this the shell shows the overlay passively (without input focus).

Settings (section “Notifications”, blueprint E22):
    notify.popups    off: nothing is popped up, everything only lands in the list
    notify.in_game   off: while a game or app is in front, nothing is popped up
                     (the notification is in the list and counts as unread). The battery warning
                     and everything with important=True still come through: an empty pad in the
                     middle of a game is exactly the case the warning is for.
    notify.battery   off: the controller battery warning is dropped entirely (also from the list)
    notify.seconds   how long a pop-up stays; sent along as "seconds" with the event

The list survives a restart of the Home (E99: crash, new version, “Restart”; otherwise what
came just before, e.g. a failed download, was gone). With store set it lives in
<state>/notifications.json: at most MAX_ITEMS entries, none older than MAX_AGE_S, texts
truncated, without sound and without whatever can be a secret in URLs (credentials,
query part with keys). It is written through the Home's WriteBehind (no fsync in the
main loop).
"""
from __future__ import annotations

import itertools
import json
import os
import re
import threading
import time
from typing import Any, Callable

from . import jsontext, log, paths

_log = log.get("notify")
MAX_ITEMS = 50
MAX_AGE_S = 7 * 86400.0             # anything older is dropped on load
MAX_TITLE, MAX_BODY = 160, 400      # this much text is stored per entry
BATTERY_ICON = "battery"            # how the shell marks the battery warning (shell._pad_toasts)
DEFAULT_SECONDS = 5.0
_ICON = re.compile(r"^[a-z][a-z0-9-]{0,23}$")
# In URLs, secrets sit in the credentials (user:pass@) and in the query part (?token=…)
_URL = re.compile(r"\b([a-zA-Z][a-zA-Z0-9+.-]*://)(?:[^\s/@]*@)?([^\s?#]*)(?:[?#]\S*)?")


def store_file() -> str:
    return os.path.join(paths.state_dir(), "notifications.json")


def scrub(text: Any, limit: int) -> str:
    """Text for the file: without credentials and query part in URLs, truncated."""
    text = _URL.sub(lambda m: m.group(1) + m.group(2), str(text or ""))
    return text if len(text) <= limit else text[:limit - 1] + "…"


def _stored(item: Any) -> dict | None:
    """A stored (or to-be-stored) entry in safe form; None if unusable."""
    if not isinstance(item, dict):
        return None
    ident, stamp = item.get("id"), item.get("time")
    if isinstance(ident, bool) or not isinstance(ident, int) or ident <= 0:
        return None
    if isinstance(stamp, bool) or not isinstance(stamp, (int, float)):
        return None
    icon = item.get("icon")
    return {"id": ident, "title": scrub(item.get("title"), MAX_TITLE), "body": scrub(item.get("body"), MAX_BODY),
            "icon": icon if isinstance(icon, str) and _ICON.match(icon) else "info", "time": float(stamp)}


class Notifications:
    def __init__(self, rpc: Any, state: Any = None, config: Any = None,
                 defer: Callable[[Callable[[], None]], None] | None = None,
                 store: str | None = None, writer: Any = None, clock: Callable[[], float] = time.time):
        self._rpc = rpc
        self._state = state
        self._config = config
        self._defer = defer                     # brings calls from threads into the main loop
        self._main = threading.get_ident()
        self._items: list[dict] = []
        self._ids = itertools.count(1)
        self._unread = 0
        self._store = store                     # file of the list (None: memory only)
        self._writer = writer                   # system.WriteBehind; without it, written directly
        self._clock = clock
        self.on_toast: Callable[[dict], None] | None = None     # set by the shell
        if store:
            self._load()

    # ------------------------------------------------------------ file
    def _load(self) -> None:
        try:
            with open(self._store, encoding="utf-8") as f:
                data = json.load(f)
        except FileNotFoundError:
            return
        except (OSError, ValueError) as e:
            _log.warning("previous notifications not readable: %s", e)
            return
        if not isinstance(data, dict) or not isinstance(data.get("items"), list):
            return
        now = self._clock()
        items = [i for i in (_stored(raw) for raw in data["items"][-MAX_ITEMS:])
                 if i is not None and now - i["time"] < MAX_AGE_S]
        unread = data.get("unread")
        self._items = items
        self._unread = unread if isinstance(unread, int) and not isinstance(unread, bool) and unread >= 0 else 0
        self._unread = min(self._unread, len(items))
        self._ids = itertools.count(max((i["id"] for i in items), default=0) + 1)
        if items:
            _log.info("%d previous notifications restored (%d unread)", len(items), self._unread)
        self._sync(save=False)

    def _save(self) -> None:
        if not self._store:
            return
        text = jsontext.dumps({"items": [_stored(i) for i in self._items], "unread": self._unread})
        try:
            if self._writer is not None:
                self._writer.write(self._store, text)
            else:
                from . import system
                system.write_atomic(self._store, text)
        except Exception as e:  # noqa: BLE001 - the list stays valid in memory
            _log.warning("notifications not saveable: %s", e)

    # ------------------------------------------------------------ settings
    def _cfg(self, key: str, default: Any) -> Any:
        if self._config is None:
            return default
        try:
            value = self._config.get(key, default)
        except Exception:
            _log.exception("setting %s", key)
            return default
        return default if value is None else value

    def seconds(self) -> float:
        """Duration of a pop-up; nonsense in the settings falls back to the default."""
        raw = self._cfg("notify.seconds", DEFAULT_SECONDS)
        if isinstance(raw, bool) or not isinstance(raw, (int, float)):
            return DEFAULT_SECONDS
        return float(min(30.0, max(2.0, raw)))

    def _app_in_front(self) -> bool:
        if self._state is None:
            return False
        try:
            return self._state.value("foreground") is not None
        except Exception:
            return False

    def _shows(self, icon: str, important: bool) -> bool:
        """Is this notification popped up (otherwise it is only in the list)?"""
        if not self._cfg("notify.popups", True):
            return False
        if important or icon == BATTERY_ICON:
            return True
        return bool(self._cfg("notify.in_game", True)) or not self._app_in_front()

    # ------------------------------------------------------------ interface
    def push(self, title: str, body: str = "", icon: str = "info", sound: str | None = None,
             silent: bool = False, important: bool = False) -> int:
        """New notification. silent: only into the list, no pop-up. important: also pop up
        over a game when notify.in_game is off. Called from a worker thread, it is
        re-run in the main loop (return value is then 0)."""
        if self._defer is not None and threading.get_ident() != self._main:
            self._defer(lambda: self.push(title, body, icon, sound, silent, important))
            return 0
        if icon == BATTERY_ICON and not self._cfg("notify.battery", True):
            return 0                            # unsubscribed: neither pop-up nor list entry
        item = {"id": next(self._ids), "title": title, "body": body, "icon": icon,
                "time": self._clock()}
        if sound:
            item["sound"] = sound
        self._items.append(item)
        del self._items[:-MAX_ITEMS]
        # Unread at most as many as are in the list (like _load and remove): otherwise the badge would show
        # more than MAX_ITEMS notifications, more than can be opened, and fewer after a restart
        self._unread = min(self._unread + 1, len(self._items))
        self._sync()
        if not silent and self._shows(icon, important):
            self._rpc.emit("toast", {**item, "seconds": self.seconds()})
            if self.on_toast:
                try:
                    self.on_toast(item)
                except Exception:
                    _log.exception("on_toast")
        return item["id"]

    def list(self) -> list[dict]:
        return [dict(i) for i in reversed(self._items)]      # newest first

    def mark_read(self) -> None:
        changed = self._unread != 0
        self._unread = 0
        self._sync(save=changed)                # every opening of the list calls this: only write what is new

    def clear(self) -> None:
        self._items.clear()
        self._unread = 0
        self._sync()

    def remove(self, item_id: int) -> bool:
        """Delete a single notification (07 6.4, square). Unknown: nothing happens."""
        before = len(self._items)
        self._items = [i for i in self._items if i["id"] != item_id]
        if len(self._items) == before:
            return False
        # Unread can be at most as many as are still in the list
        self._unread = min(self._unread, len(self._items))
        self._sync()
        return True

    def _sync(self, save: bool = True) -> None:
        if self._state:
            self._state.update(notifications=self._unread)
        if save:
            self._save()

    def register_rpc(self, rpc: Any) -> None:
        def notify_list(params: dict) -> dict:
            items = self.list()
            self.mark_read()                    # whoever opens the list has seen it
            return {"items": items}

        def notify_clear(params: dict) -> dict:
            self.clear()
            return {}

        def notify_remove(params: dict) -> dict:
            from .rpc import RpcError
            item_id = params.get("id")
            if isinstance(item_id, bool) or not isinstance(item_id, int):
                raise RpcError("Invalid call.", "BadRequest")
            self.remove(item_id)
            return {}

        rpc.register("notify.list", notify_list)
        rpc.register("notify.clear", notify_clear)
        rpc.register("notify.remove", notify_remove)
