#!/usr/bin/env bash
# uninstall.sh - remove Vorbis OS (E104 b):
#
#   bash uninstall.sh [--yes] [--purge-data] [--dry-run]
#
# Removes its own hook (only if unchanged), the desktop entries and the versions. Settings
# stay, except with --purge-data (then they go to the trash). It never touches games, Steam, Proton or Flatpaks.
# Never sudo, never a password.
set -u
here="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd -P)" || exit 1
case "${LC_ALL:-${LC_MESSAGES:-${LANG:-}}}" in
  en*) need="uninstall.sh: Python 3.10 or newer (python3) is missing." ;;
  pt*) need="uninstall.sh: o Python 3.10 ou mais novo (python3) não foi encontrado." ;;
  *)   need="uninstall.sh: Python 3.10 oder neuer (python3) fehlt." ;;
esac
py="$(command -v python3 2>/dev/null)" || py=""
if [[ -z "$py" ]] || ! "$py" -I -c 'import sys; sys.exit(0 if sys.version_info >= (3, 10) else 1)' 2>/dev/null; then
  echo "$need" >&2
  exit 1
fi
cd -- "${HOME:-/}" 2>/dev/null || cd /     # do not stay inside a version that is about to be removed
exec "$py" -I "$here/installer/vorbis_install.py" uninstall "$@"
