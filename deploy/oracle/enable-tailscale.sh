#!/usr/bin/env bash
# Join this host to the tailnet and serve the dashboard on MagicDNS.
# TS_AUTHKEY is read from a mode 600 file. It is not printed.
set +x
set -euo pipefail

if [[ "${HERMES_SWARM_ALLOW_TAILSCALE:-}" != "1" ]]; then
  echo "HERMES_SWARM_ALLOW_TAILSCALE=1 is required"
  exit 2
fi

key_file="${TS_AUTHKEY_FILE:-/srv/hermes/secrets/ts-authkey}"
if [[ ! -s "${key_file}" ]]; then
  echo "TS_AUTHKEY is not on this host"
  exit 0
fi

if ! command -v tailscale >/dev/null 2>&1; then
  curl -fsSL https://tailscale.com/install.sh | sh
fi

auth_key="$(cat "${key_file}")"
tailscale up \
  --auth-key "${auth_key}" \
  --hostname hermes-swarm \
  --ssh=false \
  --accept-dns=true \
  --reset
unset auth_key

# --yes skips the interactive confirm. Without it, serve waits on stdin forever.
tailscale serve --bg --yes "http://127.0.0.1:${HERMES_DASHBOARD_PORT:-9119}"
if command -v ufw >/dev/null 2>&1; then
  ufw allow in on tailscale0 comment hermes-swarm-tailscale
fi
echo "tailscale serve is on https://hermes-swarm"
