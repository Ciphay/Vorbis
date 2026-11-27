"""Lifecycle of the app the person wants in front, and the scene that follows from it.

The shell used to keep many loose flags (detached, preparing, launching, closing, dismissed ...) and let timers decide what
is on screen. Here the facts about the front app go in and a Scene comes out: one pure function, no state. The Home window
is the screen under every game: while a game is preparing, starting, running or without a window for a moment it shows the
launch screen (same screen, only its content changes); the Home itself shows only when nothing is in front.
docs/vorbis-1.0/01-lifecycle-scene.md has the table this module implements.
"""
from __future__ import annotations

from dataclasses import dataclass

PREPARING = "preparing"     # the person pressed Play, the launch job is being built (no process yet)
STARTING = "starting"       # process exists, no window of it yet
WINDOWED = "windowed"       # has a window Gamescope can show
GAP = "gap"                 # alive, no window now
CLOSING = "closing"         # we asked it to end

HOME = "home"
SPLASH = "splash"


@dataclass(frozen=True)
class AppFacts:
    entry_id: str
    app_id: int | None = None       # None while preparing
    is_game: bool = True            # kind game or emulator: only these get the launch screen under them
    preparing: bool = False
    launching: bool = False
    closing: bool = False
    has_window: bool = False
    on_screen: bool = True          # Gamescope really shows its window (not only: the window exists, the switch is under way)
    gone_home: bool = False         # a non-game app lost its window: the Home is shown for it


@dataclass(frozen=True)
class Scene:
    phase: str | None               # phase of the front app, None = nothing in front
    front_app_id: int | None        # the app that is really in front (input goes to it); None while the Home or the launch screen shows
    base: str                       # HOME or SPLASH: what the Home window shows
    splash_entry: str | None        # entry of the launch screen
    splash_text: bool               # launch screen with title, progress, cancel hint (preparing, starting) or art only
    splash_under: bool = False      # the screen under a running game (or one without a window): the background art only, no cover square


NOTHING = Scene(None, None, HOME, None, False)


def phase_of(facts: AppFacts) -> str:
    if facts.closing:
        return CLOSING
    if facts.preparing:
        return PREPARING
    if facts.launching:
        return STARTING
    return WINDOWED if facts.has_window else GAP


def scene_of(facts: AppFacts | None, dismissed: str | None = None) -> Scene:
    """What is shown for the front app (None = the person is at the Home)."""
    if facts is None:
        return NOTHING
    phase = phase_of(facts)
    if phase == CLOSING:
        return Scene(phase, None, HOME, None, False)
    if phase in (PREPARING, STARTING):
        if facts.entry_id == dismissed:
            return Scene(phase, None, HOME, None, False)        # the person left the launch screen: the launch goes on behind
        return Scene(phase, None, SPLASH, facts.entry_id, True)
    if phase == WINDOWED:
        if not facts.on_screen:
            # The window exists but Gamescope has not switched to it yet: the launch screen stays (art only) instead of the Home
            # showing for a moment in between. The same for every kind of app.
            return Scene(phase, facts.app_id, SPLASH, facts.entry_id, False)
        if facts.is_game:
            return Scene(phase, facts.app_id, SPLASH, facts.entry_id, False, True)      # the art stays under the game
        return Scene(phase, facts.app_id, HOME, None, False)
    # gap: no window now; the Home window is what Gamescope shows. A game keeps the art under it (a launcher closing before the game's
    # window, a login, a patch look like this); any other app gives the Home back: until the shell has seen that (gone_home) it is still the front.
    if facts.is_game:
        return Scene(phase, facts.app_id, SPLASH, facts.entry_id, False, True)
    return Scene(phase, None if facts.gone_home else facts.app_id, HOME, None, False)


# ---------------------------------------------------------------- Input owner
# Who reads the pad follows from the scene and the overlay, never from separate flags: the topmost overlay view that takes input
# (the small web window drives the pad as a mouse), else the app in front (pad as mouse or untouched), else the Home page (which
# also carries the launch screen, so its cancel key works while a game starts).
HOME_ROUTE = "home"
OVERLAY_ROUTE = "overlay"
APP_ROUTE = "app"
MOUSE_ROUTE = "mouse"


def route_of(scene: Scene, *, overlay_takes_input: bool, web_pointer: bool, mouse_ready: bool) -> str:
    """mouse_ready: the app in front wants the pad as mouse and the pad has settled (neutral, no overlay on top)."""
    if web_pointer:
        return MOUSE_ROUTE                              # a page the game asked for: the pad is the mouse, always
    if overlay_takes_input:
        return OVERLAY_ROUTE
    if scene.front_app_id is not None:
        return MOUSE_ROUTE if mouse_ready else APP_ROUTE
    return HOME_ROUTE


def exclusive_of(route: str, *, any_running: bool, profile: str, web_pointer: bool) -> bool:
    """Only the console reads the pad (the pad is grabbed) while the Home or the overlay lies over a running app, in the
    OptiScaler menu, and over the small web window: otherwise the app below would react to operating the overlay."""
    return (route in (HOME_ROUTE, OVERLAY_ROUTE) and any_running) or profile == "opti" or web_pointer
