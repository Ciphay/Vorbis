"""Discord in the background (E139): wiring, hooked in via wiring.PARTS (as the last part).

Request 2026-10-29: "Could one integrate discord into the pc5 launcher? As messages with friends, voice chat etc. like
on the ps5, only as discord in the background?" – "Yes, but Discord should stay optional and be disableable". What is allowed
and what is not is in couch/discord/__init__.py.

Default off (discord.enabled). Off means: no background start, no icon in the Control Center, no listening in on
notifications, no connection to Discord, no tile. When it is switched off, the part ends a Discord that the
process manager runs (that was always started by Vorbis OS), politely like any app (couch-flatpak-stop), and undoes
everything else. Every change of a discord.* key goes through apply() in the main loop.

  Background    after the ready signal once per session: on, "Start in the background with the session", installed,
                not running -> Shell.launch_background(app:discord, --start-minimized): no loading screen, does not come to the
                front, never paused (spec.freeze False), is in running (card in the Control Center)
  To the front  tile, card and "Open Discord" go through Shell.focus_app; if Discord has no window (without a tray for
                icons it stays invisible after --start-minimized), reveal() starts the flatpak a second time without
                extras: Electron passes that on to the running instance, which shows its window; the second process ends
  Keys          discord.key {what: mute|deafen}: Ctrl+Shift+Alt+F11/F12 via XTEST, as soon as the app in front after the
                Control Center keeps running (Shell.when_running), then a short popup without a list entry
                (only the title, request 2026-10-29: no sentence any more on whether it worked);
                Discord should see them as a global key binding (X11, the same Xwayland) or as its own when it is
                in front itself. The launcher does not know the real state (muted or not)
  Now playing  discord.presence, Application ID: a game (kind game) becomes visible -> ipc.Presence.set_game, ends -> clear
  Notifications discord.notify: notes.Monitor listens in on the session bus; messages from Discord go as a notification
                (icon chat) through notify.push, i.e. with popup, "While playing" and list like any other
  sys.state     discord {enabled, installed, running, background, front}; off: {enabled: false}

Test mode: never the real session bus and never Discord's real sockets. Listening only via COUCH_TEST_DISCORD_BUS
(address of a dedicated bus), sockets only from COUCH_TEST_DISCORD_IPC (folder) or plugged in
(wiring.discord_monitor, wiring.discord_connect); the second start for showing only for dummies (AppManager rule).
"""
from __future__ import annotations

import os
import threading
import time
from typing import Any

from . import discord, log, paths
from .discord import ipc, notes
from .rpc import RpcError

_log = log.get("wiring.discord")

REVEAL_WAIT_S = 30.0            # how long the thread waits for the second start for showing (it is never ended)
TEXT_OFF = "Discord is turned off. Turn it on under Settings › Apps › Discord."
TEXT_MISSING = "Discord isn't installed. Install it under Settings › Apps › Discord."
TEXT_NOT_RUNNING = "Discord isn't running right now. Open it first."
TEXT_NO_APP = ("This works while a game or app is in front. In the Home, mute yourself in Discord itself (Open "
               "Discord).")
TEXT_SENT = {"mute": "Microphone toggled", "deafen": "Sound toggled"}


class DiscordPart:
    def __init__(self, wiring: Any):
        self.wiring = wiring
        self.app = wiring.app
        self.config = wiring.config
        self.monitor: Any = None
        self.presence: Any = None
        self._game: int | None = None           # App ID of the game that currently counts as "Now playing"
        self._ready = False
        self._auto_done = False                 # the background start after the ready signal has run (once per session)
        self._on = discord.enabled(self.config)
        self._toasts = 0

    # ------------------------------------------------------------ State
    def _flatpak_dirs(self) -> list:
        dirs = list(getattr(getattr(self.wiring, "sources", None), "flatpak_dirs", None) or [])
        if dirs or paths.test_mode():
            return dirs
        return ["/var/lib/flatpak", os.path.join(paths.home(), ".local/share/flatpak")]

    def installed(self) -> bool:
        """Is the flatpak in an installation? Only stat (like library/apps.flatpak_installed without fallback)."""
        return any(os.path.isdir(os.path.join(root, "app", discord.FLATPAK, "current", "active"))
                   for root in self._flatpak_dirs())

    def running(self) -> Any:
        procs = getattr(self.app, "procs", None)
        return procs.by_entry(discord.ENTRY_ID) if procs is not None else None

    def status(self) -> dict:
        from .setup import catalog
        run = self.running()
        item = catalog.get("discord") or {}
        try:
            front = self.app.state.value("foreground") == discord.ENTRY_ID
        except Exception:  # noqa: BLE001
            front = False
        return {"enabled": discord.enabled(self.config), "installed": self.installed(), "running": run is not None,
                "background": bool(run is not None and getattr(run.spec, "background", False)), "front": front,
                "notes": getattr(self.monitor, "state", "off") if self.monitor is not None else "off",
                "size_mb": item.get("size_mb")}

    def publish(self) -> None:
        """sys.state.discord (main loop). Off: only {enabled: false}, the icon in the Control Center is then missing."""
        if not discord.enabled(self.config):
            value: dict = {"enabled": False}
        else:
            st = self.status()
            value = {k: st[k] for k in ("enabled", "installed", "running", "background", "front")}
            value["keys"] = dict(discord.KEY_LABELS)
        try:
            self.app.state.update(discord=value)
        except Exception:  # noqa: BLE001
            _log.exception("sys.state.discord")

    # ------------------------------------------------------------ On and off
    def apply(self) -> None:
        """Align everything with the settings (main loop; returns quickly)."""
        on = discord.enabled(self.config)
        was, self._on = self._on, on
        shell = getattr(self.app, "shell", None)
        if shell is not None and hasattr(shell, "reveal"):
            if on:
                shell.reveal[discord.ENTRY_ID] = self.reveal
            else:
                shell.reveal.pop(discord.ENTRY_ID, None)
        self._apply_notes(on and discord.flag(self.config, "discord.notify"))
        self._apply_presence(on and discord.flag(self.config, "discord.presence") and bool(discord.app_id_of(self.config)))
        if was and not on:
            self._close_own()
        if was != on:
            self._rescan(start=on)
        self.publish()

    def _apply_notes(self, wanted: bool) -> None:
        if wanted and self.monitor is None:
            monitor = self._make_monitor()
            if monitor is None:
                return
            self.monitor = monitor
            monitor.start()
        elif not wanted and self.monitor is not None:
            monitor, self.monitor = self.monitor, None
            monitor.stop()

    def _make_monitor(self) -> Any:
        factory = getattr(self.wiring, "discord_monitor", None)       # tests: dummy
        if callable(factory):
            return factory(self._note)
        address = None
        if paths.test_mode():
            address = os.environ.get("COUCH_TEST_DISCORD_BUS") or None
            if not address:
                return None                     # test mode: never the real session bus
        return notes.Monitor(self._note, address=address)

    def _apply_presence(self, wanted: bool) -> None:
        if wanted and self.presence is None:
            self.presence = ipc.Presence(lambda: discord.app_id_of(self.config), self._ipc_paths,
                                         connect=getattr(self.wiring, "discord_connect", None))
            self._presence_game()
        elif not wanted and self.presence is not None:
            presence, self.presence = self.presence, None
            presence.clear()
            presence.close()
            self._game = None

    def _ipc_paths(self) -> list:
        if paths.test_mode():
            folder = os.environ.get("COUCH_TEST_DISCORD_IPC")
            return [os.path.join(folder, "discord-ipc-%d" % n) for n in range(10)] if folder else []
        runtime = os.environ.get("XDG_RUNTIME_DIR") or "/run/user/%d" % os.getuid()
        return ipc.socket_paths(runtime)

    def _close_own(self) -> None:
        """Switched off: politely end a running Discord (always started by the launcher)."""
        run = self.running()
        shell = getattr(self.app, "shell", None)
        if run is None or shell is None:
            return
        _log.info("Discord switched off: being ended")
        try:
            shell.close_app(run)
        except Exception:  # noqa: BLE001
            _log.exception("Ending Discord")

    def _rescan(self, start: bool) -> None:
        """The tile appears or disappears only with the next scan (library/apps.SWITCHED)."""
        library = getattr(self.app, "library", None)
        fn = getattr(library, "rescan", None)
        if not callable(fn):
            return
        try:
            fut = fn()
        except Exception:  # noqa: BLE001
            _log.exception("Rescanning the library")
            return
        if start and self._ready and hasattr(fut, "add_done_callback"):
            fut.add_done_callback(lambda _f: self.wiring.main.post(self.autostart, True))

    # ------------------------------------------------------------ Background start
    def after_ready(self) -> None:
        self._ready = True
        self.apply()
        library = getattr(self.app, "library", None)
        pending = getattr(library, "first_scan_pending", lambda: None)()
        if pending is not None and hasattr(pending, "add_done_callback"):
            pending.add_done_callback(lambda _f: self.wiring.main.post(self.autostart))
        else:
            self.autostart()

    def autostart(self, switched: bool = False) -> None:
        """Once per session (or after switching on): on, background start wanted, installed, not running."""
        if self._auto_done and not switched:
            return
        if not discord.flag(self.config, "discord.autostart") or self.running() is not None or not self.installed():
            return
        shell = getattr(self.app, "shell", None)
        library = getattr(self.app, "library", None)
        if shell is None or not hasattr(shell, "launch_background") or library is None \
                or library.get(discord.ENTRY_ID) is None:
            return
        self._auto_done = True
        work = shell.launch_background(discord.ENTRY_ID, discord.BACKGROUND_ARGS)
        work.add_done_callback(lambda f: self.wiring.main.post(self._started, f))

    def _started(self, work: Any) -> None:
        try:
            work.result()
        except Exception as e:  # noqa: BLE001
            _log.warning("Discord in the background: %s", getattr(e, "message", e))
        self.publish()

    # ------------------------------------------------------------ to the front
    def open(self) -> None:
        """"Open Discord" (settings, Control Center): bring to the front or start normally. From any thread."""
        def run() -> None:
            if not discord.enabled(self.config):
                raise RpcError(TEXT_OFF, "DiscordOff")
            current = self.running()
            if current is not None:
                self.app.shell.focus_app(current)       # without a window reveal() shows it first
                return
            if not self.installed():
                raise RpcError(TEXT_MISSING, "NotInstalled")
            self.app.shell.launch(discord.ENTRY_ID)     # like the tile: loading screen, then front
        self.wiring.main.call(run)

    def reveal(self, app: Any) -> None:
        """Discord without a window: start the flatpak once more (without --start-minimized). Main loop."""
        argv = [a for a in (getattr(app.spec, "argv", None) or []) if a not in discord.BACKGROUND_ARGS]
        if not argv:
            return
        try:
            display = self.app.gs.game_display()
        except Exception as e:  # noqa: BLE001
            _log.warning("Discord show: no display (%s)", e)
            return
        from .proc import manager
        env = manager.build_env(getattr(self.app, "session_env", {}) or {}, app.spec, display, app.app_id)
        exe = manager.find_executable(argv[0], env, app.spec.cwd)
        if exe is None or (paths.test_mode() and not manager.test_mode_allows(exe)):
            _log.info("Discord show: %s is not started", argv[0])
            return
        spawn = getattr(self.wiring, "discord_spawn", None) or self._spawn
        threading.Thread(target=spawn, args=([exe, *argv[1:]], env, app.spec.cwd), name="discord-show",
                         daemon=True).start()

    def _spawn(self, argv: list, env: dict, cwd: Any) -> None:
        import subprocess
        try:
            proc = self.wiring_popen(argv, env=env, cwd=cwd or None, stdin=subprocess.DEVNULL,
                                     stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True)
        except OSError as e:
            _log.warning("Discord show: %s", e)
            return
        try:
            proc.wait(timeout=REVEAL_WAIT_S)
        except subprocess.TimeoutExpired:
            # Do not end it: if the first Discord is gone by now, this start is the real Discord (including voice chat)
            _log.warning("Discord show: the second start does not end by itself, it keeps running")

    def wiring_popen(self, argv: list, **kwargs: Any) -> Any:
        from . import wiring as wiring_mod
        return wiring_mod._popen_bound(argv, **kwargs)

    # ------------------------------------------------------------ Keys
    def key(self, what: str) -> dict:
        """discord.key: send the key binding to Discord as soon as the app in front keeps running. Main loop."""
        combo = discord.KEYS.get(what)
        if combo is None:
            raise RpcError("Invalid call.", "BadRequest")
        if not discord.enabled(self.config):
            raise RpcError(TEXT_OFF, "DiscordOff")
        if self.running() is None:
            raise RpcError(TEXT_NOT_RUNNING, "NotRunning")
        shell = self.app.shell
        inp = self.app.input

        def press(_front: Any) -> None:
            inp.press_combo(combo)
            _log.info("Discord: %s sent (%s)", what, discord.KEY_LABELS[what])
            self._feedback(discord.TITLE, TEXT_SENT[what])
        if not shell.when_running(press):
            raise RpcError(TEXT_NO_APP, "NoApp")
        return {"ok": True}

    def _feedback(self, title: str, body: str) -> None:
        """Short popup after sending, without an entry in the notification list (that would only be noise); like
        notify.push via the toast event and shell.on_toast (the overlay stands passive for it). Without popups
        (notify.popups) nothing."""
        notify = getattr(self.app, "notify", None)
        if notify is None or self.config.get("notify.popups", True) is False:
            return
        self._toasts += 1
        item = {"id": "discord-%d" % self._toasts, "title": title, "body": body, "icon": "chat", "time": time.time()}
        try:
            self.app.rpc.emit("toast", {**item, "seconds": notify.seconds()})
            if callable(getattr(notify, "on_toast", None)):
                notify.on_toast(item)
        except Exception:  # noqa: BLE001
            _log.exception("Popup after the Discord key")

    # ------------------------------------------------------------ Now playing
    def on_proc(self, app: Any, event: str) -> None:
        """Process manager (main loop): game visible -> show, game over -> delete (or the next one)."""
        if getattr(app, "entry_id", "") == discord.ENTRY_ID and event in ("started", "exited"):
            self.publish()
        if getattr(getattr(app, "spec", None), "kind", "") != "game":
            return
        if event == "visible" or (event == "exited" and app.app_id == self._game):
            self._presence_game()

    def _presence_game(self) -> None:
        if self.presence is None:
            return
        procs = getattr(self.app, "procs", None)
        games = [a for a in (procs.running() if procs is not None else [])
                 if getattr(a.spec, "kind", "") == "game" and getattr(a, "visible", False) and not getattr(a, "exited", False)]
        game = games[-1] if games else None
        if game is None:
            if self._game is not None:
                self._game = None
                self.presence.clear()
            return
        if game.app_id == self._game:
            return
        self._game = game.app_id
        entry = self.app.library.get(game.entry_id) if getattr(self.app, "library", None) is not None else None
        title = (entry.title if entry is not None else "") or getattr(game.spec, "title", "") or game.entry_id
        self.presence.set_game(title, getattr(game, "started", None))

    def _app_id_changed(self) -> None:
        """A new Application ID applies at the next switch: report the running game once more."""
        if self.presence is not None and self._game is not None:
            self._game = None
            self._presence_game()

    # ------------------------------------------------------------ Notifications
    def _note(self, note: dict, how: str) -> None:
        """From the observer's thread: as a notification into the main loop."""
        def push() -> None:
            if not discord.flag(self.config, "discord.notify"):
                return
            try:
                front = self.app.state.value("foreground") == discord.ENTRY_ID
            except Exception:  # noqa: BLE001
                front = False
            # Discord in front shows the message itself; too many at once: only into the list
            self.app.notify.push(note.get("title") or discord.TITLE, note.get("body") or "", icon="chat",
                                 silent=front or how != "toast")
        self.wiring.main.post(push)

    # ------------------------------------------------------------ End
    def stop(self) -> None:
        if self.monitor is not None:
            monitor, self.monitor = self.monitor, None
            monitor.stop()
        if self.presence is not None:
            presence, self.presence = self.presence, None
            presence.close()


def extend(wiring: Any) -> None:
    app = wiring.app
    add = getattr(app.config, "add_defaults", None)
    if callable(add):
        add(dict(discord.DEFAULTS))
    part = DiscordPart(wiring)
    wiring.discord_part = part              # Settings › Apps › Discord (settings/apps.py since E143, deps.extra["late"])

    def key(params: dict) -> dict:
        return part.key(str((params or {}).get("what") or ""))

    def open_(params: dict) -> dict:
        part.open()
        return {"ok": True}

    rpc = app.rpc
    rpc.register("discord.key", key)
    rpc.register("discord.open", open_)
    rpc.register("discord.state", lambda params: wiring._bg(part.status))

    def changed(key_name: str, _value: Any) -> None:
        if key_name == "discord.app_id":
            wiring.main.post(lambda: (part.apply(), part._app_id_changed()))
        else:
            wiring.main.post(part.apply)
    on_change = getattr(wiring.config, "on_change", None)
    if callable(on_change):
        on_change("discord.", changed)
    procs = getattr(app, "procs", None)
    if procs is not None and hasattr(procs, "on_change"):
        procs.on_change(part.on_proc)
    library = getattr(app, "library", None)
    if library is not None and hasattr(library, "on_change"):
        library.on_change(lambda: wiring.main.post(part.publish))
    wiring.after_ready.append(part.after_ready)
    wiring.shutdown_hooks.append(part.stop)
    part.publish()
