#!/usr/bin/env bash
# Write a local backup. Does not upload it.
set -euo pipefail
cd "$(dirname "$0")/.."

dest="${HERMES_SWARM_BACKUP_DIR:-${PWD}/var/backups}"
mkdir -p "${dest}"
stamp="$(date -u +%Y%m%dT%H%M%SZ)"

default_home="${HOME}/.hermes"
if [[ -z "${HERMES_HOME:-}" || "${HERMES_HOME}" == "${default_home}" ]]; then
  echo "Skipping the native Hermes backup. Set HERMES_HOME to an explicit directory."
elif command -v hermes >/dev/null 2>&1; then
  hermes backup --output "${dest}/hermes-${stamp}.zip" || true
  if [[ -d "${HERMES_HOME}/profiles" ]]; then
    tar -C "${HERMES_HOME}" -cf "${dest}/profile-state-${stamp}.tar" \
      --exclude '.env' --exclude 'cache' profiles
    echo "Profile state archive excludes .env and cache."
  fi
else
  echo "hermes is not on PATH; skipped native backup."
fi

if [[ -f var/routing-decisions.jsonl ]]; then
  cp var/routing-decisions.jsonl "${dest}/routing-decisions-${stamp}.jsonl"
fi
echo "Backup directory: ${dest}"
