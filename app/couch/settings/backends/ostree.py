"""Which system image is running, and is a new one waiting for the reboot?

Reads the ostree sysroot in its own process via libostree (about 4 ms), without root and without
waking the rpm-ostreed service. `ostree admin status` lists no versions on this image;
they are in the os-release of each deployment.

E104: Only on systems booted from ostree (/run/ostree-booted: Bazzite and other
Atomic systems). SteamOS has A/B images without ostree: there is no system image row there.
"""
from __future__ import annotations

import logging
import os

log = logging.getLogger("couch.settings.ostree")


BOOTED = "/run/ostree-booted"


def booted(marker: str = BOOTED) -> bool:
    """Is the system running from an ostree deployment? (E104; ostree creates the marker at boot)"""
    return os.path.exists(marker)


def no_ostree() -> dict:
    """State like update_state when it is not an ostree system: nothing is waiting, no error."""
    return {"booted_version": None, "next_version": None, "reboot_pending": False, "staged": False, "error": "",
            "ostree": False}


def parse_os_release(text: str) -> dict:
    out = {}
    for line in text.splitlines():
        k, sep, v = line.strip().partition("=")
        if sep and k and not k.startswith("#"):
            out[k] = v.strip().strip("'\"")
    return out


def read_os_release(path: str = "/etc/os-release") -> dict:
    try:
        with open(path, encoding="utf-8", errors="replace") as f:
            return parse_os_release(f.read())
    except OSError:
        return {}


def list_deployments() -> list[dict]:
    """Deployments in boot order: [{"osname", "csum", "serial", "booted", "staged",
    "pinned"}]. Blocking (a few ms). Raises if libostree is missing or no ostree system is running."""
    import gi
    gi.require_version("OSTree", "1.0")
    from gi.repository import OSTree
    sysroot = OSTree.Sysroot.new_default()
    sysroot.load(None)
    booted = sysroot.get_booted_deployment()
    return [{"osname": d.get_osname(), "csum": d.get_csum(), "serial": d.get_deployserial(),
             "booted": bool(booted and d.equal(booted)), "staged": bool(d.is_staged()),
             "pinned": bool(d.is_pinned())} for d in sysroot.get_deployments()]


def deployment_version(dep: dict, deploy_root: str = "/ostree/deploy") -> str | None:
    """OSTREE_VERSION from the os-release of exactly this deployment."""
    path = os.path.join(deploy_root, str(dep.get("osname")), "deploy",
                        f"{dep.get('csum')}.{dep.get('serial')}", "usr/lib/os-release")
    rel = read_os_release(path)
    return rel.get("OSTREE_VERSION") or rel.get("VERSION") or None


def update_state(lister=list_deployments, deploy_root: str = "/ostree/deploy") -> dict:
    """{"booted_version", "next_version", "reboot_pending", "staged", "error"}.

    reboot_pending: The first deployment in the list (= next boot) is not the running one.
    lister is pluggable (tests with made-up deployments)."""
    out = {"booted_version": None, "next_version": None, "reboot_pending": False, "staged": False, "error": ""}
    try:
        deps = [d for d in (lister() or []) if isinstance(d, dict)]
    except Exception as e:  # noqa: BLE001 - not an ostree system, module missing: just no hint
        log.info("ostree not readable: %s", e)
        out["error"] = f"{type(e).__name__}: {e}"
        return out
    booted = next((d for d in deps if d.get("booted")), None)
    nxt = deps[0] if deps else None
    out["booted_version"] = deployment_version(booted, deploy_root) if booted else None
    out["next_version"] = deployment_version(nxt, deploy_root) if nxt else None
    out["staged"] = any(d.get("staged") for d in deps)
    out["reboot_pending"] = bool(booted is not None and nxt is not None and nxt is not booted)
    return out
