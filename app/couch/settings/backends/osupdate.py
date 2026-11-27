"""Operating system update via Bazzite's helper (05 section 6).

    /usr/bin/steamos-polkit-helpers/steamos-update check    0 = update available, 7 = none
    /usr/bin/steamos-polkit-helpers/steamos-update          downloads and sets up, prints "NN%"

The helper calls itself via `pkexec --disable-internal-agent` (polkit: yes for the
session), so it never asks for a password. Pitfalls handled here:
- Return code 7 means "nothing available" OR "no network" OR "already set up": check the network and the marker
  /tmp/upgrade-installed beforehand ourselves.
- The return value of the installation is 0 even on failure: success is the marker alone.
- If /etc/bazzite/fixups/first_steam_gamemode_boostrap is missing, the script restarts graphical.target
  (the whole session): the helper is then not called at all. E104: This only applies on
  Bazzite (sysdetect, part P2; if the module is missing, it is checked always as before). On SteamOS the
  file does not exist, the helper's protocol is Steam's own (unconfirmed there).

The installation needs running output (progress) and therefore cannot go through run_write.
It is encapsulated here; the system area switches it off in test mode (enabled=False),
unless a dummy script is explicitly plugged in.
"""
from __future__ import annotations

import json
import logging
import os
import re
import subprocess
import threading
import time

from . import silent_helper

log = logging.getLogger("couch.settings.osupdate")

HELPER = ["/usr/bin/steamos-polkit-helpers/steamos-update"]
MARKER = "/tmp/upgrade-installed"
BOOT_ID = "/proc/sys/kernel/random/boot_id"
FIXUP = "/etc/bazzite/fixups/first_steam_gamemode_boostrap"
_PERCENT = re.compile(r"^\s*(\d{1,3})\s*%")
_ON_BAZZITE: list = []                # remembered per process (sysdetect reads a few files)


def on_bazzite() -> bool:
    """Is Bazzite running? (E104) From couch.sysdetect (part P2). If the module is missing or fails, the
    earlier check applies: yes (when in doubt rather require the fixup file)."""
    if not _ON_BAZZITE:
        try:
            from ... import sysdetect
            value = sysdetect.detect()["os"]["id"] == "bazzite"
        except Exception:  # noqa: BLE001 - ImportError (not there yet) and any error while reading
            value = True
        _ON_BAZZITE.append(bool(value))
    return _ON_BAZZITE[0]

# States: unknown | checking | current | available | offline | installing | installed | failed | blocked
TEXT = {
    "unknown": "Not checked yet",
    "checking": "Searching…",
    "current": "Up to date",
    "available": "Update available",
    "offline": "No internet connection",
    "installed": "Restart required",
    "failed": "Failed",
    "blocked": "Not possible",
    "disabled": "Disabled in test mode",
}


def _read_boot_id() -> str:
    """Identifier of this boot; "" if unreadable (then every saved state counts as old)."""
    try:
        with open(BOOT_ID, encoding="ascii", errors="replace") as f:
            return f.read().strip()
    except OSError:
        return ""


class OsUpdater:
    def __init__(self, helper: list[str] | None = None, marker: str = MARKER, fixup: str | None = FIXUP,
                 online=None, game_running=None, on_change=None, state_file: str | None = None,
                 enabled: bool = True, popen=subprocess.Popen, clock=time.time,
                 check_timeout: float = 120.0, boot_id=None, bazzite=None):
        self.helper = list(helper or HELPER)
        self.marker = marker
        self.fixup = fixup                    # None: no check (dummy scripts)
        self._bazzite = bazzite or on_bazzite  # E104: the fixup check only applies on Bazzite
        self.online = online or (lambda: True)
        self.game_running = game_running or (lambda: False)
        self.on_change = on_change
        self.state_file = state_file
        self.enabled = enabled
        self._popen = popen
        self._clock = clock
        self._check_timeout = check_timeout
        self._boot_id = boot_id or _read_boot_id
        self._lock = threading.Lock()
        self.phase = "unknown"
        self.progress: int | None = None
        self.message = ""
        self.checked_at: float | None = None
        self._load()

    # --- State ---------------------------------------------------------------------------

    def _load(self) -> None:
        if not self.state_file:
            return
        try:
            with open(self.state_file, encoding="utf-8") as f:
                data = json.load(f)
            if isinstance(data, dict) and isinstance(data.get("checked_at"), (int, float)):
                phase = data.get("phase")
                boot = self._boot_id()        # unreadable (""): nobody knows whether it has been restarted since
                if phase in ("available", "installed") and (not boot or data.get("boot") != boot):
                    # The machine was restarted since the check, maybe already into the new system (update
                    # via Steam or the desktop): "Update available" is then no longer true. The
                    # check is due again right away (E99).
                    log.info("Update state is from before the restart: checking again")
                    return
                self.checked_at = float(data["checked_at"])
                if phase in ("current", "available"):
                    self.phase = phase
        except (OSError, ValueError):
            pass

    def _save(self) -> None:
        if not self.state_file:
            return
        try:
            os.makedirs(os.path.dirname(self.state_file), exist_ok=True)
            tmp = self.state_file + ".tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump({"checked_at": self.checked_at, "phase": self.phase, "boot": self._boot_id()}, f)
            os.replace(tmp, self.state_file)
        except OSError as e:
            log.warning("Update state cannot be saved: %s", e)

    def _set(self, phase: str, message: str = "", progress: int | None = None) -> None:
        with self._lock:
            self.phase, self.message, self.progress = phase, message, progress
        if self.on_change:
            try:
                self.on_change()
            except Exception:  # noqa: BLE001
                log.exception("on_change")

    def status(self) -> dict:
        """{"phase", "text", "progress", "message", "checked_at", "busy"}; the marker always wins."""
        with self._lock:
            phase, progress, message = self.phase, self.progress, self.message
        if phase != "installing" and os.path.exists(self.marker):
            phase = "installed"
        if phase == "installing":
            text = f"Installing … {progress} %" if progress is not None else "Installing …"
        else:
            text = TEXT.get(phase, phase)
        return {"phase": phase, "text": text, "progress": progress, "message": message,
                "checked_at": self.checked_at, "busy": phase in ("checking", "installing")}

    def supported(self) -> bool:
        """Does the helper exist on this system at all? Otherwise the rows are locked."""
        return os.path.isfile(self.helper[0]) and os.access(self.helper[0], os.X_OK) \
            and silent_helper(self.helper[0])

    def _blocked(self) -> str:
        if not self.enabled:
            return "The system isn't updated in test mode."
        if not self.supported():
            return "Updates through this interface aren't supported on this system."
        if self.fixup and self._bazzite() and not os.path.exists(self.fixup):
            # Otherwise os-update restarts the graphical session (see the head of the file).
            return "Start Steam Big Picture once, then you can check for updates here."
        return ""

    # --- Checking ------------------------------------------------------------------------

    def check(self) -> dict:
        """Check for an update. Blocking (seconds, at most check_timeout)."""
        if self.status()["busy"]:
            return self.status()
        if os.path.exists(self.marker):
            self._set("installed")
            return self.status()
        why = self._blocked()
        if why:
            self._set("disabled" if not self.enabled else "blocked", why)
            return self.status()
        self._set("checking")
        if not self.online():
            # Without network the helper reports the same as "up to date"; so distinguish here.
            self._set("offline", "Can't check for updates without an internet connection.")
            return self.status()
        try:
            p = subprocess.run(self.helper + ["check"], capture_output=True, text=True,
                               stdin=subprocess.DEVNULL, timeout=self._check_timeout, errors="replace")
            rc = p.returncode
        except subprocess.TimeoutExpired:
            self._set("failed", "Checking for updates took too long.")
            return self.status()
        except OSError as e:
            log.warning("Update helper does not start: %s", e)
            self._set("failed", "Checking for updates isn't possible on this system.")
            return self.status()
        self.checked_at = self._clock()
        if rc == 0:
            self._set("available")
        elif rc == 7:
            self._set("current")
        else:
            log.warning("Update helper check: rc=%s %s", rc, (p.stderr or "").strip()[-200:])
            self._set("failed", "Checking for updates failed.")
        self._save()
        return self.status()

    def check_if_due(self, max_age: float = 86400.0) -> dict | None:
        """Daily check for the Home start: never while a game is running, never twice. Blocking."""
        if self.game_running() or self.status()["busy"]:
            return None
        if self.checked_at is not None and self._clock() - self.checked_at < max_age:
            return None
        return self.check()

    # --- Installing ----------------------------------------------------------------------

    def can_install(self) -> str:
        """Empty = allowed, otherwise the reason as a sentence."""
        st = self.status()
        if st["busy"]:
            return "An operation is already running."
        if st["phase"] == "installed":
            return "The update is already installed. Restart the console."
        if self.game_running():
            return "Close the running game first."
        why = self._blocked()
        if why:
            return why
        if st["phase"] != "available":
            return "Check for updates first."
        return ""

    def install(self) -> bool:
        """Download and set up the update. Blocking (minutes). Progress via on_change/status()."""
        why = self.can_install()
        if why:
            self._set(self.phase, why, None)
            return False
        self._set("installing", "", 0)
        try:
            proc = self._popen(self.helper, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                               stdin=subprocess.DEVNULL, text=True, errors="replace")
        except OSError as e:
            log.warning("Update helper does not start: %s", e)
            self._set("failed", "Couldn't start the update.")
            return False
        last = 0
        with proc.stdout:
            for line in proc.stdout:
                m = _PERCENT.match(line)
                if not m:
                    continue
                pct = max(0, min(100, int(m.group(1))))
                if pct != last:
                    last = pct
                    self._set("installing", "", pct)
        rc = proc.wait()
        # The return value says nothing (0 even on failure): only the marker counts.
        if os.path.exists(self.marker):
            self._set("installed", "The update is installed and takes effect on the next start.")
            self._save()
            return True
        log.warning("Update failed (rc=%s, no marker %s)", rc, self.marker)
        self._set("failed", "The update failed. Try again later.")
        return False
