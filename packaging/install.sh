#!/usr/bin/env bash
# install.sh – Install or update Vorbis OS (E104 b). In Desktop mode in the unpacked folder:
#
#   bash install.sh [--yes] [--hook|--no-hook] [--dry-run] [--no-network] [--status] [--rollback] [--adopt]
#
# Works only under your personal folder: never calls sudo, pkexec, steamos-readonly, pacman, rpm-ostree
# or ujust and never asks for a password. Only checks that python3 (3.10 or newer) is there, then hands over
# to installer/vorbis_install.py (README.md).
set -u
here="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd -P)" || exit 1
case "${LC_ALL:-${LC_MESSAGES:-${LANG:-}}}" in
  en*) need="install.sh: Python 3.10 or newer (python3) is missing. Install it with your system's package manager." ;;
  pt*) need="install.sh: o Python 3.10 ou mais novo (python3) não foi encontrado. Instale-o pelo gerenciador de pacotes do seu sistema." ;;
  *)   need="install.sh: Python 3.10 oder neuer (python3) fehlt. Installiere es über die Paketverwaltung deines Systems." ;;
esac
py="$(command -v python3 2>/dev/null)" || py=""
if [[ -z "$py" ]] || ! "$py" -I -c 'import sys; sys.exit(0 if sys.version_info >= (3, 10) else 1)' 2>/dev/null; then
  echo "$need" >&2
  exit 1
fi
exec "$py" -I "$here/installer/vorbis_install.py" install "$@"
