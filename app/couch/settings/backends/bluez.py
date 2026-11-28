"""BlueZ over D-Bus: read adapters and devices, pair controllers.

Reading: ObjectManager.GetManagedObjects (under 3 ms). Simple writes (Bluetooth on/off,
disconnect, remove) are busctl commands that the accessories area sends through run_write
(cmd_*). Only pairing needs its own connection to the bus: the agent must live in our
process, and the discovery belongs to whoever started it. These paths live in GioBluez
and are replaced by DryBluez in dry-run mode.
"""
from __future__ import annotations

import glob
import logging
import os
import re
import time

log = logging.getLogger("couch.settings.bluez")

BUS_NAME = "org.bluez"
AGENT_PATH = "/de/couch/agent"
_DEVICE_PATH = re.compile(r"^/org/bluez/hci\d+/dev_[0-9A-F]{2}(_[0-9A-F]{2}){5}$")
_ADAPTER_PATH = re.compile(r"^/org/bluez/hci\d+$")
_MAC = re.compile(r"([0-9a-f]{2}(?::[0-9a-f]{2}){5})$", re.I)

AGENT_XML = """<node><interface name="org.bluez.Agent1">
<method name="Release"/>
<method name="RequestPinCode"><arg type="o" direction="in"/><arg type="s" direction="out"/></method>
<method name="DisplayPinCode"><arg type="o" direction="in"/><arg type="s" direction="in"/></method>
<method name="RequestPasskey"><arg type="o" direction="in"/><arg type="u" direction="out"/></method>
<method name="DisplayPasskey"><arg type="o" direction="in"/><arg type="u" direction="in"/><arg type="q" direction="in"/></method>
<method name="RequestConfirmation"><arg type="o" direction="in"/><arg type="u" direction="in"/></method>
<method name="RequestAuthorization"><arg type="o" direction="in"/></method>
<method name="AuthorizeService"><arg type="o" direction="in"/><arg type="s" direction="in"/></method>
<method name="Cancel"/>
</interface></node>"""


class BluezError(Exception):
    """Error with a German sentence for the UI."""

    def __init__(self, message: str, detail: str = ""):
        super().__init__(message)
        self.message = message
        self.detail = detail


def valid_device_path(path: str) -> bool:
    return bool(_DEVICE_PATH.match(str(path)))


def valid_adapter_path(path: str) -> bool:
    return bool(_ADAPTER_PATH.match(str(path)))


# --- Lesen ------------------------------------------------------------------------------------

def battery_levels(sys_root: str = "/sys/class/power_supply") -> dict[str, dict]:
    """Battery levels by MAC (uppercase). hid_playstation creates
    ps-controller-battery-<mac>; BlueZ' Battery1 does not exist for the DualSense."""
    out: dict[str, dict] = {}
    for p in glob.glob(os.path.join(sys_root, "*")):
        ue: dict[str, str] = {}
        try:
            with open(os.path.join(p, "uevent"), encoding="utf-8", errors="replace") as f:
                for line in f:
                    k, _, v = line.strip().partition("=")
                    ue[k] = v
        except OSError:
            continue
        if ue.get("POWER_SUPPLY_SCOPE") != "Device":
            continue
        m = _MAC.search(os.path.basename(p))
        try:
            percent = int(ue["POWER_SUPPLY_CAPACITY"])
        except (KeyError, ValueError):
            continue
        if m:
            out[m.group(1).upper()] = {"percent": max(0, min(100, percent)),
                                       "status": ue.get("POWER_SUPPLY_STATUS", "")}
    return out


def parse_objects(objs: dict, batteries: dict | None = None, prefer: str = "") -> dict:
    """Aus GetManagedObjects: {"adapter": {...}|None, "adapters": [...], "devices": [...]}.
    Broken entries are dropped. Several adapters (2026-10-21: TP-Link dongle next to the Intel chip):
    prefer (address, input.bt_adapter) applies if it exists; otherwise the adapter with a
    paired controller, otherwise the first powered-on one, otherwise the first."""
    batteries = batteries or {}
    adapters, devices = [], []
    if not isinstance(objs, dict):
        return {"adapter": None, "adapters": [], "devices": []}
    for path in sorted(objs, key=str):
        ifs = objs[path]
        if not isinstance(ifs, dict):
            continue
        a = ifs.get("org.bluez.Adapter1")
        if isinstance(a, dict) and valid_adapter_path(path):
            adapters.append({"path": str(path), "powered": bool(a.get("Powered")),
                             "discovering": bool(a.get("Discovering")),
                             "alias": str(a.get("Alias") or a.get("Name") or ""),
                             "address": str(a.get("Address") or "").upper()})
        d = ifs.get("org.bluez.Device1")
        if isinstance(d, dict) and valid_device_path(path) and d.get("Address"):
            mac = str(d["Address"]).upper()
            icon = str(d.get("Icon") or "")
            b1 = ifs.get("org.bluez.Battery1")
            batt = batteries.get(mac) or {}
            percent = batt.get("percent")
            if isinstance(b1, dict) and isinstance(b1.get("Percentage"), int):
                percent = int(b1["Percentage"])
            rssi = d.get("RSSI")
            devices.append({
                "path": str(path), "mac": mac,
                "name": str(d.get("Alias") or d.get("Name") or mac),
                "named": bool(d.get("Name") or d.get("Alias") and d.get("Alias") != mac.replace(":", "-")),
                "icon": icon, "paired": bool(d.get("Paired")), "trusted": bool(d.get("Trusted")),
                "connected": bool(d.get("Connected")),
                "is_gamepad": icon == "input-gaming",
                "rssi": int(rssi) if isinstance(rssi, int) else None,
                "battery": percent, "charging": batt.get("status") == "Charging",
                "adapter": str(d.get("Adapter") or os.path.dirname(str(path)))})
    devices.sort(key=lambda x: (not x["connected"], x["name"].casefold(), x["mac"]))
    return {"adapter": pick_adapter(adapters, devices, prefer), "adapters": adapters, "devices": devices}


def pick_adapter(adapters: list, devices: list, prefer: str = "") -> dict | None:
    want = str(prefer or "").upper()
    with_pad = {d["adapter"] for d in devices if d["paired"] and d["is_gamepad"]}
    return (next((a for a in adapters if want and a["address"] == want), None)
            or next((a for a in adapters if a["path"] in with_pad), None)
            or next((a for a in adapters if a["powered"]), None)
            or (adapters[0] if adapters else None))


_VENDORS = {"8087": "Intel", "0bda": "Realtek", "37ad": "TP-Link", "2357": "TP-Link", "0a12": "CSR",
            "0b05": "ASUS", "13d3": "AzureWave", "0489": "Foxconn", "0cf3": "Qualcomm", "050d": "Belkin"}


def adapter_label(path: str, sys_root: str = "/sys") -> str:
    """"TP-Link Bluetooth USB Adapter" or "Intel Bluetooth": name of the USB device under
    /sys/class/bluetooth/<hciN> (without a name of its own from the manufacturers); empty if unknown."""
    dev = os.path.join(sys_root, "class", "bluetooth", os.path.basename(str(path)), "device")
    d = os.path.realpath(dev) if os.path.exists(dev) else ""
    while d and d not in ("/", os.path.realpath(sys_root)):
        if os.path.isfile(os.path.join(d, "idVendor")):         # the USB device itself, not the hub
            def read(name: str) -> str:
                try:
                    with open(os.path.join(d, name), encoding="utf-8", errors="replace") as fh:
                        return fh.read().strip()
                except OSError:
                    return ""
            vendor = _VENDORS.get(read("idVendor"), "")
            return read("product") or (vendor + " Bluetooth" if vendor else "")
        d = os.path.dirname(d)
    return ""


# --- einfache Schreibwege als Befehle (laufen durch run_write) ----------------------------------

def cmd_set_powered(adapter_path: str, on: bool) -> list[str]:
    if not valid_adapter_path(adapter_path):
        raise BluezError("No Bluetooth adapter found.")
    return ["busctl", "--system", "set-property", BUS_NAME, adapter_path, "org.bluez.Adapter1",
            "Powered", "b", "true" if on else "false"]


def cmd_disconnect(device_path: str) -> list[str]:
    if not valid_device_path(device_path):
        raise BluezError("This device no longer exists.")
    return ["busctl", "--system", "call", BUS_NAME, device_path, "org.bluez.Device1", "Disconnect"]


def cmd_set_trusted(device_path: str) -> list[str]:
    if not valid_device_path(device_path):
        raise BluezError("This device no longer exists.")
    return ["busctl", "--system", "set-property", BUS_NAME, device_path, "org.bluez.Device1",
            "Trusted", "b", "true"]


def cmd_remove(adapter_path: str, device_path: str) -> list[str]:
    if not valid_adapter_path(adapter_path) or not valid_device_path(device_path):
        raise BluezError("This device no longer exists.")
    return ["busctl", "--system", "call", BUS_NAME, adapter_path, "org.bluez.Adapter1",
            "RemoveDevice", "o", device_path]


# --- Koppeln ------------------------------------------------------------------------------------

_PAIR_ERRORS = {
    "org.bluez.Error.AuthenticationFailed": "Pairing failed. Put the controller into pairing mode again.",
    "org.bluez.Error.AuthenticationCanceled": "Pairing was canceled.",
    "org.bluez.Error.AuthenticationRejected": "The controller rejected the pairing.",
    "org.bluez.Error.AuthenticationTimeout": "The controller didn't respond.",
    "org.bluez.Error.ConnectionAttemptFailed": "The controller can't be reached. Is it still in pairing mode?",
    "org.bluez.Error.InProgress": "Pairing is already in progress.",
    "org.bluez.Error.NotReady": "Bluetooth is turned off.",
}


class GioBluez:
    """Real connection to BlueZ via Gio. All methods block; pair() runs in its own
    GLib context (needs no main loop, belongs in a thread).

    connection: for tests only (private bus with a BlueZ stand-in); otherwise the system bus.
    """

    def __init__(self, connection=None, bus_name: str = BUS_NAME):
        self._conn = connection
        self._name = bus_name

    def _c(self):
        if self._conn is None:
            from gi.repository import Gio
            self._conn = Gio.bus_get_sync(Gio.BusType.SYSTEM, None)
        return self._conn

    def _call(self, path: str, iface: str, method: str, params=None, reply=None, timeout_ms: int = 5000):
        from gi.repository import Gio, GLib
        return self._c().call_sync(self._name, path, iface, method, params,
                                   GLib.VariantType(reply) if reply else None,
                                   Gio.DBusCallFlags.NONE, timeout_ms, None)

    # Lesen
    def managed_objects(self) -> dict:
        r = self._call("/", "org.freedesktop.DBus.ObjectManager", "GetManagedObjects",
                       reply="(a{oa{sa{sv}}})", timeout_ms=3000)
        return r.unpack()[0]

    # SCHREIBT
    def start_discovery(self, adapter_path: str) -> None:
        """Start discovery. It runs until stop_discovery arrives or our bus connection ends."""
        from gi.repository import GLib
        try:
            # Classic and LE: a DualSense is classic, but Xbox, 8BitDo and other pads advertise over LE. LE beacons do not fill the list:
            # only devices BlueZ gives the "input-gaming" icon (class of device or appearance) are shown (parse_objects, is_gamepad).
            self._call(adapter_path, "org.bluez.Adapter1", "SetDiscoveryFilter",
                       GLib.Variant("(a{sv})", ({"Transport": GLib.Variant("s", "auto")},)))
            self._call(adapter_path, "org.bluez.Adapter1", "StartDiscovery")
        except GLib.Error as e:
            if "InProgress" in (e.message or ""):
                return
            raise self._error(e, "Couldn't start the search.") from None

    # SCHREIBT
    def stop_discovery(self, adapter_path: str) -> None:
        from gi.repository import GLib
        try:
            self._call(adapter_path, "org.bluez.Adapter1", "StopDiscovery")
        except GLib.Error:
            pass     # did not run (any more): no error

    # SCHREIBT
    def pair(self, device_path: str, timeout: float = 45.0) -> None:
        """Pair, trust, connect. Raises BluezError with a German sentence.

        Own agent "NoInputNoOutput": in game mode no desktop agent runs, and the
        DualSense pairs without a PIN. The agent only nods through the device that is being paired right now.
        Trusted=true is mandatory: without it the pad may not reconnect by itself later.
        """
        from gi.repository import Gio, GLib
        conn = self._c()
        ctx = GLib.MainContext.new()
        ctx.push_thread_default()      # agent calls and answers end up in this context
        reg_id = 0
        registered = False
        try:
            node = Gio.DBusNodeInfo.new_for_xml(AGENT_XML)
            reg_id = conn.register_object(AGENT_PATH, node.interfaces[0],
                                          lambda *a: self._agent_call(device_path, *a), None, None)
            self._call("/org/bluez", "org.bluez.AgentManager1", "RegisterAgent",
                       GLib.Variant("(os)", (AGENT_PATH, "NoInputNoOutput")))
            registered = True
            try:
                self._call_wait(ctx, device_path, "org.bluez.Device1", "Pair", None, timeout)
            except GLib.Error as e:
                if Gio.DBusError.get_remote_error(e) != "org.bluez.Error.AlreadyExists":
                    raise
            self._call(device_path, "org.freedesktop.DBus.Properties", "Set",
                       GLib.Variant("(ssv)", ("org.bluez.Device1", "Trusted", GLib.Variant("b", True))))
            try:
                self._call_wait(ctx, device_path, "org.bluez.Device1", "Connect", None, 20.0)
            except GLib.Error as e:
                # It is paired; the pad can connect by itself afterwards (PS button).
                log.info("Connect after pairing: %s", e.message)
        except GLib.Error as e:
            raise self._error(e, "Pairing failed.") from None
        finally:
            if registered:
                try:
                    self._call("/org/bluez", "org.bluez.AgentManager1", "UnregisterAgent",
                               GLib.Variant("(o)", (AGENT_PATH,)))
                except GLib.Error:
                    pass
            if reg_id:
                conn.unregister_object(reg_id)
            ctx.pop_thread_default()

    def _call_wait(self, ctx, path: str, iface: str, method: str, params, timeout: float) -> None:
        """Call asynchronously and spin the own context so the agent can answer in the meantime."""
        from gi.repository import Gio, GLib
        box: dict = {}

        def done(conn, res):
            try:
                conn.call_finish(res)
                box["ok"] = True
            except GLib.Error as e:
                box["error"] = e

        self._c().call(self._name, path, iface, method, params, None, Gio.DBusCallFlags.NONE,
                       int(timeout * 1000), None, done)
        tick = GLib.timeout_source_new(200)
        tick.set_callback(lambda *_: True)
        tick.attach(ctx)
        try:
            deadline = time.monotonic() + timeout + 2
            while not box and time.monotonic() < deadline:
                ctx.iteration(True)
        finally:
            tick.destroy()
        if "error" in box:
            raise box["error"]
        if not box:
            raise BluezError("The controller didn't respond.")

    @staticmethod
    def _agent_call(target, _conn, _sender, _path, _iface, method, params, invocation) -> None:
        args = params.unpack() if params is not None else ()
        if method in ("Release", "Cancel", "DisplayPinCode", "DisplayPasskey"):
            invocation.return_value(None)
        elif method in ("RequestConfirmation", "RequestAuthorization", "AuthorizeService") \
                and args and args[0] == target:
            invocation.return_value(None)
        else:
            # PIN prompts and foreign devices: reject. Nothing here ever asks for input.
            invocation.return_dbus_error("org.bluez.Error.Rejected", "rejected")

    @staticmethod
    def _error(e, fallback: str) -> BluezError:
        from gi.repository import Gio
        name = Gio.DBusError.get_remote_error(e) or ""
        return BluezError(_PAIR_ERRORS.get(name, fallback), f"{name} {e.message}".strip())


class DryBluez:
    """Dry-run mode: reads like the original, never writes. Write attempts are listed in writes.log."""

    def __init__(self, inner, record):
        self._inner = inner
        self._record = record          # fn(text)

    def managed_objects(self) -> dict:
        return self._inner.managed_objects()

    def start_discovery(self, adapter_path: str) -> None:
        self._record(f"bluez StartDiscovery {adapter_path}")

    def stop_discovery(self, adapter_path: str) -> None:
        self._record(f"bluez StopDiscovery {adapter_path}")

    def pair(self, device_path: str, timeout: float = 45.0) -> None:
        self._record(f"bluez Pair+Trust+Connect {device_path}")
