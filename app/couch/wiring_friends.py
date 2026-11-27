"""Steam friends and chat in the Control Center (icon "Friends"), attached through wiring.PARTS.

The source is `aurelia --json watch`: the same social stream as the bridge in the game, but without opening or
declaring a game. The part keeps the process alive (restart with a pause when it ends), reads events and sends commands
over stdin (each with an id req that the answer repeats).

RPC (blocking ones in the worker thread):
    friends.list     {} -> {ok, ready, online, friends: [{id, name, state, game, gameId, joinable, unread}], requests: [{id, name}]}
    friends.history  {id} -> {ok, messages: [{self, text, time}]}  (oldest first; counts as read)
    friends.send     {id, text} -> {ok, message?}
    friends.join     {id} -> {ok, entryId?, message?}  (sets the start line of the game; the page then calls app.launch)
    friends.profile  {id} -> {ok, rows: [{label, value}]}
    friends.add      {query} -> {ok, message}   (name, address or SteamID64; friend request)
    friends.remove   {id}
    friends.accept   {id} / friends.decline {id}
    friends.read     {id}
    friends.setOnline {online}
Events to all windows: friends.changed {}, friends.message {id}, friends.typing {id}.
sys.state.friends {unread, requests, ready}: the dot on the icon.
Notification (notify.push, icon chat) for every message, every request and every invitation.
Own status: default "online" (config friends.online).
"""
from __future__ import annotations

import json
import os
import subprocess
import threading
import time
from typing import Any

from . import log, paths

_log = log.get("wiring.friends")

DEFAULTS = {"friends.online": True}
STARTUP_DELAY_S = 6.0
RESTART_MIN_S = 5.0
RESTART_MAX_S = 90.0
CALL_TIMEOUT_S = 20.0
KEEP_MESSAGES = 60
INVITE_TTL_S = 1800.0
PLAYING, ONLINE, OFFLINE = 0, 1, 2
STATE_TEXT = {0: "Offline", 1: "Online", 2: "Busy", 3: "Away", 4: "Away", 5: "Looking to trade",
              6: "Looking to play"}
MSG_WAIT = "The friends list is still connecting. Try again in a moment."


class _Slot:
    def __init__(self) -> None:
        self.done = threading.Event()
        self.data: dict = {}


class FriendsPart:
    def __init__(self, wiring: Any):
        self.wiring = wiring
        self.app = wiring.app
        self.config = wiring.config
        self.lock = threading.RLock()
        self.friends: dict[str, dict] = {}
        self.chats: dict[str, list] = {}
        self.unread: dict[str, int] = {}
        self.names: dict[str, str] = self._load_names()      # steam id -> name, kept between starts
        self.resolving = False
        self.requests: list[dict] = []
        self.ready = False
        self.stopping = False
        self.proc: subprocess.Popen | None = None
        self.thread: threading.Thread | None = None
        self.seq = 0
        self.pending: dict[str, _Slot] = {}
        self.pending_ev: dict[tuple, _Slot] = {}
        self.invites: dict[str, dict] = {}      # steam_id -> {text, connect, game_id, time}

    # ------------------------------------------------------------ Ablauf
    def after_ready(self) -> None:
        if paths.test_mode():
            return
        self.thread = threading.Thread(target=self._run, name="couch-friends", daemon=True)
        self.thread.start()

    def stop(self) -> None:
        self.stopping = True
        proc = self.proc
        if proc is not None and proc.poll() is None:
            try:
                proc.terminate()
            except OSError:
                pass

    def restart(self) -> None:
        """The account changed: end the watch process; the loop in _run starts a new one with the new session."""
        proc = self.proc
        if proc is not None and proc.poll() is None:
            try:
                proc.terminate()
            except OSError:
                pass
        self.friends = {}
        self.requests = []
        self._publish()

    def _run(self) -> None:
        from .launch import aurelia_binary, aurelia_env
        time.sleep(STARTUP_DELAY_S)
        pause = RESTART_MIN_S
        while not self.stopping:
            exe = aurelia_binary(self.app)
            if not exe:
                time.sleep(60.0)
                continue
            started = time.monotonic()
            try:
                self.proc = subprocess.Popen([exe, "--json", "watch"], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                             stderr=subprocess.DEVNULL, text=True, errors="replace", env=aurelia_env())
                for line in self.proc.stdout:
                    self._line(line)
            except OSError as e:
                _log.info("friends: watch not started (%s)", e)
            self.ready = False
            self._drop_pending()
            self._publish()
            if self.stopping:
                return
            pause = RESTART_MIN_S if time.monotonic() - started > 120 else min(RESTART_MAX_S, pause * 2)
            time.sleep(pause)

    def _send(self, cmd: str, **fields: Any) -> str | None:
        proc = self.proc
        if proc is None or proc.poll() is not None or proc.stdin is None:
            return None
        with self.lock:
            self.seq += 1
            req = str(self.seq)
        try:
            proc.stdin.write(json.dumps({"cmd": cmd, "req": req, **fields}) + "\n")
            proc.stdin.flush()
        except (OSError, ValueError):
            return None
        return req

    def _ask(self, cmd: str, expect: str = "", key: str = "", **fields: Any) -> dict | None:
        """Send a command and wait for the answer (id req, otherwise event expect with steam_id key)."""
        if not self.ready:
            return None
        slot = _Slot()
        with self.lock:
            self.seq += 1
            req = str(self.seq)
            self.pending[req] = slot
            if expect:
                self.pending_ev[(expect, key)] = slot
        proc = self.proc
        try:
            proc.stdin.write(json.dumps({"cmd": cmd, "req": req, **fields}) + "\n")
            proc.stdin.flush()
        except (OSError, ValueError, AttributeError):
            slot.done.set()
        slot.done.wait(CALL_TIMEOUT_S)
        with self.lock:
            self.pending.pop(req, None)
            self.pending_ev.pop((expect, key), None)
        return slot.data or None

    def _drop_pending(self) -> None:
        with self.lock:
            slots = list(self.pending.values())
            self.pending.clear()
            self.pending_ev.clear()
        for slot in slots:
            slot.done.set()

    # ------------------------------------------------------------ Ereignisse
    def _line(self, line: str) -> None:
        line = line.strip()
        if not line.startswith("{"):
            return
        try:
            ev = json.loads(line)
        except ValueError:
            return
        if not isinstance(ev, dict):
            return
        kind = str(ev.get("event") or "")
        req = str(ev.get("req") or "")
        with self.lock:
            slot = self.pending.get(req) if req else None
            if slot is None:
                slot = self.pending_ev.get((kind, str(ev.get("steam_id") or "")))
        try:
            self._event(kind, ev)
        except Exception:  # noqa: BLE001 (one bad event must not end the stream)
            _log.exception("friends: Ereignis %s", kind)
        if slot is not None:
            slot.data = ev
            slot.done.set()

    def _event(self, kind: str, ev: dict) -> None:
        if kind == "ready":
            self.ready = True
            for hook in list(getattr(self.wiring, "account_online_hooks", [])):
                try:
                    hook()
                except Exception:  # noqa: BLE001
                    _log.exception("account online hook")
            if self.config.get("friends.online", True):
                self._send("persona", state=1)
            self._send("friends")
            self._send("friend_requests")
            self._publish()
        elif kind == "friends":
            with self.lock:
                self.friends = {str(f["steam_id"]): self._friend(f) for f in ev.get("friends") or [] if isinstance(f, dict)}
            self._publish()
            self._resolve_names()
        elif kind == "friend_status":
            sid = str(ev.get("steam_id") or "")
            with self.lock:
                if ev.get("change") == "removed":
                    self.friends.pop(sid, None)
                elif sid:
                    old = self.friends.get(sid, {})
                    self.friends[sid] = self._friend({**old.get("_raw", {}), **ev})
            self._publish()
        elif kind == "friend_requests":
            self._set_requests(ev.get("requests") or [])
        elif kind == "friend_request":
            if ev.get("change") == "received":
                name = str(ev.get("persona") or "").strip() or "Someone"
                self._toast(name, "Wants to be your friend.")
            self._send("friend_requests")
        elif kind == "chat_message":
            sid = str(ev.get("steam_id") or "")
            text = str(ev.get("text") or "")
            mine = bool(ev.get("from_self"))
            with self.lock:
                box = self.chats.setdefault(sid, [])
                box.append({"self": mine, "text": text, "time": int(ev.get("timestamp") or time.time())})
                del box[:-KEEP_MESSAGES]
                if not mine:
                    self.unread[sid] = self.unread.get(sid, 0) + 1
            if not mine:
                self._toast(self._name(sid), text)
            self.app.rpc.emit("friends.message", {"id": sid})
            self._publish()
        elif kind == "chat_typing":
            self.app.rpc.emit("friends.typing", {"id": str(ev.get("steam_id") or "")})
        elif kind == "chat_invite":
            sid = str(ev.get("steam_id") or "")
            text = str(ev.get("text") or "")
            lobby = str(ev.get("lobby") or "")
            connect = ("+connect_lobby " + lobby) if lobby else (text.strip() if "+connect" in text else "")
            with self.lock:
                self.unread[sid] = self.unread.get(sid, 0) + 1
                game_id = int((self.friends.get(sid) or {}).get("gameId") or 0)
                self.invites[sid] = {"connect": connect, "game_id": game_id, "time": time.time()}
            self._toast(self._name(sid), "Invites you to a game.")
            self.app.rpc.emit("friends.message", {"id": sid})
            self._publish()

    def _names_file(self) -> str:
        return os.path.join(paths.state_dir(), "friend-names.json")

    def _load_names(self) -> dict:
        try:
            with open(self._names_file(), encoding="utf-8") as fh:
                data = json.load(fh)
            return {str(k): str(v) for k, v in data.items() if isinstance(v, str) and v} if isinstance(data, dict) else {}
        except (OSError, ValueError):
            return {}

    def _save_names(self) -> None:
        try:
            tmp = self._names_file() + ".tmp"
            with open(tmp, "w", encoding="utf-8") as fh:
                json.dump(self.names, fh, ensure_ascii=False)
            os.replace(tmp, self._names_file())
        except OSError:
            pass

    def _resolve_names(self) -> None:
        """The friends list often arrives without names (they load later, and a name change is no event): ask for the
        profile of each nameless friend, one at a time, and remember the names."""
        with self.lock:
            if self.resolving or not self.ready:
                return
            todo = [sid for sid, f in self.friends.items() if not f.get("named")]
            if not todo:
                return
            self.resolving = True

        def work() -> None:
            changed = False
            try:
                for sid in todo[:40]:
                    if not self.ready:
                        break
                    res = self._ask("profile", "profile", sid, steam_id=sid)
                    name = str((res or {}).get("persona_name") or "").strip()
                    if name:
                        with self.lock:
                            self.names[sid] = name
                            if sid in self.friends:
                                self.friends[sid]["name"], self.friends[sid]["named"] = name, True
                        changed = True
            finally:
                self.resolving = False
            if changed:
                self._save_names()
                self._publish()
        threading.Thread(target=work, name="couch-friend-names", daemon=True).start()

    def _friend(self, f: dict) -> dict:
        state = int(f.get("state") or 0)
        game_id = int(f.get("game_appid") or 0)
        sid = str(f.get("steam_id"))
        persona = str(f.get("persona") or "").strip()
        if persona:
            self.names[sid] = persona
        name = persona or self.names.get(sid, "")
        return {"id": sid, "name": name or sid, "named": bool(name),
                "state": state, "game": str(f.get("game_name") or ""), "gameId": game_id,
                "joinable": bool(f.get("joinable")), "status": str(f.get("status") or ""), "_raw": dict(f)}

    def _name(self, sid: str) -> str:
        with self.lock:
            return (self.friends.get(sid) or {}).get("name") or "Friend"

    def _set_requests(self, rows: list) -> None:
        with self.lock:
            self.requests = [{"id": str(r.get("steam_id")), "name": str(r.get("persona") or "").strip() or str(r.get("steam_id"))}
                             for r in rows if isinstance(r, dict) and r.get("steam_id")]
        self._publish()

    def _toast(self, title: str, body: str) -> None:
        try:
            self.app.notify.push(title, body[:200], icon="chat", important=True)
        except Exception:  # noqa: BLE001
            _log.exception("friends: notification")

    def _publish(self) -> None:
        with self.lock:
            value = {"unread": sum(self.unread.values()), "requests": len(self.requests), "ready": self.ready}
        try:
            self.wiring.main.post(lambda: (self.app.state.update(friends=value), self.app.rpc.emit("friends.changed", {})))
        except Exception:  # noqa: BLE001
            _log.exception("sys.state.friends")

    # ------------------------------------------------------------ RPC
    def listing(self) -> dict:
        with self.lock:
            rows = []
            for f in self.friends.values():
                rows.append({"id": f["id"], "name": f["name"], "state": f["state"], "game": f["game"], "gameId": f["gameId"],
                             "joinable": f["joinable"], "status": f["status"], "unread": self.unread.get(f["id"], 0)})
            requests = list(self.requests)
            now = time.time()
            for sid in [k for k, v in self.invites.items() if now - v["time"] > INVITE_TTL_S]:
                del self.invites[sid]
            invites = [{"id": sid, "name": (self.friends.get(sid) or {}).get("name") or "Friend",
                        "game": (self.friends.get(sid) or {}).get("game") or ""} for sid in self.invites]
        # Playing first, then online, then offline; within each by name
        rows.sort(key=lambda r: (PLAYING if r["gameId"] else ONLINE if r["state"] else OFFLINE, r["name"].casefold()))
        return {"ok": True, "ready": self.ready, "online": bool(self.config.get("friends.online", True)),
                "friends": rows, "requests": requests, "invites": invites}

    def history(self, sid: str) -> dict:
        data = self._ask("chat_history", "chat_history", sid, steam_id=sid, count=30)
        with self.lock:
            if data and isinstance(data.get("messages"), list):
                msgs = [{"self": bool(m.get("from_self")), "text": str(m.get("message") or ""), "time": int(m.get("timestamp") or 0)}
                        for m in reversed(data["messages"]) if isinstance(m, dict)]
                self.chats[sid] = msgs[-KEEP_MESSAGES:]
            elif not self.ready:
                return {"ok": False, "message": MSG_WAIT}
            out = list(self.chats.get(sid, []))
        self.read(sid)
        return {"ok": True, "messages": out}

    def read(self, sid: str) -> dict:
        with self.lock:
            changed = bool(self.unread.pop(sid, 0))
        if changed:
            self._publish()
        return {"ok": True}

    def send(self, sid: str, text: str) -> dict:
        text = text.strip()
        if not text:
            return {"ok": False, "message": "The message is empty."}
        res = self._ask("chat_send", steam_id=sid, message=text)
        if res is None:
            return {"ok": False, "message": MSG_WAIT}
        if res.get("ok") is False:
            return {"ok": False, "message": str(res.get("error") or res.get("message") or "The message could not be sent.")}
        with self.lock:
            box = self.chats.setdefault(sid, [])
            box.append({"self": True, "text": text, "time": int(time.time())})
            del box[:-KEEP_MESSAGES]
        self.app.rpc.emit("friends.message", {"id": sid})
        return {"ok": True}

    def join_invite(self, sid: str) -> dict:
        with self.lock:
            inv = self.invites.get(sid)
            game_id = int(inv["game_id"]) if inv else 0
            if inv and not game_id:
                game_id = int((self.friends.get(sid) or {}).get("gameId") or 0)
        if not inv or not inv.get("connect"):
            return self.join(sid)               # without a line in the invitation text: like the button on the friend
        if not game_id:
            return {"ok": False, "message": "I do not know which game this invitation is for."}
        entry = None
        try:
            entry = self.app.library.get("steam:%d" % game_id)
        except Exception:  # noqa: BLE001
            entry = None
        if entry is None or not getattr(entry, "installed", False):
            return {"ok": False, "message": "The game is not installed. Install it first."}
        from . import launch
        launch.JOIN_ARGS[game_id] = inv["connect"]
        with self.lock:
            self.invites.pop(sid, None)
        self._publish()
        return {"ok": True, "entryId": "steam:%d" % game_id}

    def join(self, sid: str) -> dict:
        res = self._ask("join", "join", sid, steam_id=sid)
        if res is None:
            return {"ok": False, "message": MSG_WAIT}
        if res.get("error") or not res.get("connect"):
            code = str(res.get("error") or "")
            return {"ok": False, "message": "This friend is not in a game you can join."
                    if "joinable" in code or not code else code}
        app_id = int(res.get("app_id") or 0)
        if res.get("needs_install") or not res.get("installed", True):
            return {"ok": False, "message": "“%s” is not installed. Install it first." % (res.get("game_name") or app_id)}
        from . import launch
        launch.JOIN_ARGS[app_id] = str(res["connect"])
        return {"ok": True, "entryId": "steam:%d" % app_id}

    def profile(self, sid: str) -> dict:
        res = self._ask("profile", "profile", sid, steam_id=sid)
        if res is None:
            return {"ok": False, "message": MSG_WAIT}
        rows = [{"label": "Name", "value": str(res.get("persona_name") or "")},
                {"label": "Status", "value": STATE_TEXT.get(int(res.get("persona_state") or 0), "")}]
        if res.get("game_name"):
            rows.append({"label": "Playing", "value": str(res["game_name"])})
        rows.append({"label": "Profile", "value": "public" if res.get("is_public") else "private"})
        return {"ok": True, "rows": [r for r in rows if r["value"]]}

    def simple(self, cmd: str, sid: str, ok_text: str = "") -> dict:
        res = self._ask(cmd, steam_id=sid)
        if res is None:
            return {"ok": False, "message": MSG_WAIT}
        if res.get("ok") is False:
            return {"ok": False, "message": str(res.get("error") or res.get("message") or "That didn't work.")}
        self._send("friends")
        self._send("friend_requests")
        return {"ok": True, "message": ok_text}

    def add(self, query: str) -> dict:
        query = query.strip()
        if not query:
            return {"ok": False, "message": "Enter a name, URL or SteamID."}
        from .launch import aurelia_binary, aurelia_env
        exe = aurelia_binary(self.app)
        if not exe:
            return {"ok": False, "message": "Aurelia was not found."}
        try:
            done = subprocess.run([exe, "--json", "friends", "add", query], stdin=subprocess.DEVNULL, env=aurelia_env(),
                                  capture_output=True, text=True, timeout=60)
        except (OSError, subprocess.SubprocessError) as e:
            return {"ok": False, "message": str(e)}
        if done.returncode != 0:
            try:
                why = json.loads(done.stdout or "{}").get("error")
            except ValueError:
                why = None
            return {"ok": False, "message": str(why or done.stderr.strip()[:200] or "That didn't work.")}
        return {"ok": True, "message": "The friend request was sent."}

    def set_online(self, online: bool) -> dict:
        self.config.set("friends.online", bool(online))
        self._send("persona", state=1 if online else 0)
        self._publish()
        return {"ok": True, "online": bool(online)}


def extend(wiring: Any) -> None:
    app = wiring.app
    add = getattr(app.config, "add_defaults", None)
    if callable(add):
        add(dict(DEFAULTS))
    part = FriendsPart(wiring)
    wiring.friends_part = part

    def sid_of(params: dict) -> str:
        return str((params or {}).get("id") or "").strip()

    def bg(fn):
        return lambda params: wiring._bg(fn, params or {})

    rpc = app.rpc
    rpc.register("friends.list", lambda params: part.listing())
    rpc.register("friends.history", bg(lambda p: part.history(sid_of(p))))
    rpc.register("friends.read", lambda params: part.read(sid_of(params)))
    rpc.register("friends.send", bg(lambda p: part.send(sid_of(p), str(p.get("text") or ""))))
    rpc.register("friends.join", bg(lambda p: part.join(sid_of(p))))
    rpc.register("friends.joinInvite", bg(lambda p: part.join_invite(sid_of(p))))
    rpc.register("friends.profile", bg(lambda p: part.profile(sid_of(p))))
    rpc.register("friends.add", bg(lambda p: part.add(str(p.get("query") or ""))))
    rpc.register("friends.remove", bg(lambda p: part.simple("friend_remove", sid_of(p), "The friend was removed.")))
    rpc.register("friends.accept", bg(lambda p: part.simple("friend_add", sid_of(p), "You are now friends.")))
    rpc.register("friends.decline", bg(lambda p: part.simple("friend_remove", sid_of(p), "The request was declined.")))
    rpc.register("friends.setOnline", lambda params: part.set_online(bool((params or {}).get("online"))))
    wiring.after_ready.append(part.after_ready)
    wiring.shutdown_hooks.append(part.stop)
