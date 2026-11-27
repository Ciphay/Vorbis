"""Start Flatpak programs and end them politely.

Always start with --socket=x11 --nosocket=wayland: Flatpaks with fallback-x11 would otherwise land on
a Wayland socket that happens to exist (in the test: on the user's desktop), see 06 section 7.1.

Ending: Flatpak programs are not in our cgroup, and _NET_WM_PID is the PID inside the
sandbox. That is why app/bin/couch-flatpak-stop asks exactly those instances whose processes
are descendants of our reaper for this entry: SIGTERM to the programs in the sandbox, then wait
at most half the grace period (E99; "flatpak kill" was SIGKILL and left Kodi, Eden and Cemu
unable to save anything). Never by app name: that would also hit an instance in the user's
nested desktop (review finding 25).

Blocking: running() calls "flatpak ps" through the plugged-in run_read (about 50 to 100 ms).
is_installed() only looks into two folders and is fast.
"""
from __future__ import annotations

import os

from .spec import LaunchError, LaunchSpec

X11_ONLY = ("--socket=x11", "--nosocket=wayland")
PS_ARGV = ("flatpak", "ps", "--columns=instance,pid,child-pid,application")


def run_argv(app_id: str, *app_args: str, flatpak_args=()) -> list:
    """["flatpak", "run", "--socket=x11", "--nosocket=wayland", *flatpak_args, app, *args]

        E105: never --file-forwarding (document portal = FUSE mount; the damage of 2026-10-12 went through
        one like it). Access to game files only through --filesystem=<folder>:ro per start."""
    if any(str(a).startswith("--file-forwarding") for a in flatpak_args):
        raise ValueError("--file-forwarding is not allowed")
    return ["flatpak", "run", *X11_ONLY, *flatpak_args, app_id, *[str(a) for a in app_args]]


def is_installed(app_id: str, ctx) -> bool:
    """Is the app in one of the Flatpak installations? No subprocess."""
    return any(os.path.isdir(os.path.join(root, "app", app_id, "current"))
               for root in ctx.flatpak_dirs())


def parse_ps(text: str) -> list:
    """Split the output of "flatpak ps --columns=instance,pid,child-pid,application".

        Returns: [{"instance": str, "pid": int, "child_pid": int, "application": str}]
        Header lines and unreadable parts are skipped.
    """
    rows = []
    for line in (text or "").splitlines():
        # flatpak separates with tabs; an empty column (child-pid) is kept that way
        parts = [p.strip() for p in (line.split("\t") if "\t" in line else line.split())]
        if len(parts) < 4 or not parts[0].isdigit() or not parts[1].isdigit():
            continue
        rows.append({"instance": parts[0], "pid": int(parts[1]),
                     "child_pid": int(parts[2]) if parts[2].isdigit() else 0,
                     "application": parts[3]})
    return rows


def running(ctx, app_id: str | None = None) -> list | None:
    """Running Flatpak instances (optionally only one app). None if flatpak ps fails.
        Blocking (subprocess through ctx.run_read)."""
    try:
        code, out, _err = ctx.run_read(list(PS_ARGV), timeout=5)
    except Exception:
        return None
    if code != 0:
        return None
    rows = parse_ps(out)
    if app_id is not None:
        rows = [r for r in rows if r["application"] == app_id]
    return rows


def stop_argv(entry_id: str, ctx) -> list:
    """Command for LaunchSpec.polite_stop. Return values of couch-flatpak-stop:
        0 = request (SIGTERM) delivered to the programs of the own sandbox(es), 3 = no own
        instance or no program in it found (then SIGTERM to the main child suffices), 2 = call error,
        1 = flatpak ps failed or the request reached nobody."""
    return [ctx.bin("couch-flatpak-stop"), str(entry_id)]


def build(entry, ctx, app_id: str, app_args=(), *, kind: str, label: str = "",
          freeze: bool = False, mouse: bool | str = False, env=None, unset=(), check: bool = True,
          flatpak_args=()) -> LaunchSpec:
    """LaunchSpec for a Flatpak app. check=True checks whether it is installed. flatpak_args: switches for
        flatpak run before the id (E140: --command=… from the desktop file)."""
    if check and not is_installed(app_id, ctx):
        raise LaunchError("%s isn't installed." % (label or entry.title or app_id),
                          "Flatpak %s is missing" % app_id, reason="not-installed")
    return LaunchSpec(
        entry_id=entry.id,
        argv=run_argv(app_id, *app_args, flatpak_args=flatpak_args),
        env=dict(env or {}),
        unset=list(unset),
        cwd=ctx.home,
        kind=kind,
        freeze=freeze,
        mouse=mouse,
        polite_stop=stop_argv(entry.id, ctx),
        title=entry.title,
    )
