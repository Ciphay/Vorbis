#!/usr/bin/python3
"""Read the display modes and HDR/VRR capability of a DRM connector (read only).

As a module (everything blocking, about 25 ms; never call from the main loop):

    from couch.settings import drm_modes
    name = drm_modes.tv_connector()        # E104: the TV's connector (session, otherwise /sys/class/drm)
    s = drm_modes.summary(name)            # never raises; {"present": False, ...} if nothing is there
    s["texts"]["mode"]                     # "3840 × 2160, 60 Hz"

As a tool:

    python3 drm_modes.py                 # connector per tv_connector(), JSON
    python3 drm_modes.py DP-1
    python3 drm_modes.py HDMI-A-1 --all  # also 4:3/cinema modes in "choices"
    python3 drm_modes.py HDMI-A-1 --raw  # additionally the kernel's whole mode list

Two sources, both without root, without DRM master and without a subprocess:
  1. Kernel: DRM_IOCTL_MODE_GETRESOURCES/GETCONNECTOR/GETPROPERTY/GETENCODER/GETCRTC. These are
     pure queries (exact refresh rate, connector properties, running mode).
  2. EDID from /sys/class/drm/<card>-<name>/edid, parsed here ourselves (name, HDR, VRR range).

Why not /sys/.../modes: it only holds names ("3840x2160"), no refresh rates.
"""
from __future__ import annotations

import ctypes
import fcntl
import glob
import json
import os
import struct
import sys


# _IOWR('d', nr, size)
def _iowr(nr: int, size: int) -> int:
    return (3 << 30) | (size << 16) | (ord("d") << 8) | nr


CONNECTOR_TYPES = {0: "Unknown", 1: "VGA", 2: "DVI-I", 3: "DVI-D", 4: "DVI-A", 5: "Composite",
                   6: "SVIDEO", 7: "LVDS", 8: "Component", 9: "DIN", 10: "DP", 11: "HDMI-A",
                   12: "HDMI-B", 13: "TV", 14: "eDP", 15: "Virtual", 16: "DSI", 17: "DPI",
                   18: "Writeback", 19: "SPI", 20: "USB"}
MODE_FLAG_INTERLACE = 1 << 4
MODE_FLAG_DBLSCAN = 1 << 5
MODE_TYPE_PREFERRED = 1 << 3
MODEINFO = struct.Struct("=I5H5HIII32s")          # struct drm_mode_modeinfo, 68 Bytes
CARD_RES = struct.Struct("=4Q8I")                 # struct drm_mode_card_res, 64 Bytes
GET_CONN = struct.Struct("=4Q12I")                # struct drm_mode_get_connector, 80 Bytes
GET_PROP = struct.Struct("=QQII32sII")            # struct drm_mode_get_property, 64 Bytes
GET_ENC = struct.Struct("=5I")                    # struct drm_mode_get_encoder, 20 Bytes
GET_CRTC = struct.Struct("=Q7I")                  # struct drm_mode_crtc without the mode at the end
IOCTL_GETRESOURCES = _iowr(0xA0, CARD_RES.size)
IOCTL_GETCRTC = _iowr(0xA1, GET_CRTC.size + MODEINFO.size)
IOCTL_GETENCODER = _iowr(0xA6, GET_ENC.size)
IOCTL_GETCONNECTOR = _iowr(0xA7, GET_CONN.size)
IOCTL_GETPROPERTY = _iowr(0xAA, GET_PROP.size)

SYS_DRM = "/sys/class/drm"
DEV_DRI = "/dev/dri"


def _ioctl(fd: int, req: int, buf: bytearray) -> bytearray:
    fcntl.ioctl(fd, req, buf, True)
    return buf


def _mode(raw, offset: int = 0) -> dict:
    (clock, hd, _hss, _hse, ht, _hskew, vd, _vss, _vse, vt, _vscan, _vrefresh, flags, typ,
     name) = MODEINFO.unpack_from(raw, offset)
    hz = clock * 1000.0 / (ht * vt) if ht and vt else 0.0
    if flags & MODE_FLAG_INTERLACE:
        hz *= 2
    if flags & MODE_FLAG_DBLSCAN:
        hz /= 2
    return {"width": hd, "height": vd, "refresh": round(hz, 3), "clock_khz": clock,
            "interlaced": bool(flags & MODE_FLAG_INTERLACE),
            "preferred": bool(typ & MODE_TYPE_PREFERRED),
            "name": name.split(b"\0")[0].decode("ascii", "replace")}


def _current_mode(fd: int, encoder_id: int) -> dict | None:
    """The mode currently running on this connector (connector -> encoder -> CRTC)."""
    if not encoder_id:
        return None
    try:
        eb = bytearray(GET_ENC.size)
        GET_ENC.pack_into(eb, 0, encoder_id, 0, 0, 0, 0)
        _ioctl(fd, IOCTL_GETENCODER, eb)
        crtc_id = GET_ENC.unpack_from(eb)[2]
        if not crtc_id:
            return None
        cb = bytearray(GET_CRTC.size + MODEINFO.size)
        GET_CRTC.pack_into(cb, 0, 0, 0, crtc_id, 0, 0, 0, 0, 0)
        _ioctl(fd, IOCTL_GETCRTC, cb)
        if not GET_CRTC.unpack_from(cb)[7]:          # mode_valid
            return None
        m = _mode(cb, GET_CRTC.size)
        return {"width": m["width"], "height": m["height"], "refresh": m["refresh"]}
    except OSError:
        return None


def _connector(fd: int, conn_id: int) -> dict:
    """Reads a connector: type, state, modes, properties, running mode."""
    # Never ask with count_modes == 0: for a DRM master that would be the order to
    # re-probe the connector. We are never master (Gamescope or KWin is), but this way the
    # call stays a pure query even when nobody is master right now.
    n_modes, n_props, n_enc = 1, 0, 0
    buf = bytearray(GET_CONN.size)
    for _ in range(4):                               # the list can change between two calls
        modes = (ctypes.c_char * (MODEINFO.size * max(n_modes, 1)))()
        props = (ctypes.c_uint32 * max(n_props, 1))()
        vals = (ctypes.c_uint64 * max(n_props, 1))()
        encs = (ctypes.c_uint32 * max(n_enc, 1))()
        GET_CONN.pack_into(buf, 0, ctypes.addressof(encs), ctypes.addressof(modes),
                           ctypes.addressof(props), ctypes.addressof(vals),
                           max(n_modes, 1), n_props, n_enc, 0, conn_id, 0, 0, 0, 0, 0, 0, 0)
        _ioctl(fd, IOCTL_GETCONNECTOR, buf)
        f = GET_CONN.unpack_from(buf)
        if f[4] <= max(n_modes, 1) and f[5] <= n_props and f[6] <= n_enc:
            break
        n_modes, n_props, n_enc = f[4], f[5], f[6]
    else:
        raise OSError("Mode list keeps changing")
    out_modes = [_mode(modes, i * MODEINFO.size) for i in range(f[4])]
    prop_map = {}
    for i in range(f[5]):
        pb = bytearray(GET_PROP.size)
        GET_PROP.pack_into(pb, 0, 0, 0, props[i], 0, b"", 0, 0)
        try:
            _ioctl(fd, IOCTL_GETPROPERTY, pb)
        except OSError:
            continue
        pname = GET_PROP.unpack_from(pb)[4].split(b"\0")[0].decode("ascii", "replace")
        prop_map[pname] = int(vals[i])
    return {"type": CONNECTOR_TYPES.get(f[9], str(f[9])), "type_id": f[10],
            "connected": f[11] == 1, "mm": [f[12], f[13]], "modes": out_modes, "props": prop_map,
            "current": _current_mode(fd, f[7])}


# E104: order when the session names no connector: HDMI before DP before the built-in ones (eDP)
_PREFER = ("HDMI-A", "HDMI-B", "DP", "DVI-D", "DVI-I", "DVI-A", "VGA")
_INTERNAL = ("eDP", "LVDS", "DSI")


def connector_states(sys_drm: str = SYS_DRM) -> dict:
    """{"HDMI-A-1": "connected", "DP-3": "disconnected", ...} from /sys/class/drm/card*-*/status (read only;
    the kernel returns the remembered state, nothing is re-probed). Write-only outputs are missing."""
    out: dict = {}
    for path in sorted(glob.glob(os.path.join(sys_drm, "card[0-9]*-*"))):
        base = os.path.basename(path)
        name = base.split("-", 1)[1] if "-" in base else ""
        if not name or name.startswith("Writeback"):
            continue
        try:
            with open(os.path.join(path, "status"), encoding="ascii", errors="replace") as f:
                state = f.read(64).strip()
        except OSError:
            continue
        if out.get(name) != "connected":          # mehrere Karten: verbunden gewinnt
            out[name] = state
    return out


def _rank(name: str) -> tuple:
    kind = name.rsplit("-", 1)[0] if name.rsplit("-", 1)[-1].isdigit() else name
    if kind in _PREFER:
        return (0, _PREFER.index(kind), name)
    if kind in _INTERNAL:
        return (2, _INTERNAL.index(kind), name)
    return (1, 0, name)


def tv_connector(env: dict | None = None, sys_drm: str = SYS_DRM) -> str:
    """The TV's connector (E104): first OUTPUT_CONNECTOR of the session (Gamescope's --prefer-output,
    e.g. "HDMI-A-1,*"; a named connector counts if it exists, even if the TV is off right
    now; "*" = the first connected one), otherwise the first connected output from /sys/class/drm (HDMI before DP before
    eDP), otherwise "" (the settings then say "Kein Fernseher erkannt"). Reads only; a few small
    files, fast. env: the session's environment (default os.environ)."""
    env = os.environ if env is None else env
    raw = str(env.get("OUTPUT_CONNECTOR", "") or "")
    states = connector_states(sys_drm)
    connected = sorted((n for n, st in states.items() if st == "connected"), key=_rank)
    for name in (part.strip() for part in raw.split(",")):
        if not name:
            continue
        if name == "*":
            if connected:
                return connected[0]
            continue
        if not states or name in states:          # without a readable /sys the session counts as before
            return name
    return connected[0] if connected else ""


def find_card(sys_drm: str = SYS_DRM, dev_dri: str = DEV_DRI, connector: str = "") -> str:
    """The card with connectors (here card1; the number is not stable across reboots). With connector the card the
    connector is attached to, otherwise the first one that has it: with two graphics cards (laptop, processor graphics
    next to the graphics card) the TV is often not on the first one with connectors."""
    cards = [p for p in sorted(glob.glob(os.path.join(sys_drm, "card[0-9]*")))
             if "-" not in os.path.basename(p) and glob.glob(p + "-*")]
    if connector:
        having = [p for p in cards if os.path.isdir("%s-%s" % (p, connector))]
        for p in having:
            try:
                with open(os.path.join("%s-%s" % (p, connector), "status"), encoding="ascii", errors="replace") as f:
                    if f.read(64).strip() == "connected":
                        return os.path.join(dev_dri, os.path.basename(p))
            except OSError:
                continue
        cards = having or cards
    if cards:
        return os.path.join(dev_dri, os.path.basename(cards[0]))
    return os.path.join(dev_dri, "card0")


def list_connectors(card: str | None = None) -> dict:
    """All connectors of a card as {name: data}. Blocking. Raises OSError."""
    # Opened read-only; the queries need no write permission.
    fd = os.open(card or find_card(), os.O_RDONLY | os.O_CLOEXEC)
    try:
        buf = bytearray(CARD_RES.size)
        _ioctl(fd, IOCTL_GETRESOURCES, buf)
        n_conn = CARD_RES.unpack_from(buf)[6]
        ids = (ctypes.c_uint32 * max(n_conn, 1))()
        # fetch only the connector IDs; leave the other counters at 0
        CARD_RES.pack_into(buf, 0, 0, 0, ctypes.addressof(ids), 0, 0, 0, n_conn, 0, 0, 0, 0, 0)
        _ioctl(fd, IOCTL_GETRESOURCES, buf)
        n_conn = min(n_conn, CARD_RES.unpack_from(buf)[6])
        out = {}
        for i in range(n_conn):
            try:
                c = _connector(fd, ids[i])
            except OSError:
                continue
            out["%s-%d" % (c["type"], c["type_id"])] = c
        return out
    finally:
        os.close(fd)


# --------------------------------------------------------------------------- EDID

OUI_HDMI_FORUM = 0xC45DD8
OUI_HDR10_PLUS = 0x90848B
OUI_DOLBY = 0x00D046


def read_edid(connector: str, card: str | None = None, sys_drm: str = SYS_DRM) -> bytes:
    """EDID of a connector from sysfs. Empty if nothing is connected."""
    card = os.path.basename(card or find_card(sys_drm, connector=connector))
    try:
        with open(os.path.join(sys_drm, "%s-%s" % (card, connector), "edid"), "rb") as f:
            return f.read(4096)
    except OSError:
        return b""


def parse_edid(data: bytes) -> dict:
    """Name, HDR and VRR data from an EDID. Empty dict if it is not a valid one.

    Only what the settings show is read: base block (manufacturer, name, size) and the
    CTA-861 extension (HDR metadata, colour space, HDMI Forum block). Blocks with another tag
    are skipped; the HDMI-over-LAN adapter appends two blocks of garbage.
    """
    if len(data) < 128 or data[:8] != b"\x00\xff\xff\xff\xff\xff\xff\x00":
        return {}
    b = data
    info = {
        "manufacturer": "".join(chr(64 + c) for c in ((b[8] >> 2) & 31,
                                                         ((b[8] & 3) << 3) | (b[9] >> 5), b[9] & 31)),
        "product_name": None,
        "size_cm": [b[21] or None, b[22] or None],
        "hdr10": False, "hlg": False, "hdr10plus": False, "dolby_vision": False,
        "bt2020": False, "max_luminance_nits": None, "max_tmds_mhz": None,
        "vrr_min_hz": None, "vrr_max_hz": None, "allm": False,
    }
    for off in (54, 72, 90, 108):                    # four descriptor blocks of 18 bytes each
        d = b[off:off + 18]
        if d[0] == 0 and d[1] == 0 and d[3] == 0xFC:
            info["product_name"] = d[5:18].split(b"\n")[0].decode("cp437", "replace").strip() or None
    # Look at all present blocks, not only as many as byte 126 says: HDMI devices
    # often report 1 there and the true number only in the extension itself.
    for n in range(1, len(b) // 128):
        blk = b[n * 128:(n + 1) * 128]
        if blk[0] != 0x02 or sum(blk) % 256:         # only CTA-861 with a correct checksum
            continue
        end = blk[2] if 4 <= blk[2] <= 127 else 4
        i = 4
        while i < end:
            tag, length = blk[i] >> 5, blk[i] & 31
            p = blk[i + 1:i + 1 + length]
            i += 1 + length
            if len(p) < length:
                break
            if tag == 3 and length >= 3:             # herstellerspezifisch
                if p[0] | (p[1] << 8) | (p[2] << 16) == OUI_HDMI_FORUM:
                    if length >= 5 and p[4]:
                        info["max_tmds_mhz"] = p[4] * 5
                    if length >= 8:
                        info["allm"] = bool(p[7] & 0x02)
                    if length >= 10:
                        vmin, vmax = p[8] & 0x3F, ((p[8] & 0xC0) << 2) | p[9]
                        info["vrr_min_hz"] = vmin or None
                        info["vrr_max_hz"] = vmax or None
            elif tag == 7 and length >= 2:           # extended tag in the first byte
                ext = p[0]
                if ext == 0x06:                      # HDR Static Metadata
                    info["hdr10"] = bool(p[1] & 0x04)        # SMPTE ST 2084 (PQ)
                    info["hlg"] = bool(p[1] & 0x08)
                    if length >= 4 and p[3]:
                        info["max_luminance_nits"] = round(50.0 * 2 ** (p[3] / 32.0), 1)
                elif ext == 0x05:                    # Colorimetry
                    info["bt2020"] = bool(p[1] & 0x80)       # BT.2020 RGB, which Gamescope demands
                elif ext == 0x01 and length >= 4:    # herstellerspezifischer Videoblock
                    oui = p[1] | (p[2] << 8) | (p[3] << 16)
                    if oui == OUI_HDR10_PLUS:
                        info["hdr10plus"] = True
                    elif oui == OUI_DOLBY:
                        info["dolby_vision"] = True
    return info


# --------------------------------------------------------------------------- Selection and texts

def ui_choices(modes: list, show_all: bool = False) -> list:
    """Turn the kernel list into the selection for a menu.

    Rules: no interlaced modes, only 16:9, refresh rates rounded to whole Hz and
    merged (59.94 and 60 are the same for the user), cinema rates (24/25/30)
    only with show_all, because the menu judders at 24 Hz.
    """
    seen: dict = {}
    for md in modes:
        if md["interlaced"] or not md["height"]:
            continue
        w, h, hz = md["width"], md["height"], int(round(md["refresh"]))
        if not show_all:
            if abs(w / h - 16 / 9) > 0.01 or hz < 50 or h < 720:
                continue
        seen.setdefault((w, h), set()).add(hz)
    out = []
    for (w, h), rates in sorted(seen.items(), key=lambda kv: (-kv[0][0] * kv[0][1], -kv[0][0])):
        out.append({"width": w, "height": h, "label": "%s (%d × %d)" % (_short(w, h), w, h),
                    "refresh_rates": sorted(rates, reverse=True)})
    return out


def _short(w: int, h: int) -> str:
    return {2160: "4K", 1440: "1440p", 1080: "1080p", 720: "720p"}.get(h, "%dp" % h)


def mode_text(mode: dict | None) -> str:
    """{"width", "height", "refresh"} -> "3840 × 2160, 60 Hz"."""
    if not mode:
        return ""
    return "%d × %d, %d Hz" % (mode["width"], mode["height"], int(round(mode["refresh"])))


def summarize(connector: str, conn: dict | None, edid: dict | None) -> dict:
    """Summary for the info rows from the raw data (pure, no access to the system)."""
    if conn is None:
        return {"connector": connector, "present": False, "connected": False, "name": "",
                "hdr": False, "vrr": False, "preferred": None, "current": None, "choices": [],
                "texts": {"name": "", "mode": "", "modes": "", "hdr": "", "vrr": ""}}
    edid = edid or {}
    props = conn.get("props", {})
    pref = next(({"width": m["width"], "height": m["height"], "refresh": m["refresh"]}
                 for m in conn["modes"] if m["preferred"]), None)
    choices = ui_choices(conn["modes"])
    maker, product = edid.get("manufacturer") or "", edid.get("product_name") or ""
    name = product if product.upper().startswith(maker.upper()) else ("%s %s" % (maker, product)).strip()
    # Same rule as Gamescope (01, 5.1): KMS properties and EDID with BT.2020 RGB and PQ.
    hdr = bool("HDR_OUTPUT_METADATA" in props and "Colorspace" in props
               and edid.get("bt2020") and edid.get("hdr10"))
    vrr = props.get("vrr_capable") == 1
    formats = [label for key, label in (("hdr10", "HDR10"), ("hlg", "HLG"), ("hdr10plus", "HDR10+"),
                                        ("dolby_vision", "Dolby Vision")) if edid.get(key)]
    vmin, vmax = edid.get("vrr_min_hz"), edid.get("vrr_max_hz")
    if vrr and vmin and vmax:
        vrr_text = "%d–%d Hz" % (vmin, vmax)
    else:
        vrr_text = "Yes" if vrr else "No"
    return {
        "connector": connector, "present": True, "connected": bool(conn["connected"]),
        "name": name, "manufacturer": maker, "size_cm": edid.get("size_cm"),
        "preferred": pref, "current": conn.get("current"), "choices": choices,
        "hdr": hdr, "hdr_formats": formats, "bt2020": bool(edid.get("bt2020")),
        "max_luminance_nits": edid.get("max_luminance_nits"),
        "vrr": vrr, "vrr_range": [vmin, vmax] if vmin and vmax else None,
        "max_bpc": props.get("max bpc"),
        "texts": {
            "name": name,
            "mode": mode_text(conn.get("current") or pref),
            "modes": " · ".join("%s bis %d Hz" % (_short(c["width"], c["height"]), c["refresh_rates"][0])
                                for c in choices if c["height"] in (2160, 1440, 1080)),
            "hdr": ", ".join(formats) if hdr else "No",
            "vrr": vrr_text,
        },
    }


def read(connector: str | None = None, card: str | None = None) -> tuple[dict | None, dict, dict]:
    """(connector, EDID data, all connectors). Blocking. Raises OSError. connector None = tv_connector()."""
    connector = tv_connector() if connector is None else connector
    card = card or find_card(connector=connector)
    conns = list_connectors(card)
    c = conns.get(connector)
    edid = parse_edid(read_edid(connector, card)) if c is not None and c["connected"] else {}
    return c, edid, conns


def summary(connector: str | None = None, card: str | None = None) -> dict:
    """Summary of a connector for the settings. Blocking, never raises.
    connector None = tv_connector(); "" (no TV detected) reads nothing."""
    connector = tv_connector() if connector is None else connector
    if not connector:
        return summarize("", None, None)
    try:
        c, edid, _ = read(connector, card)
    except OSError as e:
        out = summarize(connector, None, None)
        out["error"] = str(e)
        return out
    return summarize(connector, c, edid)


def main(argv: list | None = None) -> int:
    argv = sys.argv[1:] if argv is None else argv
    args = [a for a in argv if not a.startswith("--")]
    name = args[0] if args else tv_connector()
    card = find_card(connector=name)
    try:
        c, edid, conns = read(name, card)
    except OSError as e:
        print(json.dumps({"error": str(e), "card": card}))
        return 1
    if c is None:
        print(json.dumps({"error": "no connector " + name, "connectors": sorted(conns)}))
        return 1
    props = c["props"]
    out = {
        "card": card, "connector": name, "connected": c["connected"],
        "kernel_modes": len(c["modes"]),
        "preferred": next(({"width": x["width"], "height": x["height"],
                            "refresh": x["refresh"]} for x in c["modes"] if x["preferred"]), None),
        "current": c["current"],
        "choices": ui_choices(c["modes"], "--all" in argv),
        "edid": edid,
        # properties the driver offers for this connector
        "drm": {"vrr_capable": props.get("vrr_capable"),
                "has_hdr_output_metadata": "HDR_OUTPUT_METADATA" in props,
                "has_colorspace": "Colorspace" in props,
                "max_bpc": props.get("max bpc"),
                "props": sorted(props)},
        "summary": summarize(name, c, edid),
        "other_connectors": {k: v["connected"] for k, v in conns.items() if k != name},
    }
    if "--raw" in argv:
        out["modes"] = c["modes"]
    print(json.dumps(out, indent=1, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())
