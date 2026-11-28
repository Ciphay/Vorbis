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
from .osinstall import disks as disks_mod, fake, hardware, plan as plan_mod, runner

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
RESERVED = {"root", "daemon", "bin", "sys", "sync", "games", "man", "mail", "nobody", "admin", "vorbis-live"}
_USER = re.compile(r"^[a-z_][a-z0-9_-]{0,30}$")
_HOST = re.compile(r"^[a-z0-9]([a-z0-9-]{0,30}[a-z0-9])?$")
MIN_PASSWORD = 4
PACKAGE_LISTS = "/usr/share/vorbis/installer/packages"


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
        return plan_mod.make_plan(disk, str(params.get("how") or ""), str(params.get("fs") or ""), self.boot())

    def check(self, params: dict) -> dict:
        errors = check_account(str(params.get("username") or ""), str(params.get("password") or ""), str(params.get("hostname") or ""))
        return {"ok": not errors, "errors": errors}

    def start(self, params: dict) -> dict:
        c = params.get("choices") if isinstance(params.get("choices"), dict) else {}
        with self.lock:
            if self.run is not None:
                return {"ok": False, "message": "An installation is already running."}
            plan = self.plan({"disk": c.get("disk"), "how": c.get("how"), "fs": c.get("fs")})
            if not plan["ok"]:
                return {"ok": False, "message": "The disk can't be used this way.", "errors": plan["errors"]}
            if plan["how"] == "whole" and c.get("confirmed") is not True:
                return {"ok": False, "message": "Erasing the disk needs the confirmation."}
            bad = check_account(str(c.get("username") or ""), str(c.get("password") or ""), str(c.get("hostname") or ""))
            if bad:
                return {"ok": False, "message": "The account is not valid.", "errors": bad}
            lang = next((x for x in LANGUAGES if x[0] == c.get("language")), LANGUAGES[0])
            choices = {**c, "plan": plan, "locale": lang[2], "keyboard": lang[3], "gpus": self.gpus()}
            choices.pop("password", None)               # the password goes to the engine, never into logs or state
            self.run = runner.Run(choices, lambda p: self.app.rpc.emit("osinstall.progress", p), self._finished, self.fake)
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
    rpc.register("osinstall.start", lambda p: part.start(p or {}))
    rpc.register("osinstall.cancel", lambda p: part.cancel(p or {}))
    rpc.register("osinstall.reboot", lambda p: part.reboot(p or {}))
    wiring.app.state.update(osinstall={"active": part.active, "fake": part.fake, "boot": part.boot()})
