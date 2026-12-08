#!/usr/bin/env bash
# Idempotent compose up for a future Oracle host.
# This script returns before doing anything unless the operator opts in.
set -euo pipefail
cd "$(dirname "$0")/../.."

if [[ "${HERMES_SWARM_ALLOW_DEPLOY:-}" != "1" ]]; then
  echo "Refusing to deploy. Oracle deployment is prepared, not executed."
  echo "On the instance, after preflight: HERMES_SWARM_ALLOW_DEPLOY=1 deploy/oracle/deploy.sh"
  exit 2
fi
if [[ -n "${GITHUB_ACTIONS:-}" || -n "${CI:-}" ]]; then
  echo "Refusing to deploy from CI."
  exit 2
fi

bash deploy/oracle/preflight.sh
bash scripts/skills-sync.sh
env_file="${HERMES_SWARM_ENV_FILE:-secrets/hermes.env}"
docker compose --env-file "${env_file}" up -d --remove-orphans
docker compose ps
