"""Controlling the TV (E142): wiring, hooked in via wiring.PARTS (after discord).

Request 2026-10-30: "I wanted to control the volume, and also switch off and change the input" – "Ok but keep in mind when committing
to github. That no personal data is taken along. And it has to work for others, not everyone has my setup".
What the couch/tv package can and may do is described there; here it hangs on the core.

Default off (tv.enabled). Off means: no search, no connection, no icon in the Control Center, nothing on
standby or wake-up. Only when switched on and paired does the part talk to the TV, and only via
worker threads with short time limits (TvService); the main loop never waits.

  Settings        settings/tvctl.py (Screen and video › Control TV) calls the methods below via
                  deps.extra["late"]("tv_part"): status, discover, pick, pick_address, submit_code, new_code,
                  learn_inputs, forget (all blocking, in the settings thread)
  Control Center  RPC tv.state, tv.key, tv.input, tv.power (pool); icon "TV" only with sys.state.tv
                  {enabled: true, paired: true}
  Standby         Power.before_system (worker thread of power.py, before logind; not before the restart, the TV
                  stays on then, request 2026-10-30): tv.off_with_pc "pc" (only if it
                  shows the PC; needs the learned inputs) or "always"; at most OFF_BUDGET_S, after that
                  nothing more is sent and standby does not wait any longer
  Wake-up         wiring.resume_hooks (ResumeWatch, main loop) and after the ready signal once per real start
                  of the PC (boot_id, uptime below BOOT_WINDOW_S): tv.wake_with_pc -> Wake-on-LAN, KEYCODE_WAKEUP, to
                  the PC's input; for up to WAKE_BUDGET_S (the network needs a few seconds after waking up)

Test mode: never the real network. Connections only to 127.0.0.1 (ports from COUCH_TEST_TV_PORTS "remote,pairing,
adb"), search only from COUCH_TEST_TV_FIND, neighbour table only from COUCH_TEST_TV_NEIGH, Wake-on-LAN only to
127.0.0.1:COUCH_TEST_TV_WOL, EDID only from COUCH_TEST_TV_EDID (file), start of the PC only from COUCH_TEST_TV_BOOT
("boot_id:seconds"); tests plug in the same via wiring.tv_overrides.
"""
from __future__ import annotations

import os
import threading
import time
from typing import Any

from . import log, paths, tv
from .rpc import RpcError
from .tv import TvError, keys, net
from .tv.service import TvService

_log = log.get("wiring.tv")

OFF_BUDGET_S = 3.0              # before standby or switching off at most this long
WAKE_BUDGET_S = 20.0            # after waking up try for this long
BOOT_WINDOW_S = 600.0           # "after a real start": the PC has not been running longer than this
TEXT_PROMPT = "Confirm “Allow debugging?” on the TV, ideally with “Always allow from this computer”."


class TvPart:
    def __init__(self, wiring: Any):
        self.wiring = wiring
        self.app = wiring.app
        self.config = wiring.config
        self._service: TvService | None = None
        self._make_lock = threading.Lock()
        self._wake_lock = threading.Lock()
        self._toasts = 0

    # ------------------------------------------------------------ Service
    def _overrides(self) -> dict:
        return dict(getattr(self.wiring, "tv_overrides", None) or {})

    def _ports(self) -> tuple[int, int, int]:
        over = self._overrides().get("ports")
        if over:
            return tuple(over)
        if paths.test_mode():
            raw = (os.environ.get("COUCH_TEST_TV_PORTS") or "").split(",")
            if len(raw) == 3 and all(p.strip().isdigit() for p in raw):
                return tuple(int(p) for p in raw)
        return (tv.REMOTE_PORT, tv.PAIR_PORT, tv.ADB_PORT)

    def _edid(self) -> bytes:
        over = self._overrides().get("edid")
        if callable(over):
            return over() or b""
        if paths.test_mode():
            path = os.environ.get("COUCH_TEST_TV_EDID") or ""
            try:
                with open(path, "rb") as f:
                    return f.read(4096)
            except OSError:
                return b""
        from .settings import drm_modes
        try:
            env = paths.session_env()
        except Exception:  # noqa: BLE001
            env = {}
        connector = drm_modes.tv_connector(env)
        return drm_modes.read_edid(connector) if connector else b""

    def service(self) -> TvService:
        with self._make_lock:
            if self._service is None:
                over = self._overrides()
                self._service = TvService(paths.tv_dir(), ports=self._ports(), edid=self._edid,
                                          test_mode=paths.test_mode(),
                                          **{k: over[k] for k in ("sleep", "clock", "neigh_path") if k in over})
            return self._service

    def enabled(self) -> bool:
        return tv.enabled(self.config)

    def paired(self) -> bool:
        try:
            return self.service().paired()
        except Exception:  # noqa: BLE001 (unreadable file: then simply not paired)
            _log.exception("Reading pairing")
            return False

    def _need(self) -> TvService:
        if not self.enabled():
            raise TvError(tv.TEXT_OFF, "TvOff")
        if not keys.available():
            raise TvError(keys.MISSING, "Unavailable")
        return self.service()

    # ------------------------------------------------------------ State
    def publish(self) -> None:
        """sys.state.tv (main loop): off {enabled: false}, otherwise {enabled, paired}."""
        value: dict = {"enabled": False}
        if self.enabled():
            # only read tv.json: loading cryptography cost time in the main loop (without it the panel says so)
            value = {"enabled": True, "paired": self.paired()}
        try:
            self.app.state.update(tv=value)
        except Exception:  # noqa: BLE001
            _log.exception("sys.state.tv")

    def apply(self) -> None:
        """A key tv.* has changed (main loop)."""
        svc = self._service
        if svc is not None:
            if self.enabled():
                svc.reopen()
            else:
                threading.Thread(target=svc.close, name="tv-close", daemon=True).start()
        self.publish()

    def status(self) -> dict:
        """For the settings (without network)."""
        out = {"available": keys.available(), "enabled": self.enabled(), "can_discover": net.can_discover(),
               "paired": False, "name": "", "adb": False, "ports": [], "pc_port": None, "pc_from": "", "wol": False,
               "pairing": False, "pairing_name": ""}
        if not out["available"] or not out["enabled"]:
            return out                          # off: do not even read tv.json
        try:
            svc = self.service()
            out.update(svc.info())
            out["pairing"] = svc.pairing_open()
            out["pairing_name"] = svc.pairing_name()
        except Exception:  # noqa: BLE001
            _log.exception("State of the TV")
        return out

    # ------------------------------------------------------------ Settings (blocking)
    def discover(self, force: bool = False) -> list[dict]:
        return self._need().discover(force)

    def pick(self, host: str, name: str = "", hostname: str = "") -> str:
        result = self._need().pick(host, name, hostname)
        self.wiring.main.post(self.publish)
        return result

    def pick_address(self, text: str) -> str:
        return self.pick(text, "", "")

    def submit_code(self, text: str) -> str:
        name = self._need().submit_code(text)
        self.wiring.main.post(self.publish)
        return name

    def new_code(self) -> None:
        self._need().new_code()

    def learn_inputs(self) -> dict:
        return self._need().learn_inputs(on_prompt=lambda: self._toast(tv.TITLE, TEXT_PROMPT))

    def forget(self) -> None:
        if keys.available():
            self.service().forget()
        self.wiring.main.post(self.publish)

    # ------------------------------------------------------------ Control Center (Pool)
    def _rpc(self, fn, *args):
        def run():
            try:
                return fn(*args)
            except TvError as e:
                raise RpcError(e.message, e.code) from None
        return self.wiring._bg(run)

    def panel(self) -> dict:
        svc = self._need()
        if not svc.paired():
            raise TvError(tv.TEXT_NOT_PAIRED, "NotPaired")
        info = svc.info()
        out = svc.panel()
        out.update(name=info["name"], hdmi_keys=not info["adb"])
        return out

    def key(self, what: str) -> dict:
        self._need().volume(what)
        return {"ok": True}

    def switch(self, params: dict) -> dict:
        port = params.get("port")
        menu = params.get("menu") is True
        if not menu and (isinstance(port, bool) or not isinstance(port, int) or not 1 <= port <= tv.MAX_PORT):
            raise TvError("Invalid call.", "BadRequest")
        how = self._need().switch(None if menu else port, menu=menu)
        return {"ok": True, "how": how}

    def power(self, params: dict) -> dict:
        on = params.get("on")
        if not isinstance(on, bool):
            raise TvError("Invalid call.", "BadRequest")
        return {"ok": True, "result": self._need().power(on)}

    def _toast(self, title: str, body: str) -> None:
        """Short popup without a list entry (like wiring_discord._feedback). From any thread."""
        notify = getattr(self.app, "notify", None)
        if notify is None or self.config.get("notify.popups", True) is False:
            return

        def show() -> None:
            self._toasts += 1
            item = {"id": "tv-%d" % self._toasts, "title": title, "body": body, "icon": "tv", "time": time.time()}
            try:
                self.app.rpc.emit("toast", {**item, "seconds": notify.seconds()})
                if callable(getattr(notify, "on_toast", None)):
                    notify.on_toast(item)
            except Exception:  # noqa: BLE001
                _log.exception("Popup for the TV")
        self.wiring.main.post(show)

    # ------------------------------------------------------------ Standby and switching off
    def before_power(self, action: str) -> None:
        """Power.before_system (worker thread): before standby and switching off at most OFF_BUDGET_S (a restart leaves it on)."""
        if action not in ("off", "suspend"):
            return
        mode = tv.off_mode(self.config)
        if mode == "never" or not keys.available() or not self.paired():
            return
        svc = self.service()
        cancelled, done, box = threading.Event(), threading.Event(), {}

        def run() -> None:
            try:
                box["result"] = svc.off_for_sleep(mode, OFF_BUDGET_S, cancelled)
            except Exception as e:  # noqa: BLE001 (standby happens in any case)
                box["result"] = "error: %s" % type(e).__name__
            finally:
                done.set()
        threading.Thread(target=run, name="tv-off", daemon=True).start()
        if not done.wait(OFF_BUDGET_S + 0.3):
            cancelled.set()
            _log.info("TV before %s: no answer within %.0f s, carrying on without", action, OFF_BUDGET_S)
            return
        _log.info("TV before %s: %s", action, box.get("result"))

    # ------------------------------------------------------------ Wake-up and start
    def on_resume(self) -> None:
        """ResumeWatch (main loop): own thread, the main loop does not wait. A connection from before
        standby is no longer valid (it would look alive, keys would go nowhere)."""
        if tv.wake_wanted(self.config) and keys.available():
            # wake() discards the old connection itself (a separate thread for that could hit the fresh one)
            threading.Thread(target=self._wake, args=("wake-up",), name="tv-wake", daemon=True).start()
        elif self._service is not None:
            threading.Thread(target=self._service.reset, name="tv-reset", daemon=True).start()

    def _boot(self) -> tuple[str, float] | None:
        """(boot_id, seconds since the start) or None."""
        over = self._overrides().get("boot")
        if callable(over):
            return over()
        if paths.test_mode():
            raw = os.environ.get("COUCH_TEST_TV_BOOT") or ""
            ident, _, secs = raw.partition(":")
            try:
                return (ident, float(secs)) if ident else None
            except ValueError:
                return None
        try:
            with open("/proc/sys/kernel/random/boot_id", encoding="ascii") as f:
                ident = f.read(64).strip()
            with open("/proc/uptime", encoding="ascii") as f:
                up = float(f.read(64).split()[0])
        except (OSError, ValueError, IndexError):
            return None
        return ident, up

    def after_ready(self) -> None:
        if tv.wake_wanted(self.config) and keys.available():
            threading.Thread(target=self._boot_wake, name="tv-boot", daemon=True).start()

    def _boot_wake(self) -> None:
        """Once per real start of the PC (not on every restart of Vorbis OS)."""
        boot = self._boot()
        if not boot or not self.paired():
            return
        ident, uptime = boot
        svc = self.service()
        if svc.store.get("boot") == ident:
            return
        svc.store.update(boot=ident)
        if uptime > BOOT_WINDOW_S:
            return
        self._wake("start of the PC")

    def _wake(self, why: str) -> None:
        if not self._wake_lock.acquire(blocking=False):
            return                              # already waking
        try:
            if not tv.wake_wanted(self.config) or not self.paired():
                return
            result = self.service().wake(budget=WAKE_BUDGET_S, switch=True)
            _log.info("TV after %s: %s", why, result)
        except TvError as e:
            _log.info("TV after %s: %s", why, e.code)
        except Exception:  # noqa: BLE001
            _log.exception("Waking the TV")
        finally:
            self._wake_lock.release()

    # ------------------------------------------------------------ End
    def stop(self) -> None:
        svc = self._service
        if svc is not None:
            svc.close()


def extend(wiring: Any) -> None:
    app = wiring.app
    add = getattr(app.config, "add_defaults", None)
    if callable(add):
        add(dict(tv.DEFAULTS))
    part = TvPart(wiring)
    wiring.tv_part = part                   # Settings › Screen and video › Control TV (settings/tvctl.py)

    rpc = app.rpc
    rpc.register("tv.state", lambda params: part._rpc(part.panel))
    rpc.register("tv.key", lambda params: part._rpc(part.key, str((params or {}).get("what") or "")))
    rpc.register("tv.input", lambda params: part._rpc(part.switch, dict(params or {})))
    rpc.register("tv.power", lambda params: part._rpc(part.power, dict(params or {})))

    on_change = getattr(wiring.config, "on_change", None)
    if callable(on_change):
        on_change("tv.", lambda _key, _value: wiring.main.post(part.apply))
    power = getattr(app, "power", None)
    hooks = getattr(power, "before_system", None)
    if isinstance(hooks, list):
        hooks.append(part.before_power)
    resume = getattr(wiring, "resume_hooks", None)
    if isinstance(resume, list):
        resume.append(part.on_resume)
    wiring.after_ready.append(part.after_ready)
    wiring.shutdown_hooks.append(part.stop)
    part.publish()
