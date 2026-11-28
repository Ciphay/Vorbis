"""The system installer (Vorbis OS ISO), mounted via wiring.PARTS. Inert on a normal system: it only does something when the Home was
started in installer mode (COUCH_MODE=osinstall, set by the live session of the ISO and by tools/run-installer).

  RPC        osinstall.state, osinstall.disks, osinstall.plan, osinstall.check, osinstall.start, osinstall.cancel, osinstall.reboot
  Events     osinstall.progress {items, done, total, percent, started}, osinstall.done {ok, error}
  sys.state  osinstall {active, fake, boot}

COUCH_OSINSTALL_FAKE=1: a simulated machine (three disks, an AMD card) and a run that only waits: nothing is written. Without it the
run answers that the engine (archinstall) is not connected yet.
"""
from __future__ import annotations

import os
import re
import threading
from typing import Any

from . import log
from .osinstall import disks as disks_mod, engine, fake, hardware, plan as plan_mod, runner

_log = log.get("wiring.osinstall")

# code, name (in its own language), locale, keyboard, default time zone
LANGUAGES = (
    ("en", "English", "en_US.UTF-8", "us", "America/New_York"),
    ("pt_BR", "Português (Brasil)", "pt_BR.UTF-8", "br-abnt2", "America/Sao_Paulo"),
    ("de", "Deutsch", "de_DE.UTF-8", "de", "Europe/Berlin"),
    ("es", "Español", "es_ES.UTF-8", "es", "Europe/Madrid"),
    ("fr", "Français", "fr_FR.UTF-8", "fr", "Europe/Paris"),
    ("it", "Italiano", "it_IT.UTF-8", "it", "Europe/Rome"),
)
# code, name (in its own language): the keyboard layouts offered (console keymap names)
KEYMAPS = (
    ("us", "English (US)"), ("us-acentos", "English (US, international)"), ("uk", "English (UK)"), ("br-abnt2", "Português (Brasil)"),
    ("pt-latin9", "Português (Portugal)"), ("de-latin1", "Deutsch"), ("es", "Español"), ("fr", "Français"), ("it", "Italiano"),
)
FALLBACK_ZONES = ("America/Sao_Paulo", "America/New_York", "America/Chicago", "America/Los_Angeles", "Europe/Lisbon", "Europe/London",
                  "Europe/Berlin", "Europe/Madrid", "Europe/Paris", "Europe/Rome", "UTC")
RESERVED = {"root", "daemon", "bin", "sys", "sync", "games", "man", "mail", "nobody", "admin", "vorbis-live"}
_USER = re.compile(r"^[a-z_][a-z0-9_-]{0,30}$")
_HOST = re.compile(r"^[a-z0-9]([a-z0-9-]{0,30}[a-z0-9])?$")
MIN_PASSWORD = 4
PACKAGE_LISTS = "/usr/share/vorbis/installer/packages"


def read_timezones(zoneinfo: str = "/usr/share/zoneinfo") -> list[str]:
    """The time zones the system knows (zone1970.tab), sorted; a short list when the file is not there."""
    try:
        with open(os.path.join(zoneinfo, "zone1970.tab"), encoding="utf-8") as fh:
            zones = sorted({ln.split("\t")[2] for ln in fh if ln.strip() and not ln.startswith("#") and ln.count("\t") >= 2})
    except OSError:
        zones = []
    return zones or list(FALLBACK_ZONES)


def check_account(username: str, password: str, hostname: str) -> list[str]:
    """Codes of what is wrong with the account (empty list: fine)."""
    errors = []
    if not _USER.match(username or "") or username in RESERVED:
        errors.append("username")
    if len(password or "") < MIN_PASSWORD:
        errors.append("password")
    if not _HOST.match(hostname or ""):
        errors.append("hostname")
    return errors


class OsInstallPart:
    def __init__(self, wiring: Any):
        self.wiring = wiring
        self.app = wiring.app
        self.fake = os.environ.get("COUCH_OSINSTALL_FAKE") == "1"
        self.active = os.environ.get("COUCH_MODE") == "osinstall"
        self.run: runner.Run | None = None
        self.lock = threading.Lock()

    # ------------------------------------------------------------ what the machine has
    def boot(self) -> str:
        return os.environ.get("COUCH_OSINSTALL_BOOT") or disks_mod.boot_mode()

    def disks(self) -> list[dict]:
        return disks_mod.parse_lsblk(fake.fake_lsblk()) if self.fake else disks_mod.read_disks()

    def bluetooth(self) -> bool:
        if self.fake:
            return os.environ.get("COUCH_OSINSTALL_FAKE_BT", "1") != "0"
        return hardware.bluetooth_present()

    def gpus(self) -> list[str]:
        return list(fake.FAKE_GPUS) if self.fake else hardware.detect_gpus()

    # ------------------------------------------------------------ RPC
    def state(self, params: dict) -> dict:
        return {"ok": True, "active": self.active, "fake": self.fake, "boot": self.boot(), "gpus": self.gpus(),
                "bluetooth": self.bluetooth(),
                "keymaps": [{"code": c, "name": n} for c, n in KEYMAPS],
                "languages": [{"code": c, "name": n, "locale": loc, "keyboard": kb, "timezone": tz} for c, n, loc, kb, tz in LANGUAGES],
                "running": self.run is not None}

    def disks_rpc(self, params: dict) -> dict:
        boot = self.boot()
        out = []
        for d in self.disks():
            plans = {how: plan_mod.make_plan(d, how, "btrfs", boot) for how in plan_mod.HOW}
            out.append({**d, "options": {how: {"ok": p["ok"], "errors": p["errors"]} for how, p in plans.items()}})
        return {"ok": True, "boot": boot, "disks": out}

    def _disk(self, path: str) -> dict | None:
        return next((d for d in self.disks() if d["path"] == path), None)

    def plan(self, params: dict) -> dict:
        disk = self._disk(str(params.get("disk") or ""))
        if disk is None:
            return {"ok": False, "errors": ["disk_missing"], "warnings": [], "partitions": []}
        try:
            shrink = int(params.get("shrink") or 0)
        except (TypeError, ValueError):
            shrink = 0
        return plan_mod.make_plan(disk, str(params.get("how") or ""), str(params.get("fs") or ""), self.boot(),
                                  shrink=shrink, shrink_part=str(params.get("shrinkPart") or ""))

    def timezones(self, params: dict) -> dict:
        return {"ok": True, "zones": read_timezones()}

    def shrink_info(self, params: dict) -> dict:
        """How small a Windows (NTFS) partition can get: ntfsresize through the helper (root); simulated: half of it."""
        path = str(params.get("partition") or "")
        disk = next((d for d in self.disks() for p in d["partitions"] if p["path"] == path), None)
        part = next((p for d in self.disks() for p in d["partitions"] if p["path"] == path and p["fstype"] == "ntfs"), None)
        if disk is None or part is None:
            return {"ok": False, "message": "That is not a Windows partition."}
        if self.fake:
            return {"ok": True, "size": part["size"], "resizable": part["size"] // 2}
        helper = os.environ.get("COUCH_OSINSTALL_HELPER") or runner.HELPER
        sudo = os.environ.get("COUCH_OSINSTALL_SUDO")
        cmd = ([sudo] if sudo else [] if sudo == "" else ["sudo", "-n"]) + [helper, "ntfs-info", path]
        import json as _json
        import subprocess
        try:
            done = subprocess.run(cmd, capture_output=True, text=True, timeout=60)
            info = _json.loads(done.stdout.strip().splitlines()[-1])
        except (OSError, subprocess.SubprocessError, ValueError, IndexError):
            return {"ok": False, "message": "The size of the Windows partition could not be read."}
        return {"ok": bool(info.get("ok")), "size": part["size"], "resizable": int(info.get("resizable") or 0),
                "message": "" if info.get("ok") else "Windows has to be shut down completely (not hibernated) first."}

    def check(self, params: dict) -> dict:
        errors = check_account(str(params.get("username") or ""), str(params.get("password") or ""), str(params.get("hostname") or ""))
        return {"ok": not errors, "errors": errors}

    def start(self, params: dict) -> dict:
        c = params.get("choices") if isinstance(params.get("choices"), dict) else {}
        with self.lock:
            if self.run is not None:
                return {"ok": False, "message": "An installation is already running."}
            plan = self.plan({"disk": c.get("disk"), "how": c.get("how"), "fs": c.get("fs"), "shrink": c.get("shrink"),
                              "shrinkPart": c.get("shrinkPart")})
            if not plan["ok"]:
                return {"ok": False, "message": "The disk can't be used this way.", "errors": plan["errors"]}
            if plan["how"] == "whole" and c.get("confirmed") is not True:
                return {"ok": False, "message": "Erasing the disk needs the confirmation."}
            bad = check_account(str(c.get("username") or ""), str(c.get("password") or ""), str(c.get("hostname") or ""))
            if bad:
                return {"ok": False, "message": "The account is not valid.", "errors": bad}
            lang = next((x for x in LANGUAGES if x[0] == c.get("language")), LANGUAGES[0])
            keymap = c.get("keyboard") if c.get("keyboard") in {k for k, _ in KEYMAPS} else lang[3]
            zone = c.get("timezone") if c.get("timezone") in read_timezones() else lang[4]
            gpus = self.gpus()
            lists = os.environ.get("COUCH_OSINSTALL_LISTS") or PACKAGE_LISTS
            packages = hardware.package_lists(lists, plan["fs"], gpus)
            if not packages and not self.fake:
                return {"ok": False, "message": "The package lists of the system are missing."}
            disk = self._disk(plan["disk"])
            config, creds = engine.build({"locale": lang[2], "keyboard": keymap, "hostname": c.get("hostname"), "username": c.get("username"),
                                          "password": c.get("password"), "timezone": zone}, plan, disk, packages)
            request = ""
            if not self.fake:
                request = runner.write_request(config, creds, {"disk": plan["disk"], "shrink": plan.get("shrink"),
                                                               "repo": engine.REPO_PATH, "packages": len(packages),
                                                               "wipe": plan["how"] == "whole"},
                                               folder=os.environ.get("COUCH_OSINSTALL_RUNDIR") or runner.FOLDER)
            choices = {"language": lang[0], "locale": lang[2], "keyboard": keymap, "timezone": zone, "gpus": gpus, "plan": plan}
            self.run = runner.Run(choices, lambda p: self.app.rpc.emit("osinstall.progress", p), self._finished, self.fake, request)
            self.run.start()
        _log.info("Installation started on %s (%s, %s, fake=%s)", plan["disk"], plan["how"], plan["fs"], self.fake)
        return {"ok": True}

    def _finished(self, ok: bool, error: str) -> None:
        with self.lock:
            self.run = None
        _log.info("Installation ended: ok=%s error=%s", ok, error)
        self.app.rpc.emit("osinstall.done", {"ok": ok, "error": error})

    def cancel(self, params: dict) -> dict:
        run = self.run
        if run is not None:
            run.cancel()
        return {"ok": True}

    def reboot(self, params: dict) -> dict:
        if self.fake:
            return {"ok": True, "message": "Simulated: the machine would restart now."}
        from . import system
        system.run_write(["systemctl", "reboot"], timeout=10.0, note="osinstall")
        return {"ok": True}


def extend(wiring: Any) -> None:
    part = OsInstallPart(wiring)
    wiring.osinstall = part
    rpc = wiring.app.rpc
    rpc.register("osinstall.state", lambda p: part.state(p or {}))
    rpc.register("osinstall.disks", lambda p: wiring._bg(lambda _p: part.disks_rpc(_p), p or {}))
    rpc.register("osinstall.plan", lambda p: wiring._bg(lambda _p: part.plan(_p), p or {}))
    rpc.register("osinstall.check", lambda p: part.check(p or {}))
    rpc.register("osinstall.timezones", lambda p: part.timezones(p or {}))
    rpc.register("osinstall.shrinkInfo", lambda p: wiring._bg(lambda _p: part.shrink_info(_p), p or {}))
    rpc.register("osinstall.start", lambda p: part.start(p or {}))
    rpc.register("osinstall.cancel", lambda p: part.cancel(p or {}))
    rpc.register("osinstall.reboot", lambda p: part.reboot(p or {}))
    wiring.app.state.update(osinstall={"active": part.active, "fake": part.fake, "boot": part.boot()})
