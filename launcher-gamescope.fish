#!/usr/bin/env fish

set -l root (path dirname (status filename))
set -l launcher "$root/app/couch-home"
set -l local_gamescope "$root/tools/gamescope/gamescope"
set -l console_gamescope "$root/../ConsoleShell/Tools/Gamescope/build/src/gamescope"
# Smooth transition when the focused window changes (game, launcher, Steam…): gamescope blends the previous image with the new one over
# this time in ms (the system Steam session uses 200). GAMESCOPE_FADE_MS=0 disables it.
set -l fade_ms 250
if set -q GAMESCOPE_FADE_MS
    set fade_ms $GAMESCOPE_FADE_MS
end
set -l gamescope_args --backend=sdl --fullscreen -W 1920 -H 1080 --xwayland-count 2 -e --fade-out-duration $fade_ms (string split " " -- $GAMESCOPE_EXTRA)
set -l gamescope_executable

if test -x "$local_gamescope"
    set gamescope_executable "$local_gamescope"
else if test -x "$console_gamescope"
    set gamescope_executable "$console_gamescope"
else if type -q gamescope
    set gamescope_executable (command -v gamescope)
else
    printf 'launcher-gamescope: gamescope não encontrado em ConsoleShell nem no PATH.\n' >&2
    exit 127
end

if not test -x "$launcher"
    printf 'launcher-gamescope: ponto de entrada não encontrado ou não executável: %s\n' "$launcher" >&2
    exit 1
end

# The gamescope WSI layer must have the same version as the compositor. The local gamescope (3.16) is the same as the
# Steam session's (~/.local/share/couch/gamescope-bin), so the layer is installed for both.
set -l layer_src "$root/tools/gamescope/layer"
set -l layer_dst "$HOME/.config/vulkan/implicit_layer.d"
if test "$gamescope_executable" = "$local_gamescope"; and test -d "$layer_src"
    mkdir -p "$layer_dst"
    for f in (path basename $layer_src/*)
        cp -f "$layer_src/$f" "$layer_dst/$f"
    end
    sed -i "s#\"library_path\": *\"[^\"]*\"#\"library_path\": \"$layer_dst/libVkLayer_FROG_gamescope_wsi_x86_64.so\"#" "$layer_dst/VkLayer_FROG_gamescope_wsi.x86_64.json"
end

"$gamescope_executable" $gamescope_args -- env GDK_BACKEND=x11 "$launcher" $argv
exit $status