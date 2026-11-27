"""Overlay for Aurelia games: the game asks for a screen (keyboard, page, purchase) and Vorbis draws it. Hooked in via wiring.PARTS.

  Channel     <run>/aurelia-overlay.sock (Unix, stream, one JSON line per message). couch-aurelia-game, the helper of
              each game, connects and says {"type":"hello","app_id":N}; after that every event of `aurelia play --plus` arrives as
              {"type":"event","event":{...}} (overlay_request, overlay_closed, ...). The reply is the plain Aurelia command line
              ({"cmd":"text_input",...}); the helper passes it on to the stdin of `play`. See plus/docs/overlay-json.md.
  Keyboard    overlay_request kind "gamepad_text": Shell.osk_open("field") with the current text and the description; the typed text
              comes back as text_input, cancelling as text_input cancel. shown/hidden notify the game (GameOverlayActivated_t).
              Floating keyboard ("floating"): the Vorbis keyboard types into the front app (Shell.osk_open("app")).
  End         overlay_closed of a request that the game withdrew or that ended with the game: closes the keyboard it opened.
  Pages       overlay_request web_page, store, community, achievements, stats, friends, user, official_game_group: the
              page opens in a small window over the game, like the Steam overlay (Shell.web_open, WebKit inside the window of the
              overlay, the pad drives it); shown on open, hidden on close. Without the small window, falls back to the Vorbis browser
              (store_open_url). Requests without a page (invite, settings, other) are only kept in the log.
  Purchases   microtxn_request: the Steam approval page opens in the same small window; on reaching steam://close/authorize…
              or …/cancel… it closes and the result goes to Aurelia as steam_url. Closing without deciding denies. Nothing is approved
              without the user's click on the Steam page. (In the Vorbis browser the result comes from steam-txn.json.)
  Notices     achievement_unlocked becomes a notification (notify.push); lobby_invite opens a timed question and replies
              accept_invite/decline_invite.
"""
from __future__ import annotations

import json
import re
import os
import socket
import threading
import time
import urllib.parse
from concurrent.futures import Future
from typing import Any

from . import log, paths

_log = log.get("wiring.overlay")

LINE_MAX = 64 * 1024
STEAM_HOSTS = ("steampowered.com", "steamcommunity.com")
BROWSER_START_S = 25.0              # time for the browser to open before the request is given up for lost
PURCHASE_MAX_S = 20 * 60            # a purchase does not wait forever for the click
INVITE_ASK_S = 20.0                 # how long the invite question stays open (no answer = decline)
# Requests that are still ignored on purpose (settings of Steam's overlay, Remote Play); the keyboard has its own path. Anything else that is
# not a page is "other": a screen the game asked for that Vorbis does not have.
NO_SCREEN_KINDS = ("settings", "remote_play_invite", "gamepad_text")
# ActivateGameOverlayToUser dialogs that do something in vorbis instead of showing a page: chat opens the conversation, the others are friend commands
USER_ACTIONS = ("chat", "friendadd", "friendrequestaccept", "friendremove", "friendrequestignore")
OFFLINE_GRACE_S = 8.0               # an offline game is only reported if it stays offline this long
INVITE_PICK_S = 60.0
INVITE_MAX_FRIENDS = 8
PAGE_KINDS = ("web_page", "store", "community", "players", "achievements", "stats", "friends", "user", "official_game_group")


def _steam_host(url: str) -> bool:
    host = (urllib.parse.urlsplit(url).hostname or "").lower()
    return url.startswith("https://") and any(host == h or host.endswith("." + h) for h in STEAM_HOSTS)


def steam_link(url: str) -> str:
    """A steam:// address a game opens as a web page, as the https page that shows the same thing; "" for the ones with no page."""
    parts = urllib.parse.urlsplit(url)
    if parts.scheme != "steam":
        return url
    path = [p for p in (parts.netloc + parts.path).split("/") if p]
    head = path[0].lower() if path else ""
    if head in ("openurl", "openurl_external") and len(path) > 1:
        target = urllib.parse.unquote(url.split("/", 3)[3] if url.count("/") >= 3 else "")
        return target if target.startswith(("https://", "http://")) else ""
    if head == "store" and len(path) > 1 and path[1].isdigit():
        return "https://store.steampowered.com/app/%s" % path[1]
    if head == "url" and len(path) > 1:
        kind, arg = path[1].lower(), (path[2] if len(path) > 2 else "")
        if kind == "storeapppage" and arg.isdigit():
            return "https://store.steampowered.com/app/%s" % arg
        if kind in ("communityhome", "communityapppage") and arg.isdigit():
            return "https://steamcommunity.com/app/%s" % arg
        if kind == "steamidpage" and arg.isdigit():
            return "https://steamcommunity.com/profiles/%s" % arg
        if kind == "steamidmyprofile":
            return "https://steamcommunity.com/my/"
        if kind == "steamidfriendspage":
            return "https://steamcommunity.com/my/friends/"
        if kind == "storefrontpage":
            return "https://store.steampowered.com/"
    if head == "friends" and len(path) > 2 and path[2].isdigit():
        return "https://steamcommunity.com/profiles/%s" % path[2]
    return ""


ACCOUNT_ID_BASE = 76561197960265728         # SteamID64 minus this = the account number

_STEAMID_DIALOG = re.compile(r"^steamid[_/](\d{17})$")


def user_dialog(event: dict) -> dict:
    """ActivateGameOverlay("steamid/<SteamID64>") (Source games, e.g. a name in the lobby or the scoreboard) is the old way to ask for a
    user's profile: Steam opens that profile. The shim passes the text on as the request kind ("steamid_<id>"); here it becomes the
    request ActivateGameOverlayToUser("steamid", id) would make."""
    m = _STEAMID_DIALOG.match(str(event.get("kind") or "").lower())
    return {**event, "kind": "user", "dialog": "steamid", "steam_id": m.group(1)} if m else event


def page_url(event: dict) -> str:
    """The address of the page the game asked for (ActivateGameOverlay…), or "" if there is no page for this request."""
    kind = str(event.get("kind") or "")
    try:
        app_id = int(event.get("app_id") or 0)
    except (TypeError, ValueError):
        app_id = 0
    target = event.get("target") if isinstance(event.get("target"), dict) else {}
    try:
        store_id = int(target.get("app_id") or app_id)
    except (TypeError, ValueError):
        store_id = app_id
    if kind == "web_page":
        url = str(event.get("url") or "")
        if url.startswith("steam://"):
            url = steam_link(url)
        return url if url.startswith(("https://", "http://")) and len(url) <= 4096 else ""
    if kind == "store":
        base = "https://store.steampowered.com/app/%d" % store_id if store_id else "https://store.steampowered.com/"
        # "add to cart" flags (1, 2): a page address cannot add anything to the cart; it opens on the purchase options instead
        return base + "#game_area_purchase" if store_id and int(target.get("flag") or 0) in (1, 2) else base
    if kind in ("community", "official_game_group") and app_id:
        return "https://steamcommunity.com/app/%d" % app_id
    if kind == "achievements" and app_id:
        return "https://steamcommunity.com/my/stats/%d/achievements/" % app_id
    if kind == "stats" and app_id:
        return "https://steamcommunity.com/my/stats/%d/" % app_id
    if kind == "players":
        return "https://steamcommunity.com/my/friends/coplay/"      # recent players, what Steam's "Players" shows
    if kind == "friends":
        return "https://steamcommunity.com/my/friends/"
    if kind == "user":
        sid = str(event.get("steam_id") or "")
        dialog = str(event.get("dialog") or "").lower()
        if not sid.isdigit():
            return "https://steamcommunity.com/my/"
        if dialog == "jointrade":
            return "https://steamcommunity.com/tradeoffer/new/?partner=%d" % (int(sid) - ACCOUNT_ID_BASE) if int(sid) > ACCOUNT_ID_BASE else ""
        if dialog == "stats" and app_id:
            return "https://steamcommunity.com/profiles/%s/stats/%d/" % (sid, app_id)
        if dialog == "achievements" and app_id:
            return "https://steamcommunity.com/profiles/%s/stats/%d/achievements/" % (sid, app_id)
        return "https://steamcommunity.com/profiles/%s" % sid
    return ""


class _Link:
    """A connection of a game's helper. Reads JSON lines; sends commands to `play`."""

    def __init__(self, hub: "_Hub", conn: socket.socket) -> None:
        self.hub = hub
        self.conn = conn
        self.app_id = 0
        self.lock = threading.Lock()
        self.keyboards: dict[str, bool] = {}        # request id -> keyboard opened by it
        self.open: dict[str, str] = {}              # request id -> "page" | "purchase" (browser opened by it)
        self.waiters: dict[str, Future] = {}        # req -> reply to a command that asks for data
        self._reqs = 0
        self.offline_timer: threading.Timer | None = None     # the "offline" notice waits a few seconds (a game often opens offline for a moment)
        self.offline_shown = False

    def send(self, command: dict) -> None:
        data = (json.dumps(command, ensure_ascii=False) + "\n").encode("utf-8")
        with self.lock:
            try:
                self.conn.sendall(data)
            except OSError:
                _log.debug("Overlay: helper of game %s no longer listens", self.app_id)

    def run(self) -> None:
        buf = b""
        try:
            while True:
                chunk = self.conn.recv(4096)
                if not chunk:
                    break
                buf += chunk
                if len(buf) > LINE_MAX and b"\n" not in buf:
                    break
                while b"\n" in buf:
                    line, buf = buf.split(b"\n", 1)
                    self._line(line)
        except OSError:
            pass
        finally:
            self.hub.gone(self)
            try:
                self.conn.close()
            except OSError:
                pass

    def _line(self, raw: bytes) -> None:
        try:
            msg = json.loads(raw.decode("utf-8", "replace"))
        except ValueError:
            return
        if not isinstance(msg, dict):
            return
        if msg.get("type") == "hello":
            try:
                self.app_id = int(msg.get("app_id") or 0)
            except (TypeError, ValueError):
                self.app_id = 0
            return
        event = msg.get("event") if msg.get("type") == "event" else None
        if isinstance(event, dict):
            waiter = self.waiters.pop(str(event.get("req") or ""), None)
            if waiter is not None and not waiter.done():
                waiter.set_result(event)
            self.hub.handle(self, event)

    def ask(self, command: dict, timeout: float = 4.0) -> dict | None:
        """Sends a command that answers with an event (the `req` comes back) and waits for the reply."""
        self._reqs += 1
        req = "vorbis-%d" % self._reqs
        fut: Future = Future()
        self.waiters[req] = fut
        self.send({**command, "req": req})
        try:
            return fut.result(timeout=timeout)
        except Exception:                           # noqa: BLE001 (no reply in time)
            self.waiters.pop(req, None)
            return None


class _Hub:
    def __init__(self, wiring: Any) -> None:
        self.wiring = wiring
        self.app = wiring.app
        self.path = paths.aurelia_overlay_socket()
        self.server: socket.socket | None = None
        self.thread: threading.Thread | None = None
        self.links: set[_Link] = set()
        self.closed = False

    # ------------------------------------------------------------ Socket
    def start(self) -> None:
        try:
            os.makedirs(os.path.dirname(self.path), mode=0o700, exist_ok=True)
            try:
                os.unlink(self.path)
            except FileNotFoundError:
                pass
            srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            srv.bind(self.path)
            os.chmod(self.path, 0o600)
            srv.listen(8)
        except OSError:
            _log.exception("Overlay: socket %s did not open", self.path)
            return
        self.server = srv
        self.thread = threading.Thread(target=self._accept, name="couch-overlay-sock", daemon=True)
        self.thread.start()
        _log.info("Aurelia games overlay: listening on %s", self.path)

    def _accept(self) -> None:
        srv = self.server
        while srv is not None and not self.closed:
            try:
                conn, _ = srv.accept()
            except OSError:
                return
            link = _Link(self, conn)
            self.links.add(link)
            threading.Thread(target=link.run, name="couch-overlay-link", daemon=True).start()

    def close(self) -> None:
        self.closed = True
        srv, self.server = self.server, None
        if srv is not None:
            try:
                srv.close()
            except OSError:
                pass
        try:
            os.unlink(self.path)
        except OSError:
            pass
        for link in list(self.links):
            try:
                link.conn.close()
            except OSError:
                pass

    def gone(self, link: _Link) -> None:
        self.links.discard(link)
        if link.offline_timer is not None:
            link.offline_timer.cancel()
            link.offline_timer = None
        if any(kind in ("page", "purchase") for kind in link.open.values()):
            self._cancel_web()
        link.open.clear()                           # the waits for pages, purchases and invites of this game end
        if link.keyboards:                          # the game closed with the keyboard open: close it too
            self._close_keyboard()

    # ------------------------------------------------------------ Game events
    def handle(self, link: _Link, event: dict) -> None:
        kind = event.get("event")
        if kind == "overlay_request":
            event = user_dialog(event)
        if kind == "overlay_request" and event.get("kind") == "gamepad_text":
            threading.Thread(target=self._keyboard, args=(link, event), name="couch-overlay-osk", daemon=True).start()
        elif kind == "overlay_request" and event.get("kind") == "user" and str(event.get("dialog") or "").lower() in USER_ACTIONS:
            threading.Thread(target=self._user_action, args=(link, event), name="couch-overlay-user", daemon=True).start()
        elif kind == "overlay_request" and event.get("kind") in PAGE_KINDS:
            threading.Thread(target=self._page, args=(link, event), name="couch-overlay-page", daemon=True).start()
        elif kind == "overlay_request" and event.get("kind") == "invite":
            threading.Thread(target=self._invite, args=(link, event), name="couch-overlay-invite-pick", daemon=True).start()
        elif kind == "overlay_request" and event.get("kind") not in NO_SCREEN_KINDS:
            self._other(link, event)                # "other" or a text the game made up
        elif kind == "overlay_request":
            _log.info("Overlay: request %s (%s) has no screen in vorbis", event.get("id"), event.get("kind"))
        elif kind == "microtxn_request":
            threading.Thread(target=self._purchase, args=(link, event), name="couch-overlay-buy", daemon=True).start()
        elif kind == "achievement_unlocked":
            self._achievement(link, event)
        elif kind == "lobby_invite":
            threading.Thread(target=self._lobby_invite, args=(link, event), name="couch-overlay-invite", daemon=True).start()
        elif kind == "setup":
            self._setup(link, event)
        elif kind in ("game_ended", "game_exited"):       # Aurelia's exact event, or the helper's watch of the processes
            self._game_ended(link)
        elif kind == "cloud":
            self._cloud(link, event)
        elif kind == "connection":
            self._connection(link, event)
        elif kind == "overlay_closed":
            rid = str(event.get("id") or "")
            if link.open.pop(rid, None) in ("page", "purchase"):
                self._cancel_web()                  # the game withdrew the request: the small window closes
            if rid in link.keyboards and event.get("reason") not in ("answered", "cancelled"):
                link.keyboards.pop(rid, None)
                self._close_keyboard()
        else:
            _log.debug("Overlay: event %s not handled yet", kind)

    # ------------------------------------------------------------ Browser (pages and purchases)
    def _browser_running(self) -> bool:
        procs = getattr(self.app, "procs", None)
        try:
            return procs is not None and procs.by_entry("app:browser") is not None
        except Exception:                           # noqa: BLE001
            return False

    def _open_browser(self, url: str, close_after: str = "") -> bool:
        opener = getattr(self.wiring, "store_open_url", None)
        if opener is None:
            return False
        try:
            res = self.wiring.main.call(opener, url, False, close_after)
            if hasattr(res, "result"):
                res = res.result(timeout=30)
        except Exception:                           # noqa: BLE001
            _log.exception("Overlay: opening %s", url[:80])
            return False
        return not (isinstance(res, dict) and res.get("ok") is False)

    def _wait_browser(self, link: _Link, rid: str, since: float = 0.0, limit: float = PURCHASE_MAX_S) -> Any:
        """Waits for this request's browser. Returns the steam://close/… address (purchase decided), "closed" (the user closed the
        browser), "game" (the game withdrew the request) or "never" (the browser did not open)."""
        started = False
        gone_at = None
        t0 = time.monotonic()
        while time.monotonic() - t0 < limit and not self.closed:
            if rid not in link.open:
                return "game"
            if since:
                try:
                    with open(paths.steam_txn_file(), encoding="utf-8") as fh:
                        got = json.load(fh)
                    if isinstance(got, dict) and float(got.get("at") or 0) >= since and str(got.get("url") or "").startswith("steam://close/"):
                        return str(got["url"])
                except (OSError, ValueError):
                    pass
            if self._browser_running():
                started, gone_at = True, None
            elif started:
                gone_at = gone_at or time.monotonic()
                if time.monotonic() - gone_at > 1.5:
                    return "closed"
            elif time.monotonic() - t0 > BROWSER_START_S:
                return "never"
            time.sleep(0.3)
        return "never"

    def _web(self, url: str) -> dict | None:
        """Small web window over the game (Shell.web_open). Waits until it closes: {"ok", "url"}; None if there is no small window."""
        shell = getattr(self.app, "shell", None)
        if shell is None or not hasattr(shell, "web_open"):
            return None
        try:
            fut = self.wiring.main.call(shell.web_open, url)
            result = fut.result(timeout=6 * 3600) if hasattr(fut, "result") else fut
        except Exception:                           # noqa: BLE001
            _log.exception("Overlay: the small web window")
            return None
        return result if isinstance(result, dict) else None

    def _cancel_web(self) -> None:
        shell = getattr(self.app, "shell", None)
        if shell is not None and hasattr(shell, "web_cancel") and not self.closed:
            try:
                self.wiring.main.post(shell.web_cancel)
            except Exception:                       # noqa: BLE001
                _log.exception("Overlay: closing the small web window")

    def _page(self, link: _Link, event: dict) -> None:
        rid = str(event.get("id") or "")
        url = page_url(event)
        if rid and not url and event.get("kind") == "web_page":
            self._notice("Steam overlay", "This page can't be opened here.")      # e.g. a steam:// address with no page
        if not rid or not url:
            return
        link.open[rid] = "page"
        link.send({"cmd": "shown", "id": rid})
        res = self._web(url)
        if res is None or res.get("ok") is False:   # without the small window: the Vorbis browser
            if not self._open_browser(url):
                link.open.pop(rid, None)
                link.send({"cmd": "hidden", "id": rid})
                return
            self._wait_browser(link, rid, limit=6 * 3600)
        if link.open.pop(rid, None) is not None:
            link.send({"cmd": "hidden", "id": rid})

    def _purchase(self, link: _Link, event: dict) -> None:
        """Purchase with the Steam wallet (microtxn_request): the approval page opens in the browser; the user's decision becomes
        steam_url. Without a decision (browser closed) the purchase is denied."""
        rid = str(event.get("id") or "")
        url = str(event.get("url") or "")
        if not rid:
            return
        if not _steam_host(url):
            _log.warning("Overlay: purchase %s with an address outside Steam; denied", rid)
            link.send({"cmd": "respond", "id": rid, "approve": False})
            return
        since = time.time()
        link.open[rid] = "purchase"
        link.send({"cmd": "shown", "id": rid})
        res = self._web(url)
        if res is not None and res.get("ok") is not False:
            outcome: Any = str(res.get("url") or "") or "closed"
        else:                                       # without the small window: the Vorbis browser (result in steam-txn.json)
            if not self._open_browser(url, "steam-txn"):
                link.open.pop(rid, None)
                link.send({"cmd": "hidden", "id": rid})
                link.send({"cmd": "respond", "id": rid, "approve": False})
                return
            outcome = self._wait_browser(link, rid, since=since)
        if outcome == "game" or rid not in link.open:
            return                                  # the game closed or withdrew the request: Aurelia already denied it
        link.open.pop(rid, None)
        if isinstance(outcome, str) and outcome.startswith("steam://close/"):
            link.send({"cmd": "steam_url", "id": rid, "url": outcome})
        else:
            link.send({"cmd": "steam_url", "id": rid, "url": "steam://close/cancel"})
        link.send({"cmd": "hidden", "id": rid})
        try:
            os.unlink(paths.steam_txn_file())
        except OSError:
            pass

    # ------------------------------------------------------------ Notices
    def _connection(self, link: _Link, event: dict) -> None:
        """The game's link to Steam went offline or came back (event `connection` {online, queued}). Offline is told only if it lasts
        OFFLINE_GRACE_S (a game opens offline for a second while Steam answers); back online is told only after an offline notice, with
        the number of items that were waiting to be sent (stats, cloud saves)."""
        online = bool(event.get("online"))
        try:
            queued = max(0, int(event.get("queued") or 0))
        except (TypeError, ValueError):
            queued = 0
        link.queued = queued
        timer = link.offline_timer
        if online:
            if timer is not None:
                timer.cancel()
                link.offline_timer = None
            if link.offline_shown:
                link.offline_shown = False
                game = self._title_of(link.app_id)
                body = ("“%s” is connected to Steam again." % game) if game else "The game is connected to Steam again."
                if queued:
                    body += (" 1 item that was waiting is being sent." if queued == 1
                             else " %d items that were waiting are being sent." % queued)
                self._notice("Back online", body)
        elif not link.offline_shown and timer is None:
            link.offline_timer = threading.Timer(OFFLINE_GRACE_S, self._offline_notice, args=(link,))
            link.offline_timer.daemon = True
            link.offline_timer.start()

    def _offline_notice(self, link: _Link) -> None:
        link.offline_timer = None
        if self.closed or link not in self.links:
            return
        link.offline_shown = True
        game = self._title_of(link.app_id)
        body = ("“%s” can't reach Steam. Achievements and saves are kept and sent when the connection is back." % game) if game \
            else "The game can't reach Steam. Achievements and saves are kept and sent when the connection is back."
        queued = int(getattr(link, "queued", 0) or 0)
        if queued:
            body += " 1 item is waiting." if queued == 1 else " %d items are waiting." % queued
        self._notice("Offline", body)

    def _game_ended(self, link: _Link) -> None:
        """The game itself is gone (its helper saw its last process end) while Aurelia is still syncing: it counts as closing, the
        console goes to the Home at once."""
        entry_id = "steam:%d" % link.app_id if link.app_id else ""
        shell = getattr(self.app, "shell", None)
        if shell is not None and entry_id:
            self.wiring.main.post(lambda: shell.game_ended(entry_id))

    def _cloud(self, link: _Link, event: dict) -> None:
        """Aurelia's cloud upload after the game's end (event cloud {state: uploading|done|conflict|failed}): the page says "Syncing
        saves" while it runs; a conflict or a failure is told as a notice (the saves are left as they were)."""
        state = str(event.get("state") or "")
        entry_id = "steam:%d" % link.app_id if link.app_id else ""
        shell = getattr(self.app, "shell", None)
        if shell is None or not entry_id or state not in ("uploading", "done", "conflict", "failed"):
            return
        self.wiring.main.post(lambda: shell.cloud_state(entry_id, state == "uploading"))
        game = self._title_of(link.app_id) or "The game"
        if state == "conflict":
            self._notice("Cloud saves", "The saves of “%s” on this console and in the cloud differ; they were left as they were." % game)
        elif state == "failed":
            self._notice("Cloud saves", "The saves of “%s” could not be uploaded; they stay on this console." % game)

    def _setup(self, link: _Link, event: dict) -> None:
        """What Aurelia does before the game starts ("Aurelia is installing ..."): shown on the starting screen of that game, only while it
        is still starting."""
        text = str(event.get("text") or "").strip()[:200]
        entry_id = "steam:%d" % link.app_id if link.app_id else ""
        if not text or not entry_id:
            return

        def show() -> None:
            shell = getattr(self.app, "shell", None)
            starting = getattr(shell, "_launching", {}) or {}
            if shell is not None and any(getattr(launch, "entry_id", "") == entry_id for launch in starting.values()):
                shell._emit_launching(entry_id, "starting", text)
        self.wiring.main.post(show)

    def _title_of(self, app_id: int) -> str:
        entry = None
        try:
            entry = self.app.library.get("steam:%d" % app_id) if app_id else None
        except Exception:                           # noqa: BLE001
            entry = None
        return getattr(entry, "title", "") or ""

    def _achievement(self, link: _Link, event: dict) -> None:
        name = str(event.get("name") or event.get("api_name") or "").strip()
        if not name:
            return
        desc = str(event.get("description") or "").strip()
        notify = getattr(self.app, "notify", None)
        if notify is None:
            return
        body = "%s: %s" % (name, desc) if desc else name
        try:
            notify.push("Achievement unlocked", body[:300], icon="trophy", important=True)
        except Exception:                           # noqa: BLE001
            _log.exception("Overlay: achievement notice")
        part = getattr(self.wiring, "trophies", None)       # the Achievements page and the Home widgets show it too, at once
        if part is not None and link.app_id:
            try:
                part.unlocked_now(int(link.app_id))
            except Exception:                       # noqa: BLE001
                _log.exception("Overlay: achievements refresh")

    def _user_action(self, link: _Link, event: dict) -> None:
        """ActivateGameOverlayToUser("chat" | "friendadd" | "friendrequestaccept" | "friendremove" | "friendrequestignore", steam_id)."""
        rid = str(event.get("id") or "")
        sid = str(event.get("steam_id") or "")
        dialog = str(event.get("dialog") or "").lower()
        shell = getattr(self.app, "shell", None)
        part = getattr(self.wiring, "friends_part", None)
        if not rid or not sid.isdigit() or shell is None:
            return
        link.open[rid] = "user-action"
        link.send({"cmd": "shown", "id": rid})
        friend = (getattr(part, "friends", None) or {}).get(sid) or {}
        name = str(friend.get("name") or "") or "this person"
        try:
            if dialog == "chat":
                self.wiring.main.post(shell.open_control_center, "", False, {"id": sid, "name": name})
            elif dialog in ("friendadd", "friendrequestaccept"):
                if part is None:
                    self._notice("Friends", "The friends list isn't available right now.")
                else:
                    res = part.simple("friend_add", sid, "Friend request sent to %s." % name if dialog == "friendadd" else "You are now friends with %s." % name)
                    self._notice("Friends", str(res.get("message") or "That didn't work."))
            else:                                   # friendremove | friendrequestignore: asks first, like Steam
                ignore = dialog == "friendrequestignore"
                fut = self.wiring.main.call(
                    shell.confirm, "Ignore request?" if ignore else "Remove friend?",
                    ("Ignore the friend request from %s?" if ignore else "Remove %s from your friends?") % name,
                    [{"value": "yes", "label": "Ignore" if ignore else "Remove"}, {"value": "no", "label": "Cancel"}], "no", INVITE_PICK_S)
                choice = fut.result(timeout=INVITE_PICK_S + 5) if hasattr(fut, "result") else "no"
                if choice == "yes" and part is not None:
                    res = part.simple("friend_remove", sid, "The request was ignored." if ignore else "%s was removed from your friends." % name)
                    self._notice("Friends", str(res.get("message") or "That didn't work."))
        except Exception:                           # noqa: BLE001
            _log.exception("Overlay: user dialog %s", dialog)
        if link.open.pop(rid, None) is not None:
            link.send({"cmd": "hidden", "id": rid})

    def _friends_now(self, link: _Link) -> list:
        """The friends [{steam_id, persona, state, game_appid}] without waiting: the list the Friends panel already keeps (updated by its own
        watch), and only while that is not ready yet, the one the game's bridge has (a round trip of up to a few seconds)."""
        part = getattr(self.wiring, "friends_part", None)
        if part is not None and getattr(part, "ready", False):
            with part.lock:
                return [{"steam_id": f["id"], "persona": f["name"], "state": f["state"], "game_appid": f["gameId"]}
                        for f in part.friends.values()]
        return [f for f in ((link.ask({"cmd": "friends"}) or {}).get("friends") or []) if isinstance(f, dict)]

    def _invite(self, link: _Link, event: dict) -> None:
        """The game opened its "invite a friend" window: a list of friends who are online (those in a game first) over the game; the one
        chosen gets the invitation (command invite, with the connect line of the game or its lobby)."""
        rid = str(event.get("id") or "")
        shell = getattr(self.app, "shell", None)
        if not rid or shell is None:
            return
        link.open[rid] = "invite-pick"
        link.send({"cmd": "shown", "id": rid})
        choice, name = "cancel", ""
        try:
            friends = [f for f in self._friends_now(link) if int(f.get("state") or 0) != 0 and f.get("steam_id")]
            friends.sort(key=lambda f: (not f.get("game_appid"), str(f.get("persona") or "").casefold()))
            friends = friends[:INVITE_MAX_FRIENDS]
            if not friends:
                self._notice("Invite a friend", "None of your friends is online right now.")
            else:
                buttons = [{"value": str(f["steam_id"]),
                            "label": str(f.get("persona") or "Friend") + (" · in a game" if f.get("game_appid") else "")}
                           for f in friends] + [{"value": "cancel", "label": "Cancel"}]
                fut = self.wiring.main.call(shell.confirm, "Invite a friend", "Who do you want to invite?", buttons, "cancel", INVITE_PICK_S)
                choice = str(fut.result(timeout=INVITE_PICK_S + 5) if hasattr(fut, "result") else "cancel")
                name = next((str(f.get("persona") or "") for f in friends if str(f["steam_id"]) == choice), "")
        except Exception:                           # noqa: BLE001
            _log.exception("Overlay: invite %s", rid)
            choice = "cancel"
        if link.open.pop(rid, None) is None:
            return                                  # the game closed or withdrew the request meanwhile
        if choice != "cancel":
            lobby = str(event.get("lobby") or "")
            connect = str(event.get("connect") or "") or (("+connect_lobby " + lobby) if lobby else "")
            command: dict = {"cmd": "invite", "steam_id": choice}
            if connect:
                command["connect"] = connect
            answer = link.ask(command, timeout=10.0)
            ok = bool(answer and answer.get("ok") is not False and not answer.get("error"))
            self._notice("Invitation sent" if ok else "Invitation not sent",
                         ("%s was invited." % (name or "Your friend")) if ok else "The invitation couldn't be sent. Try again in a moment.")
        link.send({"cmd": "hidden", "id": rid})

    def _other(self, link: _Link, event: dict) -> None:
        """A screen the game asked for that Vorbis has no equivalent of: the request is closed at once (shown, then hidden) so the game does not
        wait for it, and the player is told."""
        rid = str(event.get("id") or "")
        if not rid:
            return
        link.send({"cmd": "shown", "id": rid})
        link.send({"cmd": "hidden", "id": rid})
        self._notice("Steam overlay", "The game asked for a Steam screen that isn't available here.")

    def _notice(self, title: str, body: str) -> None:
        notify = getattr(self.app, "notify", None)
        if notify is None:
            return
        try:
            notify.push(title, body[:300], icon="info")
        except Exception:                           # noqa: BLE001
            _log.exception("Overlay: notice")

    def _lobby_invite(self, link: _Link, event: dict) -> None:
        rid = str(event.get("id") or "")
        shell = getattr(self.app, "shell", None)
        if not rid or shell is None:
            return
        inviter = str(event.get("inviter") or "")
        who = ""
        answer = link.ask({"cmd": "friends"})
        for friend in (answer or {}).get("friends", []) or []:
            if isinstance(friend, dict) and str(friend.get("steam_id")) == inviter:
                who = str(friend.get("persona") or "")
        game = self._title_of(link.app_id)
        text = ("%s invites you to “%s”." % (who, game)) if who and game else ("%s invites you." % (who or "A friend"))
        link.open[rid] = "invite"
        try:
            fut = self.wiring.main.call(shell.confirm, "Invitation", text,
                                        [{"value": "accept", "label": "Accept"}, {"value": "decline", "label": "Decline"}],
                                        "decline", INVITE_ASK_S)
            choice = fut.result(timeout=INVITE_ASK_S + 5) if hasattr(fut, "result") else "decline"
        except Exception:                           # noqa: BLE001
            _log.exception("Overlay: invite question %s", rid)
            choice = "decline"
        if link.open.pop(rid, None) is None:
            return                                  # the game closed before the reply
        link.send({"cmd": "accept_invite" if choice == "accept" else "decline_invite", "id": rid})

    def _close_keyboard(self) -> None:
        shell = getattr(self.app, "shell", None)
        if shell is not None and not self.closed:
            try:
                self.wiring.main.post(shell.osk_done, None)
            except Exception:       # noqa: BLE001 (the Home is already ending)
                _log.exception("Overlay: closing the keyboard")

    # ------------------------------------------------------------ Keyboard
    def _keyboard(self, link: _Link, event: dict) -> None:
        """Own thread: waits for the user to finish typing without blocking anything."""
        rid = str(event.get("id") or "")
        shell = getattr(self.app, "shell", None)
        if not rid or shell is None:
            return
        floating = bool(event.get("floating"))
        title = str(event.get("description") or "")[:200]
        existing = str(event.get("existing") or "")[:2048]
        secret = int(event.get("mode") or 0) == 1
        try:
            max_chars = int(event.get("max_chars") or 0)
        except (TypeError, ValueError):
            max_chars = 0
        link.keyboards[rid] = True
        try:
            if floating:
                def closed() -> None:
                    # The player closed the floating keyboard: tell the game the request is over (dismissed), so it asks
                    # again the next time the text field is activated (otherwise only after leaving the field)
                    if link.keyboards.pop(rid, None):
                        link.send({"cmd": "text_input", "id": rid, "cancel": True})
                        link.send({"cmd": "hidden", "id": rid})
                self.wiring.main.call(shell.osk_open, "app", "", "", False, True, closed)
                link.send({"cmd": "shown", "id": rid})
                return                              # types into the front app until the keyboard is closed
            link.send({"cmd": "shown", "id": rid})
            fut = self.wiring.main.call(shell.osk_open, "field", existing, title, secret)
            result = fut.result() if hasattr(fut, "result") else {"cancelled": True}
        except Exception:                           # noqa: BLE001
            _log.exception("Overlay: the keyboard of request %s", rid)
            result = {"cancelled": True}
        if rid not in link.keyboards:               # the request was already withdrawn (the game closed)
            return
        link.keyboards.pop(rid, None)
        if result.get("cancelled"):
            link.send({"cmd": "text_input", "id": rid, "cancel": True})
        else:
            text = str(result.get("text") or "")
            if max_chars > 0:
                text = text[:max_chars]
            link.send({"cmd": "text_input", "id": rid, "text": text})
        link.send({"cmd": "hidden", "id": rid})


def _bind_env(app: Any) -> None:
    """The `aurelia` processes of the core start using the games' environment (launch.aurelia_env)."""
    from .launch import bind_aurelia_env
    bind_aurelia_env(app)


def extend(wiring: Any) -> None:
    if paths.test_mode() and not os.environ.get("COUCH_OVERLAY_TEST"):
        return                                      # test mode: no real socket
    _bind_env(wiring.app)                           # already at assembly: the first library read runs `aurelia` early
    hub = _Hub(wiring)
    wiring.aurelia_overlay = hub
    wiring.after_ready.insert(0, lambda: _bind_env(wiring.app))      # before any `aurelia` of the core (the resumed install queue)
    wiring.after_ready.append(hub.start)
    from . import steamweb
    wiring.after_ready.append(steamweb.warm)          # the account cookies already cached: the first page opens logged in
    wiring.shutdown_hooks.append(hub.close)
