#!/usr/bin/bash
# vorbis-launcher-hook v1 – steamos-switch.sh (E104 d, blueprint 2.3): switch for SteamOS 3 (Steam Machine, Deck).
#
# The drop-in file ~/.config/systemd/user/steam-launcher.service.d/50-vorbis-launcher.conf starts this file instead of
# Valve's /usr/lib/steamos/steam-launcher (fixed copy under ~/.local/share/couch/hook/, only after
# passing bash -n). It decides: Vorbis OS (entry current/session/couch-session) or Valve's
# launcher, always via exec (the service's main process stays the same one).
#
# Rules: no set -e, no set -u, nothing that can hang. Any doubt means Valve's launcher, i.e. the
# Steam that would have started without us. A quick exit counts toward Valve's short-session counter (three runs under
# 60 s = Steam gets re-extracted): so this file never ends by itself.
shopt -s execfail        # if an exec fails, the script continues to the next fallback

valve=/usr/lib/steamos/steam-launcher
steam_cmd=(steam -steamos3 -steampal -steamdeck -gamepadui)   # what Valve's launcher itself runs

valve_launcher() {
    echo "vorbis-launcher: $1; starte Valves steam-launcher" >&2
    if [[ -x "$valve" ]]; then exec "$valve"; fi
    exec "${steam_cmd[@]}"
    echo "vorbis-launcher: weder $valve noch steam ausführbar" >&2
    exit 1
}

# The session starts without foreign COUCH_* values (e.g. COUCH_TEST_ROOT from a test run); COUCH_DATA (own
# data folder) and COUCH_PLATFORM (from the drop-in file) are kept.
for _v in "${!COUCH_@}"; do
    case "$_v" in COUCH_DATA|COUCH_PLATFORM) ;; *) unset "$_v" 2>/dev/null ;; esac
done
unset _v
export COUCH_PLATFORM=steamos

home="${HOME:-}"
[[ -n "$home" ]] || valve_launcher "HOME fehlt"
data="${COUCH_DATA:-$home/.local/share/couch}"
entry="$data/current/session/couch-session"
state="$home/.local/state/couch"

# Emergency switch: desktop entry "Vorbis OS – game mode off" or touch ~/.config/couch/disabled
[[ -e "$home/.config/couch/disabled" ]] && valve_launcher "Notschalter ~/.config/couch/disabled"

# Entry point present, executable and free of syntax errors?
syntax_ok() {
    if command -v timeout >/dev/null 2>&1; then timeout 5 bash -n "$1" 2>/dev/null; else bash -n "$1" 2>/dev/null; fi
}
if [[ -f "$entry" && -x "$entry" ]] && syntax_ok "$entry"; then :; else
    valve_launcher "Einstieg fehlt oder ist unbrauchbar ($entry)"
fi

# Version identifier as in the supervisor and in the gsp hook: VERSION@folder name
rel="$(readlink -f -- "$data/current" 2>/dev/null)" || rel=""
ver=""
if [[ -n "$rel" && -f "$rel/VERSION" ]]; then read -r ver <"$rel/VERSION" 2>/dev/null; fi
id="${ver:-0}@${rel##*/}"

# Safeguard fuse-launcher: applies to the version in its first line (empty = always)
if [[ -e "$state/fuse-launcher" ]]; then
    fuse=""
    read -r fuse <"$state/fuse-launcher" 2>/dev/null
    if [[ -z "$fuse" || "$fuse" == "$id" ]]; then valve_launcher "Sicherung fuse-launcher gesetzt"; fi
fi

if [[ -x "$valve" ]]; then COUCH_FALLBACK_CMD="$valve"; else COUCH_FALLBACK_CMD="${steam_cmd[*]}"; fi
export COUCH_FALLBACK_CMD
export COUCH_SESSION_ACTIVE=1
export COUCH_SESSION_RELEASE="$id"
export COUCH_SHORT_SESSION_TRACKER=      # empty: the supervisor does not touch any short-session counter
exec "$entry"
valve_launcher "Einstieg ließ sich nicht starten"
