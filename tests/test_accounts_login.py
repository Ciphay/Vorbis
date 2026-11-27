"""Targeted checks for couch.accounts.steam_login (a fake `aurelia` child prints the driver-mode JSON lines)."""
import json
import os
import queue
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "app"))

from couch.accounts.steam_login import SteamLogin  # noqa: E402

FAKE = r'''
import json, os, sys
sc = os.environ["FAKE_SCENARIO"]
out = os.environ.get("FAKE_OUT")
def err(o): sys.stderr.write(json.dumps(o) + "\n"); sys.stderr.flush()
def res(o): sys.stdout.write(json.dumps(dict(event="result", **o)) + "\n"); sys.stdout.flush()
if sc == "qr_rotate":
    err({"event": "qr_challenge", "url": "https://s.team/q/1"}); err({"event": "qr_challenge", "url": "https://s.team/q/2"})
    err({"event": "qr_scanned"}); res({"ok": True})
elif sc == "guard_confirm":
    err({"event": "guard_required", "type": "device_confirmation"}); res({"ok": True})
elif sc == "guard_code":
    err({"event": "guard_required", "type": "email"})
    line = sys.stdin.readline().strip()
    open(out, "w").write(line); res({"ok": True})
elif sc == "wait":
    err({"event": "qr_challenge", "url": "https://s.team/q/9"})
    line = sys.stdin.readline().strip()
    if line == "cancel": res({"ok": False, "type": "cancelled"})
elif sc == "ignore":
    import signal, time
    signal.signal(signal.SIGTERM, signal.SIG_IGN)
    err({"event": "qr_challenge", "url": "https://s.team/q/5"})
    time.sleep(30)
elif sc == "slowexit":
    err({"event": "qr_challenge", "url": "https://s.team/q/7"})
    line = sys.stdin.readline().strip()
    if line == "cancel":
        res({"ok": False, "type": "cancelled"})
        import time; time.sleep(1.0)
elif sc == "pretty_ok":
    sys.stdout.write(json.dumps({"logged_in": True, "account": "rafa", "steam_id": 1}, indent=2) + "\n"); sys.stdout.flush()
elif sc == "plain_bad_password":
    err({"event": "awaiting_confirmation"})
    sys.stdout.write(json.dumps({"error": "login failed: steam-vent login flow failed: Network error: Remote returned an error code: InvalidPassword", "type": "unknown"}) + "\n"); sys.stdout.flush()
    sys.exit(1)
elif sc == "plain_approve":
    err({"event": "guard_required", "type": "device_confirmation"})
    sys.stdout.write(json.dumps({"error": "approve this login in the Steam Mobile app, then run login again", "type": "unknown"}) + "\n"); sys.exit(1)
elif sc == "plain_bad_code":
    sys.stdout.write(json.dumps({"error": "login failed after providing Steam Guard code: TwoFactorCodeMismatch", "type": "unknown"}) + "\n"); sys.exit(1)
elif sc == "fail":
    res({"ok": False, "type": "invalid_credentials", "error": "bad password"})
elif sc == "crash":
    sys.exit(3)
elif sc == "echo":
    open(out, "w").write(json.dumps({"argv": sys.argv, "pw": os.environ.get("AURELIA_PASSWORD"), "nd": os.environ.get("AURELIA_NO_DAEMON")})); res({"ok": True})
'''


class Harness:
    def __init__(self, scenario, out=None):
        self.dir = tempfile.mkdtemp()
        self.script = os.path.join(self.dir, "fake.py")
        open(self.script, "w").write(FAKE)
        self.out = out or os.path.join(self.dir, "out")
        env = dict(os.environ, FAKE_SCENARIO=scenario, FAKE_OUT=self.out)
        self.events = queue.Queue()
        self.login = SteamLogin([sys.executable, self.script], env, self.events.put)

    def next(self, timeout=5):
        return self.events.get(timeout=timeout)

    def until(self, step, timeout=5):
        while True:
            ev = self.next(timeout)
            if ev["step"] == step:
                return ev


class LoginTests(unittest.TestCase):
    def test_qr_challenge_becomes_qr_step(self):
        h = Harness("qr_rotate")
        self.assertTrue(h.login.start("qr"))
        ev = h.next()
        self.assertEqual(ev, {"step": "qr", "qr": "https://s.team/q/1"})

    def test_qr_rotation_emits_each_url(self):
        h = Harness("qr_rotate")
        h.login.start("qr")
        urls = [h.until("qr")["qr"], h.until("qr")["qr"]]
        self.assertEqual(urls, ["https://s.team/q/1", "https://s.team/q/2"])
        self.assertEqual(h.until("scanned")["step"], "scanned")

    def test_guard_required_device_confirmation_maps_guardType(self):
        h = Harness("guard_confirm")
        h.login.start("qr")
        ev = h.until("guard")
        self.assertEqual(ev["guardType"], "device_confirmation")

    def test_send_writes_line_to_stdin(self):
        h = Harness("guard_code")
        h.login.start("password", "rafa", "pw")
        self.assertEqual(h.until("guard")["guardType"], "email")
        h.login.send("ABC12")
        self.assertEqual(h.until("done")["step"], "done")
        self.assertEqual(open(h.out).read(), "ABC12")

    def test_cancel_writes_cancel_and_ends(self):
        h = Harness("wait")
        h.login.start("qr")
        h.until("qr")
        h.login.cancel()
        ev = h.until("failed")
        self.assertEqual(ev["error"], "cancelled")
        self.assertFalse(h.login.running)

    def test_result_ok_emits_done(self):
        h = Harness("qr_rotate")
        h.login.start("qr")
        self.assertEqual(h.until("done")["step"], "done")

    def test_result_error_emits_failed_with_type(self):
        h = Harness("fail")
        h.login.start("password", "rafa", "bad")
        ev = h.until("failed")
        self.assertEqual(ev["error"], "invalid_credentials")

    def test_old_child_exit_does_not_end_the_next_login(self):
        import time
        h = Harness("slowexit")
        h.login.start("qr")
        h.until("qr")
        h.login.cancel()
        self.assertEqual(h.until("failed")["error"], "cancelled")
        self.assertTrue(h.login.start("qr"))            # a new login while the old child is still exiting
        h.until("qr")
        time.sleep(1.5)                                  # the old child has exited by now
        stray = []
        while not h.events.empty():
            stray.append(h.events.get_nowait())
        self.assertEqual([e for e in stray if e["step"] == "failed"], [])
        self.assertTrue(h.login.running)
        h.login.cancel()

    def test_cancel_when_idle_makes_no_timer(self):
        from couch.accounts import steam_login as sl
        made = []
        real = sl.threading.Timer
        sl.threading.Timer = lambda *a, **k: made.append(a) or real(*a, **k)
        try:
            Harness("wait").login.cancel()
        finally:
            sl.threading.Timer = real
        self.assertEqual(made, [])

    def test_cancel_timer_does_not_hold_up_exit(self):
        from couch.accounts import steam_login as sl
        made = []
        real = sl.threading.Timer

        def fake(*a, **k):
            t = real(*a, **k)
            made.append(t)
            return t
        sl.threading.Timer = fake
        try:
            h = Harness("wait")
            h.login.start("qr")
            h.until("qr")
            h.login.cancel()
            h.until("failed")
        finally:
            sl.threading.Timer = real
        self.assertTrue(made and all(t.daemon for t in made))

    def test_child_ignoring_cancel_is_killed_and_next_start_works(self):
        from couch.accounts import steam_login as sl
        old = sl.CANCEL_GRACE_S
        sl.CANCEL_GRACE_S = 0.3
        try:
            h = Harness("ignore")
            h.login.start("qr")
            h.until("qr")
            h.login.cancel()
            self.assertEqual(h.until("failed", timeout=5)["error"], "cancelled")
            self.assertFalse(h.login.running)
            self.assertTrue(h.login.start("qr"))
            h.until("qr")
            h.login.cancel()
            h.until("failed", timeout=5)
        finally:
            sl.CANCEL_GRACE_S = old

    def test_start_with_replace_takes_over_a_running_login(self):
        import time
        h = Harness("wait")
        h.login.start("qr")
        h.until("qr")
        old = h.login._proc
        self.assertTrue(h.login.start("password", "rafa", "pw", replace=True))
        h.until("qr")                                    # the new child's own first event
        time.sleep(0.5)
        self.assertIsNotNone(old.poll())                 # the old child is gone
        stray = []
        while not h.events.empty():
            stray.append(h.events.get_nowait())
        self.assertEqual([e for e in stray if e["step"] == "failed"], [])
        self.assertTrue(h.login.running)
        h.login.cancel()
        h.until("failed")

    def test_second_start_refused(self):
        h = Harness("wait")
        self.assertTrue(h.login.start("qr"))
        self.assertFalse(h.login.start("qr"))
        h.login.cancel()
        h.until("failed")

    def test_password_only_in_env_not_argv(self):
        h = Harness("echo")
        h.login.start("password", "rafa", "s3cret-pw")
        h.until("done")
        got = json.load(open(h.out))
        self.assertEqual(got["pw"], "s3cret-pw")
        self.assertNotIn("s3cret-pw", " ".join(got["argv"]))
        self.assertIn("rafa", got["argv"])

    def test_password_login_pretty_success_is_done(self):
        h = Harness("pretty_ok")
        h.login.start("password", "rafa", "pw")
        self.assertEqual(h.until("done")["step"], "done")

    def test_plain_error_line_maps_invalid_password(self):
        h = Harness("plain_bad_password")
        h.login.start("password", "rafa", "bad")
        self.assertEqual(h.until("failed")["error"], "invalid_credentials")

    def test_plain_error_line_maps_wrong_guard_code(self):
        h = Harness("plain_bad_code")
        h.login.start("password", "rafa", "pw")
        self.assertEqual(h.until("failed")["error"], "invalid_guard")

    def test_mobile_approval_error_is_its_own_kind(self):
        h = Harness("plain_approve")
        h.login.start("password", "rafa", "pw")
        self.assertEqual(h.until("guard")["guardType"], "device_confirmation")
        self.assertEqual(h.until("failed")["error"], "approval")

    def test_login_runs_without_the_daemon(self):
        h = Harness("echo")
        h.login.start("password", "rafa", "pw")
        h.until("done")
        self.assertEqual(json.load(open(h.out))["nd"], "1")

    def test_child_exit_without_result_emits_failed(self):
        h = Harness("crash")
        h.login.start("qr")
        ev = h.until("failed")
        self.assertEqual(ev["error"], "no-result")
        self.assertFalse(h.login.running)


if __name__ == "__main__":
    unittest.main()


class FakeRpc:
    def __init__(self):
        self.events = []

    def emit(self, name, payload=None):
        self.events.append((name, payload))

    def register(self, name, fn):
        pass


class FakeLogin:
    def __init__(self, command, env, on_event):
        self.on_event = on_event
        self.started = []
        self.running = False

    def start(self, mode, username="", password="", replace=False):
        if self.running and not replace:
            return False
        self.running = True
        self.started.append((mode, username))
        return True

    def send(self, text):
        self.sent = text

    def cancel(self):
        self.cancelled = True


class WiringTests(unittest.TestCase):
    def make(self, game_running=False, schema=2):
        from types import SimpleNamespace
        from couch import wiring_accounts as wa
        calls = []
        refreshed = []

        def run(args, **kw):
            calls.append(args)
            out = json.dumps({"schema": schema}) if "capabilities" in args else "{}"
            return SimpleNamespace(returncode=0, stdout=out, stderr="")
        app = SimpleNamespace(rpc=FakeRpc())
        wiring = SimpleNamespace(app=app, friends_part=SimpleNamespace(restart=lambda: refreshed.append("friends")),
                                 busy_checks=[], after_ready=[], shutdown_hooks=[])
        part = wa.AccountsPart(wiring, run=run, login_factory=FakeLogin, exe="/bin/aurelia",
                               game_running=lambda: game_running,
                               refresh_library=lambda: refreshed.append("library"))
        return part, calls, refreshed, app.rpc

    def test_login_done_triggers_reconnect_and_refresh(self):
        part, calls, refreshed, rpc = self.make()
        part.on_login_event({"step": "done"})
        self.assertIn(["/bin/aurelia", "--json", "login", "--reconnect"], calls)
        self.assertEqual(sorted(refreshed), ["friends", "library"])
        self.assertIn("accounts.steam.profile.changed", [n for n, _ in rpc.events])
        self.assertEqual(rpc.events[0][0], "accounts.steam.login")

    def test_failed_login_changes_nothing(self):
        part, calls, refreshed, rpc = self.make()
        part.on_login_event({"step": "failed", "error": "invalid_credentials"})
        self.assertEqual((calls, refreshed), ([], []))
        self.assertEqual(rpc.events[0], ("accounts.steam.login", {"step": "failed", "error": "invalid_credentials",
                                                                  "message": "The username or password is wrong."}))

    def test_cannot_switch_while_game_runs(self):
        part, *_ = self.make(game_running=True)
        r = part.can_switch()
        self.assertFalse(r["ok"])
        self.assertTrue(r["message"])

    def test_cannot_switch_with_old_aurelia(self):
        part, *_ = self.make(schema=1)
        r = part.can_switch()
        self.assertFalse(r["ok"])
        self.assertIn("Update Aurelia", r["message"])

    def test_can_switch_ok(self):
        part, *_ = self.make()
        self.assertEqual(part.can_switch(), {"ok": True})

    def test_logout_runs_command_then_refreshes(self):
        part, calls, refreshed, rpc = self.make()
        r = part.logout()
        self.assertTrue(r["ok"])
        self.assertIn(["/bin/aurelia", "--json", "logout"], calls)
        self.assertEqual(sorted(refreshed), ["friends", "library"])

    def test_start_login_refused_while_game_runs(self):
        part, *_ = self.make(game_running=True)
        self.assertFalse(part.login_start({"mode": "qr"})["ok"])


class SettingsEntryTests(unittest.TestCase):
    def area(self, account):
        from types import SimpleNamespace
        from couch.settings import accounts
        return accounts.make_area(SimpleNamespace(extra={"steam_account": lambda: account}))

    def test_steam_row_action_opens_profile_screen(self):
        self.assertEqual(self.area({"name": "Rafaelo"}).action("accounts.steam"),
                         {"ui": "steam-profile"})

    def test_steam_row_is_an_action_with_the_account_name(self):
        row = self.area({"name": "Rafaelo", "logged_in": True}).page("accounts").rows[0]
        self.assertEqual((row.type, row.id, row.note), ("action", "accounts.steam", "Rafaelo"))

    def test_steam_row_when_signed_out(self):
        row = self.area({}).page("accounts").rows[0]
        self.assertEqual(row.note, "Not signed in")


class QrTests(unittest.TestCase):
    def part(self, run):
        from types import SimpleNamespace
        from couch import wiring_accounts as wa
        wiring = SimpleNamespace(app=SimpleNamespace(rpc=FakeRpc()), busy_checks=[], after_ready=[], shutdown_hooks=[])
        return wa.AccountsPart(wiring, run=run, login_factory=FakeLogin, exe="/bin/aurelia")

    def test_qr_svg_for_url_uses_qrencode(self):
        import shutil
        if not shutil.which("qrencode"):
            self.skipTest("qrencode not installed")
        out = self.part(__import__("subprocess").run).qr({"url": "https://s.team/q/1"})
        self.assertTrue(out["ok"])
        self.assertIn("<svg", out["svg"])

    def test_qr_missing_binary_gives_message(self):
        def run(*a, **k):
            raise FileNotFoundError("qrencode")
        out = self.part(run).qr({"url": "https://s.team/q/1"})
        self.assertFalse(out["ok"])
        self.assertIn("username and password", out["message"])

    def test_qr_rejects_non_http_url(self):
        out = self.part(__import__("subprocess").run).qr({"url": "file:///etc/passwd"})
        self.assertFalse(out["ok"])


class AvatarTests(unittest.TestCase):
    def part(self, fetch, folder):
        from types import SimpleNamespace
        from couch import wiring_accounts as wa
        wiring = SimpleNamespace(app=SimpleNamespace(rpc=FakeRpc()), busy_checks=[], after_ready=[], shutdown_hooks=[])
        return wa.AccountsPart(wiring, run=None, login_factory=FakeLogin, exe="/bin/aurelia", avatar_dir=folder,
                               fetch_bytes=fetch)

    def test_avatar_is_cached_and_served_as_art_url(self):
        calls = []
        folder = tempfile.mkdtemp()
        p = self.part(lambda url: calls.append(url) or b"jpgdata", folder)
        a = p.avatar("https://avatars.x/abc_full.jpg")
        b = p.avatar("https://avatars.x/abc_full.jpg")
        self.assertTrue(a.startswith("couch://art/"))
        self.assertEqual(a, b)
        self.assertEqual(len(calls), 1)
        self.assertEqual(len(os.listdir(folder)), 1)

    def test_avatar_download_failure_gives_empty(self):
        def boom(url):
            raise OSError("offline")
        self.assertEqual(self.part(boom, tempfile.mkdtemp()).avatar("https://avatars.x/abc_full.jpg"), "")

    def test_avatar_rejects_non_https(self):
        self.assertEqual(self.part(lambda u: b"x", tempfile.mkdtemp()).avatar("file:///etc/passwd"), "")


class HardeningTests(unittest.TestCase):
    def test_concurrent_starts_create_one_login(self):
        import threading
        from types import SimpleNamespace
        from couch import wiring_accounts as wa
        made = []

        class Counting(FakeLogin):
            def __init__(self, *a):
                made.append(1)
                super().__init__(*a)

        def run(args, **kw):
            out = json.dumps({"schema": 2}) if "capabilities" in args else "{}"
            return SimpleNamespace(returncode=0, stdout=out, stderr="")
        wiring = SimpleNamespace(app=SimpleNamespace(rpc=FakeRpc()), busy_checks=[], after_ready=[], shutdown_hooks=[])
        part = wa.AccountsPart(wiring, run=run, login_factory=Counting, exe="/bin/aurelia", game_running=lambda: False)
        ts = [threading.Thread(target=part.login_start, args=({"mode": "qr"},)) for _ in range(8)]
        [t.start() for t in ts]
        [t.join() for t in ts]
        self.assertEqual(len(made), 1)

    def test_avatar_later_returns_empty_then_emits_event(self):
        from types import SimpleNamespace
        from couch import wiring_accounts as wa
        rpc = FakeRpc()
        wiring = SimpleNamespace(app=SimpleNamespace(rpc=rpc), busy_checks=[], after_ready=[], shutdown_hooks=[],
                                 _bg=lambda fn, *a: fn(*a))
        part = wa.AccountsPart(wiring, run=None, login_factory=FakeLogin, exe="/bin/aurelia", avatar_dir=tempfile.mkdtemp(),
                               fetch_bytes=lambda url: b"jpg")
        self.assertEqual(part.avatar_later("https://a/x.jpg", 7), "")
        name, payload = rpc.events[-1]
        self.assertEqual(name, "accounts.steam.profile.avatar")
        self.assertTrue(payload["avatar"].startswith("couch://art/") and payload["steamId"] == 7)
        self.assertTrue(part.avatar_later("https://a/x.jpg", 7).startswith("couch://art/"))     # cached now

    def test_history_has_installed_events_week_hours_and_art(self):
        from types import SimpleNamespace
        from couch import wiring_accounts as wa
        e1 = SimpleNamespace(id="steam:1", title="A", source="steam", last_played=500.0, added=400.0, playtime=7200,
                             art={"tile": "couch://art/a"}, kind="game", hidden=False)
        e2 = SimpleNamespace(id="steam:2", title="B", source="steam", last_played=None, added=450.0, playtime=0,
                             art={}, kind="game", hidden=False)
        lib = SimpleNamespace(entries=lambda: [e1, e2], stats=lambda r: {"top": [{"id": "steam:1", "seconds": 5400}]} if r == "week" else {"added": [{"id": "steam:2", "title": "B", "added": 450.0}, {"id": "steam:1", "title": "A", "added": 400.0}]})
        wiring = SimpleNamespace(app=SimpleNamespace(rpc=FakeRpc(), library=lib), main=SimpleNamespace(call=lambda f: f()),
                                 busy_checks=[], after_ready=[], shutdown_hooks=[])
        part = wa.AccountsPart(wiring, run=None, login_factory=FakeLogin, exe="/bin/aurelia", avatar_dir=tempfile.mkdtemp())
        h = part._history()
        self.assertEqual(h["recent"][0]["week"], 1.5)
        self.assertEqual(h["recent"][0]["art"], {"tile": "couch://art/a"})
        self.assertEqual(sorted(e["kind"] for e in h["events"]), ["installed", "installed", "played"])
