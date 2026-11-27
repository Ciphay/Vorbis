"""Setup assistant (E105, request 2026-10-24: "An install wizard that asks the user what they
want to use and then installs it for them, like the emulators etc.").

Building blocks (blueprint docs/research/e103/SPEC.md section 8):
  catalog.py   what is offered (emulators, apps, tools, runtimes, ROM systems)
  state.py     first-start marker <config>/setup.json, due()
  detect.py    what is already present on the machine (read-only)
  plan.py      resolve the selection, calculate space
  folders.py   determine emulator folders, create roms/<system> and bios only via mkdir
  umu.py       umu-launcher as a ZIP app with a fixed checksum to <data>/tools/umu
  jobs.py      one job at a time: folders → tools → Flatpaks → Proton
Installation happens only via app/bin/couch-setup-flatpak (always the user installation of Flatpak),
in test mode only via tools/fake-flatpak (COUCH_SETUP_FLATPAK).

Settings for parts without their own access to the config (library sources, archive installer):
wiring_setup binds the running config via bind_config(); without a binding (standalone runs)
settings.json is only read.
"""
from __future__ import annotations

import json
import os
from typing import Any, Callable

_config_getter: Callable[[], Any] | None = None


def bind_config(getter: Callable[[], Any] | None) -> None:
    """getter() returns an object with get(key, default). None releases the binding (tests)."""
    global _config_getter
    _config_getter = getter


def setting(key: str, default: Any = None) -> Any:
    """Value of a setting: from the bound config, otherwise from settings.json (read-only; a
    broken file counts as empty), otherwise the default from config.DEFAULTS or default."""
    getter = _config_getter
    if getter is not None:
        try:
            cfg = getter()
            if cfg is not None:
                return cfg.get(key, default)
        except Exception:  # noqa: BLE001  (a dead binding must not cost us a source)
            pass
    from .. import config as config_mod, paths
    value = config_mod.DEFAULTS.get(key, default)
    try:
        with open(paths.settings_file(), encoding="utf-8", errors="replace") as fh:
            data = json.load(fh)
        if isinstance(data, dict) and key in data:
            value = data[key]
    except (OSError, ValueError):
        pass
    return value


def flag(key: str, default: bool) -> bool:
    value = setting(key, default)
    return value if isinstance(value, bool) else default


def text(key: str) -> str:
    value = setting(key, "")
    return value.strip() if isinstance(value, str) else ""


def abspath_setting(key: str) -> str:
    """Path from a setting, only if absolute (otherwise "" = automatic)."""
    value = text(key)
    return os.path.normpath(value) if value and os.path.isabs(value) else ""
