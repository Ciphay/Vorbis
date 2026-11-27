"""System permissions: set up the few steps that need root, using the controller.

Request 2026-10-24: "To install the launcher on other devices, all the sudo commands that are needed
should be startable from the launcher, since everything is set up with the controller." For exactly
this list that lifts the rule "never sudo, never a password" (SAFETY 13, exception: system permissions):

  * Only the actions in ACTIONS, no free-form commands. What gets copied lives in the installed
    release under app/system/ (realpath checked); destinations are fixed paths.
  * Only on explicit request on screen (Settings > System > System permissions). The password is
    typed by the user (masked line, on-screen keyboard without learning). It goes only through stdin to
    `sudo -S -k`, never into argv, the environment, the log or a file, and sudo does not cache it (-k).
  * Every action has a status (status) and can be removed again.
  * One sudo call per action: a fixed script for /bin/sh whose parts are set with shlex.quote.

In test mode never the real sudo: plug in a runner (tests) or COUCH_TEST_SUDO (dummy), otherwise an error.
Everything here blocks (sudo up to TIMEOUT_S): call only from a worker thread.
"""
from __future__ import annotations

import os
import shlex
import shutil
import subprocess
from dataclasses import dataclass, field
from typing import Callable

from . import log, paths

_log = log.get("sysadmin")

TIMEOUT_S = 60.0
APP_DIR = os.path.dirname(os.path.dirname(os.path.realpath(__file__)))        # <release>/app
SYSTEM_DIR = os.path.join(APP_DIR, "system")

TEXT_WRONG = ("Incorrect password. After three failed attempts, the system locks sign-in for a few minutes.")
TEXT_NOT_ALLOWED = "Your user isn't allowed to make system changes on this system (sudo)."
TEXT_NO_SUDO = "sudo isn't available on this system."
TEXT_EMPTY = "Enter your system password."
TEXT_FAILED = ("That didn't work. If your user doesn't have a password yet (on a Steam Deck, for example), set one"
               " once in Desktop Mode with “passwd”.")
TEXT_TEST = "No real sudo runs in test mode."


@dataclass(frozen=True)
class Action:
    id: str
    title: str
    purpose: str
    files: tuple = ()                       # ((source relative to app/system, destination), …)
    after: tuple = ()                       # commands after copying or removing (argv)
    extra: dict = field(default_factory=dict)
    retired: bool = False                   # no longer needed: only remove, never set up


UDEV_RELOAD = (("udevadm", "control", "--reload"),
               ("udevadm", "trigger", "--subsystem-match=input", "--action=change"))

ACTIONS = {
    "touchpad": Action(
        id="touchpad",
        title="Controller touchpad",
        purpose=("So the touchpad of the DualSense and DualShock 4 doesn't also move and click the mouse in games."
                 " Creates a udev rule; reconnect the controller once afterwards."),
        files=(("udev/70-pc5-dualsense-touchpad.rules", "/etc/udev/rules.d/70-pc5-dualsense-touchpad.rules"),),
        after=UDEV_RELOAD),
    # E136, retired by E137 (2026-10-28): the HID-BPF filter intercepted the DualSense's disconnect (feature report
    # 0x08/0x02), but the game then waited in vain for a reconnect and stayed deaf until restart.
    # The heartbeat while pausing prevents the disconnect; the filter stays in the list only for removal
    "dualsense-link": Action(
        id="dualsense-link",
        title="Controller connection on resume (old)",
        purpose=("No longer needed: the launcher now prevents the disconnect itself. Please remove it; this takes "
                 "effect the next time the controller connects."),
        files=(("", "/etc/udev-hid-bpf/0010-PC5__DualSense-keep-connection.bpf.o"),
               ("", "/etc/udev/rules.d/99-hid-bpf-0010-PC5__DualSense-keep-connection.rules")),
        after=(("udevadm", "control", "--reload"),),
        retired=True),
}


def _rules(text: str) -> list[str]:
    """Effective lines (without comments and blank lines): comments may change."""
    return [ln.strip() for ln in text.splitlines() if ln.strip() and not ln.lstrip().startswith("#")]


def _source(rel: str) -> str:
    src = os.path.realpath(os.path.join(SYSTEM_DIR, rel))
    if not src.startswith(os.path.realpath(SYSTEM_DIR) + os.sep) or not os.path.isfile(src):
        raise ValueError("Source missing in this version: %s" % rel)
    return src


def _read(path: str) -> str | None:
    try:
        with open(path, encoding="utf-8") as f:
            return f.read()
    except (OSError, UnicodeDecodeError):
        return None


def _read_bytes(path: str) -> bytes | None:
    try:
        with open(path, "rb") as f:
            return f.read()
    except OSError:
        return None


def status(action: Action, root: str = "/") -> str:
    """"on" (eingerichtet), "off" (fehlt), "changed" (anderer Inhalt: neu einrichten). Nur lesend."""
    if action.retired:                          # nothing left to compare: present or not
        return "on" if any(os.path.lexists(os.path.join(root, d.lstrip("/"))) for _, d in action.files) else "off"
    states = []
    for rel, dest in action.files:
        have_path = os.path.join(root, dest.lstrip("/"))
        if dest.endswith(".rules"):
            have, want = _read(have_path), _read(_source(rel))
            same = want is not None and have is not None and _rules(have) == _rules(want)
        else:                                   # binary file (HID-BPF filter): byte for byte
            have, want = _read_bytes(have_path), _read_bytes(_source(rel))
            same = want is not None and have == want
        if have is None:
            states.append("off")
        else:
            states.append("on" if same else "changed")
    if not states or all(s == "off" for s in states):
        return "off"
    return "on" if all(s == "on" for s in states) else "changed"


def script(action: Action, mode: str) -> str:
    """The script for /bin/sh that sudo runs as root (fixed, quoted parts only)."""
    if mode not in ("install", "remove") or (mode == "install" and action.retired):
        raise ValueError(mode)
    q = shlex.quote
    steps = ["exec </dev/null", "set -e"]       # stdin closed: the password never reaches a command
    for rel, dest in action.files:
        if mode == "install":
            steps.append("install -D -m 0644 -o root -g root -- %s %s" % (q(_source(rel)), q(dest)))
        else:
            steps.append("rm -f -- %s" % q(dest))
    steps += [" ".join(q(a) for a in argv) for argv in action.after]
    return "\n".join(steps)


def _sudo_argv() -> list[str] | None:
    fake = os.environ.get("COUCH_TEST_SUDO", "")
    if fake:
        return shlex.split(fake)
    if paths.test_mode():
        return None
    found = shutil.which("sudo")
    return [found] if found else []


def run(action: Action, mode: str, password: str, runner: Callable | None = None) -> tuple[bool, str]:
    """(ok, sentence for the UI). Blocks. password goes to sudo only via stdin."""
    if not password:
        return False, TEXT_EMPTY
    if runner is None:
        base = _sudo_argv()
        if base is None:
            return False, TEXT_TEST
        if not base:
            return False, TEXT_NO_SUDO
        runner = subprocess.run
    else:
        base = ["sudo"]
    try:
        body = script(action, mode)
    except ValueError as e:
        _log.warning("System permission %s: %s", action.id, e)
        return False, "The file for this is missing in this version of the Vorbis OS."
    argv = [*base, "-S", "-k", "-p", "", "--", "/bin/sh", "-c", body]
    env = {k: v for k, v in os.environ.items() if k not in ("SUDO_ASKPASS",)}
    env["LC_ALL"] = "C"                       # so sudo's messages can be evaluated
    try:
        done = runner(argv, input=password + "\n", capture_output=True, text=True, timeout=TIMEOUT_S, env=env)
    except subprocess.TimeoutExpired:
        _log.warning("System permission %s (%s): timeout", action.id, mode)
        return False, TEXT_FAILED
    except OSError as e:
        _log.warning("System permission %s (%s): %s", action.id, mode, type(e).__name__)
        return False, TEXT_NO_SUDO
    err = (done.stderr or "").lower()
    if done.returncode == 0:
        _log.info("System permission %s: %s", action.id, "set up" if mode == "install" else "removed")
        return True, ("“%s” is set up." if mode == "install" else "“%s” has been removed.") % action.title
    # stderr never contains the password (sudo -p '' and -S only read it); still log only briefly
    _log.warning("System permission %s (%s): rc=%s %s", action.id, mode, done.returncode, err.strip()[-200:])
    if "incorrect password" in err or "sorry, try again" in err:
        return False, TEXT_WRONG
    if "not in the sudoers" in err or "not allowed to" in err:
        return False, TEXT_NOT_ALLOWED
    return False, TEXT_FAILED
