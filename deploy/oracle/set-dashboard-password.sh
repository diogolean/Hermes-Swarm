#!/usr/bin/env bash
# Store a dashboard password hash inside the Hermes home.
# The password file is mode 600. This script does not print it.
set +x
set -euo pipefail

if [[ "${HERMES_SWARM_ALLOW_DASHBOARD_AUTH:-}" != "1" ]]; then
  echo "HERMES_SWARM_ALLOW_DASHBOARD_AUTH=1 is required"
  exit 2
fi

file="${HERMES_DASHBOARD_PASSWORD_FILE:-/srv/hermes/secrets/dashboard-password}"
username="${HERMES_DASHBOARD_USERNAME:-diogo}"
export HERMES_DASHBOARD_PASSWORD_FILE="${file}"

if [[ ! -s "${file}" ]]; then
  install -d -m 700 "$(dirname "${file}")"
  python3 - << 'PY'
import os
import pathlib
import secrets

path = pathlib.Path(os.environ["HERMES_DASHBOARD_PASSWORD_FILE"])
path.write_text(secrets.token_urlsafe(24) + "\n", encoding="utf-8")
os.chmod(path, 0o600)
PY
fi

if ! command -v hermes >/dev/null 2>&1; then
  echo "hermes is not on PATH"
  exit 1
fi

hermes dashboard password --username "${username}" --password-stdin < "${file}" >/dev/null
echo "dashboard password stored for ${username}"
