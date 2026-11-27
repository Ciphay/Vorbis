"""Jobs of the setup wizard (E105, blueprint 8.7). One job at a time, in its own
worker thread with low priority; order: folders → tools (umu) → Flatpaks (one
transaction via the helper program) → Proton (queue from E102, wiring.proton_jobs).

State lives in <state>/setup-jobs.json while a job is running: if a new home finds the file, the
job was interrupted (D4). Events setup.progress (at most 4/s) and setup.done; under Downloads in the
Control Center the job appears in sys.state.store_jobs with store "setup" (cross: store.cancel).

The helper program: app/bin/couch-setup-flatpak; in test mode only the dummy from COUCH_SETUP_FLATPAK
(file name starts with "fake-"), otherwise none at all. Only our own child process is terminated, via its PID.
"""
from __future__ import annotations

import json
import os
import shutil
import signal
import subprocess
import threading
import time
from typing import Any, Callable

from .. import jsontext, log, paths, system
from . import catalog, folders, state as state_mod, umu

_log = log.get("setup.jobs")

STORE = "setup"
PROGRESS_S = 0.25
VIEW_S = 1.0
HELPER_WAIT_S = 15.0
PLAN_TIMEOUT_S = 90.0
PROTON_LIST_WAIT_S = 90.0
FINAL = ("done", "failed", "skipped", "cancelled")
BUSY_TEXT = "Setup is installing emulators and apps."
JOBS_FILE = "setup-jobs.json"


def jobs_file() -> str:
    return os.path.join(paths.state_dir(), JOBS_FILE)


def helper_argv() -> list | None:
    """Command of the helper program. In test mode only a dummy (fake-…) from COUCH_SETUP_FLATPAK."""
    if paths.test_mode():
        fake = os.environ.get("COUCH_SETUP_FLATPAK") or ""
        if fake and os.path.basename(fake).startswith("fake-") and os.access(fake, os.X_OK):
            return [os.path.realpath(fake)]
        return None
    return [os.path.join(paths.app_dir(), "bin", "couch-setup-flatpak")]


def _lower_priority() -> None:
    try:
        os.setpriority(os.PRIO_PROCESS, threading.get_native_id(), 10)
    except (OSError, AttributeError):
        pass


def _thread(fn: Callable[[], None]) -> None:
    def run() -> None:
        _lower_priority()
        try:
            fn()
        except Exception:
            _log.exception("setup thread")
    threading.Thread(target=run, name="couch-setup", daemon=True).start()


def in_cage(path: str) -> bool:
    """Test mode: only locations inside the cage (resolved), never the user's real disks."""
    root = paths.test_root()
    if not root:
        return False
    probe = os.path.abspath(path)
    while not os.path.lexists(probe) and os.path.dirname(probe) != probe:
        probe = os.path.dirname(probe)
    real, top = os.path.realpath(probe), os.path.realpath(root)
    return real == top or real.startswith(top + os.sep)


class Helper:
    """One run of the helper program: read lines, return value, abort via SIGTERM to its own PID."""

    def __init__(self, argv: list, popen: Callable | None = None, env: dict | None = None):
        self.argv = list(argv)
        self.popen = popen or subprocess.Popen
        self.env = env
        self.proc: Any = None
        self.lock = threading.Lock()

    def start(self, args: list) -> None:
        self.proc = self.popen(self.argv + list(args), stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                               stderr=subprocess.DEVNULL, text=True, errors="replace", env=self.env)

    def lines(self):
        for line in self.proc.stdout:
            line = line.strip()
            if not line:
                continue
            try:
                data = json.loads(line)
            except ValueError:
                _log.info("helper: %s", line[:200])
                continue
            if isinstance(data, dict):
                yield data

    def finish(self, timeout: float = HELPER_WAIT_S) -> int:
        try:
            return self.proc.wait(timeout)
        except subprocess.TimeoutExpired:
            self.terminate()
            return self.proc.wait(timeout)
        finally:
            out = getattr(self.proc, "stdout", None)     # close the pipe (otherwise a ResourceWarning per run)
            if out is not None:
                try:
                    out.close()
                except (OSError, ValueError):
                    pass

    def signal_term(self) -> None:
        """Only ask (SIGTERM to its own PID), do not wait: for the end of the home."""
        with self.lock:
            proc = self.proc
        if proc is not None and proc.poll() is None:
            try:
                proc.send_signal(signal.SIGTERM)
            except OSError:
                pass

    def terminate(self) -> None:
        with self.lock:
            proc = self.proc
        if proc is None or proc.poll() is not None:
            return
        try:
            proc.send_signal(signal.SIGTERM)
            proc.wait(HELPER_WAIT_S)
        except subprocess.TimeoutExpired:
            proc.kill()
        except OSError:
            pass

    def run(self, args: list, timeout: float = PLAN_TIMEOUT_S) -> tuple:
        """(return value, events) for short calls (remote-ensure, plan)."""
        self.start(args)
        events: list = []
        timer = threading.Timer(timeout, self.terminate)
        timer.daemon = True
        timer.start()
        try:
            events = list(self.lines())
            rc = self.finish()
        finally:
            timer.cancel()
        return rc, events


class SetupJobs:
    """Queue with at most one job. Public methods return quickly, except
    probe_plan() (worker thread)."""

    def __init__(self, part: Any):
        self.part = part
        self.wiring = part.wiring
        self.app = part.wiring.app
        self.start_thread: Callable = getattr(self.wiring, "setup_thread", None) or _thread
        self.popen: Callable | None = getattr(self.wiring, "setup_popen", None)
        self.umu_get: Callable | None = getattr(self.wiring, "setup_umu_get", None)
        self.clock: Callable[[], float] = time.monotonic
        self.lock = threading.RLock()
        self.job: dict | None = None
        self.serial = 0
        self.closed = False
        self.helper: Helper | None = None
        self._last_progress = -1e9
        self._last_view = -1e9

    # ------------------------------------------------------------ helper program
    def _helper(self) -> Helper | None:
        argv = helper_argv()
        if argv is None:
            return None
        if self.popen is None:
            # ends with the home, even if it is killed hard (setpriv --pdeathsig, like wiring._popen_bound)
            setpriv = shutil.which("setpriv")
            if setpriv:
                argv = [setpriv, "--pdeathsig", "TERM"] + argv
        return Helper(argv, popen=self.popen, env=dict(os.environ))

    def probe_plan(self, ids: list) -> dict | None:
        """Trial run of the helper program (worker thread). None if there is none or it fails."""
        if not ids:
            return {"ev": "plan", "ops": [], "skipped": [], "exact": True}
        helper = self._helper()
        if helper is None:
            return None
        try:
            rc, events = helper.run(["plan", *ids])
        except OSError as e:
            _log.warning("trial run: %s", e)
            return None
        got = next((e for e in events if e.get("ev") == "plan"), None)
        if got is None:
            _log.warning("trial run without result (return value %s)", rc)
        return got

    # ------------------------------------------------------------ job
    def running(self) -> bool:
        with self.lock:
            return self.job is not None

    def start(self, selection: dict, where: dict) -> dict:
        with self.lock:
            if self.closed:
                return {"ok": False, "message": "Home is closing."}
            if self.job is not None:
                return {"ok": False, "message": "Setup is already running."}
            self.serial += 1
            job_id = "setup-%d-%d" % (int(time.time()), self.serial)
            job = {"id": job_id, "selection": selection, "where": where, "items": self._items(selection),
                   "stop": threading.Event(), "started": self.clock(), "bytes": 0, "speed": 0.0,
                   "total_bytes": int(where.get("download") or 0), "rate": None, "failed": []}
            self.job = job
        self._save(job)
        self.part.set_state("running")
        self._view(force=True)
        try:
            self.start_thread(lambda: self._work(job))
        except Exception:
            _log.exception("setup thread does not start")
            with self.lock:
                self.job = None
            self._drop_file()
            self.part.set_state("later")
            return {"ok": False, "message": "Couldn't start setup."}
        _log.info("setup %s: %s", job_id, ", ".join(i["id"] for i in job["items"]))
        return {"ok": True, "jobId": job_id}

    def _items(self, selection: dict) -> list:
        items = [{"id": "folders", "title": "Create folder", "kind": "folders"}]
        for tool_id in selection["tools"]:
            items.append({"id": tool_id, "title": catalog.get(tool_id)["title"], "kind": tool_id})
        for item_id in selection["emulators"] + selection["apps"]:
            item = catalog.get(item_id)
            items.append({"id": item_id, "title": item["title"], "kind": "flatpak", "flatpak": item["flatpak"]})
        if selection["proton"]:
            items.append({"id": selection["proton"], "title": catalog.get(selection["proton"])["title"],
                          "kind": "proton"})
        for it in items:
            it.update(state="waiting", percent=0, bytes=0, speed=0, message="")
        return items

    def cancel(self, job_id: str | None = None) -> dict:
        with self.lock:
            job = self.job
            if job is None or (job_id and job_id != job["id"]):
                return {"ok": False, "message": "No setup is running."}
            job["stop"].set()
            helper = self.helper
        if helper is not None:
            threading.Thread(target=helper.terminate, daemon=True).start()
        pj = getattr(self.wiring, "proton_jobs", None)
        name = job.get("proton_name")
        if pj is not None and name:
            try:
                pj.cancel(name)
            except Exception:
                _log.exception("cancelling the setup's Proton job")
        return {"ok": True, "message": "Canceling setup …"}

    def busy(self) -> str | None:
        return BUSY_TEXT if self.running() else None

    def stop(self) -> None:
        """shutdown_hooks: end the running job; setup-jobs.json stays (next start: D4)."""
        with self.lock:
            self.closed = True
            job, helper = self.job, self.helper
        if job is not None:
            job["stop"].set()
            job["shutdown"] = True
        if helper is not None:
            helper.signal_term()                # do not wait: shutdown hooks are short (the worker thread waits)

    # ------------------------------------------------------------ run (worker thread)
    def _work(self, job: dict) -> None:
        try:
            for step in (self._folders, self._tools, self._flatpaks, self._proton):
                if job["stop"].is_set():
                    break
                try:
                    step(job)
                except Exception:
                    _log.exception("setup: step %s", step.__name__)
                    for it in job["items"]:
                        if it["state"] in ("waiting", "running") and self._belongs(it, step.__name__):
                            self._set(job, it, "failed", message="That didn't work.")
        finally:
            self._finish(job)

    @staticmethod
    def _belongs(item: dict, step: str) -> bool:
        kind = item["kind"]
        return {"_folders": kind == "folders", "_tools": kind == "umu", "_flatpaks": kind == "flatpak"
                or kind == "runtime", "_proton": kind == "proton"}.get(step, False)

    def _item(self, job: dict, item_id: str) -> dict | None:
        return next((i for i in job["items"] if i["id"] == item_id), None)

    def _set(self, job: dict, item: dict, st: str, **fields: Any) -> None:
        with self.lock:
            item["state"] = st
            item.update(fields)
            if st in FINAL:
                item["speed"] = 0
                if st == "done":
                    item["percent"] = 100
                if st == "failed":
                    # code for S9 ("Nicht installiert: … (keine Verbindung)", S.setupWhy)
                    item["code"] = str(item.get("code") or "failed")
                    job["failed"].append({"id": item["id"], "title": item["title"], "message": item.get("message") or "",
                                          "code": item["code"]})
        self._save(job)
        self._progress(job, force=True)

    def _folders(self, job: dict) -> None:
        item = self._item(job, "folders")
        where, systems = job["where"], job["selection"]["systems"]
        self._set(job, item, "running")
        root = where["emuRoot"]
        if paths.test_mode() and not in_cage(root):
            self._set(job, item, "failed", message="In test mode, the wizard only creates folders inside the sandbox.")
            return
        try:
            created = folders.make(root, systems, where["base"], where.get("emudeck") or "")
        except folders.FolderError as e:
            state_mod.record_folders(getattr(e, "created", []))
            self._set(job, item, "failed", message=str(e))
            return
        state_mod.record_folders(created)
        job["folders"] = created
        self._set(job, item, "done", message="")

    def _tools(self, job: dict) -> None:
        for tool_id in job["selection"]["tools"]:
            if job["stop"].is_set():
                return
            item = self._item(job, tool_id)
            self._set(job, item, "running")
            if tool_id == "umu":
                self._umu(job, item)
            else:
                self._set(job, item, "failed", message="Unknown tool.")

    def _umu(self, job: dict, item: dict) -> None:
        if umu.present():
            self._set(job, item, "skipped")
            return

        def tick(done: int, total: int) -> None:
            item["bytes"] = done
            item["percent"] = int(done * 100 / total) if total else 0
            self._progress(job)
        try:
            umu.ensure(get=self.umu_get, tick=tick, stop=job["stop"])
        except umu.UmuError as e:
            self._set(job, item, "cancelled" if e.code == "cancelled" else "failed", message=e.message,
                      code=str(e.code or "failed"))
            return
        self._set(job, item, "done")

    def _flatpaks(self, job: dict) -> None:
        wanted = [i for i in job["items"] if i["kind"] == "flatpak"]
        if not wanted:
            return
        helper = self._helper()
        if helper is None:
            for it in wanted:
                self._set(job, it, "failed", message="Without Flatpak, emulators and apps can't be installed."
                          if not paths.test_mode() else "The Flatpak mock is missing in test mode.")
            return
        rc, events = helper.run(["remote-ensure"], timeout=150)
        remote = next((e for e in events if e.get("ev") == "remote"), {})
        if not remote.get("ok"):
            text = remote.get("message") or "Flathub can't be reached right now."
            for it in wanted:
                self._set(job, it, "failed", message=text, code=remote.get("code") or "failed")
            return
        if job["stop"].is_set():
            return
        helper = self._helper()
        with self.lock:
            self.helper = helper
        by_flatpak = {it["flatpak"]: it for it in wanted}
        saw_end = {"ok": None, "cancelled": False}
        try:
            helper.start(["install", *[it["flatpak"] for it in wanted]])
            for ev in helper.lines():
                self._helper_event(job, ev, by_flatpak, saw_end)
            rc = helper.finish()
        except OSError as e:
            _log.warning("helper program does not start: %s", e)
            rc = 1
        finally:
            with self.lock:
                self.helper = None
        cancelled = job["stop"].is_set() or saw_end["cancelled"] or rc == 3
        for it in job["items"]:
            if it["kind"] in ("flatpak", "runtime") and it["state"] in ("waiting", "running"):
                if cancelled:
                    self._set(job, it, "cancelled", message="Canceled.")
                elif saw_end["ok"] is None:
                    self._set(job, it, "failed", message="The helper program stopped unexpectedly.")
                else:
                    self._set(job, it, "failed", message="That didn't work.")
        done = [{"id": it["id"], "flatpak": it["flatpak"], "installation": it.get("installation") or "user"}
                for it in wanted if it["state"] in ("done", "skipped")]
        if done:
            state_mod.record_items(done)
            job["installed"] = done

    def _helper_event(self, job: dict, ev: dict, by_flatpak: dict, saw_end: dict) -> None:
        kind = ev.get("ev")
        ref = str(ev.get("ref") or "")
        target = self._target(job, ref, by_flatpak, create=kind == "op-start")
        if kind == "skip":
            item = by_flatpak.get(str(ev.get("id") or ""))
            if item is not None:
                item["installation"] = str(ev.get("installation") or "user")
                self._set(job, item, "skipped", message="Already on this device (system-wide)."
                          if item["installation"] == "system" else "Already installed.")
        elif kind == "op-start" and target is not None:
            self._set(job, target, "running", percent=0)
        elif kind == "progress" and target is not None:
            with self.lock:
                target["percent"] = max(0, min(100, int(ev.get("percent") or 0)))
                new = int(ev.get("bytes") or 0)
                job["bytes"] += max(0, new - int(target.get("bytes") or 0))
                target["bytes"] = new
            self._rate(job, target)
            self._progress(job)
        elif kind == "op-done" and target is not None:
            self._set(job, target, "skipped" if ev.get("skipped") else "done")
        elif kind == "op-error":
            text = str(ev.get("message") or "That didn't work.")
            if target is not None:
                self._set(job, target, "failed", message=text, code=str(ev.get("code") or "failed"))
            else:
                for it in by_flatpak.values():
                    if it["state"] in ("waiting", "running"):
                        self._set(job, it, "failed", message=text, code=str(ev.get("code") or "failed"))
        elif kind == "end":
            saw_end["ok"] = bool(ev.get("ok"))
            saw_end["cancelled"] = bool(ev.get("cancelled"))

    def _target(self, job: dict, ref: str, by_flatpak: dict, create: bool) -> dict | None:
        parts = ref.split("/")
        if len(parts) >= 2 and parts[0] == "app":
            return by_flatpak.get(parts[1])
        if len(parts) >= 2 and parts[0] == "runtime":
            item_id = "runtime:" + ref
            found = self._item(job, item_id)
            if found is None and create:
                found = {"id": item_id, "title": catalog.ref_title(ref), "kind": "runtime", "state": "waiting",
                         "percent": 0, "bytes": 0, "speed": 0, "message": ""}
                with self.lock:
                    # runtimes come before the apps (they go first)
                    first = next((n for n, i in enumerate(job["items"]) if i["kind"] == "flatpak"), len(job["items"]))
                    job["items"].insert(first, found)
            return found
        return None

    def _rate(self, job: dict, item: dict) -> None:
        now = self.clock()
        rate = job.get("rate")
        if rate is None or rate[1] > job["bytes"]:
            job["rate"] = (now, job["bytes"])
            return
        dt = now - rate[0]
        if dt >= 2.0:
            speed = (job["bytes"] - rate[1]) / dt
            job["speed"] = speed if job["speed"] <= 0 else 0.7 * job["speed"] + 0.3 * speed
            job["rate"] = (now, job["bytes"])
            item["speed"] = int(job["speed"])

    def _proton(self, job: dict) -> None:
        family = job["selection"]["proton"]
        if not family:
            return
        item = self._item(job, family)
        self._set(job, item, "running")
        pj = getattr(self.wiring, "proton_jobs", None)
        if pj is None:
            self._set(job, item, "failed", message="Proton versions aren't available right now.")
            return
        name = self._proton_name(pj, family, job["stop"])
        if job["stop"].is_set():
            self._set(job, item, "cancelled", message="Canceled.")
            return
        if not name:
            self._set(job, item, "failed", message="No version of %s can be found right now. Try later under "
                                                   "Settings › Updates › Proton versions." % item["title"])
            return
        compat = pj.compat_dir()
        if compat and os.path.isdir(os.path.join(compat, name)):
            self._set(job, item, "skipped")
            return
        result = pj.install(name, origin="setup") or {}
        if not result.get("ok"):
            self._set(job, item, "failed", message=str(result.get("message") or "That didn't work."))
            return
        job["proton_name"] = name
        while not job["stop"].is_set():
            current = pj.running() or {}
            waiting = [p.get("name") for p in pj.pending() or []]
            if current.get("name") != name and name not in waiting:
                break
            if current.get("name") == name:
                item["percent"] = int(current.get("percent") or 0)
                self._progress(job)
            job["stop"].wait(0.5)
        if job["stop"].is_set():
            self._set(job, item, "cancelled", message="Canceled.")
        elif compat and os.path.isdir(os.path.join(compat, name)):
            self._set(job, item, "done")
        else:
            self._set(job, item, "failed", message="%s couldn't be installed. See Downloads for details."
                      % item["title"])

    @staticmethod
    def _proton_name(pj: Any, family: str, stop: threading.Event) -> str:
        """Newest version of the family from the list of Proton versions (E102); waits until it has been read."""
        from .. import proton_repair
        waited = 0.0
        while True:
            snap = pj.catalog() or {}
            items = [i for i in snap.get("items") or [] if i.get("family") == family and proton_repair.valid_name(
                str(i.get("name") or ""))]
            if items or (snap.get("fetched") and not snap.get("loading")) or waited >= PROTON_LIST_WAIT_S:
                break
            if stop.wait(1.0):
                return ""
            waited += 1.0
        items.sort(key=lambda i: proton_repair.version_key(str(i["name"])), reverse=True)
        return str(items[0]["name"]) if items else ""

    def _finish(self, job: dict) -> None:
        cancelled = job["stop"].is_set() and not job.get("shutdown")
        failed = list(job["failed"])
        ok = not failed and not cancelled
        with self.lock:
            if self.job is job:
                self.job = None
        if job.get("shutdown"):
            return                              # the home is ending: setup-jobs.json stays for D4
        self._drop_file()
        self.part.set_state("later" if cancelled else "done", last=True)
        self._view(force=True)
        self.part.emit("setup.done", {"jobId": job["id"], "ok": ok, "cancelled": cancelled, "failed": failed})
        self._progress(job, force=True)
        if any(it["state"] == "done" for it in job["items"] if it["kind"] in ("flatpak", "folders", "umu")):
            self.part.rescan()
        if cancelled:
            self.part.notify("Setup canceled", "Whatever is already done stays installed. You can finish "
                                                        "the rest later under Settings › Vorbis OS › Setup.", "info")
        elif failed:
            names = ", ".join(f["title"] for f in failed[:3])
            self.part.notify("Setup almost done", "Not installed: %s. Catch up under Settings › Vorbis OS › Setup." % names, "warn")
        else:
            self.part.notify("Setup complete", "Emulators and apps are installed.", "update")
        _log.info("setup %s: %s", job["id"], "cancelled" if cancelled else ("done" if ok else
                                                                                       "done with errors"))

    # ------------------------------------------------------------ state and display
    def _save(self, job: dict) -> None:
        data = {"jobId": job["id"], "state": "running", "at": int(time.time()),
                "params": job["where"].get("params") or {},
                "items": [{k: it.get(k) for k in ("id", "title", "kind", "state", "message")} for it in job["items"]]}
        try:
            system.write_atomic(jobs_file(), jsontext.dumps(data, indent=1) + "\n", mode=0o600)
        except OSError as e:
            _log.warning("setup-jobs.json not writable: %s", e)

    @staticmethod
    def _drop_file() -> None:
        try:
            os.unlink(jobs_file())
        except FileNotFoundError:
            pass
        except OSError as e:
            _log.warning("setup-jobs.json not removed: %s", e)

    def payload(self, job: dict) -> dict:
        with self.lock:
            items = [{k: it.get(k) for k in ("id", "title", "state", "percent", "bytes", "speed", "message")}
                     for it in job["items"]]
        done = sum(1 for it in items if it["state"] in FINAL)
        eta = 0
        elapsed = self.clock() - job["started"]
        if elapsed >= 10 and job["speed"] > 0 and job["total_bytes"] > job["bytes"]:
            eta = int((job["total_bytes"] - job["bytes"]) / job["speed"])
        return {"jobId": job["id"], "items": items, "done": done, "total": len(items), "eta": eta}

    def _progress(self, job: dict, force: bool = False) -> None:
        now = self.clock()
        if not force and now - self._last_progress < PROGRESS_S:
            return
        self._last_progress = now
        self.part.emit("setup.progress", self.payload(job))
        if force or now - self._last_view >= VIEW_S:
            self._view(force=True)

    def view(self) -> list:
        with self.lock:
            job = self.job
        if job is None:
            return []
        p = self.payload(job)
        current = next((it for it in p["items"] if it["state"] == "running"), None)
        percent = int(p["done"] * 100 / p["total"]) if p["total"] else 0
        text = "%d of %d done" % (p["done"], p["total"])
        if current is not None:
            text = "%s · %s" % (current["title"], text)
        # title “Emulators and apps”: below it sits the note “Setup” (panels.js DL_NOTES.setup)
        out = {"store": STORE, "id": job["id"], "title": "Emulators and apps", "kind": "install",
               "state": "downloading" if current is not None else "queued", "text": text, "percent": percent,
               "speed": int(job["speed"]), "eta": p["eta"]}
        if job["total_bytes"]:
            out.update(done=min(job["bytes"], job["total_bytes"]), total=job["total_bytes"])
        return [out]

    def _view(self, force: bool = False) -> None:
        now = self.clock()
        if not force and now - self._last_view < VIEW_S:
            return
        self._last_view = now
        self.part.publish_jobs(self.view())
