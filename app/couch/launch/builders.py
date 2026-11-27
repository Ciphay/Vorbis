"""Dispatcher of the launchers: a library entry becomes a LaunchSpec (plan 4.8).

The launchers start nothing; they only compute and check. For the wiring:

    ctx = LaunchContext(config=app.config, hdr_active=lambda: snapshot["hdr"],
                        screen_size=lambda: snapshot["size"], data_dir=…, state_dir=…,
                        app_dir=…, home=…, run_read=system.run_read)
    register_all(register_launcher)                     # or build(entry, ctx) directly

    pair = needs_adoption(entry, ctx)                   # (src, dst) | None, fast
    if pair: adopt(entry, ctx, progress_cb, cancel)     # BLOCKING, in a thread; show a notice first
    warnings = preflight(entry, ctx)                    # blocking (disk, /proc, flatpak ps)
    spec = build(entry, ctx)                            # blocking like preflight

The launchers run in the worker thread and never ask Gamescope themselves (python-xlib has no locks without
Xlib.threaded): HDR and screen size come from the snapshot that wiring_launch.refresh_snapshot keeps up to date
in the main loop. The environment of the launch is computed by the AppManager (proc/manager.build_env, patterns in
spec.unset via spec.strip_env).

Errors are always LaunchError with a German sentence in .message.

Read-only run against the real library (couch.library.sources), without starting or copying anything:

    PYTHONPATH=app python3 -m couch.launch.builders --plan [--json] [--only TEXT] [--hdr]

It writes nothing except at most the apps' own log folder (paths.app_log via
steam_launcher, without COUCH_TEST_ROOT under ~/.local/state/couch); agents run it in the cage.
"""
from __future__ import annotations

import os
import re
import shutil
import subprocess
import sys
from dataclasses import dataclass, field
from typing import Any, Callable

from . import apps, emulator, native, prefix, proton, winerun
from .prefix import AdoptCancelled, AdoptionRequired
from .spec import APP_KINDS, LaunchError, LaunchSpec

TEXT_NO_LAUNCHER = "There's no launcher for this entry."

# Sources for which register_all registers a launcher. "steam" and app:steam are handovers
# and belong to the core. "rom" (E105, ROM folder without SRM) starts like switch/wiiu through emulator.py,
# "flatpak" (E140, detected Flatpak apps and games) like the fixed apps through apps.py.
SOURCES = ("proton", "local", "native", "switch", "wiiu", "app", "rom", "flatpak")


class DictConfig:
    """Simplest settings for standalone runs and tests (Config protocol)."""

    def __init__(self, values: dict | None = None):
        self.values = dict(values or {})

    def get(self, key, default=None):
        return self.values.get(key, default)

    def set(self, key, value):
        self.values[key] = value

    def on_change(self, prefix, fn):
        return None


def default_run_read(argv, timeout=10):
    """Lesender Systemaufruf: (returncode, stdout, stderr). Blockierend."""
    try:
        done = subprocess.run(list(argv), capture_output=True, text=True, timeout=timeout,
                              stdin=subprocess.DEVNULL, check=False)
        return done.returncode, done.stdout, done.stderr
    except subprocess.TimeoutExpired:
        return 124, "", "Timed out"
    except OSError as err:
        return 127, "", str(err)


def _no_hdr() -> bool:
    return False


def _full_hd() -> tuple:
    return (1920, 1080)


def _default_app_dir() -> str:
    # …/app/couch/launch/builders.py -> …/app
    return os.path.dirname(os.path.dirname(os.path.dirname(os.path.realpath(__file__))))


@dataclass
class LaunchContext:
    """What the launchers need from outside. Everything pluggable, nothing comes from core files.

        Empty strings are filled with the defaults in __post_init__. If COUCH_TEST_ROOT
        is set, data_dir, state_dir and the prefix folder point into that cage.
    """
    config: Any = field(default_factory=DictConfig)     # get(key, default) / set / on_change
    hdr_active: Callable[[], bool] = _no_hdr            # is the session currently outputting HDR?
    screen_size: Callable[[], tuple] = _full_hd         # (width, height) of the games screen
    data_dir: str = ""
    state_dir: str = ""
    app_dir: str = ""                                   # folder with bin/ and couch/
    home: str = ""
    run_read: Callable = default_run_read               # (argv, timeout=10) -> (rc, out, err)
    # extras, mostly for tests:
    prefix_root: str = ""                               # leer: config "games.prefix_root" bzw. ~/Games/prefixes/couch
    compat_dir: str = ""                                # leer: ~/.local/share/Steam/compatibilitytools.d
    proc_root: str = "/proc"
    # default Proton of the settings as a folder name ("" = none): plugged in by the wiring
    # (wiring_settings.resolve_proton). Without the query launch/proton.py searches itself.
    default_proton: Callable[[], str] | None = None
    flatpak_roots: tuple = ()                           # empty: /var/lib/flatpak and ~/.local/share/flatpak
    media_roots: tuple = (("/run/media", 2), ("/media", 1), ("/mnt", 1))
    which: Callable = shutil.which

    def __post_init__(self):
        cage = os.environ.get("COUCH_TEST_ROOT") or ""
        if not self.home:
            self.home = os.path.expanduser("~")
        if not self.app_dir:
            self.app_dir = _default_app_dir()
        if not self.data_dir:
            self.data_dir = os.path.join(cage, "data") if cage else os.path.join(
                os.environ.get("XDG_DATA_HOME") or os.path.join(self.home, ".local/share"), "couch")
        if not self.state_dir:
            self.state_dir = os.path.join(cage, "state") if cage else os.path.join(
                os.environ.get("XDG_STATE_HOME") or os.path.join(self.home, ".local/state"), "couch")

    def bin(self, name: str) -> str:
        return os.path.join(self.app_dir, "bin", name)

    def prefix_root_dir(self) -> str:
        """Folder for own and adopted prefixes. In test mode never the real folder of the user."""
        if self.prefix_root:
            return self.prefix_root
        configured = str(self.config.get("games.prefix_root", "") or "")
        if configured:
            return native.expand(configured, self.home)
        cage = os.environ.get("COUCH_TEST_ROOT") or ""
        if cage:
            return os.path.join(cage, "data", "prefixes", "couch")
        return os.path.join(self.home, "Games", "prefixes", "couch")

    def compat_tools_dir(self) -> str:
        return self.compat_dir or os.path.join(self.home, ".local/share/Steam/compatibilitytools.d")

    def flatpak_dirs(self) -> tuple:
        return tuple(self.flatpak_roots) or (
            "/var/lib/flatpak", os.path.join(self.home, ".local/share/flatpak"))


def default_context(**overrides) -> LaunchContext:
    return LaunchContext(**overrides)


# ---------------------------------------------------------------------------------------------
# Verteiler

def _module(entry):
    source = entry.source
    if winerun.wanted(entry):
        return winerun                      # Wish 2026-10-28: per game "Start with: wine-run" instead of Proton
    if source == "proton":
        return proton
    if source == "local":
        platform = str(entry.detail.get("platform") or "")
        if platform == "windows":
            return proton
        if platform == "linux":
            return native
        raise LaunchError("It isn't set whether this is a Windows or a Linux game.", "platform=%r" % platform, reason="no-launcher")
    if source == "native":
        return native
    if source in ("switch", "wiiu", "rom"):
        return emulator
    if source in ("app", "flatpak"):
        return apps
    raise LaunchError(TEXT_NO_LAUNCHER, "Source %r, entry %s" % (source, entry.id),
                      reason="no-launcher")


def build(entry, ctx: LaunchContext | None = None, *, check: bool = True,
          planning: bool = False) -> LaunchSpec:
    """Entry -> LaunchSpec. Raises LaunchError (German sentence) for anything that prevents the start.

        check=True     runs the pre-checks of the launcher. BLOCKING (disk, /proc, for the
                       browser "flatpak ps"): call in a thread.
        planning=True  only for plan and tests: also returns the spec if the adoption of the prefix
                       is still pending (otherwise AdoptionRequired with .src and .dst).
    """
    ctx = ctx or default_context()
    module = _module(entry)
    # E134: the start path "like in Lutris" (E55) no longer exists; a saved option launcher "lutris"
    # is ignored, the game starts with Proton
    if module is proton:
        spec = proton.build(entry, ctx, check=check, planning=planning)
    else:
        spec = module.build(entry, ctx, check=check)
    if spec.kind not in APP_KINDS:
        raise LaunchError(TEXT_NO_LAUNCHER, "unknown kind %r" % spec.kind, reason="no-launcher")
    return spec


def preflight(entry, ctx: LaunchContext | None = None, *, planning: bool = False) -> list:
    """Pre-checks without a spec. Returns: hints as German sentences (for the loading screen).
        Hard errors as LaunchError. BLOCKING like build(check=True)."""
    ctx = ctx or default_context()
    module = _module(entry)
    if module is proton:
        return proton.preflight(entry, ctx, planning=planning)
    return module.preflight(entry, ctx)


def needs_adoption(entry, ctx: LaunchContext | None = None) -> tuple | None:
    """(src, dst) if the Lutris prefix has to be copied before the first start, otherwise None.

        The UI then shows prefix.TEXT_ADOPT_HINT beforehand and calls adopt() in the thread.
        Fast (a few stat calls)."""
    ctx = ctx or default_context()
    if _module_or_none(entry) is not proton:
        return None
    return prefix.needs_adoption(entry, ctx)


def _module_or_none(entry):
    try:
        return _module(entry)
    except LaunchError:
        return None


def prefix_info(entry, ctx: LaunchContext | None = None) -> dict | None:
    """Prefix decision for display and plan:
        {"path", "mode": "in-place"|"copy"|"own", "state", "source", "adopt": [src, dst]|None, "note"}"""
    ctx = ctx or default_context()
    if _module_or_none(entry) is not proton:
        return None
    plan = prefix.decide(entry, ctx)
    return {"path": plan.path, "mode": plan.mode, "state": plan.state, "source": plan.source,
            "adopt": list(plan.adopt) if plan.adopt else None, "note": plan.note}


def adopt(entry, ctx: LaunchContext | None = None, progress_cb=None, cancel=None) -> dict:
    """Perform the pending adoption for this entry. BLOCKING (seconds to minutes).

        progress_cb(done, total) is called from the calling thread; cancel is a
        threading.Event. Returns like prefix.adopt_prefix; {"copied": False, …} if there was nothing to do.
    """
    ctx = ctx or default_context()
    pair = needs_adoption(entry, ctx)
    if not pair:
        plan = prefix.decide(entry, ctx) if _module_or_none(entry) is proton else None
        return {"copied": False, "dst": plan.path if plan else "", "src": "", "entries": 0,
                "seconds": 0.0, "marker": prefix.read_marker(plan.path) if plan else None}
    src, dst = pair
    return prefix.adopt_prefix(src, dst, progress_cb, cancel=cancel,
                               state=str(entry.detail.get("prefix_state") or ""),
                               entry_id=str(entry.id), proc_root=ctx.proc_root)


def register_all(register_launcher: Callable, ctx: LaunchContext | None = None, *,
                 auto_adopt: bool = False, on_progress: Callable | None = None) -> None:
    """Registers the launchers in a foreign registry: register_launcher(source, fn).

        fn(entry, second=None) -> LaunchSpec. If the second argument is a LaunchContext, it is used;
        otherwise (the core registry passes its app object) the ctx passed here or
        a default context. fn checks completely (check=True) and is therefore BLOCKING.

        auto_adopt=False  if a prefix adoption is pending, fn raises AdoptionRequired (.src, .dst);
                          the caller shows the hint, calls adopt() and tries again.
        auto_adopt=True   fn copies itself (blocking, seconds to minutes) and reports through
                          on_progress(entry, done, total); the hint beforehand is then dropped.
    """
    bound = ctx

    def launcher(entry, second=None) -> LaunchSpec:
        use = second if isinstance(second, LaunchContext) else (bound or default_context())
        if auto_adopt and needs_adoption(entry, use):
            # Check first (disk there? start file there?), then copy
            preflight(entry, use, planning=True)
            report = (lambda done, total: on_progress(entry, done, total)) if on_progress else None
            adopt(entry, use, report)
        return build(entry, use)

    for source in SOURCES:
        register_launcher(source, launcher)


# ---------------------------------------------------------------------------------------------
# Plan run (read-only)

_SECRET = re.compile(r"(TOKEN|PASSWORD|PASSWD|SECRET|AUTH|COOKIE|KEY$)", re.I)


def _mask(key: str, value: str) -> str:
    """Never print values whose name looks like credentials."""
    return "***" if _SECRET.search(key) else value


def is_handover(entry) -> bool:
    """Entries that the core starts (launch/__init__.py): Steam games through couch-aurelia-game."""
    return entry.source == "steam"


def plan_entry(entry, ctx: LaunchContext) -> dict:
    """What would be planned for an entry. Starts and copies nothing. Blocking."""
    out = {"id": entry.id, "title": entry.title, "source": entry.source, "error": None,
           "error_detail": "", "error_reason": "", "warnings": [], "argv": None, "cwd": None,
           "env": {}, "unset": [], "kind": None, "freeze": None, "mouse": None, "polite_stop": None,
           "prelaunch": [], "prefix": None}
    if is_handover(entry):
        # Steam games: the command for couch-aurelia-game
        from types import SimpleNamespace
        from .. import launch as core
        # Substitute for the app object as in a real start: settings from ctx.config, HDR from
        # app.wiring.launch (there the LaunchContext with the snapshot, wiring_launch). Without
        # gs: there is no Gamescope in the plan, and launchers never ask for it (E99)
        app = SimpleNamespace(config=ctx.config, wiring=SimpleNamespace(launch=ctx))
        try:
            spec = core.steam_launcher(entry, app)
            out.update(kind=spec.kind, freeze=spec.freeze, mouse=spec.mouse)
            out.update(argv=spec.argv, env={k: _mask(k, v) for k, v in sorted(spec.env.items())})
        except LaunchError as err:
            out.update(error=err.message, error_detail=err.detail, error_reason=err.reason)
        return out
    try:
        out["prefix"] = prefix_info(entry, ctx)
        spec = build(entry, ctx, check=False, planning=True)
        out.update(argv=spec.argv, cwd=spec.cwd, unset=list(spec.unset), kind=spec.kind,
                   freeze=spec.freeze, mouse=spec.mouse, polite_stop=spec.polite_stop,
                   prelaunch=spec.prelaunch,
                   env={k: _mask(k, v) for k, v in sorted(spec.env.items())})
        out["warnings"] = preflight(entry, ctx, planning=True)
    except LaunchError as err:
        out["error"] = err.message
        out["error_detail"] = err.detail
        out["error_reason"] = err.reason
    return out


def load_entries(home: str) -> tuple:
    """(entries, origin, warnings) from couch.library.sources, as the library sees them. Explicit
        home: otherwise the library would read its fake data in test mode. Without cache_dir it writes
        nothing. Blocking. There is no separate reader any more (E99): it deviated from the library
        (prefix state, Lutris environment), and the plan led debugging in the wrong direction."""
    from ..library import sources
    found, warnings, _timings = sources.load_all(sources.SourceContext(home=home))
    # Steam games, Steam shortcuts and app:steam are handovers: the plan names only
    # the address for them (plan_entry)
    found = [e for e in found if e.source in SOURCES or is_handover(e)]
    return found, "couch.library.sources.load_all()", list(warnings)


def _print_plan(item: dict) -> None:
    import shlex
    print("== %s  [%s, %s]" % (item["title"], item["id"], item["source"]))
    if item["prefix"]:
        info = item["prefix"]
        print("   Prefix:   %s (%s, state %s)" % (info["path"], info["mode"], info["state"]))
        print("             %s" % info["note"])
        if info["adopt"]:
            print("   Adoption: %s -> %s" % tuple(info["adopt"]))
    if item["error"]:
        print("   ERROR:    %s%s" % (item["error"], " [%s]" % item["error_reason"] if item.get("error_reason") else ""))
        if item["error_detail"]:
            print("             (%s)" % item["error_detail"])
    if item["argv"] is None:
        print()
        return
    print("   Command:  %s" % " ".join(shlex.quote(str(a)) for a in item["argv"]))
    print("   cwd:      %s" % item["cwd"])
    print("   Kind:     %s, pause=%s, mouse=%s" % (item["kind"], item["freeze"], item["mouse"]))
    for key, val in item["env"].items():
        print("   %s=%s" % (key, shlex.quote(val)))
    if item["unset"]:
        print("   unset:    %s" % " ".join(item["unset"]))
    for command in item["prelaunch"]:
        print("   before:   %s" % " ".join(shlex.quote(str(a)) for a in command))
    if item["polite_stop"]:
        print("   end:      %s" % " ".join(shlex.quote(str(a)) for a in item["polite_stop"]))
    for text in item["warnings"]:
        print("   Hinweis:  %s" % text)
    print()


def main(argv: list | None = None) -> int:
    import argparse
    import json
    ap = argparse.ArgumentParser(prog="python3 -m couch.launch.builders",
                                 description="Shows what would be started for each entry. Doesn't start or copy anything.")
    ap.add_argument("--plan", action="store_true", help="Print the plan for the real library")
    ap.add_argument("--json", action="store_true", help="as JSON")
    ap.add_argument("--only", default="", help="only entries whose title or ID contains this text")
    ap.add_argument("--hdr", action="store_true", help="calculate as if the session outputs HDR")
    ap.add_argument("--screen", default="3840x2160", help="assumed screen size WxH")
    ap.add_argument("--home", default="", help="other Home (tests)")
    ap.add_argument("--prefix-root", default="", help="Folder for custom prefixes (display only)")
    args = ap.parse_args(argv)
    if not args.plan:
        ap.print_help()
        return 2
    try:
        width, height = (int(n) for n in args.screen.lower().split("x", 1))
    except ValueError:
        ap.error("--screen expects WxH, e.g. 3840x2160")
    ctx = LaunchContext(home=args.home, prefix_root=args.prefix_root,
                        hdr_active=lambda: args.hdr, screen_size=lambda: (width, height))
    entries, origin, warnings = load_entries(ctx.home)
    needle = args.only.casefold()
    if needle:
        entries = [e for e in entries if needle in e.title.casefold() or needle in e.id.casefold()]
    plans = [plan_entry(e, ctx) for e in entries]
    if args.json:
        json.dump({"origin": origin, "prefix_root": ctx.prefix_root_dir(), "warnings": warnings,
                   "plans": plans}, sys.stdout, indent=1, ensure_ascii=False)
        print()
        return 0
    print("# Source of the entries: %s" % origin)
    for text in warnings:
        print("# Bibliothek: %s" % text)
    print("# Prefix folder: %s   HDR assumed: %s   Screen: %dx%d\n"
          % (ctx.prefix_root_dir(), "yes" if args.hdr else "no", width, height))
    for item in plans:
        _print_plan(item)
    groups = {}
    for item in plans:
        if item["error"]:
            key = "Error"
        elif item["source"] == "steam":
            key = "Steam (couch-aurelia-game)"
        elif item["prefix"]:
            key = {"in-place": "Proton in place", "copy": "Proton with a copy",
                   "own": "Proton with its own prefix"}[item["prefix"]["mode"]]
        else:
            key = item["kind"] or item["source"]
        groups.setdefault(key, []).append(item["title"])
    print("# Summary")
    for key in sorted(groups):
        print("#   %-28s %2d  %s" % (key, len(groups[key]), ", ".join(groups[key])))
    failed = [item for item in plans if item["error"]]
    pending = [item for item in plans if item["prefix"] and item["prefix"]["adopt"] and not item["error"]]
    print("#   Plans: %d of %d entries, adoptions pending: %d, errors: %d"
          % (len(plans) - len(failed), len(plans), len(pending), len(failed)))
    for item in failed:
        print("#   scheitert: %s [%s]: %s" % (item["title"], item["id"], item["error"]))
    return 0


__all__ = ["AdoptCancelled", "AdoptionRequired", "DictConfig", "LaunchContext", "LaunchError",
           "LaunchSpec", "SOURCES", "adopt", "build", "default_context",
           "default_run_read", "needs_adoption", "plan_entry", "prefix_info", "preflight",
           "register_all"]

if __name__ == "__main__":
    sys.exit(main())
