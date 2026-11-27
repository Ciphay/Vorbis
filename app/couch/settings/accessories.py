"""Section "Accessories": controllers, light bar, Bluetooth devices, pairing.

Controller data comes from the input service via deps.extra["pads"]() -> [{id, name, battery,
charging, type}]; if the callback is missing, the page shows the connected Bluetooth controllers.

Settings (config) that the input service evaluates:
    input.rumble            bool   vibration when operating the UI
    input.lightbar          {"color": <name from LIGHTBAR_COLORS>, "brightness": 30|60|100}
                            (old form True/False is read); lightbar_rgb() converts
    input.idle_off_minutes  0 (never) | 10 | 30 | 60. Default 0 (E22), and its row is missing
                            on the page as long as nobody evaluates the value: a choice
                            "10 minutes" would promise a switch-off that does not happen (E20).
    input.cable_pair        bool   cable pairing (E78): a DualSense on the USB cable registers this PC
                            as its Bluetooth counterpart (input/ds_pairing.py). Default on.

Bluetooth: reading via D-Bus, on/off, disconnecting and removing as busctl commands through run_write,
pairing via backends.bluez (own agent). Vibration and trigger strength in games do not
exist: without Steam Input this cannot be enforced (finding 9).
"""
from __future__ import annotations

import logging
import os
import time

from ..input import ds_pairing
from . import rows as R
from .backends import TtlCache, bluez, log_write, test_mode
from .rows import AREA_ORDER, TRIAL_KEEP, TRIAL_REVERT, Page, SettingsError

log = logging.getLogger("couch.settings.accessories")

LIGHTBAR_COLORS = {            # name -> (label, R, G, B)
    "blue": ("Blue", 0, 64, 255),
    "white": ("White", 255, 255, 255),
    "red": ("Red", 255, 0, 0),
    "green": ("Green", 0, 255, 0),
    "yellow": ("Yellow", 255, 190, 0),
    "orange": ("Orange", 255, 90, 0),
    "purple": ("Purple", 150, 0, 255),
    "cyan": ("Turquoise", 0, 220, 255),
    "off": ("Off", 0, 0, 0),
}
LIGHTBAR_LEVELS = [(30, "Dim"), (60, "Medium"), (100, "Bright")]
LIGHTBAR_DEFAULT = {"color": "blue", "brightness": 100}
IDLE_CHOICES = [(10, "10 minutes"), (30, "30 minutes"), (60, "60 minutes"), (0, "Never")]
CAPTURE_CHOICES = [("ps-create", "Hold PS + Create"), ("create", "Create only")]   # capture.py
CAPTURE_DEFAULT = "ps-create"
IDLE_DEFAULT = 0               # never (E22), until switching off is built and tested on the real pad
IDLE_ROW = False               # show the row "Switch controller off after" only with a backend
BT_TRIAL_SECONDS = 15
# Mark of the running trial period "Bluetooth off" in the state folder (same as paths.bt_trial_file
# and in the supervisor): if home dies during the trial period, the supervisor or the next
# home switches Bluetooth back on. Otherwise a Bluetooth pad would stay dead, also for Steam and the emergency grip.
BT_TRIAL_MARKER = "bt-off-trial"
SCAN_SECONDS = 30
SCAN_POLL = 2.0
# After cable pairing, keep checking this long whether the pad comes via Bluetooth, and then
# make it trusted (without Trusted it must not connect by itself)
CABLE_WATCH_SECONDS = 300
CABLE_POLL = 2.0


def lightbar_value(raw) -> dict:
    """Bring the input.lightbar setting into the form {"color", "brightness"} (also True/False)."""
    if isinstance(raw, dict):
        color = raw.get("color") if raw.get("color") in LIGHTBAR_COLORS else LIGHTBAR_DEFAULT["color"]
        level = raw.get("brightness") if raw.get("brightness") in (30, 60, 100) else LIGHTBAR_DEFAULT["brightness"]
        return {"color": color, "brightness": level}
    if raw is False:
        return {"color": "off", "brightness": LIGHTBAR_DEFAULT["brightness"]}
    return dict(LIGHTBAR_DEFAULT)


def lightbar_rgb(raw) -> tuple[int, int, int]:
    """Colour for the light bar from the input.lightbar setting, brightness included.
    (0, 0, 0) means off. For the input service (dualsense_fx.set_lightbar)."""
    v = lightbar_value(raw)
    _, r, g, b = LIGHTBAR_COLORS[v["color"]]
    f = v["brightness"] / 100
    return (round(r * f), round(g * f), round(b * f))


def _battery_text(pad: dict) -> str:
    level = pad.get("battery")
    if not isinstance(level, (int, float)):
        return "Connected"
    text = f"Battery {int(level)} %"
    if pad.get("charging"):
        text += " · loading"
    return text


class AccessoriesArea:
    id = "accessories"
    label = "Accessories"
    icon = "gamepad"
    order = AREA_ORDER["accessories"]

    def __init__(self, deps):
        self.deps = deps
        self._cache = TtlCache(1.0)
        self._bus = None
        self._bt_timer = None          # trial period "Bluetooth off"
        self._bt_adapter = None
        self._scan_left = 0.0
        self._scan_timer = None
        self._scan_adapter = None
        self._cable_ignored: set[str] = set()      # devices the cable pairing does not take over
        self._cable_left: dict[str, float] = {}    # MAC -> seconds of watching that remain

    # --- Sources -------------------------------------------------------------------------

    def _bluez(self):
        if self._bus is None:
            bus = self.deps.extra.get("bluez")
            if bus is None:
                bus = bluez.GioBluez()
                if test_mode():
                    bus = bluez.DryBluez(bus, lambda text: log_write(self.deps.paths, text))
            self._bus = bus
        return self._bus

    def bt_state(self) -> dict:
        """{"adapter": {...}|None, "devices": [...], "error": str}. Blockierend (wenige ms)."""
        def load():
            try:
                objs = self._bluez().managed_objects()
            except Exception as e:  # noqa: BLE001 - bluetoothd missing, bus gone: page shows the state
                log.info("BlueZ not reachable: %s", e)
                return {"adapter": None, "devices": [], "error": "Bluetooth isn't available."}
            root = self.deps.extra.get("power_supply_root", "/sys/class/power_supply")
            st = bluez.parse_objects(objs, bluez.battery_levels(root), str(self.deps.config.get("input.bt_adapter", "") or ""))
            st["error"] = "" if st["adapter"] else "No Bluetooth adapter found."
            return st
        return self._cache.get("bt", load)

    def _pads(self) -> list[dict]:
        fn = self.deps.extra.get("pads")
        if callable(fn):
            try:
                return [p for p in (fn() or []) if isinstance(p, dict)]
            except Exception:  # noqa: BLE001
                log.exception("pads() wirft")
                return []
        return [{"id": d["mac"], "name": d["name"], "battery": d["battery"], "charging": d["charging"],
                 "type": "bluetooth"} for d in self.bt_state()["devices"] if d["connected"] and d["is_gamepad"]]

    def _device(self, mac: str) -> dict:
        d = next((d for d in self.bt_state()["devices"] if d["mac"] == mac.upper()), None)
        if d is None:
            raise SettingsError("This device no longer exists.")
        return d

    # --- Seiten --------------------------------------------------------------------------

    def pages(self) -> list[str]:
        return ["accessories", "accessories.bluetooth", "accessories.pair"]

    def page(self, page_id: str) -> Page:
        if page_id == "accessories":
            return Page(page_id, "Accessories", self._main_rows())
        if page_id == "accessories.bluetooth":
            return Page(page_id, "Bluetooth accessories", self._bt_rows())
        if page_id == "accessories.pair":
            return Page(page_id, "Pair new controller", self._pair_rows())
        if page_id.startswith("accessories.bt.device:"):
            d = self._device(page_id.split(":", 1)[1])
            return Page(page_id, d["name"], self._device_rows(d))
        raise KeyError(page_id)

    def _main_rows(self) -> list:
        cfg = self.deps.config
        rows = []
        pads = self._pads()
        if not pads:
            rows.append(R.info("accessories.pads", "Controller", "No controller connected"))
        for p in pads:
            kind = {"bluetooth": "Bluetooth", "usb": "USB"}.get(str(p.get("type") or ""), "")
            rows.append(R.info(f"accessories.pad:{p.get('id')}", str(p.get("name") or "Controller"),
                               _battery_text(p), note=kind))
        rows.append(R.toggle("accessories.rumble", "Vibration when navigating", bool(cfg.get("input.rumble", True)),
                             hint="Applies to the interface. In games, the game controls the vibration.",
                             default=True))
        capture = cfg.get("input.capture_button", CAPTURE_DEFAULT)
        rows.append(R.select("accessories.capture", "Screenshot with",
                             capture if capture in [v for v, _ in CAPTURE_CHOICES] else CAPTURE_DEFAULT,
                             [R.option(v, label) for v, label in CAPTURE_CHOICES], default=CAPTURE_DEFAULT,
                             hint="The media gallery (Media) shows your screenshots; the files are in Files › "
                                  "Screenshots. With Create alone, a game also sees the press (often map or menu)."))
        lb = lightbar_value(cfg.get("input.lightbar", None))
        rows.append(R.select("accessories.lightbar-color", "Light bar color", lb["color"],
                             [R.option(k, v[0]) for k, v in LIGHTBAR_COLORS.items()],
                             hint="Games with native controller support set the color themselves.",
                             default=LIGHTBAR_DEFAULT["color"]))
        rows.append(R.select("accessories.lightbar-brightness", "Light bar brightness", lb["brightness"],
                             [R.option(v, label) for v, label in LIGHTBAR_LEVELS], enabled=lb["color"] != "off",
                             default=LIGHTBAR_DEFAULT["brightness"]))
        if IDLE_ROW:
            idle = cfg.get("input.idle_off_minutes", IDLE_DEFAULT)
            if idle not in [v for v, _ in IDLE_CHOICES]:
                idle = IDLE_DEFAULT
            rows.append(R.select("accessories.idle-off", "Turn off controller after", idle,
                                 [R.option(v, label) for v, label in IDLE_CHOICES],
                                 hint="Turns off an unused Bluetooth controller to save battery."))
        bt = self.bt_state()
        note = bt["error"] or ("On" if bt["adapter"]["powered"] else "Off")
        rows.append(R.link("accessories.bluetooth-page", "Bluetooth accessories", "accessories.bluetooth", note=note))
        return rows

    def _adapter_rows(self, bt: dict) -> list:
        """Several adapters (e.g. a dongle on the TV next to the built-in one): which one applies for
        controllers, pairing and cable pairing (input.bt_adapter)."""
        adapters = bt.get("adapters") or []
        if len(adapters) < 2:
            return []
        sys_root = self.deps.extra.get("sys_root", "/sys")
        names = {a["address"]: (bluez.adapter_label(a["path"], sys_root) or "Bluetooth") + " · " + a["address"][-8:]
                 for a in adapters}
        want = str(self.deps.config.get("input.bt_adapter", "") or "").upper()
        options = [R.option("", "Automatic", note=names.get(bt["adapter"]["address"], ""))]
        options += [R.option(a["address"], names[a["address"]]) for a in adapters]
        return [R.select("accessories.bt.adapter", "Bluetooth adapter", want if want in names else "", options,
                         default="", hint="Automatic uses the adapter your controller is paired with. A different "
                                          "adapter needs a new pairing.")]

    def _bt_rows(self) -> list:
        bt = self.bt_state()
        if bt["error"]:
            return [R.info("accessories.bt.none", bt["error"], enabled=False)]
        on = bt["adapter"]["powered"]
        rows = [R.toggle("accessories.bt.power", "Bluetooth", on,
                         trial={"seconds": BT_TRIAL_SECONDS, "text": "Leave Bluetooth off?"},
                         hint=f"Turning it off disconnects wireless controllers. Without confirmation, Bluetooth "
                              f"turns back on after {BT_TRIAL_SECONDS} seconds."),
                *self._adapter_rows(bt),
                R.toggle("accessories.bt.cable", "Pair via cable",
                         bool(self.deps.config.get("input.cable_pair", True)), default=True,
                         hint="If you connect a controller with a USB cable, it pairs with this PC. Then unplug "
                              "the cable and press the PS button.")]
        for d in bt["devices"]:
            if not d["paired"]:
                continue
            if d["connected"]:
                note = "Connected" + (f" · Battery {d['battery']} %" if d["battery"] is not None else "")
            else:
                note = "Not connected"
            rows.append(R.link(f"accessories.bt.dev:{d['mac']}", d["name"], f"accessories.bt.device:{d['mac']}", note=note))
        rows.append(R.link("accessories.pair-page", "Pair new controller", "accessories.pair",
                           enabled=on, note="" if on else "Bluetooth is off"))
        return rows

    def _device_rows(self, d: dict) -> list:
        mac = d["mac"]
        rows = [R.info(f"accessories.bt.status:{mac}", "Status", "Connected" if d["connected"] else "Not connected")]
        if d["battery"] is not None:
            rows.append(R.info(f"accessories.bt.battery:{mac}", "Battery",
                               f"{d['battery']} %" + (" · loading" if d["charging"] else "")))
        rows.append(R.info(f"accessories.bt.mac:{mac}", "Address", mac))
        if d["connected"]:
            rows.append(R.action(f"accessories.bt.disconnect:{mac}", "Disconnect",
                                 hint="Turns off the controller. Press the PS button to reconnect it."))
        rows.append(R.confirm_action(
            f"accessories.bt.remove:{mac}", "Remove device",
            title=f"Remove “{d['name']}”?",
            text="The device will be disconnected and forgotten. To pair it again, you'll need a second controller"
                 " or a USB cable.",
            ok="Remove"))
        return rows

    def _pair_rows(self) -> list:
        bt = self.bt_state()
        if bt["error"]:
            return [R.info("accessories.pair.none", bt["error"], enabled=False)]
        rows = [R.info("accessories.pair.howto", "Pairing mode", "Hold Create + PS button for 5 seconds",
                       hint="With the controller turned off, hold the Create button (left of the touchpad) and the"
                            " PS button until the light bar quickly double-flashes.")]
        if not bt["adapter"]["powered"]:
            rows.append(R.info("accessories.pair.off", "Bluetooth is turned off.", enabled=False))
            return rows
        scanning = bt["adapter"]["discovering"] or self._scan_left > 0
        if scanning:
            rows.append(R.action("accessories.pair.stop", "Stop searching", note="Searching…"))
        else:
            rows.append(R.action("accessories.pair.scan", "Start searching"))
        found = [d for d in bt["devices"] if not d["paired"] and d["is_gamepad"]]
        found.sort(key=lambda d: -(d["rssi"] if d["rssi"] is not None else -200))
        for d in found:
            rows.append(R.action(f"accessories.pair.device:{d['mac']}", d["name"], note="Found",
                                 hint="Select to pair."))
        if scanning and not found:
            rows.append(R.info("accessories.pair.empty", "No controller found yet.", enabled=False))
        return rows

    # --- Schreiben -----------------------------------------------------------------------

    def _write(self, argv: list[str], failure: str) -> None:
        rc, _out, err = self.deps.run_write(argv, timeout=15)
        self._cache.drop()
        if rc != 0:
            log.warning("%s: rc=%s %s", " ".join(argv), rc, (err or "").strip())
            raise SettingsError(failure)

    def set(self, row_id: str, value):
        cfg = self.deps.config
        if row_id == "accessories.bt.adapter":
            known = {a["address"] for a in self.bt_state().get("adapters") or []}
            if value not in known and value != "":
                raise SettingsError("This adapter doesn't exist.")
            cfg.set("input.bt_adapter", value)
            self._cache.drop("bt")
            return {"refresh": True}
        if row_id == "accessories.capture":
            if value not in [v for v, _ in CAPTURE_CHOICES]:
                raise SettingsError("Invalid value.")
            cfg.set("input.capture_button", value)
            return None
        if row_id == "accessories.rumble":
            cfg.set("input.rumble", bool(value))
            return None
        if row_id == "accessories.lightbar-color":
            if value not in LIGHTBAR_COLORS:
                raise SettingsError("This color doesn't exist.")
            cfg.set("input.lightbar", {**lightbar_value(cfg.get("input.lightbar", None)), "color": value})
            return {"refresh": True}
        if row_id == "accessories.lightbar-brightness":
            if value not in [v for v, _ in LIGHTBAR_LEVELS]:
                raise SettingsError("Invalid value.")
            cfg.set("input.lightbar", {**lightbar_value(cfg.get("input.lightbar", None)), "brightness": value})
            return None
        if row_id == "accessories.idle-off" and IDLE_ROW:
            if value not in [v for v, _ in IDLE_CHOICES]:
                raise SettingsError("Invalid value.")
            cfg.set("input.idle_off_minutes", value)
            return None
        if row_id == "accessories.bt.power":
            return self._set_bt_power(bool(value))
        if row_id == "accessories.bt.cable":
            cfg.set("input.cable_pair", bool(value))
            return None
        raise SettingsError("This setting doesn't exist.")

    def _set_bt_power(self, on: bool):
        adapter = self.bt_state()["adapter"]
        if adapter is None:
            raise SettingsError("No Bluetooth adapter found.")
        self._cancel_bt_trial()
        if not on:
            # The mark first: if home dies right after switching off, the next one knows
            self._mark_trial(adapter["path"])
        try:
            self._write(bluez.cmd_set_powered(adapter["path"], on), "Couldn't switch Bluetooth.")
        except SettingsError:
            if not on:
                self._clear_trial()
            raise
        if on:
            self._bt_adapter = None
            self._clear_trial()                 # switched on by hand: no trial period any more
            return {"refresh": True}
        # With Bluetooth the controller goes off too, the one you could use to switch it back on.
        # Hence the trial period: without confirmation (e.g. via a USB controller) Bluetooth comes back.
        self._bt_adapter = adapter["path"]
        # The timer runs in the main loop, switching on blocks: so in the background.
        self._bt_timer = self.deps.scheduler.later(
            BT_TRIAL_SECONDS, lambda: self.deps.scheduler.background(self._bt_revert))
        return {"refresh": True, "trial": {"row": "accessories.bt.power", "seconds": BT_TRIAL_SECONDS,
                                           "text": "Leave Bluetooth off?"}}

    def _cancel_bt_trial(self) -> None:
        if self._bt_timer is not None:
            self.deps.scheduler.cancel(self._bt_timer)
            self._bt_timer = None

    def _bt_revert(self) -> None:
        self._bt_timer = None
        path, self._bt_adapter = self._bt_adapter, None
        if not path:
            return
        try:
            self._write(bluez.cmd_set_powered(path, True), "Couldn't turn on Bluetooth.")
        except SettingsError:
            # The mark stays: supervisor or next start try again
            log.error("Bluetooth could not be switched back on after the trial period")
        else:
            self._clear_trial()
        self.deps.changed("accessories.bluetooth")

    # --- Trial period mark -------------------------------------------------------------

    def _trial_file(self) -> str | None:
        state = getattr(self.deps.paths, "state_dir", None)
        return os.path.join(state, BT_TRIAL_MARKER) if state else None

    def _mark_trial(self, adapter_path: str) -> None:
        path = self._trial_file()
        if not path:
            return
        tmp = "%s.tmp-%d" % (path, os.getpid())
        try:
            os.makedirs(os.path.dirname(path), mode=0o700, exist_ok=True)
            fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                f.write("%s %.3f\n" % (adapter_path, time.time()))
                f.flush()
                os.fsync(f.fileno())
            os.replace(tmp, path)
        except OSError as e:
            log.warning("Bluetooth trial period mark not writable: %s", e)

    def _clear_trial(self) -> None:
        path = self._trial_file()
        if not path:
            return
        try:
            os.unlink(path)
        except FileNotFoundError:
            pass
        except OSError as e:
            log.warning("Bluetooth trial period mark not removable: %s", e)

    def restore_after_restart(self) -> bool:
        """After start (worker thread): if the mark of an earlier home is still there, its
        trial period never ended. Switch Bluetooth back on. True = something done. Blocking."""
        path = self._trial_file()
        if not path or self._bt_adapter is not None:
            return False                        # no mark, or a trial period of our own is running
        try:
            with open(path, encoding="utf-8", errors="replace") as f:
                adapter = (f.readline().split() or [""])[0]
        except FileNotFoundError:
            return False
        except OSError as e:
            log.warning("Bluetooth trial period mark not readable: %s", e)
            return False
        if not bluez.valid_adapter_path(adapter):
            log.warning("Bluetooth trial period mark unusable, discarded: %r", adapter[:80])
            self._clear_trial()
            return True
        log.warning("Trial period 'Bluetooth off' of an earlier start never ended: Bluetooth back on (%s)", adapter)
        for _ in range(3):
            try:
                self._write(bluez.cmd_set_powered(adapter, True), "Couldn't turn on Bluetooth.")
            except SettingsError:
                time.sleep(1.0)
                continue
            self._clear_trial()
            self.deps.changed("accessories.bluetooth")
            return True
        log.error("Bluetooth could not be switched back on; the mark stays for the supervisor")
        return True

    def end_trial(self) -> None:
        """At the end of home: nobody can confirm a running trial period any more, so back.
        If that fails, the mark stays for the supervisor."""
        if self._bt_adapter is None:
            return
        self._cancel_bt_trial()
        self._bt_revert()

    def action(self, row_id: str, value=None):
        if row_id == "accessories.bt.power":
            if value == TRIAL_KEEP:
                self._cancel_bt_trial()
                self._bt_adapter = None
                self._clear_trial()             # confirmed: Bluetooth stays off as intended
                return {"refresh": True}
            if value == TRIAL_REVERT:
                self._cancel_bt_trial()
                self._bt_revert()
                return {"refresh": True}
            raise SettingsError("This action doesn't exist.")
        if row_id == "accessories.pair.scan":
            return self._scan_start()
        if row_id == "accessories.pair.stop":
            self._scan_stop()
            return {"refresh": True}
        head, _, mac = row_id.partition(":")
        if head == "accessories.pair.device":
            return self._pair(mac)
        if head == "accessories.bt.disconnect":
            d = self._device(mac)
            self._write(bluez.cmd_disconnect(d["path"]), "Couldn't disconnect the device.")
            return {"message": f"“{d['name']}” was disconnected.", "refresh": True}
        if head == "accessories.bt.remove":
            d = self._device(mac)
            self._refuse_last_pad(d)
            self._write(bluez.cmd_remove(d["adapter"], d["path"]), "Couldn't remove the device.")
            return {"message": f"“{d['name']}” was removed.", "page": "accessories.bluetooth"}
        raise SettingsError("This action doesn't exist.")

    def _refuse_last_pad(self, d: dict) -> None:
        """Do not remove the currently connected and only controller: afterwards the
        console could no longer be operated, and re-pairing works only with a second controller or
        a USB cable."""
        if not (d.get("connected") and d.get("is_gamepad")):
            return
        pads = self.deps.extra.get("pads")
        count = None
        if callable(pads):
            try:
                count = len([p for p in (pads() or []) if isinstance(p, dict)])
            except Exception:  # noqa: BLE001 - without a list the connected Bluetooth controllers count
                log.exception("counting pads")
        if count is None:
            count = sum(1 for x in self.bt_state()["devices"] if x.get("connected") and x.get("is_gamepad"))
        if count <= 1:
            raise SettingsError(f"“{d['name']}” is your only controller right now. Connect a second controller or a"
                                f" USB cable first, or you won't be able to control the console anymore.")

    # --- Koppeln -------------------------------------------------------------------------

    def _scan_start(self):
        bt = self.bt_state()
        if bt["error"] or not bt["adapter"]["powered"]:
            raise SettingsError(bt["error"] or "Bluetooth is turned off.")
        try:
            self._bluez().start_discovery(bt["adapter"]["path"])
        except bluez.BluezError as e:
            raise SettingsError(e.message) from None
        self._scan_adapter = bt["adapter"]["path"]
        self._scan_left = float(SCAN_SECONDS)
        self._cache.drop()
        self._scan_tick_arm()
        return {"message": "Searching…", "refresh": True}

    def _scan_tick_arm(self) -> None:
        if self._scan_timer is not None:
            self.deps.scheduler.cancel(self._scan_timer)
        self._scan_timer = self.deps.scheduler.later(SCAN_POLL, self._scan_tick)

    def _scan_tick(self) -> None:
        # While searching, let the page redraw regularly; after SCAN_SECONDS it ends
        # by itself, so the radio does not scan constantly.
        self._scan_timer = None
        if self._scan_left <= 0:
            return
        self._scan_left -= SCAN_POLL
        self._cache.drop()
        if self._scan_left <= 0:
            # StopDiscovery is a D-Bus call: do not wait in the main loop.
            self.deps.scheduler.background(lambda: (self._scan_stop(), self.deps.changed("accessories.pair")))
        else:
            self._scan_tick_arm()
            self.deps.changed("accessories.pair")

    def _scan_stop(self) -> None:
        self._scan_left = 0.0
        if self._scan_timer is not None:
            self.deps.scheduler.cancel(self._scan_timer)
            self._scan_timer = None
        path, self._scan_adapter = self._scan_adapter, None
        if path is None:
            adapter = self.bt_state()["adapter"]
            path = adapter["path"] if adapter else None
        if path:
            try:
                self._bluez().stop_discovery(path)
            except Exception:  # noqa: BLE001
                log.exception("StopDiscovery")
        self._cache.drop()

    def _pair(self, mac: str):
        d = self._device(mac)
        if not d["is_gamepad"]:
            raise SettingsError("Only controllers can be paired here.")
        try:
            self._bluez().pair(d["path"])     # blocks for up to about 45 s
        except bluez.BluezError as e:
            self._cache.drop()
            raise SettingsError(e.message) from None
        self._scan_stop()
        return {"message": f"“{d['name']}” was paired.", "page": "accessories.bluetooth"}

    # --- Kabel-Kopplung (E78) -------------------------------------------------------------

    def cable_pair(self, pad: dict) -> str:
        """A DualSense is plugged in via USB (input service; worker thread): register this PC as its
        Bluetooth counterpart. pad = {id: MAC per kernel, name, hidraw: /dev/hidrawN}.
        Returns the outcome for the log: off, ignored, no-bluetooth, no-hidraw, unreadable,
        already, paired."""
        mac = str(pad.get("id") or "").upper()
        if not self.deps.config.get("input.cable_pair", True):
            return "off"
        if mac in self._cable_ignored:
            return "ignored"
        adapter = self.bt_state()["adapter"]
        if adapter is None or not adapter["powered"] or not ds_pairing.valid_mac(adapter["address"]):
            log.info("Cable pairing %s: Bluetooth is off or missing", mac or "?")
            return "no-bluetooth"
        opener = self.deps.extra.get("hidraw_open")
        if opener is None:
            if test_mode():
                return "no-hidraw"              # test run: never write to a real pad
            opener = ds_pairing.Hidraw
        node = str(pad.get("hidraw") or "")
        try:
            dev = opener(node)
        except OSError as e:
            log.info("Cable pairing %s: %s cannot be opened: %s", mac or "?", node or "no hidraw", e)
            return "no-hidraw"
        try:
            res = ds_pairing.pair_over_cable(dev, adapter["address"])
        finally:
            dev.close()
        status = res["status"]
        log.info("Cable pairing %s: %s (counterpart before %s)%s", res.get("pad") or mac, status,
                 res.get("host") or "?", f" {res['error']}" if res.get("error") else "")
        if status == "ignored":
            self._cable_ignored.add(mac)
        elif status == "paired":
            self.deps.notify("Controller paired", "Unplug the cable and press the PS button.", "gamepad")
            self._cable_left[res["pad"]] = float(CABLE_WATCH_SECONDS)
            self._cable_watch(res["pad"])
        return status

    def _cable_watch(self, mac: str) -> None:
        self.deps.scheduler.later(CABLE_POLL, lambda: self.deps.scheduler.background(lambda: self._cable_check(mac)))

    def _cable_check(self, mac: str) -> None:
        """Worker thread: if the pad is paired via Bluetooth, trust it; if it is connected, done."""
        self._cache.drop()
        d = next((d for d in self.bt_state()["devices"] if d["mac"] == mac), None)
        if d is not None and d["paired"] and not d["trusted"]:
            try:
                self._write(bluez.cmd_set_trusted(d["path"]), "Couldn't trust the device.")
                log.info("Cable pairing %s: registered as trusted", mac)
            except (SettingsError, bluez.BluezError):
                pass
        if d is not None and d["paired"] and d["connected"]:
            log.info("Cable pairing %s: connected via Bluetooth", mac)
            self._cable_left.pop(mac, None)
            self.deps.changed("accessories.bluetooth")
            return
        left = self._cable_left.get(mac, 0.0) - CABLE_POLL
        if left > 0:
            self._cable_left[mac] = left
            self._cable_watch(mac)
        else:
            self._cable_left.pop(mac, None)
            log.info("Cable pairing %s: did not come via Bluetooth within %d s", mac, CABLE_WATCH_SECONDS)


def make_area(deps) -> AccessoriesArea:
    return AccessoriesArea(deps)
