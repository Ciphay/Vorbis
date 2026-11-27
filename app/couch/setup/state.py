"""First start and state of the setup wizard (E105, blueprint 8.2).

Marker <config>/setup.json (atomic, 0600): {state, at, items: [{id, flatpak, installation, at}],
folders: [<created>], gamesDisk, emuRoot}. state ∈ new shown later done existing running interrupted.
The marker is not a setting: “Reset settings” empties settings.json (config.reset_all),
setup.json stays, and the wizard does not come back afterwards.

due() decides once on wiring (wiring_setup):
  - test mode: only with COUCH_TEST_SETUP=1 (like COUCH_TEST_INTRO)
  - marker present: done, later, existing, shown → never on its own (shown: a crash during the
    wizard must not create a loop); running/interrupted → not on its own, but a notification (D4)
  - no marker, but existing data (settings.json, library.json, home-order.json or library-cache.json
    were already there; older installation) → silently write {"state": "existing"}, never show
  - otherwise show and immediately write {"state": "shown"}
"""
from __future__ import annotations

import json
import os
import time
from typing import Any

from .. import jsontext, log, paths, system

_log = log.get("setup.state")

STATES = ("new", "shown", "later", "done", "existing", "running", "interrupted")
NEVER = ("done", "later", "existing", "shown")
RESUME = ("running", "interrupted")
FILE = "setup.json"


def setup_file() -> str:
    return os.path.join(paths.config_dir(), FILE)


def existing_files() -> list:
    """Files of an existing installation (same detection as portable.migrate, blueprint 4.6)."""
    return [paths.settings_file(), paths.library_file(), os.path.join(paths.config_dir(), "home-order.json"),
            paths.library_cache_file()]


def is_existing() -> bool:
    """Existing installation? portable.existing() (part P3) knows the state from before this start (snapshot
    early in main, marker portable.json); without the module, the files as they are now decide."""
    try:
        from .. import portable
        return bool(portable.existing())
    except Exception:  # noqa: BLE001  (missing or failing: the files decide)
        return any(os.path.lexists(p) for p in existing_files())


def read() -> dict:
    """Contents of setup.json; {} if it does not exist or is broken."""
    try:
        with open(setup_file(), encoding="utf-8") as fh:
            data = json.load(fh)
    except FileNotFoundError:
        return {}
    except (OSError, ValueError) as e:
        _log.warning("setup.json not readable (%s)", type(e).__name__)
        return {"state": "broken"}
    return data if isinstance(data, dict) else {"state": "broken"}


def write(data: dict) -> dict:
    data = {k: v for k, v in data.items() if v is not None}
    try:
        system.write_atomic(setup_file(), jsontext.dumps(data, indent=1, sort_keys=True) + "\n", mode=0o600)
    except OSError as e:
        _log.error("setup.json not writable: %s", e)
    return data


def _writable() -> dict:
    """Contents of the marker as a basis for writing: a broken one counts as empty."""
    data = read()
    return {} if data.get("state") == "broken" else data


def update(clock=time.time, **fields: Any) -> dict:
    """Set fields (state, items, folders, gamesDisk, emuRoot …) and save."""
    data = _writable()
    data.update(fields)
    if "state" in fields:
        data["at"] = int(clock())
    return write(data)


def state_of(data: dict | None = None) -> str:
    """State from the marker. Without a marker (before wiring, test mode without COUCH_TEST_SETUP) as due()
    would decide: existing data → "existing" (older installation, also in a replayed run), else "new"."""
    data = read() if data is None else data
    value = data.get("state") if isinstance(data, dict) else None
    if value in STATES:
        return value
    if not data:
        return "existing" if is_existing() else "new"
    return "existing"


def due(config: Any = None, clock=time.time) -> dict:
    """{"due": bool, "state": str, "resume": bool}; writes the marker as described above.
    resume: an installation was still running when the Home last ended (notification D4)."""
    if paths.test_mode() and os.environ.get("COUCH_TEST_SETUP") != "1":
        data = read()                           # test runs without the switch: write nothing, never show
        return {"due": False, "state": state_of(data), "resume": data.get("state") in RESUME}
    data = read()
    if data:
        current = state_of(data)
        if data.get("state") == "broken":
            # a broken marker is not a new machine: never show on its own
            update(clock, state="existing")
            return {"due": False, "state": "existing", "resume": False}
        return {"due": False, "state": current, "resume": current in RESUME}
    if is_existing():
        update(clock, state="existing")
        _log.info("setup: existing installation detected, the wizard does not appear on its own")
        return {"due": False, "state": "existing", "resume": False}
    update(clock, state="shown")
    return {"due": True, "state": "shown", "resume": False}


def record_items(items: list, clock=time.time) -> None:
    """Remember installed Flatpaks ({id, flatpak, installation, at}); a new entry replaces a duplicate."""
    data = _writable()
    known = {str(i.get("flatpak") or i.get("id")): i for i in data.get("items") or [] if isinstance(i, dict)}
    for item in items:
        known[str(item.get("flatpak") or item.get("id"))] = {**item, "at": int(item.get("at") or clock())}
    data["items"] = list(known.values())
    write(data)


def record_folders(created: list) -> None:
    data = _writable()
    folders = [f for f in data.get("folders") or [] if isinstance(f, str)]
    for f in created:
        if f not in folders:
            folders.append(f)
    data["folders"] = folders
    write(data)
