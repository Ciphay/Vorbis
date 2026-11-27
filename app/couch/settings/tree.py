"""Settings tree: loads the area modules and forwards pages, changes and actions.

Use by the wirer (everything here may block, so call it from a thread):

    deps = SimpleNamespace(config=..., run_read=..., run_write=..., gs=..., paths=...,
                           scheduler=..., notify=..., extra={...})
    tree = SettingsTree(deps)
    tree.on_changed(lambda page_id: rpc.emit("settings.changed", {"page": page_id}))
    tree.categories() / tree.page(id) / tree.set(row_id, value) / tree.action(row_id, value)

Standalone (read-only, run_write is a recording dummy):

    PYTHONPATH=app COUCH_TEST_ROOT=<folder> python3 -m couch.settings.tree --dump
"""
from __future__ import annotations

import importlib
import logging
import os
import subprocess
import sys
import threading
import time
from types import SimpleNamespace
from typing import Any, Callable

from .rows import TRIAL_KEEP, TRIAL_REVERT, Page, Row, SettingsError

log = logging.getLogger("couch.settings")

GENERIC_ERROR = "That didn't work."

# Rows of type confirm-action (ID up to the first ":"): irreversible things that the core only runs after a
# confirmed prompt (settings.action with confirmed: true, otherwise the core asks itself).
# What counts is the row's type on its page; this list only applies if the row was on no
# drawn page. tests/wiring/settings/test_confirm_core.py keeps it complete (every
# confirm-action row of all drawn pages and those that only appear with their own state).
CONFIRM_PREFIXES = frozenset({
    "accessories.bt.remove", "network.wifi.forget", "storage.local.delete", "games.steam.open",
    "session.steam", "session.desktop", "session.restart", "session.reset",
    "system.os.reboot", "system.os.install", "system.power.off", "system.power.reboot",
    "system.power.suspend",
    "games.itch.logout",                # E100: logging out revokes the key at itch.io
    # E102: download Proton versions (hundreds of MB), reload, move to the trash
    "system.proton.get", "system.proton.build.reload", "system.proton.build.remove",
    # E116: update Vorbis OS from GitHub, then restart (closes running games)
    "system.launcher.update", "system.launcher.restart",
    # Aurelia from the GitHub release: replaces the program and restarts its service
    "modules.aurelia.update",
    # missing until 2026-10-30: download Proton-CachyOS, remove start and standby video, forget TV (E142)
    "system.updates.proton.install", "home.intro_video_remove", "home.suspend_video_remove", "display.tvctl.forget",
})
GENERIC_CONFIRM = {"title": "Really run this?", "text": "This can't be undone.",
                   "ok": "Run", "cancel": "Cancel"}
NOT_RESETTABLE = "This setting can't be reset on its own."


class SettingsTree:
    AREA_MODULES = ["audio", "display", "network", "accessories", "accounts", "games", "updates", "apps", "modules", "performance",
                    "storage", "home", "notifications", "accessibility", "system", "session"]

    def __init__(self, deps, modules: list[str] | None = None, package: str = "couch.settings"):
        """deps: SimpleNamespace(config, run_read, run_write, gs, paths, scheduler, notify, extra).

        Missing parts are filled in with harmless defaults (see make_deps). The tree hooks in
        deps.changed(page_id); areas use it to report changes from outside.
        modules/package only for tests (other module names or a package with dummies).
        """
        self.deps = fill_deps(deps)
        self._listeners: list[Callable[[str], None]] = []
        self._lock = threading.Lock()
        self._row_page: dict[str, str] = {}      # row -> page it last appeared on
        self.areas: list = []
        self.skipped: dict[str, str] = {}        # module name -> reason (for log and tests)
        self.deps.changed = self._emit_changed
        for name in (modules if modules is not None else self.AREA_MODULES):
            self._load(package, name)
        self.areas.sort(key=lambda a: (getattr(a, "order", 1000), a.id))
        # E133: An area that shows rows of another one (updates shows the update rows of system) gets the
        # tree once all are loaded. Optional; an error costs only that area.
        for area in list(self.areas):
            attach = getattr(area, "attach", None)
            if callable(attach):
                try:
                    attach(self)
                except Exception:  # noqa: BLE001
                    log.exception("attach() of %s raises", area.id)

    # --- Loading -------------------------------------------------------------------------

    def _load(self, package: str, name: str) -> None:
        # A broken area must never drag the others down: catch everything, note it, carry on.
        try:
            mod = importlib.import_module(f"{package}.{name}")
            area = mod.make_area(self.deps)
            for attr in ("id", "label", "icon", "order", "pages", "page", "set", "action"):
                if not hasattr(area, attr):
                    raise TypeError(f"Bereich ohne '{attr}'")
            if any(a.id == area.id for a in self.areas):
                raise ValueError(f"Area ID '{area.id}' twice")
        except ModuleNotFoundError as e:
            # Only the area module itself may be silently missing; if something inside it is missing, that is an error.
            if e.name == f"{package}.{name}":
                self.skipped[name] = "fehlt"
                log.info("Settings area %s is missing, skipped", name)
            else:
                self.skipped[name] = f"ModuleNotFoundError: {e}"
                log.exception("Settings area %s does not load", name)
            return
        except Exception as e:  # noqa: BLE001 - deliberately broad, see above
            self.skipped[name] = f"{type(e).__name__}: {e}"
            log.exception("Settings area %s does not load", name)
            return
        self.areas.append(area)

    # --- Assignment ----------------------------------------------------------------------

    def _area_for(self, ident: str):
        """Area for a page or row ID: first the exact page, then the prefix before the dot."""
        ident = str(ident)
        for a in self.areas:
            if ident == a.id:
                return a
        for a in self.areas:
            try:
                if ident in a.pages():
                    return a
            except Exception:  # noqa: BLE001
                log.exception("pages() of %s raises", a.id)
        head = ident.split(".", 1)[0].split(":", 1)[0]
        for a in self.areas:
            if a.id == head:
                return a
        return None

    # --- Interface -----------------------------------------------------------------------

    def categories(self) -> list[dict]:
        return [{"id": a.id, "label": a.label, "icon": a.icon} for a in self.areas]

    def page(self, page_id: str) -> dict:
        """{"id", "title", "rows": [Row.to_dict()]}; on errors a page with a notice row and "error"."""
        area = self._area_for(page_id)
        if area is None:
            return _error_page(page_id, "Settings", "This page doesn't exist.")
        try:
            page = area.page(page_id)
            if not isinstance(page, Page):
                raise TypeError(f"page() liefert {type(page).__name__}")
            out = page.to_dict()
        except KeyError:
            return _error_page(page_id, area.label, "This page doesn't exist.")
        except SettingsError as e:
            return _error_page(page_id, area.label, e.message)
        except Exception:  # noqa: BLE001
            log.exception("Page %s raises", page_id)
            return _error_page(page_id, area.label, "This section isn't available right now.")
        with self._lock:
            for r in out["rows"]:
                self._row_page[r["id"]] = out["id"]
        return out

    def set(self, row_id: str, value: Any) -> dict:
        """Forwards to the area. Returns {"message"?, "trial"?, "page"?, "rows"?, "error"?}."""
        return self._forward("set", row_id, value)

    def action(self, row_id: str, value: Any = None) -> dict:
        return self._forward("action", row_id, value)

    def reset(self, row_id: str) -> dict:
        """settings.reset: reset a row to its default (Row.default), via the same
        path as set(). The row is looked up on the page it last appeared on
        (freshly drawn); without a default an error in the result. Result like set(), always with
        the fresh page."""
        row_id = str(row_id)
        area = self._area_for(row_id) if row_id else None
        if area is None:
            return {"error": True, "message": "This setting doesn't exist."}
        with self._lock:
            page_id = self._row_page.get(row_id)
        row = None
        for pid in ([page_id] if page_id else []) + [area.id]:
            row = next((r for r in self.page(pid).get("rows", []) if r.get("id") == row_id), None)
            if row is not None:
                break
        if row is None or row.get("default") is None or row.get("type") not in ("toggle", "select", "slider", "action"):
            return {"error": True, "message": NOT_RESETTABLE}
        if row.get("value") == row["default"]:
            fresh = self.page(page_id or area.id)
            return {"rows": fresh["rows"], "rows_page": fresh["id"]}
        log.info("Setting %s reset to its default", row_id)
        out = self._forward("set", row_id, row["default"])
        if "rows" not in out:
            fresh = self.page(page_id or area.id)
            out["rows"], out["rows_page"] = fresh["rows"], fresh["id"]
        return out

    def confirm_for(self, row_id: str, value: Any = None) -> dict | None:
        """The prompt {title, text, ok, cancel} before action(row_id), or None if the row
        needs none. Blocking (redraws the page the row last appeared on, so
        the text contains the current sentences, e.g. running games)."""
        row_id = str(row_id)
        if value in (TRIAL_KEEP, TRIAL_REVERT):
            return None                         # reply to a trial period, not an action of its own
        with self._lock:
            page_id = self._row_page.get(row_id)
        if page_id is not None:
            for row in self.page(page_id).get("rows", []):
                if row.get("id") == row_id:
                    if row.get("type") != "confirm-action":
                        return None
                    return {**GENERIC_CONFIRM, **{k: v for k, v in (row.get("confirm") or {}).items() if v}}
        if row_id.split(":", 1)[0] in CONFIRM_PREFIXES:
            return dict(GENERIC_CONFIRM)        # never drawn or disappeared: ask anyway
        return None

    def on_changed(self, fn: Callable[[str], None]) -> None:
        """fn(page_id) on changes from outside. May come from a thread: the wirer
        forwards it to the main loop (GLib.idle_add)."""
        self._listeners.append(fn)

    def changed(self, page_id: str) -> None:
        """For the wirer: report a page as changed from outside (e.g. "accessories" on
        pads.changed). Same as deps.changed from an area."""
        self._emit_changed(page_id)

    def area(self, area_id: str):
        for a in self.areas:
            if a.id == area_id:
                return a
        return None

    # --- internal ------------------------------------------------------------------------

    def _forward(self, kind: str, row_id: str, value: Any) -> dict:
        area = self._area_for(row_id)
        if area is None:
            return {"error": True, "message": "This setting doesn't exist."}
        try:
            res = area.set(row_id, value) if kind == "set" else area.action(row_id, value)
        except SettingsError as e:
            res = {"error": True, "message": e.message, "refresh": True}
        except Exception:  # noqa: BLE001
            log.exception("%s(%s) raises", kind, row_id)
            res = {"error": True, "message": GENERIC_ERROR, "refresh": True}
        out = dict(res) if isinstance(res, dict) else {}
        if out.pop("refresh", False):
            # Return the page the row last appeared on right away (saves a round trip).
            with self._lock:
                page_id = self._row_page.get(row_id)
            if page_id is None:
                page_id = area.id
            fresh = self.page(page_id)
            out["rows"] = fresh["rows"]
            out["rows_page"] = fresh["id"]
        return out

    def _emit_changed(self, page_id: str) -> None:
        for fn in list(self._listeners):
            try:
                fn(page_id)
            except Exception:  # noqa: BLE001
                log.exception("Observer for settings.changed raises")


def _error_page(page_id: str, title: str, message: str) -> dict:
    row = Row(id=f"{page_id}.unavailable", type="info", label=message, enabled=False)
    return {"id": page_id, "title": title, "rows": [row.to_dict()], "error": True}


# =============================================================================================
# Defaults for standalone runs and tests. The core plugs in its real services.
# =============================================================================================

class MemoryConfig:
    """Config according to interfaces.Config, in memory only."""

    def __init__(self, values: dict | None = None):
        self.values = dict(values or {})
        self._watch: list[tuple[str, Callable[[str, Any], None]]] = []

    def get(self, key: str, default: Any = None) -> Any:
        return self.values.get(key, default)

    def set(self, key: str, value: Any) -> None:
        self.values[key] = value
        for prefix, fn in list(self._watch):
            if key.startswith(prefix):
                fn(key, value)

    def on_change(self, prefix: str, fn: Callable[[str, Any], None]) -> None:
        self._watch.append((prefix, fn))


class WriteRecorder:
    """run_write dummy: only records, executes nothing, reports success."""

    def __init__(self, result: tuple[int, str, str] = (0, "", "")):
        self.calls: list[list[str]] = []
        self.result = result
        self.results: dict[str, tuple[int, str, str]] = {}   # argv[0] or whole command -> result

    def __call__(self, argv, timeout: float = 30):
        argv = [str(a) for a in argv]
        self.calls.append(argv)
        return self.results.get(" ".join(argv), self.results.get(argv[0], self.result))

    def clear(self) -> None:
        self.calls.clear()


def subprocess_read(argv, timeout: float = 10) -> tuple[int, str, str]:
    """run_read via subprocess. Blocking. Never use it for commands that change something."""
    try:
        p = subprocess.run([str(a) for a in argv], capture_output=True, text=True, timeout=timeout,
                           stdin=subprocess.DEVNULL, errors="replace")
        return p.returncode, p.stdout, p.stderr
    except FileNotFoundError:
        return 127, "", f"{argv[0]}: not found"
    except subprocess.TimeoutExpired:
        return 124, "", "Timed out"
    except OSError as e:
        return 126, "", str(e)


class NullGamescope:
    """Gamescope dummy: no session, properties only in memory."""

    def __init__(self):
        self.props: dict[str, list[int]] = {}

    def get(self, name, window=None):
        return self.props.get(name)

    def set(self, name, values, window=None):
        self.props[name] = list(values)

    def delete(self, name, window=None):
        self.props.pop(name, None)

    def focused_app(self): return 0
    def focusable_apps(self): return []
    def focusable_windows(self): return []
    def root_size(self): return (3840, 2160)
    def game_display(self): return ""
    def hdr_output_active(self): return False
    def watch(self, callback): pass


class ThreadScheduler:
    """Scheduler without GLib: threading.Timer and threads."""

    def later(self, seconds: float, fn: Callable[[], None]):
        t = threading.Timer(max(0.0, seconds), fn)
        t.daemon = True
        t.start()
        return t

    def cancel(self, handle) -> None:
        try:
            handle.cancel()
        except Exception:  # noqa: BLE001
            pass

    def background(self, fn: Callable[[], None]) -> None:
        threading.Thread(target=fn, daemon=True).start()


class _GTimer:
    """Handle of a timer from GLibScheduler. Any thread may set cancelled; done is set
    only by the main loop, and the GLib source itself is also only touched by it."""
    __slots__ = ("source", "done", "cancelled")

    def __init__(self) -> None:
        self.source = 0
        self.done = False           # expired or cancelled
        self.cancelled = False


class GLibScheduler:
    """Scheduler for Home: timers run in the GLib main loop, work in threads.

    later() and cancel() may come from any thread (sound watchers, trial periods,
    OffMainScheduler). A source is only cancelled in the thread of the main loop, though: if a
    worker thread fetches it via its number (find_source_by_id) and frees it while the
    main loop is just running or clearing it, Home crashes with SIGSEGV (finding of
    2026-10-14, reproduced in tests/unit/test_timer_threads.py). From another thread
    therefore only the flag is set (the callback then does nothing) and the cancelling is
    handed to the main loop."""

    def __init__(self):
        from gi.repository import GLib   # only here, so tests work without gi
        self._glib = GLib

    def later(self, seconds: float, fn: Callable[[], None]):
        timer = _GTimer()

        def once():
            timer.done = True
            if not timer.cancelled:
                fn()
            return False
        timer.source = self._glib.timeout_add(int(max(0.0, seconds) * 1000), once)
        return timer

    def cancel(self, handle) -> None:
        if not isinstance(handle, _GTimer):
            return                      # None or foreign handle: do nothing (rows.Scheduler)
        handle.cancelled = True
        if handle.done:
            return
        try:
            if self._glib.MainContext.default().is_owner():
                self._remove(handle)
            else:
                self._glib.idle_add(lambda: self._remove(handle))
        except Exception:  # noqa: BLE001
            log.exception("Cancel timer")

    def _remove(self, timer: _GTimer) -> bool:
        """Only in the thread of the main loop: once() also runs there; a source without a done flag
        has therefore not expired yet and may be cancelled via its number."""
        if not timer.done and timer.source:
            timer.done = True
            self._glib.source_remove(timer.source)
        return False

    def background(self, fn: Callable[[], None]) -> None:
        threading.Thread(target=fn, daemon=True).start()


class ManualScheduler:
    """Scheduler for tests: time only runs via advance(); background() runs immediately (or collected)."""

    def __init__(self, defer_background: bool = False):
        self.now = 0.0
        self.timers: list[list] = []          # [due, fn, active]
        self.defer_background = defer_background
        self.jobs: list[Callable[[], None]] = []

    def later(self, seconds: float, fn: Callable[[], None]):
        entry = [self.now + max(0.0, seconds), fn, True]
        self.timers.append(entry)
        return entry

    def cancel(self, handle) -> None:
        if isinstance(handle, list) and len(handle) == 3:
            handle[2] = False

    def background(self, fn: Callable[[], None]) -> None:
        if self.defer_background:
            self.jobs.append(fn)
        else:
            fn()

    def run_background(self) -> None:
        jobs, self.jobs = self.jobs, []
        for fn in jobs:
            fn()

    def advance(self, seconds: float) -> None:
        """Advance time; due timers run in their order, the clock stands
        at their due time each time (so timers that set new ones are also correct)."""
        target = self.now + seconds
        while True:
            due = [t for t in self.timers if t[2] and t[0] <= target]
            if not due:
                break
            nxt = min(due, key=lambda t: t[0])
            nxt[2] = False
            self.now = max(self.now, nxt[0])
            nxt[1]()
        self.now = target
        self.timers = [t for t in self.timers if t[2]]

    def pending(self) -> int:
        return sum(1 for t in self.timers if t[2])


def default_paths(root: str | None = None) -> SimpleNamespace:
    """Locations according to blueprint section 2. COUCH_TEST_ROOT (or root) redirects all five."""
    root = root or os.environ.get("COUCH_TEST_ROOT")
    if root:
        root = os.path.abspath(root)
        return SimpleNamespace(config_dir=os.path.join(root, "config"), data_dir=os.path.join(root, "data"),
                               state_dir=os.path.join(root, "state"), run_dir=os.path.join(root, "run"),
                               cache_dir=os.path.join(root, "cache"))
    home = os.path.expanduser("~")
    xdg = lambda var, rel: os.environ.get(var) or os.path.join(home, rel)   # noqa: E731
    run = os.environ.get("XDG_RUNTIME_DIR") or f"/run/user/{os.getuid()}"
    return SimpleNamespace(config_dir=os.path.join(xdg("XDG_CONFIG_HOME", ".config"), "couch"),
                           data_dir=os.path.join(xdg("XDG_DATA_HOME", ".local/share"), "couch"),
                           state_dir=os.path.join(xdg("XDG_STATE_HOME", ".local/state"), "couch"),
                           run_dir=os.path.join(run, "couch"),
                           cache_dir=os.path.join(xdg("XDG_CACHE_HOME", ".cache"), "couch"))


def fill_deps(deps=None) -> SimpleNamespace:
    """Completes missing dependencies with harmless defaults. run_write is then ALWAYS a
    dummy: anyone who really wants to write must plug it in explicitly."""
    d = deps if deps is not None else SimpleNamespace()
    defaults = {
        "config": MemoryConfig,
        "run_read": lambda: subprocess_read,
        "run_write": WriteRecorder,
        "gs": NullGamescope,
        "paths": default_paths,
        "scheduler": ThreadScheduler,
        "notify": lambda: (lambda title, body="", icon="": None),
        "extra": dict,
        "changed": lambda: (lambda page_id: None),
    }
    for name, factory in defaults.items():
        if getattr(d, name, None) is None:
            setattr(d, name, factory())
    return d


def make_deps(**overrides) -> SimpleNamespace:
    """Complete deps object for tests and standalone runs."""
    return fill_deps(SimpleNamespace(**overrides))


# =============================================================================================
# Read-only run against the machine
# =============================================================================================

def _format_row(r: dict) -> str:
    val = r["value"]
    if r["type"] == "toggle":
        shown = "On" if val else "Off"
    elif r["type"] == "select":
        shown = next((o["label"] for o in (r["options"] or []) if o["value"] == val), repr(val))
        shown += f"   ({len(r['options'] or [])} options)"
    elif r["type"] == "slider":
        shown = f"{val}{r['unit']}  [{r['min']}..{r['max']} / {r['step']}]"
    elif r["type"] == "page":
        shown = f"-> {r['page']}"
    elif r["type"] == "text":
        shown = "•••" if r["secret"] and val else (val or "")
    else:
        shown = "" if val is None else str(val)
    flags = "" if r["enabled"] else "  [locked]"
    note = f"  ({r['note']})" if r["note"] else ""
    line = f"  {r['type']:<14} {r['id']:<44} {r['label']}: {shown}{note}{flags}"
    if r["hint"]:
        line += f"\n{'':17}· {r['hint']}"
    return line


def dump(tree: SettingsTree, out=None, follow: bool = True) -> list[tuple[str, float]]:
    """Creates every page once and prints it as text. Returns [(page, seconds)]."""
    out = out or sys.stdout
    timings: list[tuple[str, float]] = []
    seen: set[str] = set()
    for cat in tree.categories():
        area = tree.area(cat["id"])
        queue = list(area.pages())
        print(f"\n=== {cat['label']}  [{cat['id']}, icon {cat['icon']}] ===", file=out)
        while queue:
            pid = queue.pop(0)
            if pid in seen:
                continue
            seen.add(pid)
            t0 = time.monotonic()
            page = tree.page(pid)
            dt = time.monotonic() - t0
            timings.append((pid, dt))
            mark = "  ERROR" if page.get("error") else ""
            print(f"\n--- {page['id']}: {page['title']}  ({dt * 1000:.0f} ms){mark}", file=out)
            for r in page["rows"]:
                print(_format_row(r), file=out)
                if follow and r["type"] == "page" and r["page"] and r["page"] not in seen:
                    queue.append(r["page"])
    if tree.skipped:
        print("\nSkipped areas:", file=out)
        for name, why in tree.skipped.items():
            print(f"  {name}: {why}", file=out)
    return timings


def main(argv: list[str] | None = None) -> int:
    import argparse
    ap = argparse.ArgumentParser(description="Generate the settings pages read-only against this computer")
    ap.add_argument("--dump", action="store_true", help="print every page once as text")
    ap.add_argument("--twice", action="store_true", help="second pass with warm cache")
    ap.add_argument("--only", default="", help="only these areas (comma-separated)")
    ap.add_argument("-v", "--verbose", action="store_true")
    args = ap.parse_args(argv)
    logging.basicConfig(level=logging.DEBUG if args.verbose else logging.WARNING,
                        format="%(levelname)s %(name)s: %(message)s")
    if not args.dump:
        ap.print_help()
        return 2
    if not os.environ.get("COUCH_TEST_ROOT"):
        # Without a cage, caches would land in the user's real folders.
        print("COUCH_TEST_ROOT is not set (folder for caches).", file=sys.stderr)
        return 2
    writes = WriteRecorder()
    deps = make_deps(run_write=writes)
    modules = [m.strip() for m in args.only.split(",") if m.strip()] or None
    t0 = time.monotonic()
    tree = SettingsTree(deps, modules=modules)
    print(f"Areas loaded in {(time.monotonic() - t0) * 1000:.0f} ms: "
          f"{', '.join(a.id for a in tree.areas)}")
    timings = dump(tree)
    if args.twice:
        time.sleep(1.0)   # wait for the background work of the first run
        print("\n\n########## second run (warm) ##########")
        warm = dump(tree, out=open(os.devnull, "w"))
        print("\nRun times cold/warm:")
        cold = dict(timings)
        for pid, dt in warm:
            print(f"  {pid:<40} {cold.get(pid, 0) * 1000:7.0f} ms {dt * 1000:7.0f} ms")
    else:
        print("\nRun times:")
        for pid, dt in timings:
            print(f"  {pid:<40} {dt * 1000:7.0f} ms")
    print(f"\nrun_write calls (only recorded, nothing executed): {len(writes.calls)}")
    for c in writes.calls:
        print("  ", " ".join(c))
    return 0


if __name__ == "__main__":
    sys.exit(main())
