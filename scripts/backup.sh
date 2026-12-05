#!/usr/bin/env bash
# Write a local backup. Does not upload it.
set -euo pipefail
cd "$(dirname "$0")/.."

dest="${MASTER_HERMES_BACKUP_DIR:-${PWD}/var/backups}"
mkdir -p "${dest}"
stamp="$(date -u +%Y%m%dT%H%M%SZ)"

if command -v hermes >/dev/null 2>&1; then
  hermes backup --output "${dest}/hermes-${stamp}.zip" || hermes backup
  echo "Native hermes backup requested. If the CLI ignored --output, the archive is in the Hermes home backups directory."
else
  echo "hermes is not on PATH; skipped native backup."
fi

if [[ -f var/routing-decisions.jsonl ]]; then
  cp var/routing-decisions.jsonl "${dest}/routing-decisions-${stamp}.jsonl"
fi
echo "Backup directory: ${dest}"
