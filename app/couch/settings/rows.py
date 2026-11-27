"""Contract of the settings: rows, pages, areas.

The UI does not know any single setting. An area (module couch.settings.<name>) delivers
pages made of rows; the page draws them generically by their type. This file is the common
contract of all area modules: extend only compatibly (new fields with a default), never rework.

Rules for areas:
- Page and row IDs always begin with "<area>." or are equal to the area ID
  ("audio", "audio.output", "audio.devices", "network.wifi.connect:<ssid>"). The tree routes
  page/set/action to the area solely via this prefix.
- page() may block (the wiring code calls it in a thread), main pages should stay under 100 ms
  with a warm cache.
- Every row has a backend or is dropped; whatever has no effect here is locked
  (enabled=False) with a note, e.g. "Not supported".
- Everything that changes the system goes through deps.run_write, never directly through subprocess. What does not
  work that way (password via D-Bus, own BlueZ agent, update with running output) is
  encapsulated in backends/ (nm.wifi_connect, bluez.GioBluez, osupdate.OsUpdater) and switched
  off in test mode.
- Errors with text for the UI: raise SettingsError("German sentence").
"""
from __future__ import annotations

import logging
from dataclasses import dataclass, field
from typing import Any, Callable, Protocol

ROW_TYPES = ("toggle", "select", "slider", "action", "info", "page", "text", "confirm-action")

# Who calls what: toggle/select/slider/text -> set(row_id, value) (text: input from the
# on-screen keyboard); action -> action(row_id); confirm-action -> action(row_id) after a confirmed
# prompt; page -> the UI opens Row.page itself. settings.reset -> set(row_id,
# Row.default) for rows with a default (the tree looks them up on the page drawn last).

# Recommended values for Area.order (order of the categories as in tree.AREA_MODULES). E133: "Updates" under "Games"
# (request 2026-10-27), so that the area with its dot is visible without scrolling (the root shows eight areas, System
# was in eleventh place)
AREA_ORDER = {"audio": 10, "display": 20, "network": 30, "accessories": 40, "accounts": 45, "games": 50, "updates": 55,
              "apps": 57,               # E141: under "Updates", which stays directly under "Games" as in E133
              "modules": 58,            # parts that come from outside (Aurelia), under "Apps"
              "performance": 60, "storage": 70, "home": 80, "notifications": 90,
              "accessibility": 100, "system": 110, "session": 120}

# Trial period (Row.trial): set() applies and returns {"trial": {"row", "seconds", "text"}}. The
# UI asks and reports the answer via action(row_id, TRIAL_KEEP | TRIAL_REVERT).
# If nothing arrives within "seconds", the area reverts the change itself (deps.scheduler).
TRIAL_KEEP = "trial-keep"
TRIAL_REVERT = "trial-revert"


class SettingsError(Exception):
    """Error with a German sentence for the UI. The tree turns it into {"error", "message"}."""

    def __init__(self, message: str):
        super().__init__(message)
        self.message = message


@dataclass
class Row:
    id: str                         # "area.name", e.g. "audio.output"
    type: str                       # one of ROW_TYPES
    label: str
    value: Any = None               # toggle: bool; select: value; slider: number; info: text; text: text
    options: list | None = None     # select: [{"value", "label", "note"?}]
    min: float | None = None
    max: float | None = None
    step: float | None = None
    unit: str = ""
    enabled: bool = True
    hint: str = ""                  # explanatory line below the row
    note: str = ""                  # short state on the right, e.g. "Not supported"
    page: str | None = None         # type "page": target page
    confirm: dict | None = None     # confirm-action: {"title", "text", "ok", "cancel"}
    trial: dict | None = None       # trial period: {"seconds": 15, "text": "Keep picture?"}
    secret: bool = False            # text: hide input (Wi-Fi password)
    learn: bool = True              # text: False = the on-screen keyboard remembers no words (IDs, E100)
    # Default in the form of the row (percent for the slider, value of the selection …) for "Reset to
    # default" (settings.reset, 07 §8). None = cannot be reset individually.
    default: Any = None

    def to_dict(self) -> dict:
        """Version for the page: always the same keys, JSON values only."""
        return {
            "id": self.id,
            "type": self.type,
            "label": self.label,
            "value": self.value,
            "options": [dict(o) for o in self.options] if self.options is not None else None,
            "min": self.min,
            "max": self.max,
            "step": self.step,
            "unit": self.unit,
            "enabled": bool(self.enabled),
            "hint": self.hint,
            "note": self.note,
            "page": self.page,
            "confirm": dict(self.confirm) if self.confirm is not None else None,
            "trial": dict(self.trial) if self.trial is not None else None,
            "secret": bool(self.secret),
            "learn": bool(self.learn),
            "default": self.default,
        }


@dataclass
class Page:
    id: str
    title: str
    rows: list[Row] = field(default_factory=list)

    def to_dict(self) -> dict:
        return {"id": self.id, "title": self.title, "rows": [r.to_dict() for r in self.rows]}


class Area(Protocol):
    """An area = one module couch.settings.<name> with make_area(deps) -> Area."""
    id: str        # also the ID of the main page and the prefix of all row IDs
    label: str     # name of the category in the left column
    icon: str      # name of the symbol in icons.svg
    order: int     # order of the categories (ascending)

    def pages(self) -> list[str]: ...
    # Page IDs of this area; the first is the main page. Subpages with a variable
    # name ("network.wifi:<ssid>") need not be listed here, the prefix suffices.

    def page(self, page_id: str) -> Page: ...
    # Blocking allowed. Unknown page: KeyError.

    def set(self, row_id: str, value: Any) -> dict | None: ...
    # toggle/select/slider/text. Returns {"message"?: str, "refresh"?: bool, "trial"?: {...}};
    # refresh=True means: other rows of the page changed, fetch the page again.

    def action(self, row_id: str, value: Any = None) -> dict | None: ...
    # action/confirm-action (after a confirmed prompt) and the answer to a trial period.
    # Returns like set(); additionally "page"?: page ID that the UI should open.


class Scheduler(Protocol):
    """Timer and background work, pluggable (GLib in the Home, dummy in tests)."""

    def later(self, seconds: float, fn: Callable[[], None]) -> Any: ...   # once; returns a handle
    def cancel(self, handle: Any) -> None: ...                           # unknown handle: do nothing
    def background(self, fn: Callable[[], None]) -> None: ...            # run fn in a thread


# --- Shorthands so that areas stay readable ---------------------------------------------

def toggle(id: str, label: str, value: bool, **kw) -> Row:
    return Row(id=id, type="toggle", label=label, value=bool(value), **kw)


def select(id: str, label: str, value: Any, options: list, **kw) -> Row:
    return Row(id=id, type="select", label=label, value=value, options=list(options), **kw)


def slider(id: str, label: str, value: float, min: float = 0, max: float = 100, step: float = 1,
           unit: str = "", **kw) -> Row:
    return Row(id=id, type="slider", label=label, value=value, min=min, max=max, step=step,
               unit=unit, **kw)


def action(id: str, label: str, **kw) -> Row:
    return Row(id=id, type="action", label=label, **kw)


def info(id: str, label: str, value: Any = "", **kw) -> Row:
    return Row(id=id, type="info", label=label, value=value, **kw)


def link(id: str, label: str, page: str, **kw) -> Row:
    """Row that opens a subpage."""
    return Row(id=id, type="page", label=label, page=page, **kw)


def text(id: str, label: str, value: str = "", secret: bool = False, **kw) -> Row:
    return Row(id=id, type="text", label=label, value=value, secret=secret, **kw)


def confirm_action(id: str, label: str, title: str, text: str, ok: str = "OK",
                   cancel: str = "Cancel", **kw) -> Row:
    return Row(id=id, type="confirm-action", label=label,
               confirm={"title": title, "text": text, "ok": ok, "cancel": cancel}, **kw)


def option(value: Any, label: str, note: str = "") -> dict:
    o = {"value": value, "label": label}
    if note:
        o["note"] = note
    return o


# --- Helpers for all areas ---------------------------------------------------------------

def late_part(extra: dict | None, name: str, log: logging.Logger | None = None) -> Any:
    """A late-bound part of the wiring (deps.extra["late"](name), e.g. "tv_part"), None without it. Never
    raises: a failure while fetching costs only the rows of this part and is in the log."""
    late = (extra or {}).get("late")
    if not callable(late):
        return None
    try:
        return late(name)
    except Exception:  # noqa: BLE001
        (log or logging.getLogger("couch.settings")).exception("late(%s)", name)
        return None


def message_of(e: BaseException) -> str:
    """The German sentence of a foreign exception (field message as in SettingsError, TvError, UpdateError), otherwise ""."""
    message = getattr(e, "message", None)
    return message if isinstance(message, str) and message else ""


def call_or_raise(fn: Callable[..., Any], *args: Any) -> Any:
    """fn(*args) for callbacks of the core: a foreign exception with a German sentence (LaunchError, "A
    process is already running." and the like) becomes a SettingsError with that sentence; anything else stays as it is (the tree reports it)."""
    try:
        return fn(*args)
    except SettingsError:
        raise
    except Exception as e:  # noqa: BLE001
        message = message_of(e)
        if message:
            raise SettingsError(message) from e
        raise
