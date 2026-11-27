# App lifecycle and scene (phases 1-2)

Before: the shell kept ~58 loose attributes (`_front_id`, `_detached`, `_detach_timer`, `_launching`, `_preparing`,
`_closing`, `_starting_dismissed`, `_hold_mode`, ...) and several timers (`DETACH_MS`, `DETACH_GAME_MS`, settle, hold)
decided what the person sees. Each bug fixed one combination and opened another.

Now: one phase per app and one pure function from facts to a **scene**.

## Phases (`couch/lifecycle.py`)
| Phase | Meaning | Facts |
|---|---|---|
| `preparing` | the person pressed Play, the launch job is being built | entry in `_preparing`, no process |
| `starting` | process exists, no game window yet | in `_launching` |
| `windowed` | has a focusable window | `gs.focusable_apps` |
| `gap` | alive, no window now | not launching, no window |
| `closing` | we asked it to end | in `_closing` |

## Scene = what is shown, derived (never stored)
| Front app phase | Base layer list | Home window shows | Pad owner |
|---|---|---|---|
| none | `[HOME]` | Home | home |
| `preparing`, `starting` | `[HOME]` + pending | **launch screen** with text, progress, cancel | home |
| `windowed`, game | `[app, HOME]` | **background art only** (no cover square) under the game | app / mouse |
| `windowed`, other app | `[app, HOME]` | Home (under the app) | app / mouse |
| `windowed`, window not shown yet | `[app, HOME]` | launch screen, art and cover, no text (until Gamescope shows the window) | app |
| `gap`, game | `[HOME]` | background art only, for as long as the game runs | app |
| `gap`, other app | `[HOME]` | Home, operable at once | home |
| `closing` | we asked it to end | in `_closing` |

## Scene = what is shown, derived (never stored)
| Front app phase | Base layer list | Home window shows | Pad owner |
|---|---|---|---|
| none | `[HOME]` | Home | home |
| `preparing`, `starting` | `[HOME]` + pending | **launch screen** with text, progress, cancel | home |
| `windowed` | `[app, HOME]` | Home (under the game) | app / mouse |
| `gap` (no window now) | `[HOME]` | Home, operable at once | home |
| `closing` | `[HOME]` | Home | home |

Rules: going Home (PS) or closing from the UI clears the intent, so the scene is Home at once. The launch screen is the Home page's own screen from the
click on Play until the game has a window; the Control Center opens over it like over any screen.

**Under a running game (restored 2026-11-27):** the Home window shows only the background art of the game (class `is-under`, the cover square fades
out) while a game runs or has no window. What ends it is the game's own process, told from a launcher by its window (`Shell._track_game`):
* While the game has a window, the process of that window and what it started are remembered. Launchers do not count: the list
  `LAUNCHER_PROGRAMS` in `gs/focus.py` (Ubisoft Connect, Battle.net, Rockstar, EA, Epic, GOG Galaxy, the Steam client in Wine) plus what a
  spec declares in `hide_windows` (no real launch spec declares any today; the list is the declaration). Wine's helpers and installers do not count either.
* Under Wine/Proton only `.exe` programs count as "something else that could be the game": the Proton script, pressure-vessel and the
  sandbox around the game live as long as the launcher does and say nothing about the game (found with the real AC Unity tree).
* The game quit when those processes are gone, no window of the game is left, and nothing else that could be the game is alive: everything
  of the app's tree counts except the reaper, Aurelia, the console's helper scripts, Wine's server and helpers, installers and the launcher's
  own programs. Then `Shell.game_ended`: Home at once, even if the launcher stays alive. A window of the game that goes away and is replaced
  by another one (a splash, an in-game launcher) keeps the art, because its next process is alive.
* The wake-up when one of those processes ends is a pidfd on each (no timer, no polling).
Aurelia's `game_exited` and the helper's watch still end it too. Limits: a launcher that is not in `LAUNCHER_PROGRAMS` and stays alive keeps the art
until it ends; a game whose own process has no window and a different process number than its window is covered by the "everything else" rule.

Optional, from Aurelia (accelerators, nothing depends on them):
Aurelia tells the exact moment: `aurelia play --json` prints `{"event":"cloud","state":"uploading"}` after the game's processes ended and
before it uploads the cloud saves, then `done`, `conflict` (with `conflicts`) or `failed` (with `error`)
(`steam_client/launch.rs`, `CloudUpload` in `launch/shaders.rs`, reporter in `commands/launch.rs`). The helper forwards it; the shell
(`Shell.cloud_state`) marks the game as ended and the running entry carries `syncing: true` while the upload runs: the Home, the Control
Center cards and the switcher say "Syncing saves ..." instead of "Closing ...". A conflict or a failure is told as a notice (the saves stay as
they were). Without cloud (shortcuts, cloud off, offline) there is no event and the label stays "Closing ...".
