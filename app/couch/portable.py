"""Detect an existing install and lift it once onto the keys of E104/E105 (blueprint E103, section 4.6).

"Existing install" means: this installation already had settings or a library before the first
version with E104 started (e.g. the development machine). There everything stays as before:

    library.games_disk = /run/media/<user>/Spiele    (regardless of whether the disk is currently mounted)
    library.roms       = False                       (ROM folder without SRM only on request, E105)

The check uses the four files from EXISTING_FILES, as they were before this start
(snapshot(), early in main.main). The result is then stored forever in <config>/portable.json:
"Reset settings" only empties settings.json and does not turn an existing install into a fresh install
(paths.games_disk asks existing()). settings.json is written only via config.set.

    from couch import portable
    portable.snapshot()             # before anything else, read-only
    portable.migrate(config)        # once at the start of Home, before the wiring; never raises
    portable.existing()             # existing install? (also for the setup wizard, E105)
"""
from __future__ import annotations

import json
import os
import time

from . import jsontext, log, paths, system

_log = log.get("portable")

FORMAT = 1
MARKER_NAME = "portable.json"
# Location (paths function) and name of the files by which an existing install is recognised
EXISTING_FILES = (("config", "settings.json"), ("data", "library.json"), ("config", "home-order.json"),
                  ("data", "library-cache.json"))
# States in <config>/setup.json (setup wizard, E105) that prove a new installation
_SETUP_NEW = ("new", "shown", "later", "done", "running", "interrupted")

# Per location (config and data folder; tests switch the cage in the same process):
_snapshot: dict = {}                    # files that already existed at this process's first look
_existing: dict = {}                    # decided (marker, migrate or files)


def _where() -> tuple:
    return (paths.config_dir(), paths.data_dir())


def _dir(kind: str) -> str:
    return paths.config_dir() if kind == "config" else paths.data_dir()


def found_files() -> list[str]:
    """The files from EXISTING_FILES that are currently there (names). Only reads."""
    return [name for kind, name in EXISTING_FILES if os.path.lexists(os.path.join(_dir(kind), name))]


def snapshot() -> list[str]:
    """Records once per process which of the files already existed before the start (read-only)."""
    where = _where()
    if where not in _snapshot:
        try:
            _snapshot[where] = found_files()
        except Exception:                   # noqa: BLE001 - nie am Start scheitern
            _log.exception("Existing install: files cannot be checked")
            _snapshot[where] = []
    return list(_snapshot[where])


def marker_file() -> str:
    return os.path.join(paths.config_dir(), MARKER_NAME)


def read_marker() -> dict | None:
    try:
        with open(marker_file(), encoding="utf-8") as f:
            data = json.loads(f.read(64 * 1024))
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) and isinstance(data.get("existing"), bool) else None


def _setup_state() -> str:
    """State from the wizard's <config>/setup.json (read only; the file belongs to setup/state.py)."""
    try:
        with open(os.path.join(paths.config_dir(), "setup.json"), encoding="utf-8") as f:
            data = json.loads(f.read(256 * 1024))
    except (OSError, ValueError):
        return ""
    state = data.get("state") if isinstance(data, dict) else ""
    return state if isinstance(state, str) else ""


def _decide() -> bool:
    """Without marker: if the wizard has already run here as a new installation, it is not an existing install
    (otherwise a lost marker would turn a new machine into an existing install); otherwise the files from
    before the start."""
    if _setup_state() in _SETUP_NEW:
        return False
    return bool(snapshot())


def existing() -> bool:
    """Is this an existing install (E104/E105)? On the development machine: yes. Only reads; the result holds for the process."""
    where = _where()
    if where not in _existing:
        marker = read_marker()
        _existing[where] = bool(marker["existing"]) if marker is not None else _decide()
    return _existing[where]


def migrate(config, writer=None) -> dict:
    """Once at the start of Home, before the wiring (E104). Existing install with empty library.games_disk:
    games location /run/media/<user>/Spiele and library.roms = False, both via config.set. After that never
    again (marker <config>/portable.json, 0600). writer (system.WriteBehind): the marker is then written by
    its thread, no fsync in the main loop. Returns {existing, first, changed}; never raises."""
    out = {"existing": False, "first": False, "changed": []}
    try:
        paths.use_config(config)            # paths.games_disk now reads the running settings
        marker = read_marker()
        if marker is not None:
            out["existing"] = _existing[_where()] = bool(marker["existing"])
            return out
        existing_now = _decide()
        out.update(existing=existing_now, first=True)
        if existing_now and not str(config.get("library.games_disk", "") or "").strip():
            config.set("library.games_disk", paths.legacy_games_disk())
            config.set("library.roms", False)
            out["changed"] = ["library.games_disk", "library.roms"]
        _existing[_where()] = existing_now
        if getattr(config, "read_failed", False):
            # settings.json was not readable: nothing is saved, so once more at the next start
            _log.warning("Existing install: settings not readable, takeover again at the next start")
            return out
        data = {"format": FORMAT, "existing": existing_now, "at": round(time.time(), 3),
                "files": snapshot(), "changed": out["changed"]}
        text = jsontext.dumps(data, indent=1, sort_keys=True) + "\n"
        if writer is not None:
            writer.write(marker_file(), text, 0o600)
        else:
            system.write_atomic(marker_file(), text, 0o600)
        if existing_now:
            _log.info("Existing install detected (%s): games location %s%s", ", ".join(data["files"]) or "-",
                      paths.games_disk(), ", ROM folder without SRM off" if out["changed"] else "")
        else:
            _log.info("New installation: games location %s", paths.games_disk())
    except Exception:                       # noqa: BLE001 - Home starts anyway
        _log.exception("Existing install takeover")
    return out


def _reset_for_tests() -> None:
    """Tests only: forget what this process has already decided."""
    _snapshot.clear()
    _existing.clear()
    paths.use_config(None)
