# Review of Vorbis 1.0 (2026-11-27)

Method: syntax check of every Python and JS file, the unit tests (35), a read of every diff against 0.5.1 (shell, focus, host, overlay and
screen host, launch screen, router), and a run in the test cage with fake games and apps (launch, window, no window, close, Control Center,
settings over the game, keyboard over settings, notifications).

## Fixed in this review
* **Overlay page kept the lower view after `overlay.close`.** When the core dropped several views at once (Home pressed with the keyboard over
  Settings) the page removed the wrong ones and left the bottom view alive, with its scope. Now every view goes, the topmost fades.
* **A window that only was not shown yet counted as lost.** With the 1.5 s debounce gone, a focus event with Home still focused right after the
  window appeared marked the app "detached" (Home shown) until the next event. Now only an app whose window is really gone detaches.
* **Scene read from Gamescope up to 6 times per apply.** `_apply_once` reads it once and shares it.

## Known risks (not fixed, need real use)
* **`game_exited` from Aurelia while a launcher hands over.** Aurelia prints it when the game's processes are gone. If a launcher hands over to the
  game with a gap and the game had already been counted as arrived, the shell would send the game "closing" (Home). While the app is still
  `launching` (hidden launcher windows, `waits_for_game`) the event is ignored. Watch the log line "ended by itself" in the AC Unity case.
* **`_on_screen` depends on `GAMESCOPE_FOCUSED_APP_GFX` changing after the switch.** If it changes before the picture is there, the launch
  screen leaves a few ms early (as before this change); if it never changes the launch screen would stay. A window that cannot be read counts as shown.
* **Three web processes** (Home, overlay, toast) cost memory: about the size of one more small page.
* **Settings over the game** are modules loaded twice (Home and overlay page); a screen that keeps global state in the module (not in the store)
  would have two copies. None found; `watchWhatsNew` is limited to the Home on purpose.
* **Flatpak sound** is matched by the portal app id in the command line of the app. An app started by another wrapper that does not name
  its Flatpak id would be seen as unknown (it is then silenced only with the Home in front, and unmuted when it is in front).
* **Muted state is remembered by PipeWire per application name** (`module-stream-restore`): a stream muted when its app closed makes the next
  one start muted. The foreign-stream rule now unmutes every muted unknown stream when the front app has no recognised stream.

## Checked and fine
* Pad routes from the scene (`route_of`): launch screen -> Home reads the pad, running app -> app/mouse, overlay view -> overlay, web window -> mouse.
* Notifications in their own window do not change the overlay's mode, blur or input; hint cards and toasts appear above the Control Center.
* Closing a game from the UI goes Home at once; a game without window goes Home at once; apps and games use the same scene rule.
* i18n: new Python and JS texts have German translations (the guard test passes).

## Whole-code pass (2026-11-27, second round)
Scope: 225 Python files (about 84,000 lines) and 71 JS files (about 20,000 lines).

Tools written for it (kept out of the tree, run by hand): undefined-name check on every function scope, `self.x` read but never assigned,
import/export check of every JS module, a pattern scan (shell=True, eval, bare except, mutable defaults, `is` with literals, subprocess and
urlopen without timeout, text `open` without encoding, plain http, secret-like constants), importing all 220 Python modules, and opening
every registered Home screen in the test cage and reading the page's error list and `home.log`.

Results
* Undefined names, unassigned `self` attributes, broken JS imports: none. The only missing JS module is `dev/mock-backend.js`, left out of the
  release on purpose.
* All 220 modules import. Every screen opens (those that need an entry throw when opened without one, as they should); no page error, no traceback.
* No `shell=True`, `eval`, `innerHTML` or `document.write` anywhere; every `subprocess.run` and `urlopen` has a timeout; `couch://` resolves
  through `realpath` and an allow-list of folders; the small web window has its own session and no `couch` message handler.
* Process signals go through pidfd with a start-time check (no wrong-process kills after PID reuse).
Fixed
* `shell.py`: `getattr(e, "<format string>", e)` in the background start warning (worked by accident); now just `e`.
* `browser/window.py`: `gi.require_version("Soup", "3.0")` was missing (a warning, and a wrong library if Soup 2 were loaded first).
Left as they are (honest limits of the code, not bugs)
* Hardware paths marked UNCONFIRMED by their authors: DualSense effects and pairing, `padreader` hidraw for the touchpad, XTEST pointer
  in the real Game Mode on the TV, xaudio2 shim.
* Rust (Aurelia) was not part of this pass beyond the two events added today.

## Layout note (2026-11-27)
The tests moved from `app/tests` to `tests/` (top level): `tools/make-dist` forbids a `tests` folder inside the package, and the package is built from `app`, `session`, `packaging`, `VERSION` only. Run them from the project root: `python3 -m unittest tests.test_lifecycle` (the modules put `app/` on the path themselves; `PYTHONPATH=app` for the few that do not).
