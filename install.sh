#!/usr/bin/env bash
set -euo pipefail

# Local installer for agy-speed-lab Antigravity CLI plugin (v0.2).
# Usage:
#   ./install.sh [--plugin-dir PATH] [--bin-dir PATH]

PLUGIN_DIR="${HOME}/.gemini/config/plugins/agy-speed-lab"
BIN_DIR="${HOME}/.local/bin"

while [[ $# -gt 0 ]]; do
  case "$1" in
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
Install agy-speed-lab into Antigravity CLI plugins directory.

Options:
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

SRC_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

if ! command -v python3 >/dev/null 2>&1; then
  echo "Error: python3 (3.9+) is required." >&2
  exit 1
fi

echo "Installing agy-speed-lab -> ${PLUGIN_DIR}"
mkdir -p "${PLUGIN_DIR}" "${PLUGIN_DIR}/scripts" "${PLUGIN_DIR}/rules" "${PLUGIN_DIR}/benchmarks" "${BIN_DIR}"

cp "${SRC_DIR}/plugin.json" "${PLUGIN_DIR}/plugin.json"
cp "${SRC_DIR}/hooks.json" "${PLUGIN_DIR}/hooks.json"
cp "${SRC_DIR}/LICENSE" "${PLUGIN_DIR}/LICENSE"
cp "${SRC_DIR}/README.md" "${PLUGIN_DIR}/README.md"
cp "${SRC_DIR}/scripts/"*.py "${PLUGIN_DIR}/scripts/"
cp "${SRC_DIR}/benchmarks/"*.py "${PLUGIN_DIR}/benchmarks/"

# Best-effort cleanup of any legacy v0.1 idle_auto_compact launchd/systemd units
LEGACY_PLIST="${HOME}/Library/LaunchAgents/dev.agy-speed-lab.idle-compactor.plist"
if [[ -f "${LEGACY_PLIST}" ]]; then
  if command -v launchctl >/dev/null 2>&1; then
    launchctl unload -w "${LEGACY_PLIST}" >/dev/null 2>&1 || true
  fi
  rm -f "${LEGACY_PLIST}" || true
  echo "Removed legacy launchd agent: ${LEGACY_PLIST}"
fi

LEGACY_SD_DIR="${HOME}/.config/systemd/user"
LEGACY_SD_SVC="${LEGACY_SD_DIR}/agy-speed-idle-compactor.service"
LEGACY_SD_TMR="${LEGACY_SD_DIR}/agy-speed-idle-compactor.timer"
if [[ -f "${LEGACY_SD_SVC}" || -f "${LEGACY_SD_TMR}" ]]; then
  if command -v systemctl >/dev/null 2>&1; then
    systemctl --user disable --now agy-speed-idle-compactor.timer >/dev/null 2>&1 || true
  fi
  rm -f "${LEGACY_SD_TMR}" "${LEGACY_SD_SVC}" || true
  if command -v systemctl >/dev/null 2>&1; then
    systemctl --user daemon-reload >/dev/null 2>&1 || true
  fi
  echo "Removed legacy systemd units from ${LEGACY_SD_DIR}"
fi

# Clean up obsolete v0.1 idle_compactor.py if upgrading an existing installation
if [[ -f "${PLUGIN_DIR}/scripts/idle_compactor.py" ]]; then
  rm -f "${PLUGIN_DIR}/scripts/idle_compactor.py"
  echo "Removed obsolete ${PLUGIN_DIR}/scripts/idle_compactor.py"
fi

if [[ ! -f "${PLUGIN_DIR}/experiments.json" ]]; then
  cp "${SRC_DIR}/experiments.json" "${PLUGIN_DIR}/experiments.json"
else
  echo "Migrating existing ${PLUGIN_DIR}/experiments.json to v0.2 (preserving custom skip lists)"
  python3 "${PLUGIN_DIR}/scripts/cli.py" migrate
fi

chmod +x \
  "${PLUGIN_DIR}/scripts/cli.py" \
  "${PLUGIN_DIR}/scripts/cmd_compact_wrap.py" \
  "${PLUGIN_DIR}/scripts/pre_tool_compact_hook.py" \
  "${PLUGIN_DIR}/benchmarks/run_microbench.py" \
  "${PLUGIN_DIR}/benchmarks/replay_local_history.py" \
  "${PLUGIN_DIR}/benchmarks/live_ab_bench.py"

ln -sf "${PLUGIN_DIR}/scripts/cli.py" "${BIN_DIR}/agy-speed"

python3 "${PLUGIN_DIR}/scripts/cli.py" sync

echo ""
echo "Installed agy-speed-lab successfully!"
echo "  Plugin dir : ${PLUGIN_DIR}"
echo "  CLI symlink: ${BIN_DIR}/agy-speed"
echo ""
echo "Next steps:"
echo "  1. Ensure ${BIN_DIR} is in your PATH."
echo "  2. Run: agy-speed status"
echo "  3. Run: agy-speed report --days 14"
