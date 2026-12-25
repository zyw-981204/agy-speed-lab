#!/usr/bin/env bash
set -euo pipefail

# Local uninstaller for agy-speed-lab Antigravity CLI plugin.
# Usage:
#   ./uninstall.sh [--purge-cache] [--plugin-dir PATH] [--bin-dir PATH]

PURGE_CACHE=0
PLUGIN_DIR="${HOME}/.gemini/config/plugins/agy-speed-lab"
BIN_DIR="${HOME}/.local/bin"

while [[ $# -gt 0 ]]; do
  case "$1" in
    --purge-cache)
      PURGE_CACHE=1
      shift
      ;;
    --plugin-dir)
      PLUGIN_DIR="$2"
      shift 2
      ;;
    --bin-dir)
      BIN_DIR="$2"
      shift 2
      ;;
    -h|--help)
      cat <<'EOF'
Uninstall agy-speed-lab from Antigravity CLI plugins directory.

Options:
  --purge-cache        Also delete ~/.cache/agy-speed-lab (spills and stats)
  --plugin-dir PATH    Override plugin destination (default: ~/.gemini/config/plugins/agy-speed-lab)
  --bin-dir PATH       Override CLI symlink directory (default: ~/.local/bin)
EOF
      exit 0
      ;;
    *)
      echo "Unknown option: $1" >&2
      exit 2
      ;;
  esac
done

# Best-effort cleanup of any legacy v0.1 idle_auto_compact launchd/systemd units
LEGACY_PLIST="${HOME}/Library/LaunchAgents/dev.agy-speed-lab.idle-compactor.plist"
if [[ -f "${LEGACY_PLIST}" ]]; then
  if command -v launchctl >/dev/null 2>&1; then
    launchctl unload -w "${LEGACY_PLIST}" >/dev/null 2>&1 || true
  fi
  rm -f "${LEGACY_PLIST}"
  echo "Removed legacy launchd agent: ${LEGACY_PLIST}"
fi

LEGACY_SD_DIR="${HOME}/.config/systemd/user"
LEGACY_SD_SVC="${LEGACY_SD_DIR}/agy-speed-idle-compactor.service"
LEGACY_SD_TMR="${LEGACY_SD_DIR}/agy-speed-idle-compactor.timer"
if [[ -f "${LEGACY_SD_SVC}" || -f "${LEGACY_SD_TMR}" ]]; then
  if command -v systemctl >/dev/null 2>&1; then
    systemctl --user disable --now agy-speed-idle-compactor.timer >/dev/null 2>&1 || true
  fi
  rm -f "${LEGACY_SD_TMR}" "${LEGACY_SD_SVC}"
  if command -v systemctl >/dev/null 2>&1; then
    systemctl --user daemon-reload >/dev/null 2>&1 || true
  fi
  echo "Removed legacy systemd units from ${LEGACY_SD_DIR}"
fi

if [[ -L "${BIN_DIR}/agy-speed" || -f "${BIN_DIR}/agy-speed" ]]; then
  rm -f "${BIN_DIR}/agy-speed"
  echo "Removed ${BIN_DIR}/agy-speed"
fi

if [[ -d "${PLUGIN_DIR}" ]]; then
  rm -rf "${PLUGIN_DIR}"
  echo "Removed ${PLUGIN_DIR}"
fi

if [[ "${PURGE_CACHE}" -eq 1 && -d "${HOME}/.cache/agy-speed-lab" ]]; then
  rm -rf "${HOME}/.cache/agy-speed-lab"
  echo "Removed ${HOME}/.cache/agy-speed-lab"
fi

echo "agy-speed-lab uninstalled."
