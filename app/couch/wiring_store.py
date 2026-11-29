"""Store at the core (blueprint E68): RPC store.* and the downloads of Steam games via Aurelia.

Reading (catalog, account, entries on disk) runs in the worker thread. The Steam downloads (install,
update, verify, move, uninstall) are run by store/aurelia_downloads.py via `aurelia install|update|verify|move|
uninstall`; the queue lives in <state>/store-steam.json and survives a restart. Those of
GOG and Epic live in store-gog.json and store-epic.json (E99, 0600) and carry on after the
ready signal. GOG and itch.io (wiring_itch.py, E100) share _FolderQueue: their own
download into a marked folder on the store level <games folder>/<GOG|itch.io>/<title>.
Progress: sys.state.store_jobs [{store, id, title, percent, state, text, kind?, done, total,
speed, eta}] (Control Center › Downloads; bytes, bytes/s, seconds), one collection point for all
shops (publish_jobs). The result is a notification, after which the library re-reads.
"""
from __future__ import annotations

import json
import os
import secrets
import signal
import subprocess
import threading
import time
import uuid
from typing import Any

from . import log, paths
from .store import steam as steam_store
from .installer import winsetup
from .store import steam_account, steam_install

_log = log.get("wiring.store")
OPEN_WAIT_S = 1.5               # opening a game waits at most this long for the update check (it was started when the game was selected)
ACCOUNT_TTL_S = 120.0
ERROR_TTL_S = 10.0              # Konto-Abfrage gescheitert (Netz): so bald wieder fragen (E99)
PURCHASE_WATCH_S = 20 * 60      # how long after "Buy" to check whether the game is now yours
PURCHASE_STEP_S = 10.0
MSG_NO_SHOP = "This store isn't available right now."     # store.* with a shop that has no part of its own
STATES = {"queued": "Waiting",
          "downloading": "Installing …", "cancelling": "Cancelling …", "removing": "Uninstalling …"}
# Order under Downloads; launcher shops afterwards (E100: itch.io after Epic)
STORE_ORDER = {"steam": 0, "gog": 1, "epic": 2, "itch": 3}


def publish_jobs(app: Any, stores: set, jobs: list) -> None:
    """Main loop: replace the jobs of these shops in sys.state.store_jobs (E99). One collection point
    for all queues (Steam, GOG, Epic; the launchers via wiring.store_publish_jobs): the old
    state is only read here, never in another thread (otherwise ghost downloads)."""
    state = app.state
    old = (state.value("store_jobs") or []) if hasattr(state, "value") else []
    merged = [j for j in old if j.get("store") not in stores] + list(jobs)
    merged.sort(key=lambda j: STORE_ORDER.get(j.get("store"), len(STORE_ORDER)))   # stable: per shop as delivered
    state.update(store_jobs=merged)


class _Rate:
    """Speed from byte counts, smoothed, for "12 MB/s · about 9 min left" (E99)."""

    def __init__(self, clock=time.monotonic):
        self.clock = clock
        self.at: float | None = None
        self.base = 0
        self.speed = 0.0

    def update(self, done: int) -> None:
        now = self.clock()
        if self.at is None or done < self.base:
            self.at, self.base = now, done
            return
        dt = now - self.at
        if dt < 2.0:
            return
        now_speed = (done - self.base) / dt
        self.speed = now_speed if self.speed <= 0 else 0.7 * self.speed + 0.3 * now_speed
        self.at, self.base = now, done

    def view(self, done, total) -> dict:
        out = {"done": int(done or 0), "total": int(total or 0), "speed": int(self.speed), "eta": 0}
        if self.speed > 0 and out["total"] > out["done"]:
            out["eta"] = int((out["total"] - out["done"]) / self.speed)
        return out


def _installer_running(path: str) -> bool:
    """Is there a separate process that has this installer on its command line (Linux path or Z:\\…)?
    Read-only (/proc)."""
    plain = os.fsencode(path)
    windows = os.fsencode(winsetup.windows_dir(path)).lower()
    uid, me = os.getuid(), os.getpid()
    try:
        names = os.listdir("/proc")
    except OSError:
        return False
    for name in names:
        if not name.isdigit() or int(name) == me:
            continue
        try:
            if os.stat("/proc/" + name).st_uid != uid:
                continue
            with open("/proc/%s/cmdline" % name, "rb") as fh:
                cmd = fh.read()
        except OSError:
            continue
        if plain in cmd or windows in cmd.lower():
            return True
    return False


def installer_launch(wiring: Any, entry_id: str, title: str, installer: str, detail: dict | None = None,
                     proc_root: str = "/proc") -> tuple:
    """(umu-run, environment) for an installer that runs invisibly in the prefix of the later entry entry_id
    (GOG E99, itch.io E100, own setup.exe E114): the same prefix as at the later launch, because
    proton.build derives it from the entry ID (<prefixes>/local-<id>). Blocking (disk, /proc).
    E101: If the only Proton build is damaged, or Wine is already working in the prefix, it raises
    winsetup.InstallError with the launcher's sentence; then nothing starts."""
    from .launch import proton
    from .launch.spec import LaunchError, strip_env
    from .library.model import Entry
    from .proc.manager import SCRUB
    ctx = getattr(wiring, "launch", None)
    if ctx is None:
        raise winsetup.InstallError("Proton isn't ready right now. Try again in a moment.")
    temp = Entry(id=entry_id, title=title, source="local",
                 detail=dict({"platform": "windows", "install_dir": os.path.dirname(installer),
                              "exe": os.path.basename(installer)}, **(detail or {})))
    try:
        spec = proton.build(temp, ctx, check=False)
        prefix = str((spec.env or {}).get("WINEPREFIX") or "")
        if prefix:
            proton.prefix_free(prefix, str((spec.env or {}).get("PROTONPATH") or ""), proc_root)
    except LaunchError as e:
        raise winsetup.InstallError(e.message) from e
    # As with the AppManager (E99): session leftovers removed (SCRUB) and spec.unset including patterns ("LUTRIS_*");
    # before, it compared literally, and patterns remained
    env = strip_env(dict(os.environ), SCRUB + tuple(spec.unset or ()))
    env.update(spec.env or {})
    try:
        display = wiring.app.gs.game_display()
    except Exception:
        display = None
    if display:
        env["DISPLAY"] = display
    return spec.argv[0], env


# ---------------------------------------------------------------- RPC
def extend(wiring: Any) -> None:
    app = wiring.app
    rpc = app.rpc
    ctx = getattr(wiring, "sources", None)
    if ctx is None:
        from .library.sources import SourceContext
        ctx = SourceContext()
    # Prices in the user's country and currency, texts in the UI language (config store.country overrides the locale)
    from . import i18n
    steam_store.configure(str(app.config.get("store.country", "") or ""), i18n.language(app.config))
    shop = steam_store.SteamStore(os.path.join(paths.cache_dir(), "store", "steam"))
    # Com o Aurelia, os downloads passam por ele (sem Steam, sem .acf, sem Xvfb); sem ele, o caminho antigo
    from .store import aurelia_downloads
    downloads = aurelia_downloads.AureliaDownloads(wiring, ctx)
    wiring.store_downloads = downloads
    from .store import steam_updates
    gate = steam_updates.Gate()
    wiring.steam_update_gate = gate
    wiring.store_publish_jobs = lambda stores, jobs: publish_jobs(app, set(stores), jobs)    # main loop
    account = {"at": 0.0, "data": None, "good": None}
    account_lock = threading.Lock()

    def get_account(force: bool = False) -> dict:
        with account_lock:
            data = account["data"]
            ttl = ERROR_TTL_S if data is not None and data.get("error") else ACCOUNT_TTL_S
            if not force and data is not None and time.monotonic() - account["at"] < ttl:
                return data
            good = account["good"]
        cookies = steam_account.browser_cookies(os.path.join(paths.data_dir(), "browser", "cookies.sqlite"))
        data = steam_account.userdata(cookies)
        if data.get("error") and good is not None:
            # network briefly gone (E99): the last good state applies, after ERROR_TTL_S it asks again
            data = dict(good, error=True)
        with account_lock:
            account.update(at=time.monotonic(), data=data)
            if not data.get("error"):
                account["good"] = data
        return data

    def annotate(cards: list[dict]) -> list[dict]:
        acct = get_account()
        info = steam_install.manifests(ctx)
        queued = {j["appid"] for j in downloads.jobs()}
        for c in cards:
            appid = int(c["id"])
            m = info.get(appid)
            # installed = bit 4 as in the library (E99): an open update does not turn it into a download
            c["installed"] = steam_install.present(m)
            c["update_pending"] = steam_install.update_pending(m)
            c["downloading"] = appid in queued or (bool(m) and not c["installed"])
            c["owned"] = appid in acct["owned"] or c["installed"]
            c["wishlist"] = appid in acct["wishlist"]
        return cards

    def steam_owned() -> dict:
        """Tab "My games": what belongs to you (games only), names from Steam's cache."""
        acct = get_account()
        cards = [steam_store.SteamStore.card(appid, name) for appid, name in steam_install.owned_games(ctx, acct["owned"])]
        for c in cards:
            c["price"] = ""
        return {"id": "owned", "title": "My games", "items": annotate(cards)}

    def steam_front(params: dict) -> dict:
        """Login, genres and "My games"; the page fetches the lists with store.list (E70)."""
        acct = get_account()
        return {"ok": True, "sections": [steam_owned()], "loggedIn": acct["logged_in"], "genres": steam_store.genres()}

    def steam_list(params: dict) -> dict:
        """One page of a tab or of the search (E70): {items, total, more}."""
        try:
            page = shop.browse(str(params.get("tab") or ""), int(params.get("page") or 0),
                               str(params.get("genre") or ""), str(params.get("query") or ""))
        except (steam_store.StoreError, ValueError) as e:
            return {"ok": False, "message": str(e), "items": [], "total": 0, "more": False}
        annotate(page["items"])
        return {"ok": True, **page}

    def steam_delisted(appid: int, info: dict | None) -> dict:
        """Own game that the shop no longer carries (E99): a brief page from Steam's appinfo,
        installable like any other (as with Epic)."""
        name = steam_install.app_name(ctx, appid) or str((info or {}).get("name") or "") or "Steam game %d" % appid
        d = steam_store.SteamStore.card(appid, name)
        d.update(type="game", short="", about="", hero=steam_store.CDN % (appid, "library_hero.jpg"),
                 cover=steam_store.CDN % (appid, "library_600x900.jpg"), screenshots=[], free=False, buyable=False,
                 release="", coming_soon=False, developers=[], publishers=[], genres=[], metacritic=0, controller="",
                 linux=False, size_gb=0.0, url="%s/app/%d/" % (steam_store.SHOP, appid), deck="", protondb="",
                 hint="The Steam store no longer lists this game. You can still install it.")
        try:
            real = shop.assets([appid]).get(appid) or {}
        except steam_store.StoreError:
            real = {}
        d.update({k: real[k] for k in ("hero", "cover") if real.get(k)})
        if real.get("header"):
            d["image"] = real["header"]
        return d

    def steam_item(params: dict) -> dict:
        appid = _appid(params)
        if appid is None:
            return {"ok": False, "message": "This game doesn't exist."}
        try:
            d = shop.details(appid)
            d["deck"] = shop.deck(appid)
            d["protondb"] = shop.protondb(appid)
        except steam_store.NotListed as e:
            # only if the shop really delivers nothing; without network it stays with the message (E99)
            info = steam_install.manifests(ctx).get(appid)
            if appid not in get_account()["owned"] and not steam_install.present(info):
                return {"ok": False, "message": str(e)}
            d = steam_delisted(appid, info)
        except steam_store.StoreError as e:
            return {"ok": False, "message": str(e)}
        annotate([d])
        job = next((j for j in downloads.jobs() if j["appid"] == appid), None)
        d["job"] = {"percent": job.get("percent", 0), "state": job.get("state"), "text": STATES.get(job.get("state"), "")} if job else None
        d["entryId"] = "steam:%d" % appid
        d["loggedIn"] = get_account()["logged_in"]
        libs = steam_install.libraries(ctx)
        lib = steam_install.pick_library(libs, str(app.config.get("store.steam_library", "") or ""), paths.games_disk())
        d["library"] = {"path": lib["path"], "free_gb": round(lib["free"] / 2**30)} if lib else None
        return {"ok": True, "item": d}

    def disk_choices(libs: list) -> list[dict]:
        """One Aurelia library per disk: [{path, free, free_gb, label}]. On a disk with several libraries the one of
        Aurelia (its own folder, "Aurelia" in the name) is taken, otherwise the first."""
        groups: dict = {}
        for lib in libs:
            try:
                dev = os.stat(lib["path"]).st_dev
            except OSError:
                continue
            groups.setdefault(dev, []).append(lib)
        out = []
        for members in groups.values():
            best = next((l for l in members if "aurelia" in l["path"].lower()), members[0])
            part = getattr(wiring, "diskgames_part", None)
            label = ""
            try:
                df = subprocess.run(["df", "--output=target", best["path"]], capture_output=True, text=True, timeout=5).stdout
                target = df.strip().splitlines()[-1]
                label = part._label(target) if part is not None else os.path.basename(target) or target
            except Exception:  # noqa: BLE001
                label = ""
            out.append({"path": best["path"], "free": best["free"], "free_gb": round(best["free"] / 2**30), "label": label})
        out.sort(key=lambda c: -c["free"])
        return out

    def steam_install_rpc(params: dict) -> dict:
        appid = _appid(params)
        if appid is None:
            return {"ok": False, "message": "This game doesn't exist."}
        info = steam_install.manifests(ctx).get(appid)
        via_aurelia = isinstance(downloads, aurelia_downloads.AureliaDownloads)
        if steam_install.present(info) or (via_aurelia and appid in aurelia_downloads.installed_ids()):
            # E99: also with an open update; a job for it removed the entry when cancelled
            return {"ok": False, "message": "The game is already installed."
                    + (" Steam will download the update before the next launch." if steam_install.update_pending(info) else "")}
        # Always ask where to install (no network first): the page opens its menu at once and fills in these disks. Room is
        # checked only after the choice (below).
        choices = disk_choices(steam_install.libraries(ctx))
        chosen = str((params or {}).get("library") or "")
        if choices and not any(c["path"] == chosen for c in choices):
            return {"ok": False, "needsLibrary": True, "title": str((params or {}).get("title") or ""),
                    "libraries": [{k: c[k] for k in ("path", "free_gb", "label")} for c in choices]}
        acct_data = get_account()
        # With Aurelia, ownership comes from Aurelia's list, not from the Vorbis browser's cookies
        owned = aurelia_downloads.owned_ids() if via_aurelia else set()
        if via_aurelia and owned:
            acct_data = dict(acct_data, owned=owned, error=None)
        if appid not in acct_data["owned"]:
            if acct_data.get("error"):
                return {"ok": False, "message": "Steam can't be reached right now. Try again in a moment."}
            return {"ok": False, "message": "You don't own this game (yet). Buy it first."}
        try:
            d = shop.details(appid)
            name, need = d["title"], float(d.get("size_gb") or 0) * 1e9
        except steam_store.NotListed as e:
            # Own game that the shop no longer carries (E99): name from appinfo, size unknown
            name, need = steam_install.app_name(ctx, appid), 0.0
            if not name:
                return {"ok": False, "message": str(e)}
        except steam_store.StoreError as e:
            return {"ok": False, "message": str(e)}             # network: not without a space check
        lib = next((c for c in choices if c["path"] == chosen), None) if chosen else None
        if lib is None and choices:
            lib = choices[0]
        if lib is None:
            return {"ok": False, "message": "No Steam library to install into."}
        if need:
            # What an interrupted download already holds in that library does not need room again
            need = max(0.0, need - steam_install.installed_bytes(lib["path"], appid))
        if need and lib["free"] < need * 1.1:
            return {"ok": False, "message": "Not enough space on %s (%d GB free, %d GB needed)."
                    % (lib["path"], lib["free"] // 2**30, round(need / 1e9))}
        downloads.add(appid, name, lib["path"], steam_install.install_dir_name(ctx, appid, name))
        _log.info("Store: %s (%d) is being installed to %s", name, appid, lib["path"])
        return {"ok": True, "message": "“%s” is being installed in the background. You can see the progress under Downloads." % name}

    def steam_uninstall(params: dict) -> dict:
        appid = _appid(params)
        if appid is None:
            return {"ok": False, "message": "This game doesn't exist."}
        if wiring.main.call(app.procs.by_entry, "steam:%d" % appid) is not None:     # runs in the worker thread
            return {"ok": False, "message": "Close the game first to uninstall it."}
        info = install_info(appid)
        if info is None:
            return {"ok": False, "message": "The game isn't installed."}
        name = info["name"] or str(params.get("title") or "The game")
        downloads.uninstall(appid, name, info["lib"])
        _log.info("Store: %s (%d) is being uninstalled", name, appid)
        return {"ok": True, "message": "Uninstalling “%s”." % name}

    def install_info(appid: int) -> dict | None:
        """The game's manifest; otherwise (Aurelia-only library, outside Steam's libraryfolders) what `aurelia list` says."""
        info = steam_install.manifests(ctx).get(appid)
        if info is not None:
            return info
        from .library import aurelia as _aur
        game = next((g for g in aurelia_downloads.owned_games() if g.get("app_id") == appid and g.get("is_installed")), None)
        path = str((game or {}).get("install_path") or "")
        if not path:
            return None
        return {"lib": _aur._library_of(path), "name": str(game.get("name") or ""), "path": "", "flags": 4}

    def steam_update(params: dict) -> dict:
        appid = _appid(params)
        if appid is None or not via_aurelia_store():
            return {"ok": False, "message": "This game doesn't exist."}
        if wiring.main.call(app.procs.by_entry, "steam:%d" % appid) is not None:
            return {"ok": False, "message": "Close the game first to update it."}
        info = install_info(appid)
        if info is None:
            return {"ok": False, "message": "The game isn't installed."}
        name = info["name"] or str(params.get("title") or "The game")
        downloads.add(appid, name, info["lib"], "", update=True)
        gate.updated(appid)
        _log.info("Store: %s (%d) is being updated", name, appid)
        return {"ok": True, "message": "“%s” is being updated in the background. You can follow the progress under Downloads." % name}

    def steam_update_check(params: dict) -> dict:
        """Right before a game opens: does it have an update? Never blocks the start (any problem is "no update")."""
        appid = _appid(params)
        if appid is None or not via_aurelia_store() or downloads.find(appid) is not None:
            return {"ok": True, "update": False}
        r = gate.ask(appid, wait=OPEN_WAIT_S)
        return {"ok": True, "update": bool(r["update"]), "title": r["title"]}

    def steam_update_skip(params: dict) -> dict:
        """"Not now": the game opens without updating and is not asked about again for a while."""
        appid = _appid(params)
        if appid is not None:
            gate.decline(appid)
        return {"ok": True}

    def _aurelia_json(args: list, timeout: float = 60.0) -> dict:
        exe = aurelia_downloads.aurelia_binary()
        if not exe:
            return {"error": "Aurelia was not found."}
        from .launch import aurelia_env
        try:
            done = subprocess.run([exe, "--json", *args], stdin=subprocess.DEVNULL, env=aurelia_env(), capture_output=True,
                                  text=True, timeout=timeout)
        except (OSError, subprocess.SubprocessError) as e:
            return {"error": str(e)}
        out = aurelia_downloads._last_json(done.stdout)
        if done.returncode != 0 and not out.get("error"):
            out["error"] = (done.stderr.strip() or "código %d" % done.returncode)[:300]
        return out

    def _set_dlc(appid: int, params: dict, running: bool) -> dict:
        """A DLC on or off. The choice is kept for the game (also before it is installed: the download takes only the DLC that are on);
        for an installed game Aurelia flips it in the game's appmanifest, and a DLC turned on that was never downloaded is queued."""
        dlc_id = params.get("dlc")
        if not isinstance(dlc_id, int):
            return {"ok": False, "message": "This DLC does not exist."}
        on = bool(params.get("enabled"))
        info = install_info(appid)
        if info is not None and running:
            return {"ok": False, "message": "Close the game first."}
        off = aurelia_downloads.dlc_off(app.config, appid)
        (off.discard if on else off.add)(dlc_id)
        table = dict(app.config.get(aurelia_downloads.DLC_OFF_KEY, {}) or {})
        if off:
            table[str(appid)] = sorted(off)
        else:
            table.pop(str(appid), None)
        app.config.set(aurelia_downloads.DLC_OFF_KEY, table)
        if info is None:
            return {"ok": True, "message": ""}
        r = _aurelia_json(["enable" if on else "disable", str(dlc_id)])
        if r.get("error"):
            return {"ok": False, "message": str(r["error"])}
        if on:
            item = next((d for d in (_aurelia_json(["dlc", str(appid)]).get("dlc") or []) if isinstance(d, dict) and d.get("app_id") == dlc_id), None)
            if item is not None and item.get("owned") and not item.get("installed") and int(item.get("size_bytes") or 0) > 0:
                downloads.add(dlc_id, str(item.get("name") or "DLC %d" % dlc_id), info["lib"], "")
                return {"ok": True, "message": "“%s” is being downloaded. You can follow the progress under Downloads." % str(item.get("name") or "DLC")}
        return {"ok": True, "message": ""}

    def steam_manage(params: dict) -> dict:
        """Management of an Aurelia game: info | branch | dlc | verify | move (branches, DLC, verify, move)."""
        appid = _appid(params)
        op = str(params.get("op") or "")
        if appid is None or not via_aurelia_store():
            return {"ok": False, "message": "This game doesn't exist."}
        running = wiring.main.call(app.procs.by_entry, "steam:%d" % appid) is not None
        if op == "dlc":
            return _set_dlc(appid, params, running)
        if op == "info":
            branches = _aurelia_json(["branches", str(appid)]).get("branches")
            dlc = _aurelia_json(["dlc", str(appid)]).get("dlc")
            off = aurelia_downloads.dlc_off(app.config, appid)
            out_dlc = [{"id": int(d["app_id"]), "name": str(d.get("name") or "DLC %s" % d["app_id"]),
                        "size": int(d.get("size_bytes") or 0),
                        "enabled": not d.get("disabled") and int(d["app_id"]) not in off}
                       for d in (dlc if isinstance(dlc, list) else []) if isinstance(d, dict) and d.get("owned")]
            libs = steam_install.libraries(ctx)
            mine = install_info(appid) or {}
            game = next((g for g in aurelia_downloads.owned_games() if g.get("app_id") == appid), {})
            return {"ok": True, "current": str(mine.get("lib") or ""), "branch": str(game.get("active_branch") or ""), "branches": [str(b) for b in branches] if isinstance(branches, list) else [],
                    "dlc": out_dlc, "libraries": [{"path": l["path"], "free_gb": round(l["free"] / 2**30)} for l in libs]}
        if running:
            return {"ok": False, "message": "Close the game first."}
        info = install_info(appid)
        if info is None:
            return {"ok": False, "message": "The game isn't installed."}
        name = info["name"] or str(params.get("title") or "The game")
        if op == "branch":
            branch = str(params.get("value") or "").strip()
            if not branch:
                return {"ok": False, "message": "No branch selected."}
            r = _aurelia_json(["set-branch", str(appid), branch])
            if r.get("error"):
                return {"ok": False, "message": str(r["error"])}
            return {"ok": True, "message": "“%s” now uses the “%s” branch. Install the update under “Update”." % (name, branch)}
        if op == "verify":
            downloads.add(appid, name, info["lib"], "", op="verify")
            return {"ok": True, "message": "“%s” is being verified. You can follow the progress under Downloads." % name}
        if op == "move":
            dest = str(params.get("value") or "")
            if not dest or os.path.realpath(dest) == os.path.realpath(info["lib"]):
                return {"ok": False, "message": "The game is already there."}
            downloads.add(appid, name, info["lib"], "", op="move", dest=dest)
            return {"ok": True, "message": "“%s” is being moved. You can follow the progress under Downloads." % name}
        return {"ok": False, "message": "Unknown action."}

    def via_aurelia_store() -> bool:
        return isinstance(downloads, aurelia_downloads.AureliaDownloads)

    def steam_cancel(params: dict) -> dict:
        appid = _appid(params)
        job = next((j for j in downloads.jobs() if j["appid"] == appid), None) if appid is not None else None
        if job is not None and job.get("uninstall"):
            return {"ok": False, "message": "The uninstall is already running and can't be canceled."}
        if appid is None or not downloads.cancel(appid):
            return {"ok": False, "message": "This download isn't running."}
        return {"ok": True, "message": "Canceling the download."}

    def steam_pause(params: dict) -> dict:
        appid = _appid(params)
        if appid is None or not hasattr(downloads, "pause") or not downloads.pause(appid):
            return {"ok": False, "message": "This download can't be paused."}
        return {"ok": True, "message": "Download paused."}

    def steam_resume(params: dict) -> dict:
        appid = _appid(params)
        if appid is None or not hasattr(downloads, "resume") or not downloads.resume(appid):
            return {"ok": False, "message": "This download isn't paused."}
        return {"ok": True, "message": "Download resumed."}

    def open_url(url: str, close_other: bool = False, close_after: str = "") -> Any:
        """Address in Vorbis OS's browser. close_after "steam-login"/"gog-login": the
        browser closes itself after the login (back into the store)."""
        from .launch import apps
        from . import steamweb
        if steamweb.is_steam_url(url):
            steamweb.write_file()               # the Aurelia account goes to the browser (no login); only what is already cached
        running = app.procs.by_entry("app:browser")
        if running is not None:
            try:
                tmp = paths.browser_open_file() + ".neu"
                with open(tmp, "w", encoding="utf-8") as fh:
                    json.dump({"url": url, "at": time.time(), "close": close_after}, fh)
                os.replace(tmp, paths.browser_open_file())
            except OSError as e:
                return {"ok": False, "message": "The browser can't be controlled right now: %s" % e}
            app.shell.focus_app(running)
            return {"ok": True}
        apps.PENDING_OPEN["app:browser"] = (url, time.monotonic(), close_after)
        try:
            # If something else is in front, the page asks as for every start (needsConfirm, closeOther)
            return app.shell.launch("app:browser", close_other=close_other)
        except Exception as e:  # noqa: BLE001
            apps.PENDING_OPEN.pop("app:browser", None)
            return {"ok": False, "message": getattr(e, "message", str(e))}

    # ------------------------------------------------------------ Kauf beobachten (E71)
    watching: dict = {}                         # (shop, number) -> end of the watching

    extra_owned: dict = {}                      # weitere Shops (wiring_launchers, E94): shop -> fn(pid) -> bool

    def owned_now(store_id: str, pid: Any) -> bool:
        try:
            if store_id in extra_owned:
                return bool(extra_owned[store_id](pid))
            return pid in get_account(force=True)["owned"]
        except Exception as e:                  # network gone: again at the next step
            _log.debug("Store: ownership of %s %s unknown: %s", store_id, pid, e)
            return False

    def watch_purchase(store_id: str, pid: Any, title: str) -> None:
        """After "Buy": every PURCHASE_STEP_S check whether the game now belongs to you. Then close the
        browser, report and have the store shown again (request 2026-10-19: the browser stayed
        open after the purchase, the game only appeared after a detour under "My games")."""
        key = (store_id, pid)
        if key in watching:
            watching[key] = time.monotonic() + PURCHASE_WATCH_S
            return
        watching[key] = time.monotonic() + PURCHASE_WATCH_S
        if owned_now(store_id, pid):
            watching.pop(key, None)             # already owned (e.g. only viewed): nothing to do
            return
        away_since = None
        try:
            while time.monotonic() < watching.get(key, 0):
                time.sleep(PURCHASE_STEP_S)
                try:
                    running = wiring.main.call(lambda: app.procs.by_entry("app:browser"))
                except RuntimeError:            # Home is ending
                    return
                if owned_now(store_id, pid):
                    _log.info("Store: %s (%s %s) gekauft", title, store_id, pid)

                    def done() -> None:
                        browser = app.procs.by_entry("app:browser")
                        if browser is not None:
                            app.shell.close_app(browser)
                        app.notify.push("“%s” is now yours" % title, "You can install it now.", icon="check")
                        rpc.emit("store.owned", {"store": store_id, "id": str(pid)})
                    wiring.main.post(done)
                    return
                # browser closed (without purchase): keep checking for another minute, then stop
                away_since = None if running is not None else (away_since or time.monotonic())
                if away_since and time.monotonic() - away_since > 60:
                    return
        finally:
            watching.pop(key, None)

    def steam_buy(params: dict) -> Any:
        appid = _appid(params)
        if appid is None:
            return {"ok": False, "message": "This game doesn't exist."}
        with account_lock:
            account["at"] = 0.0                 # ask again after the purchase
        threading.Thread(target=watch_purchase, args=("steam", appid, str(params.get("title") or "The game")),
                         name="couch-store-kauf", daemon=True).start()
        return open_url("%s/app/%d/" % (steam_store.SHOP, appid), bool(params.get("closeOther")))

    def steam_login(params: dict) -> Any:
        with account_lock:
            account["at"] = 0.0
        return open_url(steam_account.LOGIN, bool((params or {}).get("closeOther")), "steam-login")

    # ------------------------------------------------------------ dispatch by shop
    routes = {
        # store.search and store.account are gone (E99): the search runs via store.list (E70)
        "store.front": ({"steam": steam_front}, True),
        "store.list": ({"steam": steam_list}, True),
        "store.item": ({"steam": steam_item}, True),
        "store.install": ({"steam": steam_install_rpc}, True),
        "store.update": ({"steam": steam_update}, True),
        "store.manage": ({"steam": steam_manage}, True),
        "store.cancel": ({"steam": steam_cancel}, False),
        "store.updateCheck": ({"steam": steam_update_check}, True),
        "store.updateSkip": ({"steam": steam_update_skip}, False),
        "store.pause": ({"steam": steam_pause}, False),
        "store.resume": ({"steam": steam_resume}, False),
        "store.buy": ({"steam": steam_buy}, False),
        "store.login": ({"steam": steam_login}, False),
        "store.uninstall": ({"steam": steam_uninstall}, True),
    }

    def route(fns: dict, in_bg: bool):
        def call(params):
            params = params or {}
            fn = fns.get(str(params.get("store") or "steam"))
            if fn is None:
                return {"ok": False, "message": MSG_NO_SHOP}
            return wiring._bg(fn, params) if in_bg else fn(params)
        return call

    for name, (fns, in_bg) in routes.items():
        rpc.register(name, route(fns, in_bg))
    wiring.store_routes = {name: fns for name, (fns, _bg) in routes.items()}
    wiring.store_open_url = open_url
    wiring.store_steam_account = get_account    # E122: wishlist (wiring_wishlist.py), call in the worker thread
    wiring.store_watch_purchase = watch_purchase
    wiring.store_extra_owned = extra_owned

    art_memo: dict = {}

    def home_art(params: dict) -> dict:
        """Background of the store tile in Home (request 2026-10-21): the wide image of one of the first
        ten Steam top sellers, a different one each day. The real address comes from GetItems (newer
        games: subfolder with a check ID). Remembered for the day. {ok, hero, title}."""
        if paths.test_mode():
            return {"ok": False}                # no real network in check mode (images from the Steam CDN)
        day = int(time.time() // 86400)
        if art_memo.get("day") == day:
            return art_memo["result"]
        try:
            items = [c for c in shop.browse("top_sellers", 0)["items"] if str(c.get("id") or "").isdigit()][:10]
            heroes = shop.assets([int(c["id"]) for c in items])
        except (steam_store.StoreError, ValueError, KeyError):
            return {"ok": False}
        with_hero = [c for c in items if (heroes.get(int(c["id"])) or {}).get("hero")]
        if not with_hero:
            return {"ok": False}
        pick = with_hero[day % len(with_hero)]
        result = {"ok": True, "hero": heroes[int(pick["id"])]["hero"], "title": str(pick.get("title") or "")}
        art_memo.update(day=day, result=result)
        return result
    rpc.register("store.homeArt", lambda params: wiring._bg(home_art, params or {}))

    cards_memo: dict = {}

    def home_cards(params: dict) -> dict:
        """Cards under the store tile in Home (request 2026-10-21: "more info than just Open,
        e.g. special offers"): the strongest deal at Steam; at most four.
        Every source may be missing. {ok, cards: [{store, id, title, image, label, value, card}]}."""
        if paths.test_mode():
            return {"ok": True, "cards": []}    # no real network in check mode
        now = time.time()
        if cards_memo.get("at", 0) > now - 1800:
            return cards_memo["result"]
        out: list = []

        def add(c: dict, label: str, value: str) -> None:
            if c.get("id") and c.get("image"):
                out.append({"store": c["store"], "id": str(c["id"]), "title": str(c.get("title") or ""),
                            "image": c["image"], "label": label, "value": value, "card": c})
        def best(items: list) -> dict | None:
            # strongest discount among the first twenty (the lists are sorted by popularity)
            deals = [c for c in items[:20] if int(c.get("discount") or 0) > 0 and c.get("price")]
            return max(deals, key=lambda c: int(c["discount"])) if deals else None
        try:
            specials = next((sec["items"] for sec in shop.front() if sec["id"] == "specials"), [])
            deal = best(specials)
            if deal:
                add(deal, "Deal on Steam · −%d %%" % deal["discount"], deal["price"])
        except Exception as e:  # noqa: BLE001
            _log.warning("Store cards Steam: %s", e)
        result = {"ok": True, "cards": out[:4]}
        if out:
            cards_memo.update(at=now, result=result)
        return result
    rpc.register("store.homeCards", lambda params: wiring._bg(home_cards, params or {}))

    def jobs_busy() -> str | None:
        jobs = downloads.jobs()
        if jobs:
            return "Steam is downloading “%s” for the Store." % jobs[0]["name"]
        return None
    wiring.busy_checks.append(jobs_busy)
    wiring.shutdown_hooks.append(downloads.stop)
    if downloads.queue:                         # jobs from before the restart
        wiring.after_ready.append(downloads.start)
    if downloads.queue:
        # Installations from before the reopening already appear on the first screen (bar in Home and on the game page)
        try:
            downloads.publish()
        except Exception:
            _log.exception("Store: jobs not published right away")
            wiring.after_ready.insert(0, downloads.publish)


def _appid(params: dict) -> int | None:
    raw = str((params or {}).get("id") or "")
    return int(raw) if raw.isdigit() and 0 < int(raw) < 2**31 else None
