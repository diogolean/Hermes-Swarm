#!/usr/bin/env bash
# Restore a Hermes backup archive. Requires an explicit path and confirmation.
set -euo pipefail

if [[ "${MASTER_HERMES_ALLOW_RESTORE:-}" != "1" ]]; then
  echo "Refusing to restore. Set MASTER_HERMES_ALLOW_RESTORE=1 and pass an archive path."
  exit 2
fi
archive="${1:-}"
if [[ -z "${archive}" || ! -f "${archive}" ]]; then
  echo "Usage: MASTER_HERMES_ALLOW_RESTORE=1 scripts/restore.sh <backup.zip>"
  exit 2
fi
if ! command -v hermes >/dev/null 2>&1; then
  echo "hermes is not on PATH."
  exit 1
fi
hermes import "${archive}"
