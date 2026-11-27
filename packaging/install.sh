#!/usr/bin/env bash
# install.sh – Install or update Vorbis OS (E104 b). In Desktop mode in the unpacked folder:
#
#   bash install.sh [--yes] [--hook|--no-hook] [--dry-run] [--no-network] [--status] [--rollback] [--adopt]
#                   [--install-deps|--no-deps]
#
# First it looks for missing system packages (app/couch/depcheck.py). With your consent (a question, or --install-deps)
# it installs them with sudo on Arch, Fedora, Debian and Ubuntu (pacman, dnf, apt); sudo asks for your password
# itself, this script never sees it. Immutable systems (Bazzite, SteamOS) are never changed: it only says what is missing.
# Everything else works only under your personal folder: installer/vorbis_install.py (README.md) never calls sudo.
set -u
here="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd -P)" || exit 1
lang="${LC_ALL:-${LC_MESSAGES:-${LANG:-}}}"
case "$lang" in
  en*) need="install.sh: Python 3.10 or newer (python3) is missing. Install it with your system's package manager."
       m_missing="Missing system packages:" ; m_ask="Install them now with sudo? [y/N] "
       m_run="Running:" ; m_fail="The packages were not installed. Vorbis OS may not start until they are." 
       m_manual="Install them yourself (or run again with --install-deps):" ; m_immutable="This system can't be changed here (immutable). Install the missing parts as the system's documentation says." ;;
  pt*) need="install.sh: o Python 3.10 ou mais novo (python3) não foi encontrado. Instale-o pelo gerenciador de pacotes do seu sistema."
       m_missing="Pacotes do sistema que faltam:" ; m_ask="Instalar agora com sudo? [s/N] "
       m_run="Executando:" ; m_fail="Os pacotes não foram instalados. O Vorbis OS pode não iniciar até que estejam."
       m_manual="Instale você mesmo (ou rode de novo com --install-deps):" ; m_immutable="Este sistema não pode ser alterado aqui (imutável). Instale o que falta como a documentação do sistema indica." ;;
  *)   need="install.sh: Python 3.10 oder neuer (python3) fehlt. Installiere es über die Paketverwaltung deines Systems."
       m_missing="Fehlende Systempakete:" ; m_ask="Jetzt mit sudo installieren? [j/N] "
       m_run="Ausführung:" ; m_fail="Die Pakete wurden nicht installiert. Vorbis OS startet eventuell nicht, bis sie da sind."
       m_manual="Installiere sie selbst (oder starte mit --install-deps neu):" ; m_immutable="Dieses System lässt sich hier nicht ändern (unveränderlich). Installiere das Fehlende, wie es die Dokumentation des Systems sagt." ;;
esac
py="$(command -v python3 2>/dev/null)" || py=""
if [[ -z "$py" ]] || ! "$py" -I -c 'import sys; sys.exit(0 if sys.version_info >= (3, 10) else 1)' 2>/dev/null; then
  echo "$need" >&2
  exit 1
fi

deps=ask; yes=0; args=()
for a in "$@"; do
  case "$a" in
    --install-deps) deps=yes ;;
    --no-deps) deps=no ;;
    *) args+=("$a"); [[ "$a" == "--yes" || "$a" == "--dry-run" || "$a" == "--status" || "$a" == "--rollback" ]] && yes=1 ;;
  esac
done

install_deps() {
  local info os pkgs cmd
  info="$("$py" "$here/app/couch/depcheck.py" --json 2>/dev/null | "$py" -I -c '
import json, sys
d = json.load(sys.stdin)
words = (d.get("packages") or "").split()
print(d.get("system", "other"), " ".join(words[2:]))' 2>/dev/null)" || return 0
  os="${info%% *}"; pkgs="${info#* }"
  [[ "$info" == *" "* && -n "$pkgs" ]] || return 0
  case "$os" in
    arch)          cmd=(sudo pacman -S --needed $pkgs) ;;
    fedora)        cmd=(sudo dnf install -y $pkgs) ;;
    debian|ubuntu) cmd=(sudo apt install -y $pkgs) ;;
    *)             echo "$m_missing $pkgs" >&2; echo "$m_immutable" >&2; return 0 ;;
  esac
  echo "$m_missing $pkgs"
  if [[ $deps == ask ]]; then
    if [[ $yes == 1 || ! -t 0 ]]; then
      echo "$m_manual ${cmd[*]}" >&2; return 0
    fi
    local answer; read -r -p "$m_ask" answer
    case "$answer" in [yYsSjJ]*) ;; *) echo "$m_manual ${cmd[*]}" >&2; return 0 ;; esac
  fi
  echo "$m_run ${cmd[*]}"
  "${cmd[@]}" || echo "$m_fail" >&2
}

[[ $deps == no ]] || install_deps
exec "$py" -I "$here/installer/vorbis_install.py" install "${args[@]}"
