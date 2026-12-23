#!/usr/bin/env bash
# Install the shipped profile distributions into a Hermes home.
# Refuses to touch a home unless you set both variables.
set -euo pipefail
cd "$(dirname "$0")/.."

if [[ "${HERMES_SWARM_INSTALL_PROFILES:-}" != "1" ]]; then
  echo "Refusing to install profiles."
  echo "Set HERMES_SWARM_INSTALL_PROFILES=1 and HERMES_HOME to an explicit directory."
  exit 2
fi
if [[ -z "${HERMES_HOME:-}" ]]; then
  echo "HERMES_HOME is required."
  exit 2
fi
if ! command -v hermes >/dev/null 2>&1; then
  echo "hermes is not on PATH."
  exit 1
fi

mkdir -p "${HERMES_HOME}"
for name in general developer research automation media ui-reverse; do
  hermes profile install "${PWD}/profiles/${name}" --name "${name}" -y
done
hermes profile list
