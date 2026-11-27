"""Widget bar on Home (E126): wiring, hooked in via wiring.PARTS (after "trophies").

At the bottom of Home are cards (web/js/components/widgets.js): storage of the games disk, total trophies
(trophies.summary, E124), wishlist offers (E122) and Recently played (the Home row, without core).
Each widget can be hidden under Settings › Home screen › Widgets (settings/home.py).

    widgets.get {}           -> {storage: {path, label, free, total} | null, deals: {count, best, checked} | null}
                                in the pool (statvfs may hang on a sleeping disk, never in the main loop)
    sys.state.widgets        {storage, trophies, deals, recent}: which widgets are on (ui.widget_*)

deals only reads <state>/wishlist-deals.json (store/wishlist.py writes it): number of currently reported offers, the
biggest discount and when it was last checked; null as long as it was never checked (no Steam login in the store).
"""
from __future__ import annotations

import json
import os
from typing import Any

from . import log, paths

_log = log.get("wiring.widgets")

KEYS = {"storage": "ui.widget_storage", "trophies": "ui.widget_trophies", "deals": "ui.widget_deals",
        "recent": "ui.widget_recent"}
DEFAULTS = {key: True for key in KEYS.values()}
DEALS_FILE = "wishlist-deals.json"


def storage(path: str | None = None) -> dict | None:
    """Free and total space on the games disk; None if it is currently missing."""
    path = path or paths.games_disk()
    try:
        if not os.path.isdir(path):
            return None
        st = os.statvfs(path)
    except OSError:
        return None
    return {"path": path, "label": os.path.basename(os.path.normpath(path)) or path,
            "free": st.f_bavail * st.f_frsize, "total": st.f_blocks * st.f_frsize}


def deals(state_dir: str | None = None) -> dict | None:
    """Wishlist offers from the state of E122; None = never checked."""
    try:
        with open(os.path.join(state_dir or paths.state_dir(), DEALS_FILE), encoding="utf-8") as f:
            data = json.load(f)
    except (OSError, ValueError):
        return None
    if not isinstance(data, dict):
        return None
    checked = data.get("checked_at")
    reported = data.get("reported") if isinstance(data.get("reported"), dict) else {}
    found = [v for k, v in reported.items() if str(k).isdigit() and isinstance(v, int) and not isinstance(v, bool) and v > 0]
    if not isinstance(checked, (int, float)) or isinstance(checked, bool):
        return None if not found else {"count": len(found), "best": max(found), "checked": 0}
    return {"count": len(found), "best": max(found, default=0), "checked": int(checked)}


def flags(config: Any) -> dict:
    out = {}
    for name, key in KEYS.items():
        try:
            out[name] = bool(config.get(key, True))
        except Exception:  # noqa: BLE001 (kaputte Einstellung: Vorgabe an)
            out[name] = True
    return out


def extend(wiring: Any) -> None:
    app = wiring.app
    add = getattr(app.config, "add_defaults", None)
    if add is not None:
        add(dict(DEFAULTS))

    def get(params: dict) -> Any:
        return wiring._bg(lambda: {"storage": storage(), "deals": deals()})

    app.rpc.register("widgets.get", get)

    def push() -> None:
        app.state.update(widgets=flags(wiring.config))
    push()
    on_change = getattr(wiring.config, "on_change", None)
    if callable(on_change):
        on_change("ui.widget_", lambda _key, _value: wiring.main.post(push))
