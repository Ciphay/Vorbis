"""Gamescope bindings: atoms (X properties, observers), focus (who is in front,
overlay, session defaults), ctl (Wayland protocol gamescope_control). Blueprint 4.4."""


class GamescopeError(Exception):
    """Gamescope is not reachable, or the display does not belong to Gamescope."""
