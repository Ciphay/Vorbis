"""Area "Network": status, Wi-Fi on/off, scan for and connect to networks, test the connection.

Reading via nmcli (backends/nm.py). Writing via run_write:
    nmcli radio wifi on|off
    nmcli device wifi rescan
    nmcli -w 30 connection up uuid <uuid>          connect to a remembered network
    nmcli connection delete uuid <uuid>            remove a remembered network (Wi-Fi profiles only)
A new network (with or without a password) goes through libnm (nm.wifi_connect), so that neither password
nor SSID appear on a command line; in test mode this is only logged.
Measure speed (E111, lifts the exclusion from finding 9): backends/speedtest.py in its own
thread, cancellable; not while downloads or installations are running; result in
<state>/speedtest.json. In test mode only against a local server (COUCH_SPEEDTEST_URL).
"""
from __future__ import annotations

import logging
import socket
import threading
import time

from . import rows as R
from .backends import TtlCache, log_write, nm, speedtest, test_mode
from .rows import AREA_ORDER, Page, SettingsError

log = logging.getLogger("couch.settings.network")

# E111: measure speed
SPEED_HINT = "Downloads up to 250 MB from speed.cloudflare.com, about 10 seconds. Nothing is uploaded."
SPEED_BUSY = "Downloads or installations are running. Measure afterwards, or the result won't be accurate."
SPEED_RUNNING = "Measuring … %d %%"
SPEED_TEST_MODE = "Not available in test mode"
SPEED_REFRESH_S = 1.0               # how often the page redraws the progress (not per percent)

_CONNECTIVITY = {
    "full": "Connected",
    "limited": "Connected, no internet",
    "portal": "Network sign-in required",
    "none": "No internet",
}


def _hex(text: str) -> str:
    return text.encode("utf-8").hex()


def _unhex(code: str) -> str:
    try:
        return bytes.fromhex(code).decode("utf-8")
    except ValueError:
        raise SettingsError("This network no longer exists.") from None


def _probe_internet() -> bool:
    """Fallback when NetworkManager does not check reachability: a TCP connection."""
    try:
        socket.create_connection(("1.1.1.1", 443), timeout=3).close()
        return True
    except OSError:
        return False


class NetworkArea:
    id = "network"
    label = "Network"
    icon = "network"
    order = AREA_ORDER["network"]

    def __init__(self, deps):
        self.deps = deps
        self._cache = TtlCache(2.0)
        # E111: running measurement, last error (memory only), last result (from storage)
        self._speed_lock = threading.Lock()
        self._speed: speedtest.Measurement | None = None
        self._speed_error = ""
        self._speed_last: dict | None = None
        self._speed_loaded = False
        self._speed_drawn = 0.0

    # --- Lesen ---------------------------------------------------------------------------

    def state(self) -> dict:
        return self._cache.get("state", lambda: nm.read_state(self.deps.run_read))

    def invalidate(self) -> None:
        """For the wiring: the network watcher reported a change, re-read."""
        self._cache.drop()

    def summary(self) -> dict:
        """For sys.state: {"state": "connected"|"limited"|"offline", "type": "ethernet"|"wifi"|None, "name"}."""
        st = self.state()
        p = st.get("primary")
        if not p:
            return {"state": "offline", "type": None, "name": ""}
        return {"state": "connected" if st["connectivity"] in ("full", "unknown") else "limited",
                "type": p["type"], "name": p["connection"]}

    def pages(self) -> list[str]:
        return ["network", "network.details", "network.wifi"]

    def page(self, page_id: str) -> Page:
        if page_id == "network":
            return Page("network", "Network", self._main_rows())
        if page_id == "network.details":
            return Page("network.details", "Connection status", self._detail_rows())
        if page_id == "network.wifi":
            return Page("network.wifi", "Wi-Fi networks", self._wifi_rows())
        raise KeyError(page_id)

    def _main_rows(self) -> list:
        st = self.state()
        if st["error"]:
            return [R.info("network.error", "The network service isn't responding.", enabled=False)]
        p = st["primary"]
        rows = []
        if p:
            rows.append(R.info("network.status", "Connection status", _CONNECTIVITY.get(st["connectivity"], "Connected")))
            rows.append(R.info("network.type", "Connection type", "Wi-Fi" if p["type"] == "wifi" else "Wired (LAN)"))
            rows.append(R.info("network.name", "Network", p["connection"]))
            rows.append(R.info("network.ip", "IP address", (p["ip4"][0].split("/")[0] if p["ip4"] else "None")))
            rows.append(R.link("network.details-page", "View connection status", "network.details"))
        else:
            rows.append(R.info("network.status", "Connection status", "Not connected"))
        rows.append(R.action("network.test", "Test internet connection",
                             hint="Checks whether the internet is reachable."))
        rows += self._speed_rows()
        if st["wifi_device"] is None:
            rows.append(R.toggle("network.wifi", "Wi-Fi", False, enabled=False, note="No Wi-Fi adapter"))
        elif not st["wifi_hw"]:
            rows.append(R.toggle("network.wifi", "Wi-Fi", False, enabled=False, note="Turned off on the device"))
        else:
            rows.append(R.toggle("network.wifi", "Wi-Fi", st["wifi"]))
            wifi_dev = next((d for d in st["devices"] if d["type"] == "wifi"), None)
            rows.append(R.link("network.wifi-page", "Set up Wi-Fi network", "network.wifi", enabled=st["wifi"],
                               note=(wifi_dev["connection"] if wifi_dev and wifi_dev["connected"] else "")
                               if st["wifi"] else "Wi-Fi is off"))
        return rows

    def _detail_rows(self) -> list:
        st = self.state()
        p = st.get("primary")
        if not p:
            return [R.info("network.d.status", "Connection status", "Not connected")]
        rows = [
            R.info("network.d.status", "Internet", _CONNECTIVITY.get(st["connectivity"], "Unknown")),
            R.info("network.d.type", "Connection type", "Wi-Fi" if p["type"] == "wifi" else "Wired (LAN)"),
            R.info("network.d.name", "Network", p["connection"]),
            R.info("network.d.ip", "IP address", ", ".join(p["ip4"]) or "None"),
            R.info("network.d.gateway", "Default gateway", p["gateway"] or "None"),
            R.info("network.d.dns", "DNS", ", ".join(p["dns"]) or "None"),
            R.info("network.d.mac", "MAC address", p["hwaddr"]),
        ]
        if p["speed"]:
            rows.append(R.info("network.d.speed", "Connection speed", p["speed"].replace("Mb/s", "Mbit/s")))
        return rows

    def _wifi_rows(self) -> list:
        st = self.state()
        if st["error"] or st["wifi_device"] is None:
            return [R.info("network.wifi.none", "No Wi-Fi adapter found.", enabled=False)]
        if not st["wifi"]:
            return [R.info("network.wifi.off", "Wi-Fi is turned off.", enabled=False,
                           hint="Turn on Wi-Fi under Network to search for networks.")]
        saved = nm.read_saved_wifi(self.deps.run_read)
        by_name = {c["name"]: c for c in saved}
        rows = [R.action("network.wifi.scan", "Search for networks")]
        aps = nm.read_wifi_list(self.deps.run_read)
        if not aps:
            rows.append(R.info("network.wifi.empty", "No networks found.", enabled=False))
        for ap in aps:
            strength = f"Signal {ap['signal']} %"
            known = by_name.get(ap["ssid"])
            if ap["in_use"]:
                rows.append(R.info(f"network.wifi.ap:{_hex(ap['ssid'])}", ap["ssid"], "Connected", note=strength))
            elif known:
                rows.append(R.action(f"network.wifi.up:{known['uuid']}", ap["ssid"], note=f"Saved · {strength}"))
            elif ap["enterprise"]:
                rows.append(R.info(f"network.wifi.ap:{_hex(ap['ssid'])}", ap["ssid"], enabled=False,
                                   note="Not supported", hint="Networks with user login (802.1X) aren't supported here."))
            elif ap["secured"]:
                rows.append(R.text(f"network.wifi.connect:{_hex(ap['ssid'])}", ap["ssid"], "", secret=True,
                                   note=f"Secured · {strength}", hint="Enter the password to connect."))
            else:
                rows.append(R.action(f"network.wifi.open:{_hex(ap['ssid'])}", ap["ssid"], note=f"Open · {strength}"))
        for c in saved:
            rows.append(R.confirm_action(
                f"network.wifi.forget:{c['uuid']}", f"Remove saved network: {c['name']}",
                title=f"Remove “{c['name']}”?",
                text="The password will be deleted. You can set up the network again later.",
                ok="Remove"))
        return rows

    # --- Schreiben -----------------------------------------------------------------------

    def _write(self, argv: list[str], failure: str, timeout: float = 30) -> None:
        rc, _out, err = self.deps.run_write(argv, timeout=timeout)
        self._cache.drop()
        if rc != 0:
            log.warning("%s: rc=%s %s", " ".join(argv[:6]), rc, (err or "").strip())
            raise SettingsError(failure)

    def _connect_new(self, ssid: str, password: str | None) -> dict:
        ap = next((a for a in nm.read_wifi_list(self.deps.run_read) if a["ssid"] == ssid), None)
        if ap is None:
            raise SettingsError("This network is no longer in range.")
        if ap["enterprise"]:
            raise SettingsError("Networks with user login aren't supported.")
        if ap["secured"]:
            password = password or ""
            if not (8 <= len(password) <= 63 or (len(password) == 64 and all(c in "0123456789abcdefABCDEF" for c in password))):
                raise SettingsError("The password must be 8 to 63 characters long.")
        else:
            password = None
        fn = self.deps.extra.get("wifi_connect")
        if fn is not None:
            ok, message = fn(ssid, password, ap["security"])
        elif test_mode():
            # Test mode: change nothing on the network. The password is deliberately not in the log.
            log_write(self.deps.paths, f"nm wifi-connect ssid={ssid!r} security={ap['security']!r}")
            ok, message = True, ""
        else:
            ok, message = nm.wifi_connect(ssid, password, ap["security"])
        self._cache.drop()
        if not ok:
            raise SettingsError(message or "Connection failed.")
        return {"message": f"Connected to “{ssid}”.", "refresh": True}

    def set(self, row_id: str, value):
        if row_id == "network.wifi":
            self._write(["nmcli", "radio", "wifi", "on" if value else "off"],
                        "Couldn't switch Wi-Fi.")
            return {"refresh": True}
        if row_id.startswith("network.wifi.connect:"):
            return self._connect_new(_unhex(row_id.split(":", 1)[1]), str(value or ""))
        raise SettingsError("This setting doesn't exist.")

    def action(self, row_id: str, value=None):
        if row_id == "network.test":
            return {"message": self._test(), "refresh": True}
        if row_id == "network.speed":
            return self._speed_action()
        if row_id == "network.wifi.scan":
            self._write(["nmcli", "device", "wifi", "rescan"], "Couldn't start the search.")
            # The results take a few seconds; then have the page redraw.
            self.deps.scheduler.later(4.0, lambda: (self._cache.drop(), self.deps.changed("network.wifi")))
            return {"message": "Searching for networks…"}
        head, _, arg = row_id.partition(":")
        if head == "network.wifi.connect":
            return self._connect_new(_unhex(arg), str(value or ""))
        if head == "network.wifi.open":
            return self._connect_new(_unhex(arg), None)
        if head in ("network.wifi.up", "network.wifi.forget"):
            # Only Wi-Fi profiles that really exist: never touch a wired profile.
            known = next((c for c in nm.read_saved_wifi(self.deps.run_read) if c["uuid"] == arg), None)
            if known is None:
                raise SettingsError("This network is no longer saved.")
            if head == "network.wifi.up":
                self._write(["nmcli", "-w", "30", "connection", "up", "uuid", arg],
                            "Connection failed.", timeout=40)
                return {"message": f"Connected to “{known['name']}”.", "refresh": True}
            self._write(["nmcli", "connection", "delete", "uuid", arg], "Couldn't remove the network.")
            return {"message": f"“{known['name']}” was removed.", "refresh": True}
        raise SettingsError("This action doesn't exist.")

    # --- Speed (E111) --------------------------------------------------------

    def _last_speed(self) -> dict | None:
        with self._speed_lock:
            if not self._speed_loaded:
                self._speed_loaded = True
                self._speed_last = speedtest.load(self.deps.paths.state_dir)
            return self._speed_last

    def _speed_rows(self) -> list:
        with self._speed_lock:
            run, error = self._speed, self._speed_error
        if run is not None:
            # same line: Cross cancels, the focus stays put
            return [R.action("network.speed", "Cancel", note=SPEED_RUNNING % run.percent, hint=SPEED_HINT)]
        if speedtest.target() is None:
            rows = [R.action("network.speed", "Test speed", enabled=False, note=SPEED_TEST_MODE,
                             hint=SPEED_HINT)]
        else:
            rows = [R.action("network.speed", "Test speed", note=error, hint=SPEED_HINT)]
        last = self._last_speed()
        if last:
            rows += [R.info("network.speed.down", "Download", speedtest.mbps_text(last["down_mbps"])),
                     R.info("network.speed.ping", "Response time", speedtest.ping_text(last["ping_ms"])),
                     R.info("network.speed.at", "Measured", speedtest.when_text(last["at"]))]
        return rows

    def _transfers(self) -> list[str]:
        """What would distort a measurement: the wiring's busy_checks (installations,
        store downloads, Proton, setup …) and browser downloads. Open games do not count
        (they are paused while the settings are open). Without wiring (tests):
        deps.extra["busy"]."""
        extra = self.deps.extra
        busy, main = R.late_part(extra, "busy", log), R.late_part(extra, "main", log)
        if callable(busy) and callable(getattr(main, "call", None)):
            reasons = list(main.call(busy) or [])
        else:
            fn = extra.get("busy")
            reasons = list(fn() or []) if callable(fn) else []
        app = R.late_part(extra, "app", log)
        state = getattr(app, "state", None)
        downloads = state.value("downloads") if callable(getattr(state, "value", None)) else None
        if any(isinstance(d, dict) and d.get("state") in ("running", "queued") for d in downloads or []):
            reasons.append("A download is running.")
        return [str(r) for r in reasons if r]

    def _speed_action(self) -> dict:
        with self._speed_lock:
            run = self._speed
            if run is not None:
                self._speed = None
                run.cancel()
                log.info("Speed test: cancelled")
                return {"message": "Speed test canceled.", "refresh": True}
        found = speedtest.target()
        if found is None:
            raise SettingsError(SPEED_TEST_MODE + ".")
        reasons = self._transfers()
        if reasons:
            log.info("Speed test rejected: %s", " | ".join(reasons))
            raise SettingsError(SPEED_BUSY)
        holder: dict = {}

        def progress(_percent: int) -> None:
            now = time.monotonic()
            with self._speed_lock:
                if self._speed is not holder.get("run") or now - self._speed_drawn < SPEED_REFRESH_S:
                    return
                self._speed_drawn = now
            self.deps.changed("network")

        def done(result: dict) -> None:
            with self._speed_lock:
                if self._speed is not holder.get("run"):
                    return                      # cancelled or replaced by a new measurement
                self._speed = None
                if result.get("ok"):
                    self._speed_last = {k: result.get(k) for k in ("down_mbps", "ping_ms", "at")}
                    self._speed_loaded = True
                    self._speed_error = ""
                elif not result.get("cancelled"):
                    self._speed_error = str(result.get("message") or speedtest.TEXT_UNREACHABLE)
            if result.get("ok"):
                try:
                    speedtest.save(self.deps.paths.state_dir, result)
                except OSError as e:
                    log.warning("speedtest.json not writable: %s", e)
            self.deps.changed("network")

        run = speedtest.Measurement(*found, on_progress=progress, on_done=done)
        holder["run"] = run
        with self._speed_lock:
            if self._speed is not None:
                return {"refresh": True}        # pressed at the same time: it is already measuring
            self._speed = run
            self._speed_error = ""
            self._speed_drawn = time.monotonic()
        run.start()
        return {"refresh": True}

    def _test(self) -> str:
        self._cache.drop()
        st = self.state()
        if st["error"] or not st["primary"]:
            return "Not connected to a network."
        word = nm.check_connectivity(self.deps.run_read)
        if word == "unknown":
            probe = self.deps.extra.get("internet_probe") or _probe_internet
            word = "full" if probe() else "none"
        self._cache.drop()
        if word == "full":
            return "Internet connection: successful."
        if word == "portal":
            return "The network requires you to sign in using the browser."
        return "Connected to the network, but the internet can't be reached."


def make_area(deps) -> NetworkArea:
    return NetworkArea(deps)
