#!/usr/bin/env bash
# Probe the Hermes API health endpoint on the host loopback.
# Does not start containers. Exit 0 only on HTTP 200.
set -euo pipefail

port="${HERMES_API_PORT:-8642}"
url="http://127.0.0.1:${port}/health"
if ! command -v curl >/dev/null 2>&1; then
  echo "curl is required."
  exit 1
fi
code="$(curl --silent --show-error --output /tmp/master-hermes-health.json --write-out '%{http_code}' --max-time 5 "${url}" || true)"
if [[ "${code}" != "200" ]]; then
  echo "health check failed for ${url} (HTTP ${code:-none})."
  echo "The API server is off until API_SERVER_ENABLED=true and API_SERVER_KEY is set."
  exit 1
fi
echo "ok ${url}"
