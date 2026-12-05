#!/usr/bin/env bash
# Check a future Oracle host before any compose action. Does not call OCI.
set -euo pipefail
cd "$(dirname "$0")/../.."

fail=0
note() { echo "FAIL $1"; fail=1; }
ok() { echo "ok   $1"; }

if [[ -n "${GITHUB_ACTIONS:-}" ]]; then
  note "preflight is not a production deploy and must not run as the CI job"
fi
command -v docker >/dev/null 2>&1 && ok "docker" || note "docker is not installed"
docker compose version >/dev/null 2>&1 && ok "docker compose" || note "docker compose is not installed"

env_file="${MASTER_HERMES_ENV_FILE:-secrets/hermes.env}"
if [[ ! -f "${env_file}" ]]; then
  note "missing ${env_file}; copy secrets/hermes.env.example and fill it from OCI Vault"
else
  ok "env file present"
  mode="$(stat -c '%a' "${env_file}" 2>/dev/null || stat -f '%OLp' "${env_file}")"
  if [[ "${mode}" != "600" && "${mode}" != "400" ]]; then
    note "${env_file} mode is ${mode}; chmod 600 it"
  else
    ok "env file mode ${mode}"
  fi
  # shellcheck disable=SC1090
  set -a
  # shellcheck disable=SC1091
  source "${env_file}"
  set +a
  if [[ "${API_SERVER_ENABLED:-false}" == "true" && -z "${API_SERVER_KEY:-}" ]]; then
    note "API_SERVER_ENABLED=true requires API_SERVER_KEY"
  else
    ok "API server gate"
  fi
fi

if git rev-parse --is-inside-work-tree >/dev/null 2>&1; then
  if git ls-files --error-unmatch .env secrets/hermes.env >/dev/null 2>&1; then
    note "a secret env file is tracked by git"
  else
    ok "secret env files are not tracked"
  fi
fi

if [[ "${fail}" -ne 0 ]]; then
  exit 1
fi
echo "preflight passed"
