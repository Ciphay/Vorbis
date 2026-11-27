"""The paired TV (E142): <config>/tv/tv.json (0600), next to the keys.

  host        address (IPv4 or hostname) last used to talk to the TV
  name        name from discovery (mDNS) or the address that was entered; display only
  hostname    hostname from discovery: if the address no longer answers (new address via DHCP), the part
              searches for the TV again under this name or name
  mac, iface  MAC and network device from the neighbour table (Wake-on-LAN)
  paired_at   when it was paired
  adb         whether "detect inputs more precisely" worked (the key is stored in adbkey)
  ports       learned HDMI inputs [{port, id, name, state}] (adb)
  pc_port     the PC's input; pc_from: "adb" (worked during detection) or "edid"
  boot        boot_id after which a wake-up already happened (switch on after a real start, once per start)

"Forget pairing" writes an empty file; the keys stay (SAFETY: deletion only goes through trash.py).
"""
from __future__ import annotations

import json
import logging
import os
import threading

from .. import system

log = logging.getLogger("couch.tv")

FILE = "tv.json"
KEYS = ("host", "name", "hostname", "mac", "iface", "paired_at", "adb", "ports", "pc_port", "pc_from", "boot")
MAX_BYTES = 256 * 1024


class Store:
    def __init__(self, folder: str):
        self.folder = folder
        self.path = os.path.join(folder, FILE)
        self._lock = threading.Lock()
        self._data: dict | None = None

    def _load(self) -> dict:
        if self._data is None:
            data: dict = {}
            try:
                fd = os.open(self.path, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC)
                with os.fdopen(fd, "rb") as f:
                    raw = json.loads(f.read(MAX_BYTES).decode("utf-8"))
                if isinstance(raw, dict):
                    data = {k: v for k, v in raw.items() if k in KEYS}
            except FileNotFoundError:
                pass
            except (OSError, ValueError, UnicodeDecodeError) as e:
                log.warning("tv.json unreadable: %s", e)
            self._data = data
        return self._data

    def get(self, key: str, default=None):
        with self._lock:
            return self._load().get(key, default)

    def all(self) -> dict:
        with self._lock:
            return json.loads(json.dumps(self._load()))

    def update(self, **values) -> None:
        with self._lock:
            data = dict(self._load())
            for k, v in values.items():
                if k not in KEYS:
                    raise KeyError(k)
                if v is None:
                    data.pop(k, None)
                else:
                    data[k] = v
            if data == self._data and os.path.exists(self.path):
                return
            self._write(data)

    def clear(self) -> None:
        with self._lock:
            self._write({})

    def _write(self, data: dict) -> None:
        os.makedirs(self.folder, mode=0o700, exist_ok=True)
        system.write_atomic(self.path, json.dumps(data, ensure_ascii=False, indent=1) + "\n", mode=0o600)
        self._data = data

    def paired(self) -> bool:
        return bool(self.get("host")) and bool(self.get("paired_at"))
