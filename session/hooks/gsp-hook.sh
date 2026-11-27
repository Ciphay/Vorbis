# vorbis-launcher-hook v1 – gsp-hook.sh (E104 b, Blueprint 2.2): hook for systems with gamescope-session-plus
# (Bazzite, ChimeraOS, Nobara …). install.sh puts a fixed copy at ~/.local/share/couch/hook/gsp-hook.sh
# (replacing it only after a passing bash -n) and appends this block to ~/.config/gamescope-session-plus/sessions.d/<client>
# or creates the file with exactly this block:
#
#   # >>> vorbis-launcher >>> (created by install.sh, removed by uninstall.sh; do not edit by hand)
#   [ -r "${HOME:-/nonexistent}/.local/share/couch/hook/gsp-hook.sh" ] && . "${HOME}/.local/share/couch/hook/gsp-hook.sh"
#   # <<< vorbis-launcher <<<
#
# Content-wise session/sessions.d-steam, but without OUTPUT_CONNECTOR (the connector stays as the system
# chooses it) and with COUCH_PLATFORM=gsp. gamescope-session-plus reads the file via "." under "set -a", after
# the system's stock file. Rules:
#   * no abort of the shell, no error mode, nothing that can hang. Any error here (entry point missing,
#     syntax error, kill switch) means: plain Steam as without us.
#   * GAMESCOPECMD, resolution, HDR and connector stay untouched (E1).
#   * Everything lives in one function: Bash reads a file command by command. If it had a syntax error,
#     the lines before it would already have run without a function; this way nothing runs at all.

_couch_gsp_hook() {
    _couch_home="${HOME:-}"
    _couch_data="${COUCH_DATA:-$_couch_home/.local/share/couch}"
    _couch_entry="$_couch_data/current/session/couch-session"
    _couch_state="$_couch_home/.local/state/couch"

    if [[ -n "${CLIENTCMD:-}" && "${CLIENTCMD:-}" == "$_couch_entry" ]]; then
        :   # already hooked in (read twice, e.g. via a link ogui-steam -> steam)
    else
        # The real session starts without COUCH_* variables (a COUCH_TEST_ROOT from a test run in the
        # user environment would otherwise make it run in check mode). COUCH_DATA stays (own data folder).
        for _couch_var in "${!COUCH_@}"; do
            [[ "$_couch_var" == COUCH_DATA ]] || unset "$_couch_var" 2>/dev/null || :
        done
        unset _couch_var
        COUCH_PLATFORM=gsp

        _couch_on=1
        [[ -n "$_couch_home" ]] || _couch_on=0
        # Kill switch: desktop entry "Vorbis OS – Spielmodus aus" or touch ~/.config/couch/disabled
        [[ -e "$_couch_home/.config/couch/disabled" ]] && _couch_on=0
        # The session splits $CLIENTCMD into words: the path must contain neither whitespace nor patterns.
        case "$_couch_entry" in *[[:space:]\*\?\[\]]*) _couch_on=0 ;; esac
        if [[ $_couch_on == 1 ]]; then
            if [[ -f "$_couch_entry" && -x "$_couch_entry" ]] && timeout 5 bash -n "$_couch_entry" 2>/dev/null; then :; else _couch_on=0; fi
        fi
        # Without a stock command there would be no fallback.
        [[ -n "${CLIENTCMD:-}" ]] || _couch_on=0

        # Identifier of the hooked-in version as in the supervisor: VERSION@folder name
        _couch_rel="$(readlink -f -- "$_couch_data/current" 2>/dev/null)" || _couch_rel=""
        _couch_ver=""
        if [[ -n "$_couch_rel" && -f "$_couch_rel/VERSION" ]]; then
            read -r _couch_ver <"$_couch_rel/VERSION" 2>/dev/null || :
        fi
        _couch_id="${_couch_ver:-0}@${_couch_rel##*/}"

        # Safeguard fuse-launcher (supervisor gave up, five short sessions): applies to the version from
        # its first line (empty = always), until "couch-session --reset" runs.
        if [[ $_couch_on == 1 && -e "$_couch_state/fuse-launcher" ]]; then
            _couch_fuse=""
            read -r _couch_fuse <"$_couch_state/fuse-launcher" 2>/dev/null || :
            if [[ -z "$_couch_fuse" || "$_couch_fuse" == "$_couch_id" ]]; then _couch_on=0; fi
        fi

        COUCH_SESSION_ACTIVE=0
        COUCH_SESSION_RELEASE="$_couch_id"
        if [[ $_couch_on == 1 ]]; then
            COUCH_FALLBACK_CMD="$CLIENTCMD"
            CLIENTCMD="$_couch_entry"
            COUCH_SESSION_ACTIVE=1
        fi
    fi

    # Five sessions under 60 s: the stock version of short_session_recover unpacks Steam's archive and
    # switches to desktop mode. The first stage here is only the safeguard (next session = plain Steam).
    if ! declare -F _couch_stock_short_session_recover >/dev/null 2>&1; then
        _couch_src="$(declare -f short_session_recover 2>/dev/null)" || _couch_src=""
        if [[ -n "$_couch_src" ]]; then
            eval "_couch_stock_${_couch_src}" 2>/dev/null || :
        fi
    fi
    if declare -F _couch_stock_short_session_recover >/dev/null 2>&1; then
        short_session_recover() {
            local state="${HOME:-}/.local/state/couch"
            local tracker="${short_session_tracker_file:-/tmp/chimeraos-short-session-tracker}"
            if [[ "${COUCH_SESSION_ACTIVE:-0}" == 1 && -n "${HOME:-}" ]] \
                && grep -qv '^gamescope failed' "$tracker" 2>/dev/null \
                && mkdir -p "$state" 2>/dev/null \
                && printf '%s\n%s\n' "${COUCH_SESSION_RELEASE:-}" "$(date '+%F %T' 2>/dev/null) fünf kurze Sitzungen" 2>/dev/null >"$state/fuse-launcher"; then
                echo "vorbis-launcher: fünf kurze Sitzungen, Sicherung fuse-launcher gesetzt; die nächste Sitzung startet reines Steam" >&2
                return 0
            fi
            _couch_stock_short_session_recover
        }
    fi
    unset _couch_home _couch_data _couch_entry _couch_state _couch_on _couch_rel _couch_ver _couch_id _couch_fuse _couch_src
}
_couch_gsp_hook || :
unset -f _couch_gsp_hook 2>/dev/null || :
