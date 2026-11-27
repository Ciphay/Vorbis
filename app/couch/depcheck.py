"""Checks whether this system can carry Vorbis OS (E104, blueprint 7.4). Standard library only, read-only.

  couch-home --check [--json]          (calls this file with the home's Python)
  python3 -I depcheck.py [--json]

Every item runs in its own "python3 -I -c ...": a crash of gi or of a C extension only hits
that item, not the checker. Nothing is installed, nothing is written, no network.

Return value 0 = all required parts present, 1 = at least one required part missing, 2 = wrong invocation.
For installer tests: VORBIS_DEPCHECK=<file.json> returns the contents of that file as the result
(return value from its "ok"). VORBIS_SYSROOT only switches the system detection (package names) to a dummy.
"""
import concurrent.futures
import importlib.util
import json
import os
import shutil
import subprocess
import sys

TIMEOUT_S = 20
MIN_PYTHON = (3, 10)

# (kind, name, required, check, consequence German, consequence English). Check: GI "namespace version",
# module = import name, tool = program name in PATH.
CHECKS = (
    ("gi", "Gtk 4.0", True, "Gtk 4.0", "", ""),
    ("gi", "Gdk 4.0", True, "Gdk 4.0", "", ""),
    ("gi", "WebKit 6.0", True, "WebKit 6.0", "", ""),
    ("gi", "JavaScriptCore 6.0", True, "JavaScriptCore 6.0", "", ""),
    ("gi", "Soup 3.0", True, "Soup 3.0", "", ""),
    ("gi", "GLibUnix 2.0", False, "GLibUnix 2.0",
     "No impact: the Vorbis OS then uses the older path via GLib.", "None: an older GLib path is used."),
    ("gi", "NM 1.0", False, "NM 1.0",
     "Wi-Fi is set up through nmcli (somewhat slower).", "Wi-Fi is configured through nmcli (a bit slower)."),
    ("gi", "OSTree 1.0", False, "OSTree 1.0",
     "The “System image” row is missing from Settings.", "The “system image” row in Settings is missing."),
    ("gi", "Flatpak 1.0", False, "Flatpak 1.0",
     "The setup wizard installs via the command line; progress only as “n of m”.",
     "The setup assistant installs through the command line; progress shows only “n of m”."),
    ("module", "PIL", True, "PIL", "", ""),
    ("module", "evdev", True, "evdev", "", ""),
    ("module", "Xlib", True, "Xlib", "", ""),
    ("module", "pyudev", True, "pyudev", "", ""),
    ("module", "vdf", True, "vdf", "", ""),
    ("module", "yaml", True, "yaml", "", ""),
    ("module", "requests", False, "requests",
     "The Vorbis OS doesn't download images (covers) from the internet.", "Cover images are not downloaded."),
    ("tool", "gamescope", True, "gamescope", "", ""),
    ("tool", "gamescopectl", True, "gamescopectl", "", ""),
    ("tool", "bwrap", True, "bwrap", "", ""),
    ("tool", "flatpak", False, "flatpak",
     "The setup wizard can't install emulators and apps.",
     "The setup assistant cannot install emulators and apps."),
    ("tool", "7z", False, "7z",
     "7z archives can't be extracted (ZIP and TAR work).",
     "7z archives cannot be unpacked (ZIP and TAR work)."),
    ("tool", "unrar", False, "unrar",
     "RAR archives can't be extracted.", "RAR archives cannot be unpacked."),
    ("tool", "umu-run", False, "umu-run",
     "Windows games from GOG, Epic and other stores won't start until the setup wizard has downloaded umu-launcher.",
     "Windows games from GOG, Epic and other stores start only after the setup assistant has fetched umu-launcher."),
    ("tool", "steamosctl", False, "steamosctl",
     "“Switch to desktop” and the system update in the Power menu are missing.",
     "“Switch to desktop” and the system update in the power menu are missing."),
    ("tool", "pactl", False, "pactl",
     "Sound output and volume can't be adjusted.", "Audio output and volume cannot be changed."),
    ("tool", "wpctl", False, "wpctl",
     "The volume of individual apps can't be adjusted.", "Per-app volume cannot be changed."),
    ("tool", "nmcli", False, "nmcli",
     "Wi-Fi settings are missing if NM 1.0 is missing too.", "Wi-Fi settings are missing if NM 1.0 is missing too."),
    ("tool", "busctl", False, "busctl",
     "Power off, restart and Bluetooth don't work from the console.",
     "Power off, restart and Bluetooth do not work from the console."),
    ("tool", "bluetoothctl", False, "bluetoothctl",
     "Controllers can't be paired through the console.", "Controllers cannot be paired from the console."),
    ("tool", "startplasma-wayland", False, "startplasma-wayland",
     "The “Desktop” tile is missing.", "The “Desktop” tile is missing."),
    ("tool", "xdg-open", False, "xdg-open",
     "Links from apps don't open in the built-in browser.", "Links from apps do not open in the built-in browser."),
    ("tool", "setpriv", False, "setpriv",
     "Launched apps don't quit on their own if Home crashes.",
     "Started apps do not end by themselves if the Home crashes."),
    ("tool", "ionice", False, "ionice",
     "Background work runs at normal priority.", "Background work runs with normal priority."),
    ("tool", "claude", False, "claude",
     "The “Claude Code” tile is missing.", "The “Claude Code” tile is missing."),
)

# Package names per system (to the best of our knowledge, unconfirmed; text only, the installer never runs anything)
PACKAGES = {
    "fedora": {"gi": "python3-gobject", "Gtk 4.0": "gtk4", "Gdk 4.0": "gtk4", "WebKit 6.0": "webkitgtk6.0",
               "JavaScriptCore 6.0": "webkitgtk6.0", "Soup 3.0": "libsoup3", "PIL": "python3-pillow",
               "evdev": "python3-evdev", "Xlib": "python3-xlib", "pyudev": "python3-pyudev", "vdf": "python3-vdf",
               "yaml": "python3-pyyaml", "requests": "python3-requests", "bwrap": "bubblewrap", "7z": "7zip",
               "gamescope": "gamescope", "gamescopectl": "gamescope", "umu-run": "umu-launcher",
               "flatpak": "flatpak", "NM 1.0": "NetworkManager-libnm", "Flatpak 1.0": "flatpak-libs"},
    "arch": {"gi": "python-gobject", "Gtk 4.0": "gtk4", "Gdk 4.0": "gtk4", "WebKit 6.0": "webkitgtk-6.0",
             "JavaScriptCore 6.0": "webkitgtk-6.0", "Soup 3.0": "libsoup3", "PIL": "python-pillow",
             "evdev": "python-evdev", "Xlib": "python-xlib", "pyudev": "python-pyudev", "vdf": "python-vdf",
             "yaml": "python-yaml", "requests": "python-requests", "bwrap": "bubblewrap", "7z": "7zip",
             "gamescope": "gamescope", "gamescopectl": "gamescope", "flatpak": "flatpak", "NM 1.0": "libnm"},
    "debian": {"gi": "python3-gi", "Gtk 4.0": "gir1.2-gtk-4.0", "Gdk 4.0": "gir1.2-gtk-4.0",
               "WebKit 6.0": "gir1.2-webkit-6.0", "JavaScriptCore 6.0": "gir1.2-javascriptcoregtk-6.0",
               "Soup 3.0": "gir1.2-soup-3.0", "PIL": "python3-pil", "evdev": "python3-evdev",
               "Xlib": "python3-xlib", "pyudev": "python3-pyudev", "vdf": "python3-vdf", "yaml": "python3-yaml",
               "requests": "python3-requests", "bwrap": "bubblewrap", "7z": "7zip", "gamescope": "gamescope",
               "gamescopectl": "gamescope", "flatpak": "flatpak", "NM 1.0": "gir1.2-nm-1.0"},
}
PACKAGES["bazzite"] = PACKAGES["fedora"]
PACKAGES["ubuntu"] = PACKAGES["debian"]
INSTALL_WORD = {"fedora": "dnf install", "bazzite": "rpm-ostree install", "arch": "pacman -S",
                "debian": "apt install", "ubuntu": "apt install"}
SYSTEM_NOTE = {
    "bazzite": ("Bazzite normally has everything. Anything missing can only be layered into the system image "
                "(“rpm-ostree install …”, then reboot). The installer never does that itself.",
                "Bazzite normally has everything. Anything missing can only be layered into the system image "
                "(“rpm-ostree install …”, then reboot). The installer never does that itself."),
    "steamos": ("On SteamOS this can't be installed without unlocking the system. The runtime will come with a "
                "later version (Flatpak, stage 2).",
                "On SteamOS this cannot be added without unlocking the system. The runtime will come with a "
                "later version (Flatpak, stage 2)."),
    "arch": ("umu-launcher and gamescope-session-plus are in the AUR.",
             "umu-launcher and gamescope-session-plus are in the AUR."),
}

GI_CODE = ("import gi, sys\n"
           "ns, ver = sys.argv[1], sys.argv[2]\n"
           "gi.require_version(ns, ver)\n"
           "import importlib\n"
           "importlib.import_module('gi.repository.' + ns)\n")
MODULE_CODE = "import importlib, sys\nimportlib.import_module(sys.argv[1])\n"


def _python():
    return sys.executable or "python3"


def _data_dir():
    root = os.environ.get("COUCH_TEST_ROOT")
    if root:
        return os.path.join(root, "data")
    return os.path.join(os.path.expanduser("~"), ".local", "share", "couch")


def _run_python(code, args):
    """(ok, message) of a check child; never longer than TIMEOUT_S."""
    try:
        proc = subprocess.run([_python(), "-I", "-c", code] + list(args), stdin=subprocess.DEVNULL,
                              stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, timeout=TIMEOUT_S,
                              env=_child_env())
    except subprocess.TimeoutExpired:
        return False, "Time limit of %d s exceeded" % TIMEOUT_S
    except OSError as e:
        return False, str(e)
    if proc.returncode == 0:
        return True, ""
    lines = [line for line in proc.stderr.decode("utf-8", "replace").strip().splitlines() if line.strip()]
    return False, (lines[-1] if lines else "Exit code %d" % proc.returncode)[:200]


def _child_env():
    # without a display: the check must never open a window or attach to a screen. Importing
    # Gtk would otherwise create ~/.cache (empty, but new): a cache location that does not exist, and nothing is left behind.
    env = {k: v for k, v in os.environ.items() if k not in ("DISPLAY", "WAYLAND_DISPLAY")}
    env.setdefault("PATH", os.defpath)
    env["XDG_CACHE_HOME"] = "/nonexistent/vorbis-depcheck"
    return env


def _tool(name):
    found = shutil.which(name)
    if found:
        return True, found
    own = None
    if name == "umu-run":                   # like paths.tool: own copy from the setup assistant
        own = os.path.join(_data_dir(), "tools", "umu", "umu-run")
    elif name == "claude":                  # like the tile (E105): also ~/.local/bin
        own = os.path.join(os.path.expanduser("~"), ".local", "bin", "claude")
    if own and os.path.isfile(own) and os.access(own, os.X_OK):
        return True, own
    return False, "not in PATH"


def check_one(entry):
    kind, name, required, probe, effect, effect_en = entry
    if kind == "gi":
        ns, ver = probe.split()
        ok, detail = _run_python(GI_CODE, [ns, ver])
    elif kind == "module":
        ok, detail = _run_python(MODULE_CODE, [probe])
    else:
        ok, detail = _tool(probe)
        if ok:
            detail = ""
    return {"kind": kind, "name": name, "required": required, "ok": ok, "detail": detail,
            "effect": "" if ok else effect, "effect_en": "" if ok else effect_en}


def _sysdetect():
    """sysdetect from the same folder, without loading the couch package (that already needs gi)."""
    here = os.path.dirname(os.path.realpath(__file__))
    sys.dont_write_bytecode = True          # never put __pycache__ next to the package (make-dist, versions)
    spec = importlib.util.spec_from_file_location("_couch_sysdetect", os.path.join(here, "sysdetect.py"))
    if spec is None or spec.loader is None:
        return None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def package_hint(os_id, missing, gi_missing):
    table = PACKAGES.get(os_id)
    if not table:
        return ""
    names = []
    if gi_missing and table.get("gi"):
        names.append(table["gi"])
    for name in missing:
        pkg = table.get(name)
        if pkg and pkg not in names:
            names.append(pkg)
    return ("%s %s" % (INSTALL_WORD.get(os_id, ""), " ".join(names))).strip() if names else ""


def check():
    version = sys.version_info[:3]
    items = [{"kind": "python", "name": "Python ≥ %d.%d" % MIN_PYTHON, "required": True,
              "ok": version >= MIN_PYTHON, "detail": "%d.%d.%d" % version, "effect": "", "effect_en": ""}]
    gi_ok, gi_detail = _run_python("import gi\n", [])
    with concurrent.futures.ThreadPoolExecutor(max_workers=6) as pool:
        for entry, result in zip(CHECKS, pool.map(check_one, CHECKS)):
            if entry[0] == "gi" and not gi_ok:
                result.update(ok=False, detail="PyGObject (gi) is missing: " + gi_detail)
            items.append(result)
    try:
        sysinfo = _sysdetect().detect()
    except Exception:                       # detection is a nice-to-have: without it only the package names are missing
        sysinfo = {"os": {"id": "other", "name": "Linux"}}
    os_id = sysinfo.get("os", {}).get("id", "other")
    missing_req = [i["name"] for i in items if i["required"] and not i["ok"]]
    missing_opt = [i["name"] for i in items if not i["required"] and not i["ok"]]
    note = SYSTEM_NOTE.get(os_id, ("", ""))
    return {"ok": not missing_req, "python": "%d.%d.%d" % version, "system": os_id,
            "system_name": sysinfo.get("os", {}).get("name", ""),
            "items": items, "missing_required": missing_req, "missing_optional": missing_opt,
            "packages": package_hint(os_id, missing_req + missing_opt, not gi_ok),
            "note": note[0], "note_en": note[1]}


def load_fake(path):
    """Result from VORBIS_DEPCHECK (dummy for tests). If something is missing, it counts as failed."""
    try:
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
    except (OSError, ValueError) as e:
        return {"ok": False, "items": [], "missing_required": ["VORBIS_DEPCHECK unreadable: %s" % e],
                "missing_optional": [], "packages": "", "note": "", "note_en": ""}
    if not isinstance(data, dict):
        data = {}
    data.setdefault("items", [])
    data.setdefault("missing_required", [])
    data.setdefault("missing_optional", [])
    data["ok"] = bool(data.get("ok")) and not data["missing_required"]
    return data


def lang(env=None):
    """Language of the text output as in install.sh: English if the locale starts with "en", otherwise German."""
    env = os.environ if env is None else env
    loc = env.get("LC_ALL") or env.get("LC_MESSAGES") or env.get("LANG") or ""
    return "en" if loc.lower().startswith("en") else "de"


# Textausgabe: (deutsch, englisch)
_TEXT = {"ok": ("ok   ", "ok   "), "MISSING": ("MISSING", "MISSING"), "missing": ("fehlt", "missing"),
         "required": ("(Pflicht) ", "(required) "), "effect": ("       Consequence: ", "       Effect: "),
         "all": ("All required components are present.", "All required parts are present."),
         "lacking": ("Required parts are missing: ", "Required parts are missing: "),
         "packages": ("Package names on this system (for reference only): ",
                      "Package names on this system (for reference only): ")}
_DETAIL_EN = (("PyGObject (gi) is missing", "PyGObject (gi) is missing"), ("not in PATH", "not in PATH"))


def text(result, language=None):
    en = (language or lang()) == "en"

    def say(key):
        return _TEXT[key][1 if en else 0]

    lines = []
    for item in result.get("items", []):
        mark = say("ok") if item.get("ok") else say("MISSING" if item.get("required") else "missing")
        extra = item.get("detail") if not item.get("ok") else ""
        if en and extra:
            for de, eng in _DETAIL_EN:
                extra = extra.replace(de, eng)
        lines.append("%s  %-22s %s%s" % (mark, item.get("name", ""), say("required") if item.get("required") and not
                                           item.get("ok") else "", extra or ""))
        effect = item.get("effect_en" if en else "effect") or (item.get("effect") if en else "")
        if not item.get("ok") and effect:
            lines.append(say("effect") + effect)
    if result.get("ok"):
        lines.append(say("all"))
    else:
        lines.append(say("lacking") + ", ".join(result.get("missing_required", [])))
    if result.get("packages"):
        lines.append(say("packages") + result["packages"])
    note = result.get("note_en" if en else "note") or (result.get("note") if en else "")
    if note and not result.get("ok"):
        lines.append(note)
    return "\n".join(lines)


def main(argv):
    args = argv[1:]
    if any(a not in ("--json",) for a in args):
        sys.stderr.write("%s: couch-home --check [--json]\n" % ("Usage" if lang() == "en" else "Usage"))
        return 2
    fake = os.environ.get("VORBIS_DEPCHECK")
    result = load_fake(fake) if fake else check()
    try:
        sys.stdout.reconfigure(errors="replace")
    except (AttributeError, ValueError):
        pass
    if "--json" in args:
        print(json.dumps(result, ensure_ascii=False, indent=1))
    else:
        print(text(result))
    return 0 if result.get("ok") else 1


if __name__ == "__main__":
    sys.exit(main(sys.argv))
