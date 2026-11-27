# Gamescope catalog (phase 1)

Source: `strings tools/gamescope/gamescope` (the bundled build) plus what the Home process already sets
(`app/couch/gs/atoms.py`, `gs/focus.py`). Atoms are properties on X windows or on the root of a Gamescope
Xwayland server. "Used" = Vorbis already writes or reads it today.

## Layers Gamescope composes (back to front)
1. **Base layer**: the window of the app named first in `GAMESCOPECTRL_BASELAYER_APPID`, else the next entry (Home is
   `HOME_APPID`). An app without a window is skipped, so the list `[game, HOME]` shows Home until the game has a window.
2. **Overlay window**: a window tagged `STEAM_OVERLAY` (our `overlay` role). Opacity `_NET_WM_WINDOW_OPACITY`, input
   `STEAM_INPUT_FOCUS`, blur of everything below `GAMESCOPE_BLUR_MODE/RADIUS`.
3. **External overlay**: `GAMESCOPE_EXTERNAL_OVERLAY` (Steam's menu/QAM layer). Not used yet.

| Atom | Meaning | Used |
|---|---|---|
| `GAMESCOPECTRL_BASELAYER_APPID` | ordered app ids for the base layer | yes (`focus._write_list`) |
| `GAMESCOPE_FOCUSABLE_APPS` / `_WINDOWS` | apps/windows that can take focus (an app is listed once it has a window) | yes (`gs.focusable_apps`) |
| `GAMESCOPE_FOCUSED_APP` / `_GFX` | which app Gamescope really shows / has input | yes |
| `STEAM_GAME` | app id of a window | yes (windows we start) |
| `STEAM_OVERLAY` | marks the overlay window | yes |
| `STEAM_INPUT_FOCUS` | 1 = overlay receives input | yes |
| `STEAM_BIGPICTURE` | marks the main UI window (our Home) | no |
| `_NET_WM_WINDOW_OPACITY` | window alpha | yes (hide/show) |
| `GAMESCOPE_BLUR_MODE`, `_RADIUS`, `_FADE_DURATION` | blur behind the overlay; Gamescope can fade the blur itself | mode/radius yes, **fade no** |
| `GAMESCOPE_FOCUS_DISPLAY`, `GAMESCOPE_KEYBOARD_FOCUS_DISPLAY`, `GAMESCOPE_MOUSE_FOCUS_DISPLAY` | which Xwayland server gets focus / keyboard / mouse | no |
| `GAMESCOPE_INPUT_COUNTER` | count of input events | no |
| `GAMESCOPE_FPS_LIMIT`, `GAMESCOPE_DYNAMIC_REFRESH*`, `GAMESCOPE_ALLOW_TEARING`, `GAMESCOPE_LOW_LATENCY` | pacing | fps limit yes |
| `GAMESCOPE_DISPLAY_HDR_ENABLED`, `GAMESCOPE_HDR_*` | HDR | yes |
| `GAMESCOPE_CURSOR_VISIBLE_FEEDBACK` | whether the focused client shows a cursor | no |
| `_NET_WM_WINDOW_TYPE_SPLASH` | window type Gamescope understands | no |
| `--fade-out-duration` (command line) | when the focused window goes away its last picture is blended out | yes (session flag) |

## Consequences for the design
* The base layer already behaves like Steam's: put the game first and Home second, and Home is what shows while the
  game has no window. So **the screen under a game is the Home window itself**; it only has to *look* like the launch
  screen while a game is starting, in a window gap, or running.
* Fades of the overlay window are ours (opacity ramps); the only native fade is the one of a window that closes
  (`--fade-out-duration`) and of the blur (`GAMESCOPE_BLUR_FADE_DURATION`, to adopt).
* Input focus per display (`GAMESCOPE_*_FOCUS_DISPLAY`) is the native way to say which server receives keyboard and
  mouse; phase 4 uses the scene to decide it instead of guessing in several places.

## Measured in the nested Gamescope (test cage, same binary)
* Two windows tagged `STEAM_OVERLAY` are composed together: the Control Center and a notification window above it show at the same
  time, each with its own opacity. A window tagged only `GAMESCOPE_EXTERNAL_OVERLAY` with `STEAM_INPUT_FOCUS=0` is not drawn
  at all; it appears once the focus is 1, which would take the keyboard and mouse from the game. So notifications use the second
  `STEAM_OVERLAY` window (role `toast`), never the external overlay.
* The base layer shows Home while a game in the list has no window; the Home page therefore carries the launch screen.
* The second `STEAM_OVERLAY` window (notifications) is drawn with the main overlay hidden only when its tag is written again after its opacity
  was raised (`FocusManager.toast_visible`); the opacity alone shows nothing. Found when the "Aurelia isn't installed" warning at session start stayed invisible.
