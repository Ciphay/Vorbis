"""Read PipeWire: outputs, inputs, default devices, HDMI ports of the graphics card.

The source is `pw-dump` (about 20 ms, real UTF-8). `pactl -f json` replaces texts with umlauts by
"(null)" and is therefore useless for names (05 section 0).
"""
from __future__ import annotations

import json
import re

from ... import APP_ID

EMPTY = {"default_sink": None, "default_source": None, "configured_sink": None,
         "sinks": [], "sources": [], "hdmi_ports": [], "own_streams": [], "app_streams": [], "error": ""}


def _empty(error: str) -> dict:
    """Empty state with error text; every list new (otherwise every error case would share the one from EMPTY)."""
    return {**EMPTY, **{k: [] for k, v in EMPTY.items() if isinstance(v, list)}, "error": error}

# USB audio of the controllers (DualSense, DualShock 4): never offer, never choose on its own
_PAD_NAME = re.compile(r"wireless controller|dualsense|dualshock", re.I)
_SONY = "0x054c"


def _kv(flat) -> dict:
    """pw-dump liefert Routen-Infos als [n, k1, v1, k2, v2, …]."""
    if not isinstance(flat, list):
        return {}
    return dict(zip(flat[1::2], flat[2::2]))


def _dict(v) -> dict:
    return v if isinstance(v, dict) else {}


def _list(v) -> list:
    return v if isinstance(v, list) else []


def _is_pad(node_props: dict, dev_props: dict) -> bool:
    vendor = str(dev_props.get("device.vendor.id") or node_props.get("device.vendor.id") or "").lower()
    if vendor == _SONY:
        return True
    for src in (node_props, dev_props):
        for key in ("alsa.card_name", "api.alsa.card.name", "device.description", "node.description"):
            if _PAD_NAME.search(str(src.get(key) or "")):
                return True
    return False


def _level(channel_volumes) -> float:
    """Volume as wpctl/pactl show it: cube root of the linear gain."""
    vals = [v for v in _list(channel_volumes) if isinstance(v, (int, float)) and v >= 0]
    if not vals:
        return 1.0
    return round(max(vals) ** (1 / 3), 3)


def parse_pw_dump(text: str) -> dict:
    """Turns the output of pw-dump into the sound state. Broken parts are skipped;
        if the whole is not JSON, the empty state with "error" comes back (never an exception)."""
    try:
        objs = json.loads(text)
    except (ValueError, TypeError) as e:
        return _empty(f"pw-dump unreadable: {e}")
    if not isinstance(objs, list):
        return _empty("pw-dump unreadable")
    objs = [o for o in objs if isinstance(o, dict) and isinstance(o.get("type"), str)]

    defaults: dict = {}
    for o in objs:
        if o["type"].endswith("Metadata") and _dict(o.get("props")).get("metadata.name") == "default":
            for m in _list(o.get("metadata")):
                if not isinstance(m, dict) or "key" not in m:
                    continue
                v = m.get("value")
                defaults[m["key"]] = v.get("name") if isinstance(v, dict) else v

    devices = {o.get("id"): o for o in objs if o["type"].endswith(":Device")}
    clients = {o.get("id"): _dict(_dict(o.get("info")).get("props")) for o in objs if o["type"].endswith(":Client")}
    sinks, sources, own, others = [], [], [], []
    for o in objs:
        if not o["type"].endswith(":Node"):
            continue
        info = _dict(o.get("info"))
        p = _dict(info.get("props"))
        cls = p.get("media.class")
        if cls == "Stream/Output/Audio" and is_own_stream(p):
            pr = _dict((_list(_dict(info.get("params")).get("Props")) or [{}])[0])
            own.append({"id": o.get("id"), "serial": str(p.get("object.serial") or ""),
                        "target": p.get("target.object") or "", "volume": _level(pr.get("channelVolumes")),
                        "mute": bool(pr.get("mute"))})
            continue
        if cls == "Stream/Output/Audio":
            # sound streams of the apps with the process behind them (E137: sound of a paused game muted)
            pr = _dict((_list(_dict(info.get("params")).get("Props")) or [{}])[0])
            client = clients.get(p.get("client.id"), {})
            # Two numbers, both kept: pipewire.sec.pid is who connected to PipeWire (for a portal client the real process, but for every
            # Pulse client the pipewire-pulse server itself), application.process.id is what the app says about itself (the real one for a
            # game under Proton; inside a Flatpak sandbox it can be a number of the sandbox). A stream belongs to an app if either matches.
            sec, own_pid = client.get("pipewire.sec.pid"), client.get("application.process.id") or p.get("application.process.id")
            pids = [v for v in (own_pid, sec) if isinstance(v, int)]
            # A Flatpak app shows no process number we know; the portal names the app instead (rocks.shy.VacuumTube), and the console starts
            # such an app with `flatpak run ... <that id>`
            flatpak = str(client.get("pipewire.access.portal.app_id") or p.get("pipewire.access.portal.app_id") or "")
            others.append({"serial": str(p.get("object.serial") or ""),
                           "pid": pids[0] if pids else None, "pids": pids, "flatpak": flatpak, "mute": bool(pr.get("mute")),
                           "volume": _level(pr.get("channelVolumes"))})
            continue
        if cls not in ("Audio/Sink", "Audio/Source") or not p.get("node.name"):
            continue
        pr = _dict((_list(_dict(info.get("params")).get("Props")) or [{}])[0])
        dev = _dict(devices.get(p.get("device.id")))
        dinfo = _dict(dev.get("info"))
        dprops = _dict(dinfo.get("props"))
        # active route of this node (port name and, for HDMI, the display name)
        route = next((r for r in _list(_dict(dinfo.get("params")).get("Route"))
                      if isinstance(r, dict) and r.get("device") == p.get("card.profile.device")), {})
        rinfo = _kv(route.get("info"))
        entry = {
            "id": o.get("id"), "name": p["node.name"],
            "description": p.get("node.description") or "",
            "nick": p.get("node.nick") or "",
            "card": dprops.get("device.name"), "bus": p.get("device.bus"),
            "port": route.get("name"), "port_description": route.get("description") or "",
            "product_name": rinfo.get("device.product.name"),
            "is_hdmi": rinfo.get("port.type") == "hdmi" or ".hdmi-" in p["node.name"],
            "volume": _level(pr.get("channelVolumes")), "mute": bool(pr.get("mute")),
            "controller": _is_pad(p, dprops),
        }
        key = "default.audio.sink" if cls == "Audio/Sink" else "default.audio.source"
        entry["is_default"] = entry["name"] == defaults.get(key)
        entry["label"] = _label(entry)
        (sinks if cls == "Audio/Sink" else sources).append(entry)

    hdmi = []
    for d in devices.values():
        dinfo = _dict(d.get("info"))
        params = _dict(dinfo.get("params"))
        card = _dict(dinfo.get("props")).get("device.name") or ""
        profiles = {p.get("index"): p for p in _list(params.get("EnumProfile")) if isinstance(p, dict)}
        active = _dict((_list(params.get("Profile")) or [{}])[0]).get("name")
        for r in _list(params.get("EnumRoute")):
            if not isinstance(r, dict):
                continue
            info = _kv(r.get("info"))
            if info.get("port.type") != "hdmi" or not r.get("name"):
                continue
            names = [profiles[i].get("name") for i in _list(r.get("profiles"))
                     if i in profiles and isinstance(profiles[i].get("name"), str)]
            stereo = next((n for n in names if n.startswith("output:") and "stereo" in n), None)
            hdmi.append({
                "card": card, "port": r["name"], "available": r.get("available") or "unknown",
                "product_name": info.get("device.product.name"),
                "profiles": names, "active_profile": active, "stereo_profile": stereo,
                # this is the name of the sink as soon as the stereo profile of this port is active
                "stereo_sink": (card.replace("alsa_card.", "alsa_output.", 1) + "." + stereo.split(":", 1)[1])
                if stereo and card else None,
            })
    sinks.sort(key=lambda s: (not s["is_default"], s["label"].casefold()))
    sources.sort(key=lambda s: (not s["is_default"], s["label"].casefold()))
    return {"default_sink": defaults.get("default.audio.sink"),
            "default_source": defaults.get("default.audio.source"),
            "configured_sink": defaults.get("default.configured.audio.sink"),
            "sinks": sinks, "sources": sources, "hdmi_ports": hdmi, "own_streams": own,
            "app_streams": others, "error": ""}


# E104: the app id from couch.APP_ID (own sound streams)
OWN_APP_IDS = (APP_ID,)
OWN_NAMES = ("Vorbis OS", "couch")         # "couch" bis 2026-10-19


def is_own_stream(props: dict) -> bool:
    """Sound stream of the console UI (WebKit pages of Home and Overlay)."""
    return (props.get("pipewire.access.portal.app_id") in OWN_APP_IDS
            or (props.get("application.name") in OWN_NAMES
                and props.get("application.process.binary") == "WebKitWebProcess"))


def _label(entry: dict) -> str:
    """Name for the list: for HDMI the display, otherwise the description of the node."""
    if entry.get("is_hdmi"):
        monitor = entry.get("product_name") or entry.get("nick")
        if monitor:
            return str(monitor)
    return str(entry.get("description") or entry.get("nick") or entry.get("name") or "Unknown device")


def read_state(run_read) -> dict:
    """Blockierend (rund 20 ms). Liefert immer einen Zustand; Fehler stehen in "error"."""
    rc, out, err = run_read(["pw-dump"], timeout=5)
    if rc != 0:
        return _empty((err or "pw-dump failed").strip())
    return parse_pw_dump(out)


def find_monitor_port(state: dict, monitor_name: str) -> dict | None:
    """HDMI port to which the display with this EDID name is connected. None while the output
        is dark: without a picture there is no ELD, the port is "no" and carries no name."""
    for p in state.get("hdmi_ports", []):
        if p.get("product_name") == monitor_name and p.get("available") != "no" and p.get("stereo_sink"):
            return p
    return None


def sink_by_name(state: dict, name: str | None) -> dict | None:
    return next((s for s in state.get("sinks", []) if s["name"] == name), None)


def source_by_name(state: dict, name: str | None) -> dict | None:
    return next((s for s in state.get("sources", []) if s["name"] == name), None)
