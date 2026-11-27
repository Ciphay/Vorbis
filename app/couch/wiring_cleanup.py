"""Free up space (E110, part P13): wiring, plugged in via wiring.PARTS.

RPC storage.cleanupScan {} -> cleanup.scan() in the worker thread (blueprint 4.3, 9.5): groups, sizes, actions.
wiring.cleanup is the service; the Settings › Storage page shows the “Free up space” row only if it
exists (deps.extra["late"]("cleanup"), settings/storage.py), and uses it to open the cleanup screen.

Nothing is deleted here and there is no new deletion point (SAFETY 13): afterwards the page calls the
existing paths install.purge, files.op empty and files.op trash (trash, recoverable), each
after a confirmation prompt that defaults to Cancel. If a scan is already running, a second call gets its result.
"""
from __future__ import annotations

import os
import threading
from concurrent.futures import Future
from typing import Any

from . import cleanup, log, paths

_log = log.get("wiring.cleanup")


class CleanupService:
    def __init__(self, wiring: Any):
        self.wiring = wiring
        self._lock = threading.Lock()           # for _running
        self._running: Any = None               # future of the running scan
        self._trash_lock = threading.Lock()     # own lock: the search run itself asks for it
        self._trash: Future | None = None       # running list of the console trash (with sizes)

    # ------------------------------------------------------------ what the scan reads
    def _prefix_root(self) -> str:
        ctx = getattr(self.wiring, "launch", None)
        fn = getattr(ctx, "prefix_root_dir", None)
        try:
            return str(fn()) if callable(fn) else ""
        except Exception:  # noqa: BLE001
            _log.exception("Prefix-Ordner")
            return ""

    def _games_root(self) -> str:
        try:
            from . import wiring_install
            return wiring_install.games_root(self.wiring.app)
        except Exception:  # noqa: BLE001
            _log.exception("Installer games folder")
            return ""

    def _installer(self) -> Any:
        return getattr(getattr(self.wiring, "install_hub", None), "installer", None)

    def _console_trash(self):
        """installer.trash_list (measures the sizes once, then serves them from its memory). If the measurement of an
        earlier scan is still running, this one waits for it instead of walking the tree a second time."""
        installer = self._installer()
        if installer is None:
            return None

        def listing() -> dict:
            with self._trash_lock:
                running = self._trash
                mine = running is None or running.done()
                if mine:
                    running = self._trash = Future()
            if mine:
                try:
                    running.set_result(installer.trash_list())
                except Exception as e:  # noqa: BLE001
                    running.set_exception(e)
            return running.result()
        return listing

    def _console_trash_quick(self):
        """Only the entries, without sizes (installer/trash.list_trash reads the small companion files)."""
        if self._installer() is None:
            return None
        root = self._games_root()

        def quick() -> dict:
            from .installer import trash
            return {"items": trash.list_trash(root)}
        return quick

    @staticmethod
    def _system_trash() -> list:
        from . import files, xdgtrash
        return xdgtrash.list_items(xdgtrash.trash_dirs(files.roots()), sizes=True)

    @staticmethod
    def _allowed(path: str) -> bool:
        from . import files
        return files.allowed(path)

    def context(self) -> cleanup.Context:
        app = self.wiring.app
        library = getattr(app, "library", None)
        src = getattr(self.wiring, "sources", None)
        steam_root = getattr(src, "steam_root", None)
        from .launch.prefix import prefix_name
        # Games location and personal folder as on the storage page (source context; in test mode the test world)
        games = getattr(src, "games_disk", None) or paths.games_disk()
        home = getattr(src, "home", None) or paths.user_place("")
        return cleanup.Context(
            state_dir=paths.state_dir(), games_root=self._games_root(), downloads=paths.user_dir("DOWNLOAD"),
            prefix_root=self._prefix_root(), steam_roots=[steam_root] if steam_root else [],
            entries=library.entries if library is not None else None, prefix_name=prefix_name,
            console_trash=self._console_trash(), console_trash_quick=self._console_trash_quick(),
            system_trash=self._system_trash, allowed=self._allowed,
            # "Free: 910 GB on "Games" · 230 GB in the personal folder" (in test mode the cage)
            volumes=[("games", os.path.basename(games.rstrip("/")) or games, games), ("home", "", os.path.realpath(home))])

    # ------------------------------------------------------------ RPC
    def scan(self, params: dict | None = None) -> Any:
        """storage.cleanupScan: future from the worker thread (at most about 20 s)."""
        with self._lock:
            if self._running is not None and not self._running.done():
                return self._running
            self._running = self.wiring._bg(self._work)
            return self._running

    def _work(self) -> dict:
        return cleanup.scan(self.context())


def extend(wiring: Any) -> None:
    service = CleanupService(wiring)
    wiring.cleanup = service
    wiring.app.rpc.register("storage.cleanupScan", service.scan)
