"""The Home asks whether Steam is signed in (accounts.steam.state): a block with the Steam logo is shown in the games row until it is."""
import json
import os
import sys
import unittest
from types import SimpleNamespace

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "app"))

from couch import wiring_accounts  # noqa: E402


def part(stdout="", returncode=0, exe="/x/aurelia"):
    wiring = SimpleNamespace(app=SimpleNamespace(rpc=SimpleNamespace(emit=lambda *a, **k: None)), _bg=lambda fn, *a: None)
    run = lambda argv, **kw: SimpleNamespace(returncode=returncode, stdout=stdout)   # noqa: E731
    return wiring_accounts.AccountsPart(wiring, run=run, exe=exe, avatar_dir="/tmp")


class SteamStateTest(unittest.TestCase):
    def test_signed_in_when_aurelia_knows_the_account(self):
        p = part(json.dumps({"account_name": "x", "steam_id": 7656}))
        self.assertEqual(p.state(), {"known": True, "signedIn": True})

    def test_signed_out_when_there_is_no_account(self):
        self.assertEqual(part("", returncode=1).state(), {"known": True, "signedIn": False})
        self.assertEqual(part(json.dumps({"error": "not logged in"})).state(), {"known": True, "signedIn": False})

    def test_unknown_when_aurelia_is_not_there(self):
        p = part()
        p._binary = lambda: ""
        self.assertEqual(p.state(), {"known": False, "signedIn": False})


if __name__ == "__main__":
    unittest.main()
