"""Connected accounts (Steam): profile, sign-in modal, sign-out. Hooked in via wiring.PARTS.

RPC:
    accounts.steam.profile {}                       -> signed_out() | build_local(...); the web part follows as the event
                                                       accounts.steam.profile.web {steamId, level?, hours2w?}
    accounts.steam.canSwitch {}                     -> {ok} | {ok: False, message}
    accounts.steam.login.start {mode, username?, password?} -> {ok, message?}   (mode "qr" | "password")
    accounts.steam.login.input {text}               (a Steam Guard code)
    accounts.steam.login.cancel {}
    accounts.steam.qr {url}                         -> {ok, svg} | {ok: False, message}   (system tool qrencode)
    accounts.steam.logout {}                        -> {ok, message?}
Events: accounts.steam.login {step, qr?, guardType?, error?}; accounts.steam.profile.changed {}.
The password only travels to the Aurelia child in its environment (see accounts/steam_login.py).
"""
from __future__ import annotations

import hashlib
import json
import os
import subprocess
import threading
import urllib.parse
import urllib.request
from typing import Any, Callable

from . import log, paths
from .accounts import steam_login, steam_profile

_log = log.get("wiring.accounts")

MSG_GAME = "Close the running game first."
MSG_OLD = "This Aurelia version can't sign in from here. Update Aurelia."
MSG_BUSY = "A sign-in is already running."
MSG_NO_AURELIA = "Aurelia isn't available."
MSG_LOGOUT_FAILED = "Signing out didn't work."
MSG_QR_MISSING = "The QR code can't be drawn here. Sign in with username and password instead."
MSG_QR_URL = "That QR code isn't valid."
LOGIN_SCHEMA = 2
WEB_TIMEOUT_S = 6.0
RIBBON_TTL_S = 600.0             # a cached trophy ribbon younger than this is not fetched again
ERRORS = {"invalid_credentials": "The username or password is wrong.", "invalid_guard": "That code isn't right.",
          "cancelled": "The sign-in was cancelled.", "timeout": "The sign-in timed out.", "no-result": "The sign-in stopped.",
          "network": "No connection to Steam.",
          "approval": "Approve the sign-in in the Steam app on your phone, then press Sign in again."}


def _http_get(url: str) -> str:
    req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
    with urllib.request.urlopen(req, timeout=WEB_TIMEOUT_S) as r:    # noqa: S310 (fixed steamcommunity.com URLs)
        return r.read(2_000_000).decode("utf-8", "replace")


def _http_bytes(url: str) -> bytes:
    req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
    with urllib.request.urlopen(req, timeout=WEB_TIMEOUT_S) as r:    # noqa: S310 (https avatar of the signed-in account)
        return r.read(2_000_000)


def avatar_dir() -> str:
    return os.path.join(paths.cache_dir(), "avatars")


class AccountsPart:
    def __init__(self, wiring: Any, run: Callable = subprocess.run, login_factory: Callable = steam_login.SteamLogin,
                 exe: str = "", web_get: Callable[[str], str] = _http_get, game_running: Callable[[], bool] | None = None,
                 refresh_library: Callable[[], Any] | None = None, avatar_dir: str = "",
                 fetch_bytes: Callable[[str], bytes] = _http_bytes):
        self._avatar_dir = avatar_dir or globals()["avatar_dir"]()
        self._fetch_bytes = fetch_bytes
        self.wiring = wiring
        self.app = wiring.app
        self._run = run
        self._exe = exe
        self._web_get = web_get
        self._game_running = game_running or self._steam_game_running
        self._refresh_library = refresh_library or self._rescan
        self._login_factory = login_factory
        self._login = None
        self._login_lock = threading.Lock()

    # ------------------------------------------------------------ helpers
    def _binary(self) -> str:
        if self._exe:
            return self._exe
        from .launch import aurelia_binary
        return aurelia_binary(self.app) or ""

    def _env(self) -> dict:
        from .launch import aurelia_env
        import os
        return {**os.environ, **aurelia_env()}

    def _json(self, *args: str) -> Any:
        exe = self._binary()
        if not exe:
            return None
        try:
            done = self._run([exe, "--json", *args], stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=60,
                             env=self._env() if not self._exe else None)
            return json.loads(done.stdout or "null") if done.returncode == 0 else None
        except (OSError, ValueError, subprocess.SubprocessError):
            return None

    def _steam_game_running(self) -> bool:
        procs = getattr(self.app, "procs", None)
        try:
            return any(str(getattr(r, "entry_id", "")).startswith("steam:") for r in (procs.running() if procs else []))
        except Exception:  # noqa: BLE001
            return False

    def _rescan(self) -> None:
        from . import wiring_library
        wiring_library.rescan(self.app)

    def _emit(self, name: str, payload: Any = None) -> None:
        self.app.rpc.emit(name, payload if payload is not None else {})

    # ------------------------------------------------------------ switching
    def can_switch(self) -> dict:
        if self._game_running():
            return {"ok": False, "message": MSG_GAME}
        caps = self._json("capabilities", "login")
        if not isinstance(caps, dict) or int(caps.get("schema") or 0) < LOGIN_SCHEMA:
            return {"ok": False, "message": MSG_OLD}
        return {"ok": True}

    def login_start(self, params: dict) -> dict:
        ok = self.can_switch()
        if not ok["ok"]:
            return ok
        mode = "qr" if str(params.get("mode")) == "qr" else "password"
        with self._login_lock:
            if self._login is None:
                self._login = self._login_factory([self._binary()], self._env(), self.on_login_event)
            if not self._login.start(mode, str(params.get("username") or ""), str(params.get("password") or ""), replace=True):
                return {"ok": False, "message": MSG_BUSY}
        return {"ok": True}

    def login_input(self, params: dict) -> dict:
        if self._login is not None:
            self._login.send(str(params.get("text") or ""))
        return {"ok": True}

    def login_cancel(self, params: dict | None = None) -> dict:
        if self._login is not None:
            self._login.cancel()
        return {"ok": True}

    def on_login_event(self, ev: dict) -> None:
        if ev.get("step") == "failed":
            ev = {**ev, "message": ERRORS.get(str(ev.get("error")), "The sign-in didn't work.")}
        self._emit("accounts.steam.login", ev)
        if ev.get("step") == "done":
            self._session_changed()

    def logout(self, params: dict | None = None) -> dict:
        check = self.can_switch()
        if not check["ok"]:
            return check
        if self._json("logout") is None:
            return {"ok": False, "message": MSG_LOGOUT_FAILED}
        self._session_changed()
        return {"ok": True}

    def _session_changed(self) -> None:
        self._json("login", "--reconnect")
        try:
            from .library import aurelia
            aurelia._CACHE.clear()
        except Exception:  # noqa: BLE001
            pass
        friends = getattr(self.wiring, "friends_part", None)
        if friends is not None and hasattr(friends, "restart"):
            friends.restart()
        try:
            self._refresh_library()
        except Exception:  # noqa: BLE001
            _log.exception("Library refresh after the account change")
        self._emit("accounts.steam.profile.changed")

    def _avatar_path(self, url: str) -> str:
        return os.path.join(self._avatar_dir, hashlib.sha1(url.encode()).hexdigest()[:20] + ".jpg")

    def avatar_later(self, url: str, steam_id: int) -> str:
        """The cached avatar at once, or "" now and the event accounts.steam.profile.avatar when it has been downloaded."""
        if not url.startswith("https://"):
            return ""
        if os.path.isfile(self._avatar_path(url)):
            return self.avatar(url)

        def job() -> None:
            got = self.avatar(url)
            if got:
                self._emit("accounts.steam.profile.avatar", {"steamId": steam_id, "avatar": got})
        self.wiring._bg(job)
        return ""

    def avatar(self, url: str) -> str:
        """The avatar downloaded once into the art cache, as a couch://art URL ("" if it can't be had)."""
        if not url.startswith("https://"):
            return ""
        path = self._avatar_path(url)
        try:
            if not os.path.isfile(path):
                data = self._fetch_bytes(url)
                os.makedirs(self._avatar_dir, exist_ok=True)
                with open(path + ".part", "wb") as f:
                    f.write(data)
                os.replace(path + ".part", path)
        except OSError:
            return ""
        return "couch://art/" + urllib.parse.quote(os.path.abspath(path), safe="")

    def qr(self, params: dict) -> dict:
        """SVG of the QR code for a login challenge url (drawn by the system tool qrencode)."""
        url = str((params or {}).get("url") or "")
        if not url.startswith("https://"):
            return {"ok": False, "message": MSG_QR_URL}
        try:
            done = self._run(["qrencode", "-t", "SVG", "-m", "1", "-l", "M", "-o", "-", url], capture_output=True, text=True,
                             timeout=10)
        except (OSError, subprocess.SubprocessError):
            return {"ok": False, "message": MSG_QR_MISSING}
        if done.returncode != 0 or "<svg" not in (done.stdout or ""):
            return {"ok": False, "message": MSG_QR_MISSING}
        return {"ok": True, "svg": done.stdout}

    # ------------------------------------------------------------ profile
    def profile(self, params: dict | None = None) -> dict:
        me = self._json("user", "me")
        if not isinstance(me, dict) or not me.get("steam_id"):
            return steam_profile.signed_out()
        games = self._json("list")
        games = games if isinstance(games, list) else []
        trophies = getattr(self.wiring, "trophies", None)
        summary = trophies.summary({}) if trophies is not None else {}

        def items(game_id):
            r = trophies.game({"id": game_id}) if trophies is not None else {}
            return ((r or {}).get("steam") or {}).get("items") or []
        steam_id = int(me["steam_id"])
        summary = summary if isinstance(summary, dict) else {}
        # The trophy ribbon needs the network (cold cache: up to 20 s): the page shows the last one it knew at once, and a fresh one is
        # fetched behind and sent as an event
        cached = steam_profile.load_ribbon(self._ribbon_path(), steam_id)
        local = steam_profile.build_local(me, games, self._history(), summary, items, ribbon=cached[0] if cached else [])
        local["avatar"] = self.avatar_later(local["avatar"], local["steamId"])
        if cached is None or cached[1] > RIBBON_TTL_S:
            self.wiring._bg(self._refresh_ribbon, me, games, summary, items, cached[0] if cached else None)
        self.wiring._bg(self._web, steam_id)
        return local

    def _ribbon_path(self) -> str:
        return os.path.join(paths.cache_dir(), "steam-ribbon.json")

    def _refresh_ribbon(self, me: dict, games: list, summary: dict, items: Callable, before: list | None) -> None:
        local = steam_profile.build_local(me, games, self._history(), summary, items)
        steam_id = int(me["steam_id"])
        steam_profile.save_ribbon(self._ribbon_path(), steam_id, local["ribbon"])
        if local["ribbon"] != (before or []):
            self._emit("accounts.steam.profile.ribbon", {"steamId": steam_id, "ribbon": local["ribbon"], "activity": local["activity"]})

    def _history(self) -> dict:
        def grab():
            lib = self.app.library
            return list(lib.entries()), lib.stats("week"), lib.stats("all")
        try:
            entries, week, alltime = self.wiring.main.call(grab)
        except Exception:  # noqa: BLE001  (history is optional)
            return {}
        seconds = {t.get("id"): t.get("seconds") or 0 for t in (week or {}).get("top") or []}
        played = sorted((e for e in entries if e.source == "steam" and e.last_played), key=lambda e: e.last_played, reverse=True)
        recent = [{"id": e.id, "title": e.title, "hours": round((e.playtime or 0) / 3600, 1), "last": int(e.last_played),
                   "week": round(seconds.get(e.id, 0) / 3600, 1), "art": dict(e.art or {})} for e in played]
        events = [{"kind": "played", "title": r["title"], "time": r["last"]} for r in recent[:6]]
        events += [{"kind": "installed", "title": a["title"], "time": int(a["added"])}
                   for a in (alltime or {}).get("added") or [] if a.get("title") and a.get("added")]
        return {"recent": recent, "events": events}

    def _web(self, steam_id: int) -> None:
        data = steam_profile.fetch_web(steam_id, self._web_get)
        if data:
            self._emit("accounts.steam.profile.web", {"steamId": steam_id, **data})


def extend(wiring: Any) -> None:
    app = wiring.app
    part = AccountsPart(wiring)
    wiring.accounts_part = part
    folder = avatar_dir()
    os.makedirs(folder, exist_ok=True)
    paths.add_art_root(folder)              # before the first window: couch://art serves only registered roots

    def bg(fn):
        return lambda params: wiring._bg(fn, params or {})

    rpc = app.rpc
    rpc.register("accounts.steam.profile", bg(part.profile))
    rpc.register("accounts.steam.canSwitch", bg(lambda p: part.can_switch()))
    rpc.register("accounts.steam.login.start", bg(part.login_start))
    rpc.register("accounts.steam.qr", bg(part.qr))
    rpc.register("accounts.steam.login.input", part.login_input)
    rpc.register("accounts.steam.login.cancel", part.login_cancel)
    rpc.register("accounts.steam.logout", bg(part.logout))
    wiring.shutdown_hooks.append(part.login_cancel)
