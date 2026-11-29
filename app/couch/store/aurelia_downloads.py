"""Steam game downloads through Aurelia (replaces the .acf + invisible Steam trick, formerly wiring_store.SteamDownloads).

Same interface as the former SteamDownloads (add, uninstall, cancel, jobs, find, start, stop, publish), the same queue in
<state>/store-steam.json and the same display fields (store_jobs). One download at a time:

  aurelia --json install <app> --library <library>      progress: JSON lines {"event":"progress",...} on stderr,
                                                        result: one JSON object on stdout
  aurelia --json install pause <app>                    pause (what was downloaded stays; "install resume" goes on from there)
  aurelia --json install stop <app>                     cancel; "install forget --delete-files" then removes what was downloaded, but only
                                                        for an install the person cancelled by hand and that never finished
  aurelia --json uninstall <app>                        remove (Aurelia deletes the files, it does not use the trash)

No Steam running, no Xvfb, no writing of Steam files.
"""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import threading
import time
from typing import Any

from .. import log, paths
from ..launch import aurelia_env

_log = log.get("store.aurelia")
STEP_S = 1.0
PUBLISH_S = 1.0
SAVE_S = 2.0
VERIFY_HOLD_S = 0.8            # how long a finished check stays on screen (at 100 %) before "Installing"
OP_TEXT = {"verify": "Verifying …", "move": "Moving …"}
STATES = {"queued": "Waiting", "downloading": "Installing …", "cancelling": "Cancelling …",
          "removing": "Uninstalling …", "pausing": "Pausing …", "paused": "Paused"}


def aurelia_binary() -> str:
    from ..launch import aurelia_binary as find
    return find(None)


def _last_json(text: str) -> dict:
    """The last JSON object of an output (Aurelia prints the result on stdout, sometimes with text before it)."""
    for line in reversed((text or "").strip().splitlines()):
        line = line.strip()
        if line.startswith("{"):
            try:
                data = json.loads(line)
                return data if isinstance(data, dict) else {}
            except ValueError:
                continue
    try:
        data = json.loads(text or "{}")
        return data if isinstance(data, dict) else {}
    except ValueError:
        return {}


DLC_OFF_KEY = "games.dlc_off"          # {"<app id>": [DLC app ids the person turned off]}, kept even while the game is not installed


def dlc_off(config: Any, appid: int) -> set:
    """The DLC (app ids) the person turned off for a game."""
    try:
        raw = (config.get(DLC_OFF_KEY, {}) or {}).get(str(appid)) or []
        return {int(i) for i in raw}
    except (AttributeError, TypeError, ValueError):
        return set()


_DLC_FLAGS: dict = {}


def _takes_dlc_flags(exe: str, run=subprocess.run) -> bool:
    """Does this Aurelia know `install --dlc/--no-dlc`? An older one doesn't (and would refuse the command). Asked once per file version."""
    try:
        key = (exe, os.stat(exe).st_mtime_ns)
    except OSError:
        return False
    if key not in _DLC_FLAGS:
        try:
            done = run([exe, "install", "--help"], stdin=subprocess.DEVNULL, env=aurelia_env(), capture_output=True, text=True, timeout=30)
            _DLC_FLAGS[key] = "--no-dlc" in (done.stdout or "")
        except (OSError, subprocess.SubprocessError):
            return False
    return _DLC_FLAGS[key]


def dlc_args(exe: str, appid: int, off: set, run=subprocess.run) -> list:
    """What `aurelia install` takes along: the DLC the account owns minus the ones turned off (`--dlc a,b`), or `--no-dlc` for the base
    game alone. When the list can't be had, the base game alone: a DLC can be added later, 20 depots nobody asked for cannot be un-downloaded.
    An Aurelia without those flags gets none (it installs what it always did)."""
    if not _takes_dlc_flags(exe, run):
        return []
    try:
        done = run([exe, "--json", "dlc", str(appid)], stdin=subprocess.DEVNULL, env=aurelia_env(), capture_output=True, text=True,
                   timeout=120)
        items = _last_json(done.stdout).get("dlc")
        owned = [int(d["app_id"]) for d in items if isinstance(d, dict) and d.get("owned")] if isinstance(items, list) else []
    except (OSError, subprocess.SubprocessError, ValueError, KeyError, TypeError):
        owned = []
    on = [i for i in owned if i not in off]
    return ["--dlc", ",".join(str(i) for i in on)] if on else ["--no-dlc"]


_LIST_CACHE: dict = {"at": 0.0, "games": []}
LIST_TTL_S = 60.0


def owned_games(force: bool = False) -> list[dict]:
    """The games of the account according to Aurelia (`aurelia --json list`), cached for one minute. [] on failure."""
    now = time.monotonic()
    if not force and now - _LIST_CACHE["at"] < LIST_TTL_S and _LIST_CACHE["games"]:
        return _LIST_CACHE["games"]
    exe = aurelia_binary()
    if not exe:
        return []
    try:
        from ..launch import aurelia_env
        done = subprocess.run([exe, "--json", "list"], stdin=subprocess.DEVNULL, env=aurelia_env(), capture_output=True, text=True,
                              timeout=60)
        data = json.loads(done.stdout or "[]") if done.returncode == 0 else []
    except (OSError, ValueError, subprocess.SubprocessError):
        return _LIST_CACHE["games"]
    games = [g for g in data if isinstance(g, dict) and isinstance(g.get("app_id"), int)] if isinstance(data, list) else []
    _LIST_CACHE.update(at=now, games=games)
    return games


def owned_ids() -> set:
    return {g["app_id"] for g in owned_games() if g.get("is_owned") or g.get("is_family_shared")}


def installed_ids() -> set:
    return {g["app_id"] for g in owned_games() if g.get("is_installed")}


RESCAN_AGAIN_S = (3.0, 10.0)      # after an uninstall: the library is read again, Aurelia may answer the old list at first

class AureliaDownloads:
    def __init__(self, wiring: Any, ctx: Any, clock=time.time, popen=subprocess.Popen):
        self.wiring = wiring
        self.app = wiring.app
        self.ctx = ctx
        self.clock = clock
        self.popen = popen
        self.lock = threading.Lock()
        self.wake = threading.Event()
        self.closed = False
        self.file = os.path.join(paths.state_dir(), "store-steam.json")
        self.queue: list[dict] = self._load()
        for job in self.queue:                  # new start: what was in progress starts over (Aurelia resumes from disk)
            if job.get("state") in ("downloading",):
                job["state"] = "queued"
        self._save_dirty = threading.Event()
        self._saver: threading.Thread | None = None
        self.proc: subprocess.Popen | None = None
        self.proc_appid = 0
        self.thread: threading.Thread | None = None
        self._last_publish = 0.0

    # ------------------------------------------------------------ Fila (a mesma interface de SteamDownloads)
    def _load(self) -> list[dict]:
        try:
            with open(self.file, encoding="utf-8") as fh:
                data = json.load(fh)
            return [j for j in data.get("queue", []) if isinstance(j, dict) and isinstance(j.get("appid"), int)]
        except (OSError, ValueError, AttributeError):
            return []

    def _save_soon(self) -> None:
        """Progress lines come four times a second: the queue file is written by a thread of its own, at most every SAVE_S, and never by the
        thread that reads Aurelia's output (nor by the UI thread)."""
        self._save_dirty.set()
        if self._saver is None or not self._saver.is_alive():
            self._saver = threading.Thread(target=self._saver_loop, name="store-save", daemon=True)
            self._saver.start()

    def _saver_loop(self) -> None:
        while self._save_dirty.wait(timeout=30.0):
            self._save_dirty.clear()
            with self.lock:
                self._save()
            time.sleep(SAVE_S)

    def _save(self) -> None:
        tmp = self.file + ".neu"
        try:
            os.makedirs(os.path.dirname(self.file), exist_ok=True)
            with open(tmp, "w", encoding="utf-8") as fh:
                json.dump({"queue": self.queue}, fh, indent=1)
            os.replace(tmp, self.file)
        except OSError:
            _log.exception("Save the Store queue")

    def jobs(self) -> list[dict]:
        with self.lock:
            return [dict(j) for j in self.queue]

    def find(self, appid: int) -> dict | None:
        return next((j for j in self.queue if j["appid"] == appid), None)

    def add(self, appid: int, name: str, lib: str, installdir: str = "", update: bool = False, op: str = "", dest: str = "") -> None:
        with self.lock:
            if self.find(appid) is None:
                self.queue.append({"appid": appid, "name": name, "lib": lib, "installdir": installdir,
                                   "state": "queued", "percent": 0, "added": int(self.clock()), "done": 0,
                                   **({"op": op or ("update" if update else "install")} if (update or op) else {}),
                                   **({"dest": dest} if dest else {})})
                self._save()
        self.wiring.main.post(self.publish)       # already appears on the game page and in Home, without waiting for the first progress from Aurelia
        self.start()
        self.wake.set()

    def uninstall(self, appid: int, name: str, lib: str) -> None:
        with self.lock:
            job = self.find(appid)
            if job is None:
                job = {"appid": appid, "name": name, "lib": lib, "installdir": "", "percent": 0,
                       "added": int(self.clock()), "done": 0}
                self.queue.append(job)
            job.update(cancel=True, uninstall=True, state="removing")
            self._save()
        self.start()
        self.wake.set()

    def cancel(self, appid: int) -> bool:
        with self.lock:
            job = self.find(appid)
            if job is None or job.get("uninstall"):
                return False
            job["cancel"] = True
            job["pause"] = False
            # Cancelled by hand: what an install had downloaded is deleted. An update, a verification or a move never deletes the game.
            job["wipe"] = str(job.get("op") or "install") == "install"
            job["state"] = "cancelling"
            self._save()
            running = self.proc is not None and self.proc_appid == appid
        if running:
            self._stop_install(appid)
        self.wake.set()
        return True

    def pause(self, appid: int) -> bool:
        """Pause a download or a waiting job, keeping what is on disk. Not for an uninstall, a cancel or a verify/move."""
        with self.lock:
            job = self.find(appid)
            if job is None or job.get("uninstall") or job.get("cancel") or job.get("pause"):
                return False
            if str(job.get("op") or "install") not in ("install", "update"):
                return False
            running = self.proc is not None and self.proc_appid == appid
            job["pause"] = True
            job["speed"] = 0
            job["eta"] = 0
            job["state"] = "pausing" if running else "paused"
            self._save()
        if running:
            # Off the caller's thread (the main loop): `aurelia install pause` and the wait for the process can take seconds
            threading.Thread(target=self._pause_install, args=(appid,), name="couch-store-pause", daemon=True).start()
        self.wiring.main.post(self.publish)
        self.wake.set()
        return True

    def resume(self, appid: int) -> bool:
        with self.lock:
            job = self.find(appid)
            if job is None or not job.get("pause"):
                return False
            job["pause"] = False
            job["resume"] = True            # the first attempt goes on through Aurelia's backlog entry; a retry is a plain install
            job["state"] = "queued"
            self._save()
        self.wiring.main.post(self.publish)
        self.start()
        self.wake.set()
        return True

    # ------------------------------------------------------------ Fio
    def start(self) -> None:
        if self.thread is None or not self.thread.is_alive():
            self.thread = threading.Thread(target=self._run, name="couch-store-aurelia", daemon=True)
            self.thread.start()

    def stop(self) -> None:
        self.closed = True
        with self.lock:
            self._save()                    # what the saver thread had not written yet
        self.wake.set()
        proc = self.proc
        if proc is not None and proc.poll() is None:
            try:
                proc.terminate()
            except OSError:
                pass

    def _run(self) -> None:
        while not self.closed:
            try:
                busy = self.step()
            except Exception:
                _log.exception("Downloads des Stores")
                busy = True
            self._publish_later(force=True)
            if not busy:
                return
            self.wake.wait(STEP_S)
            self.wake.clear()

    def publish(self) -> None:
        from ..wiring_store import publish_jobs
        jobs = []
        for j in self.jobs():
            state = j.get("state") or "queued"
            text = OP_TEXT.get(j.get("op")) if state == "downloading" else None
            if state == "downloading" and j.get("verifying") and not text:
                text = "Verifying …"
            jobs.append({"store": "steam", "id": str(j["appid"]), "title": j["name"],
                         "kind": str(j.get("op") or "install"),
                         "percent": int(j.get("percent") or 0), "state": state, "text": text or STATES.get(state, ""),
                         "done": int(j.get("dl_done") or 0), "total": int(j.get("dl_total") or 0),
                         "speed": int(j.get("speed") or 0), "eta": int(j.get("eta") or 0)})
        publish_jobs(self.app, {"steam"}, jobs)

    def _publish_later(self, force: bool = False) -> None:
        now = time.monotonic()
        if force or now - self._last_publish >= PUBLISH_S:
            self._last_publish = now
            self.wiring.main.post(self.publish)

    # ------------------------------------------------------------ One step: the next job in the queue
    def step(self) -> bool:
        """Um trabalho por vez. False: nada mais a fazer."""
        with self.lock:
            job = next((dict(j) for j in self.queue if j.get("uninstall")), None) \
                or next((dict(j) for j in self.queue if j.get("cancel")), None) \
                or next((dict(j) for j in self.queue if not j.get("pause")), None)
        if job is None:
            return False
        exe = aurelia_binary()
        if not exe:
            self._fail_all("O Aurelia não foi encontrado.")
            return False
        if job.get("uninstall"):
            self._do_uninstall(exe, job)
        elif job.get("cancel"):
            self._do_cancel(exe, job)
        else:
            self._do_install(exe, job)
        return True

    def _do_install(self, exe: str, job: dict) -> None:
        appid = job["appid"]
        op = str(job.get("op") or "install")
        update = op == "update"
        argv = [exe, "--json", op, str(appid)]
        if op == "install" and job.get("resume"):
            argv = [exe, "--json", "install", "resume", str(appid)]
        elif op == "install":
            if job.get("lib"):
                argv += ["--library", job["lib"]]
            argv += dlc_args(exe, appid, dlc_off(self.app.config, appid))      # only the DLC that are on come along
        elif op == "move":
            argv.append(job.get("dest") or "")
        with self.lock:
            live = self.find(appid)
            if live is not None:
                live["resume"] = False
                live["verifying"] = False           # a new attempt counts from zero again
                live.pop("_vdone", None)
                live["_prior"] = int(live.get("_raw_done") or live.get("dl_done") or 0)     # what was downloaded before this attempt: the size of the check
                live["_reused"] = live["_fetched"] = 0
        _log.info("Store: aurelia %s %d (%s)", op, appid, job.get("dest") or job.get("lib"))
        try:
            from ..launch import aurelia_env
            proc = self.popen(argv, stdin=subprocess.DEVNULL, env=aurelia_env(), stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                              text=True, errors="replace")
        except OSError as e:
            self._drop(job, "“%s” was not installed" % job["name"], str(e), ok=False)
            return
        self.proc, self.proc_appid = proc, appid
        out_chunks: list[str] = []
        err_tail: list[str] = []
        reader = threading.Thread(target=self._read_stdout, args=(proc, out_chunks), daemon=True)
        reader.start()
        for line in proc.stderr:
            line = line.strip()
            if not line:
                continue
            if line.startswith("{"):
                try:
                    self._on_event(appid, json.loads(line))
                    continue
                except ValueError:
                    pass
            err_tail = (err_tail + [line])[-5:]
        proc.wait()
        reader.join(timeout=2)
        self.proc, self.proc_appid = None, 0
        result = _last_json("".join(out_chunks))
        with self.lock:
            live = self.find(appid)
            cancelled = bool(live and live.get("cancel"))
        if cancelled:
            return                              # o passo seguinte trata o cancelamento
        with self.lock:
            live = self.find(appid)
            paused = bool(live and live.get("pause"))
            if paused:
                live["state"] = "paused"
                live["speed"] = 0
                live["eta"] = 0
                self._save()
        if paused:
            self.wiring.main.post(self.publish)
            return                              # paused by hand: stays in the queue, nothing is reported or retried
        if self.closed:
            # The console is shutting down (stop() ended the process): the download is not over. It stays in the queue as it was and the
            # next start goes on from the disk. Dropping it here (the process ended with -15) is what made it vanish at every restart.
            with self.lock:
                live = self.find(appid)
                if live is not None:
                    live["state"] = "queued"
                    live["speed"] = 0
                    live["eta"] = 0
                    self._save()
            return
        incomplete = proc.returncode == 0 and not result.get("error") and not self._finished(op, appid, str(job.get("lib") or ""))
        if proc.returncode == 0 and not result.get("error") and not incomplete:
            if op == "verify":
                self._drop(job, "“%s” was verified" % job["name"], "The files are fine or were repaired.", ok=True)
            elif op == "move":
                self._drop(job, "“%s” was moved" % job["name"], "The game is now in the new library.", ok=True)
            elif update:
                gate = getattr(self.wiring, "steam_update_gate", None)
                if gate is not None:
                    gate.updated(appid)
                self._drop(job, "“%s” is up to date" % job["name"], "The update is installed.", ok=True)
            else:
                self._drop(job, "“%s” is installed" % job["name"], "You'll find it in the Library now.", ok=True)
            self.wiring.main.post(self._rescan)
        else:
            why = str(result.get("error") or " ".join(err_tail) or "código %s" % proc.returncode)[:300]
            if incomplete:
                why = "The download stopped before it finished."
            _log.warning("Store: aurelia install %d falhou: %s", appid, why)
            # No network (yet): not a failure of the download. At start the Wi-Fi comes up well after the console, so it waits and tries again,
            # without using up the retries, until the connection is there.
            net = str(result.get("type") or "") in ("offline", "network_timeout") or "unreachable" in why.lower() or "offline" in why.lower()
            with self.lock:
                live = self.find(appid)
                retry = (live is not None and op in ("install", "update") and not self.closed and not live.get("cancel")
                         and (net or int(live.get("retries") or 0) < 5)
                         and (net or incomplete or int(live.get("dl_done") or 0) > 0 or int(live.get("percent") or 0) > 0))
                if retry:
                    if not net:
                        live["retries"] = int(live.get("retries") or 0) + 1
                    live["state"] = "queued"
                    self._save()
            if retry:
                # The Aurelia daemon that was downloading was stopped (a game was opened and needs its own daemon): start over from disk
                _log.info("Store: aurelia install %d interrupted (%s); starting over shortly", appid, why[:80])
                self.wake.wait(15.0 if net else 8.0)
                return
            bad = {"update": "“%s” was not updated", "verify": "“%s” could not be verified",
                   "move": "“%s” was not moved"}.get(op, "“%s” was not installed")
            self._drop(job, bad % job["name"], why, ok=False)

    def _finished(self, op: str, appid: int, lib: str = "") -> bool:
        """Exit code 0 is not enough (an interrupted download once reported it): the manifest must say it is complete.
        Only install and update are checked; if the manifest can't be read the exit code stands.
        The library the job went to may be one Steam does not list (Aurelia has its own, e.g. a folder on another disk): the manifest is
        then read there directly. Without this the game never "finished", and the update started over, verifying everything, forever."""
        if op not in ("install", "update"):
            return True
        try:
            from . import steam_install
            info = steam_install.manifests(self.ctx).get(appid)
            if info is None and lib:
                info = self._manifest_in(lib, appid)
        except Exception:  # noqa: BLE001
            _log.warning("Store: reading the manifest of %d failed", appid, exc_info=True)
            return True
        return bool(info) and steam_install.installed(info) if op == "update" else steam_install.present(info)

    @staticmethod
    def _manifest_in(lib: str, appid: int) -> dict | None:
        from ..library import steam as steam_lib
        path = os.path.join(lib, "steamapps", "appmanifest_%d.acf" % appid)
        if not os.path.isfile(path):
            return None
        state = steam_lib.ci(steam_lib._load_text_vdf(path), "AppState", default=None)
        if not isinstance(state, dict):
            return None
        return {"lib": lib, "path": path, "flags": steam_lib.to_int(steam_lib.ci(state, "StateFlags"))}

    @staticmethod
    def _read_stdout(proc: subprocess.Popen, chunks: list) -> None:
        try:
            for line in proc.stdout:
                chunks.append(line)
        except (OSError, ValueError):
            pass

    def _on_event(self, appid: int, ev: dict) -> None:
        if ev.get("event") != "progress":
            return
        with self.lock:
            live = self.find(appid)
            if live is None:
                return
            live["state"] = "downloading" if ev.get("state") in ("downloading", "verifying", "moving") else "queued"
            live["percent"] = int(float(ev.get("percent") or 0))
            # On a resume Aurelia first reads what is on the disk and checks it chunk by chunk, counting it as done ("reused"). While the
            # progress comes only from that, it is a verification, not a download: only real downloaded bytes make it "Downloading"
            done, reused = int(ev.get("bytes_downloaded") or 0), int(ev.get("reused_bytes") or 0)
            fetched = max(0, done - reused)
            prev_reused, prev_fetched = int(live.get("_reused") or 0), int(live.get("_fetched") or 0)
            if fetched > prev_fetched:
                if live.get("verifying"):
                    # The first byte that really had to be downloaded ends the check. The bar did not necessarily get to the end before
                    # that (the chunks are checked side by side), so the check is shown finished, at 100 %, for a moment before it
                    # turns into "Downloading": otherwise it seemed to jump over the end.
                    now = time.monotonic()
                    started = live.get("_vdone")
                    if started is None:
                        live["_vdone"] = now
                    elif now - started >= VERIFY_HOLD_S:
                        live["verifying"] = False
                        live.pop("_vdone", None)
            elif reused > prev_reused:
                live["verifying"] = True
            live["_reused"], live["_fetched"] = reused, fetched
            prior = int(live.get("_prior") or 0)
            if live.get("verifying"):
                # While it only checks what an earlier attempt had downloaded, the bar is that check (0 to 100 %), not a share of the whole
                # game: otherwise it stops at the point where the download had stopped (18 %) and only then turns into "Downloading".
                if live.get("_vdone") is not None:
                    live["percent"] = 100
                elif prior > 0 and reused <= prior:
                    live["percent"] = min(99, int(reused * 100 / prior))
            live["_raw_done"] = done               # the disk-size figure the verification above compares with
            # What is shown is the download: what the network carries (compressed), like the Steam client. An Aurelia that does not count it
            # sends the size on disk, which is then all there is.
            net_total = int(ev.get("download_total_bytes") or 0)
            if net_total > 0:
                live["dl_done"] = min(int(ev.get("download_bytes") or 0), net_total)
                live["dl_total"] = net_total
            else:
                live["dl_done"] = done
                live["dl_total"] = int(ev.get("total_bytes") or 0)
            live["speed"] = int(ev.get("speed_bps") or 0)
            live["eta"] = int(ev.get("eta_seconds") or 0)
            self._save_soon()
        self._publish_later()

    def _stop_install(self, appid: int) -> None:
        exe = aurelia_binary()
        if exe:
            try:
                subprocess.run([exe, "--json", "install", "stop", str(appid)], stdin=subprocess.DEVNULL, env=aurelia_env(),
                               capture_output=True, timeout=20)
            except (OSError, subprocess.SubprocessError):
                pass
        proc = self.proc
        if proc is not None and proc.poll() is None:
            try:
                proc.terminate()
            except OSError:
                pass

    def _pause_install(self, appid: int) -> None:
        exe = aurelia_binary()
        if exe:
            try:
                subprocess.run([exe, "--json", "install", "pause", str(appid)], stdin=subprocess.DEVNULL, env=aurelia_env(),
                               capture_output=True, timeout=20)
            except (OSError, subprocess.SubprocessError):
                pass
        proc = self.proc
        if proc is not None and proc.poll() is None:
            try:
                proc.wait(timeout=15)
            except subprocess.TimeoutExpired:
                try:
                    proc.terminate()                # still going: the pause flag is set, so the end of the process counts as a pause
                except OSError:
                    pass

    def _do_cancel(self, exe: str, job: dict) -> None:
        appid = job["appid"]
        wipe = bool(job.get("wipe"))
        info = None
        if wipe:
            try:
                from . import steam_install
                info = steam_install.manifests(self.ctx).get(appid)
                if info and info["flags"] & steam_install.FULLY_INSTALLED:
                    wipe = False                    # it was installed before: only a partial download could go, never the game
            except Exception:                       # noqa: BLE001
                _log.exception("Store: manifest of %d before cancelling", appid)
                wipe = False
        deleted = False
        try:
            if wipe:
                # Aurelia knows what is safe to delete: it refuses a folder that is unknown, shared with a base game (DLC) or finished
                done = subprocess.run([exe, "--json", "install", "forget", str(appid), "--delete-files"], stdin=subprocess.DEVNULL,
                                      env=aurelia_env(), capture_output=True, text=True, timeout=600)
                deleted = done.returncode == 0 and not _last_json(done.stdout).get("error")
                if not deleted:
                    _log.warning("Store: the files of %d were not deleted: %s", appid, (done.stdout or done.stderr).strip()[:200])
            if not deleted:
                subprocess.run([exe, "--json", "install", "forget", str(appid)], stdin=subprocess.DEVNULL, env=aurelia_env(),
                               capture_output=True, timeout=20)
        except (OSError, subprocess.SubprocessError):
            pass
        if wipe and info:
            self._wipe_leftovers(info, appid)
        body = ("“%s” won't be installed. What was downloaded was deleted." if wipe and deleted else "“%s” won't be installed.") % job["name"]
        self._drop(job, "Download canceled", body, ok=True)
        self.wiring.main.post(self._rescan)

    @staticmethod
    def _wipe_leftovers(info: dict, appid: int) -> None:
        """What a cancelled install leaves outside the game folder: steamapps/downloading/<id>, steamapps/temp/<id> and, when the game
        folder is gone, the unfinished manifest. Only inside the library's steamapps and only entries named for this app."""
        steamapps = os.path.realpath(os.path.join(info["lib"], "steamapps"))
        targets = [os.path.join(steamapps, name, str(appid)) for name in ("downloading", "temp")]
        game = os.path.join(steamapps, "common", info["installdir"]) if info.get("installdir") and "/" not in info["installdir"] else ""
        if not (game and os.path.lexists(game)) and os.path.basename(info["path"]) == "appmanifest_%d.acf" % appid:
            targets.append(os.path.join(steamapps, "appmanifest_%d.acf" % appid))
        for path in targets:
            if not os.path.lexists(path) or not os.path.realpath(path).startswith(steamapps + os.sep):
                continue
            try:
                if os.path.isdir(path) and not os.path.islink(path):
                    shutil.rmtree(path)
                else:
                    os.unlink(path)
            except OSError:
                _log.warning("Store: %s could not be deleted", path)

    def _do_uninstall(self, exe: str, job: dict) -> None:
        appid = job["appid"]
        try:
            done = subprocess.run([exe, "--json", "uninstall", str(appid)], stdin=subprocess.DEVNULL, env=aurelia_env(),
                                  capture_output=True, text=True, timeout=600)
            result = _last_json(done.stdout)
            ok = done.returncode == 0 and not result.get("error")
            why = str(result.get("error") or done.stderr.strip()[:300] or "")
        except (OSError, subprocess.SubprocessError) as e:
            ok, why = False, str(e)
        if ok:
            self._drop(job, "“%s” is uninstalled" % job["name"], "Saved games are kept.", ok=True)
        else:
            self._drop(job, "“%s” was not uninstalled" % job["name"], why, ok=False)
        self.wiring.main.post(self._rescan)
        if ok:
            for delay in RESCAN_AGAIN_S:            # Aurelia's list can still name the game for a moment after the uninstall
                threading.Timer(delay, lambda: self.wiring.main.post(self._rescan)).start()

    # ------------------------------------------------------------ Fim
    def _fail_all(self, why: str) -> None:
        for job in self.jobs():
            self._drop(job, "“%s” was not installed" % job["name"], why, ok=False)

    def _drop(self, job: dict, title: str, body: str, ok: bool) -> None:
        with self.lock:
            self.queue = [j for j in self.queue if j["appid"] != job["appid"]]
            self._save()
        self.wiring.main.post(self._notify, title, body, ok)

    def _notify(self, title: str, body: str, ok: bool) -> None:
        try:
            self.app.notify.push(title, body, icon="download" if ok else "warn", sound=None if ok else "error")
        except Exception:
            _log.exception("Notification")

    def _rescan(self) -> None:
        try:
            self.app.library.rescan()
        except Exception:
            _log.exception("Re-read the library")
