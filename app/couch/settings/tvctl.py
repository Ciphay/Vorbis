"""Settings › Screen and video › Control the TV (E142).

No section of its own (a new category would shift the counted photos, E141): the display section shows the row
"Control TV" at the end of its page and routes all pages and rows under display.tvctl here.

  display.tvctl          "Control TV over the network" (tv.enabled, default off); when on: TV,
                         "Pair TV", once paired also "Detect inputs more precisely (optional)", the PC's input,
                         "Turn TV off on standby and shutdown" (tv.off_with_pc), "On wake-up
                         turn TV on and switch to the PC" (tv.wake_with_pc), network standby,
                         "Forget pairing"
  display.tvctl.pair     Search on the home network (only when on), one row per find, "Search again", "Enter address"
  display.tvctl.code     Enter the code from the TV, "Request new code"
  display.tvctl.inputs   ADB explained in three steps, "Detect now", the inputs found

What the core plugs in: deps.extra["late"]("tv_part") -> wiring_tv.TvPart (status, discover, pick, pick_address,
submit_code, new_code, learn_inputs, forget; all blocking, errors as TvError with a sentence). Without the part the
row does not exist. The switches take effect via the tv.* keys (the part watches them).
"""
from __future__ import annotations

import logging

from .. import tv
from ..tv import keys as tv_keys
from ..tv import net as tv_net
from .rows import (Page, SettingsError, action, confirm_action, info, late_part, link, message_of, option, select,
                   text, toggle)

log = logging.getLogger("couch.settings.tvctl")

PAGE = "display.tvctl"
PAGE_PAIR = "display.tvctl.pair"
PAGE_CODE = "display.tvctl.code"
PAGE_INPUTS = "display.tvctl.inputs"
PAGES = [PAGE, PAGE_PAIR, PAGE_CODE, PAGE_INPUTS]

ROW_ENABLED = "display.tvctl.enabled"
ROW_OFF = "display.tvctl.off"
ROW_WAKE = "display.tvctl.wake"
ROW_FORGET = "display.tvctl.forget"
ROW_PICK = "display.tvctl.pair.pick:"
ROW_SEARCH = "display.tvctl.pair.search"
ROW_ADDRESS = "display.tvctl.pair.address"
ROW_CODE = "display.tvctl.code.enter"
ROW_CODE_NEW = "display.tvctl.code.new"
ROW_READ = "display.tvctl.inputs.read"
KEYS = {ROW_ENABLED: "tv.enabled", ROW_OFF: "tv.off_with_pc", ROW_WAKE: "tv.wake_with_pc"}

OFF_LABELS = {"never": "Never", "pc": "Only when it shows the PC", "always": "Always"}
HINT_ENABLED = ("Volume, input and power-off of the TV over the home network, in the Control Center under “TV”. "
                "Only works with TVs running Google TV or Android TV. Off: Vorbis OS never talks to the TV and "
                "doesn't look for it either.")
HINT_PAIR = ("The TV must be on and in the same home network as the PC. If it doesn't know this PC yet, it shows a"
             " code that you then enter here.")
HINT_INPUTS = ("Without it, Vorbis OS switches with the HDMI 1 to 4 keys, which some TVs ignore, and doesn't know "
               "which input is active. With network debugging on the TV it knows the inputs including the names of"
               " the devices on them and switches reliably.")
HINT_OFF = ("“Only when it shows the PC” needs “Detect inputs precisely”. “Always” also turns it off while another"
            " device is showing. Waits three seconds at most; sleep happens either way.")
HINT_WAKE = ("After sleep and after the PC is turned on (not on every restart of Vorbis OS): wakes the TV over the"
             " network and switches to the PC's input.")
HINT_STANDBY = ("For Vorbis OS to reach the TV in standby and wake it up, “Network standby” must be on in the TV's"
                " settings (depending on the maker also called “Wake on LAN”, “Turn on via network” or “Quick "
                "start”).")
HINT_FORGET = "After that, Vorbis OS no longer controls the TV until you pair it again."
HINT_ADDRESS = ("If the TV isn't found: its IP address from its network settings (four numbers with dots) or its "
                "name on the network.")
STEPS = [
    ("display.tvctl.inputs.step1", "1. Unlock developer options",
     "On the TV, go to Settings › System › About and press “Build” (Android TV OS build) seven times."),
    ("display.tvctl.inputs.step2", "2. Turn on network debugging",
     "In Settings › System › Developer options, turn on “Network debugging” (depending on the device also “ADB "
     "debugging” or “USB debugging”)."),
    ("display.tvctl.inputs.step3", "3. Confirm on the TV",
     "Then choose “Detect now” here and confirm “Allow debugging?” on the TV, ideally with “Always allow from this"
     " computer”."),
]
HINT_READ = ("Vorbis OS then only reads the list of inputs, the names of the devices on them and which input is "
             "active right now (that's the PC's), and switches inputs. Nothing else.")
TEXT_SWITCH_ON = "Turn on “Control the TV over the network” first."
TEXT_UNAVAILABLE = "That's not available right now."


def owns(ident: str) -> bool:
    return ident == PAGE or ident.startswith(PAGE + ".")


def _error(e: Exception) -> SettingsError:
    return SettingsError(message_of(e) or "That didn't work.")


def _call(fn):
    """One call to the part (blocking); every error becomes a SettingsError with the TvError's sentence."""
    try:
        return fn()
    except Exception as e:  # noqa: BLE001
        raise _error(e) from None


class TvRows:
    def __init__(self, deps):
        self.deps = deps
        self.config = deps.config
        self.extra = getattr(deps, "extra", None) or {}

    def part(self):
        return late_part(self.extra, "tv_part", log)

    def _status(self) -> dict:
        part = self.part()
        try:
            return part.status() if part is not None else {}
        except Exception:  # noqa: BLE001 (display only)
            log.exception("tv_part.status()")
            return {}

    # --- the row on the "Screen and video" page -----------------------------------

    def link_row(self):
        if self.part() is None:
            return None
        st = self._status()
        if not st.get("available", True):
            note = "Not available"
        elif not tv.enabled(self.config):
            note = "Off"
        else:
            note = "Paired" if st.get("paired") else "Not paired"
        return link(PAGE, "Control the TV", PAGE, note=note,
                    hint="Volume, input and power-off over the home network (Google TV and Android TV).")

    # --- pages ---------------------------------------------------------------------------

    def page(self, page_id: str) -> Page:
        if self.part() is None:
            raise KeyError(page_id)
        if page_id == PAGE:
            return Page(PAGE, "Control the TV", self._main_rows())
        if page_id == PAGE_PAIR:
            return Page(PAGE_PAIR, "Pair TV", self._pair_rows())
        if page_id == PAGE_CODE:
            return Page(PAGE_CODE, "Enter code", self._code_rows())
        if page_id == PAGE_INPUTS:
            return Page(PAGE_INPUTS, "Detect inputs precisely", self._input_rows())
        raise KeyError(page_id)

    def _main_rows(self) -> list:
        st = self._status()
        on = tv.enabled(self.config)
        if not st.get("available", True):
            return [toggle(ROW_ENABLED, "Control the TV over the network", False, enabled=False, note="Not available",
                           hint=st.get("missing") or tv_keys.MISSING)]
        rows = [toggle(ROW_ENABLED, "Control the TV over the network", on, default=tv.DEFAULTS["tv.enabled"],
                       hint=HINT_ENABLED)]
        if not on:
            return rows
        paired = bool(st.get("paired"))
        rows.append(info("display.tvctl.status", "TV", st.get("name") if paired else "Not paired",
                         note="Paired" if paired else ""))
        rows.append(link(PAGE_PAIR, "Pair a different TV" if paired else "Pair TV", PAGE_PAIR,
                         hint=HINT_PAIR))
        if not paired:
            rows.append(info("display.tvctl.standby", "TV in standby", "", hint=HINT_STANDBY))
            return rows
        adb = bool(st.get("adb"))
        rows.append(link(PAGE_INPUTS, "Detect inputs precisely (optional)", PAGE_INPUTS,
                         note="Set up" if adb else "Not set up", hint=HINT_INPUTS))
        port, source = st.get("pc_port"), st.get("pc_from") or ""
        rows.append(info("display.tvctl.pcport", "PC's input", tv.port_label(port) if port else "Unknown",
                         note={"adb": "Detected", "edid": "From the EDID"}.get(source, ""),
                         hint="Is the PC on this input? It's detected from the video signal (CEC address) or when "
                              "detecting the inputs." if port else
                              "Vorbis OS doesn't know the PC's input. “Detect inputs precisely” finds it; until "
                              "then it doesn't switch after waking up."))
        mode = tv.off_mode(self.config)             # when on: the stored value, unknown values as the default
        rows.append(select(ROW_OFF, "Turn off the TV on sleep and shutdown", mode,
                           [option(k, OFF_LABELS[k], "Needs “Detect inputs precisely”" if k == "pc" and not adb
                                   else "") for k in tv.OFF_CHOICES],
                           default=tv.DEFAULTS["tv.off_with_pc"], hint=HINT_OFF,
                           note="Only works with “Detect inputs precisely”" if mode == "pc" and not adb else ""))
        rows.append(toggle(ROW_WAKE, "On wake-up, turn on the TV and switch to the PC",
                           self.config.get("tv.wake_with_pc", False) is True, default=tv.DEFAULTS["tv.wake_with_pc"],
                           hint=HINT_WAKE))
        rows.append(info("display.tvctl.standby", "TV in standby", "", hint=HINT_STANDBY))
        rows.append(confirm_action(ROW_FORGET, "Forget pairing", "Forget pairing?",
                                   "Vorbis OS forgets “%s”. %s" % (st.get("name") or "the TV", HINT_FORGET),
                                   ok="Forget", hint=HINT_FORGET))
        return rows

    def _found(self, force: bool = False) -> list[dict]:
        part = self.part()
        return [i for i in (_call(lambda: part.discover(force)) or []) if isinstance(i, dict) and i.get("host")]

    def _pair_rows(self) -> list:
        if not tv.enabled(self.config):
            return [info("display.tvctl.pair.off", TEXT_SWITCH_ON, enabled=False)]
        st = self._status()
        rows = [info("display.tvctl.pair.howto", "How it works", "", hint=HINT_PAIR)]
        if st.get("can_discover", True):
            found = self._found()
            for item in found:
                rows.append(action(ROW_PICK + item["host"], item.get("name") or item["host"], note=item["host"],
                                   hint="Select to pair."))
            if not found:
                rows.append(info("display.tvctl.pair.none", "No TV found.", enabled=False,
                                 hint="Is it on and in the same home network? Some routers block the search; then "
                                      "enter its address."))
            rows.append(action(ROW_SEARCH, "Search again"))
        else:
            rows.append(info("display.tvctl.pair.noavahi", "Search not available", enabled=False,
                             hint=tv_net.TEXT_NO_AVAHI))
        rows.append(text(ROW_ADDRESS, "Enter address", "", learn=False, hint=HINT_ADDRESS))
        return rows

    def _code_rows(self) -> list:
        st = self._status()
        if not st.get("pairing"):
            return [info("display.tvctl.code.none", "No pairing in progress.", enabled=False,
                         hint="Choose the TV under “Pair TV”.")]
        return [info("display.tvctl.code.howto", "The TV now shows a code", st.get("pairing_name") or "",
                     hint="6 characters made of digits and the letters A to F. Enter them below."),
                text(ROW_CODE, "Enter code", "", learn=False, hint=tv.TEXT_CODE_FORMAT),
                action(ROW_CODE_NEW, "Request a new code", hint="If the code has disappeared from the TV.")]

    def _input_rows(self) -> list:
        st = self._status()
        if not st.get("paired"):
            return [info("display.tvctl.inputs.none", "Pair the TV first.", enabled=False)]
        rows = [info(ident, label, "", hint=hint) for ident, label, hint in STEPS]
        rows.append(action(ROW_READ, "Detect again" if st.get("adb") else "Detect now", hint=HINT_READ))
        pc = st.get("pc_port")
        for p in st.get("ports") or []:
            if not isinstance(p, dict) or not isinstance(p.get("port"), int):
                continue
            note = "This PC" if p["port"] == pc else ("Not connected" if p.get("state") == "disconnected" else "")
            rows.append(info("display.tvctl.inputs.port:%d" % p["port"], tv.port_label(p["port"]),
                             str(p.get("name") or ""), note=note))
        return rows

    # --- changes ---------------------------------------------------------------------------

    def set(self, row_id: str, value):
        part = self.part()
        if part is None:
            raise SettingsError(TEXT_UNAVAILABLE)
        if row_id == ROW_ENABLED:
            if not self._status().get("available", True):
                raise SettingsError(tv_keys.MISSING)
            self.config.set("tv.enabled", bool(value))
            return {"refresh": True}
        if not tv.enabled(self.config):
            raise SettingsError(TEXT_SWITCH_ON)
        if row_id == ROW_OFF:
            if value not in tv.OFF_CHOICES:
                raise SettingsError("This choice doesn't exist.")
            self.config.set("tv.off_with_pc", value)
            if value == "pc" and not self._status().get("adb"):
                return {"refresh": True, "message": "This only takes effect once “Detect inputs precisely” is set "
                                                    "up. Until then the TV stays on."}
            return {"refresh": True}
        if row_id == ROW_WAKE:
            self.config.set("tv.wake_with_pc", bool(value))
            return {"refresh": True}
        if row_id == ROW_ADDRESS:
            return self._picked(lambda: part.pick_address(str(value or "")), str(value or "").strip())
        if row_id == ROW_CODE:
            name = _call(lambda: part.submit_code(str(value or "")))
            return {"message": "“%s” is paired." % name, "page": PAGE}
        raise SettingsError("This setting can't be changed.")

    def _picked(self, fn, name: str) -> dict:
        result = _call(fn)
        if result == "paired":
            return {"message": "“%s” is paired. The TV already knew this PC." % name, "page": PAGE}
        return {"page": PAGE_CODE}

    def action(self, row_id: str, value=None):
        part = self.part()
        if part is None:
            raise SettingsError(TEXT_UNAVAILABLE)
        if row_id == ROW_FORGET:
            _call(part.forget)
            return {"message": "The pairing is forgotten.", "refresh": True}
        if not tv.enabled(self.config):
            raise SettingsError(TEXT_SWITCH_ON)
        if row_id.startswith(ROW_PICK):
            host = row_id[len(ROW_PICK):]
            item = next((i for i in self._found() if i.get("host") == host), None)
            if item is None:
                raise SettingsError("This TV is no longer in the list. Search again.")
            name = item.get("name") or host
            return self._picked(lambda: part.pick(host, name, item.get("hostname") or ""), name)
        if row_id == ROW_SEARCH:
            self._found(force=True)
            return {"refresh": True}
        if row_id == ROW_CODE_NEW:
            _call(part.new_code)
            return {"message": "The TV shows a new code.", "refresh": True}
        if row_id == ROW_READ:
            found = _call(part.learn_inputs)
            ports = found.get("ports") or []
            current = found.get("current")
            if current:
                message = "%d inputs found. The PC is on %s." % (len(ports), tv.port_label(current))
            else:
                message = "%d inputs found." % len(ports)
            return {"message": message, "refresh": True}
        raise SettingsError("This action doesn't exist.")
