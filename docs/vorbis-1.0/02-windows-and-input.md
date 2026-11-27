# Windows, layers and input (phases 3-4)

## Windows (three pages, one bundle, `?role=`)
| Role | Window | Gamescope | Holds |
|---|---|---|---|
| `home` | fullscreen, opaque | `STEAM_GAME=HOME_APPID` | Home, library, store **and the launch screen under every game** |
| `overlay` | transparent | `STEAM_OVERLAY`, input focus when a view takes input | Control Center, confirmations, on-screen keyboard, the small web window, **the screen host** |
| `toast` | transparent | second `STEAM_OVERLAY`, never input | notifications and hint cards |

* **Screen host** (`overlay/screens.js`): the same screen modules and router as the Home (each page has its own copy), so
  Settings and what it opens run over the game; Circle on the first screen closes the view. A screen the overlay page does not
  have goes to the Home (`ui.open` with `handover`). The Home keeps `power-ending` and `launch` (`HOME_SCREENS`).
* **View stack** (`overlay/overlay.js`): the core's views are kept bottom to top; the one above is operable, the ones below keep
  their state. Opening the keyboard from Settings no longer rebuilds Settings when the keyboard closes.
* **Notifications**: their own window, so a toast never changes the overlay's mode, blur or input (before: `PASSIVE` mode of the
  overlay for a few seconds). Several `STEAM_OVERLAY` windows compose together (measured); `GAMESCOPE_EXTERNAL_OVERLAY` does not
  work for this, it is only drawn while it holds the input focus.
* **Keyboard** stays a view of the overlay: with the view stack it already sits above the screen it serves, and Gamescope gives
  the input focus to one window at a time, so a window of its own would only duplicate the routing.

## Input (phase 4)
`lifecycle.route_of` / `exclusive_of` are the only place that decides who reads the pad: the small web window (pad as mouse),
else the overlay view that takes input, else the front app (pad as mouse or untouched), else the Home page (which carries the
launch screen, so Circle cancels a start). `exclusive` (the pad is grabbed) only over a running app, in the OptiScaler menu and
over the small web window. Input synthesis (XTEST) stays behind `input/padmouse.py`; the native Gamescope atoms
`GAMESCOPE_*_FOCUS_DISPLAY` are for real keyboard and mouse and are not needed for a pad.
