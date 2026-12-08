#!/usr/bin/env bash
# Install only the immutable skill sources declared by skills/manifest.yaml.
set -euo pipefail

root="${HERMES_SWARM_ROOT:-$(cd "$(dirname "$0")/.." && pwd)}"
home="${HERMES_SWARM_HOME:-/srv/hermes}"
manifest="${HERMES_SWARM_SKILLS_MANIFEST:-${root}/skills/manifest.yaml}"
export PYTHONPATH="${root}/src${PYTHONPATH:+:${PYTHONPATH}}"

exec /usr/bin/python3 -m hermes_swarm.cli skills sync \
  --root "${root}" \
  --home "${home}" \
  --manifest "${manifest}"
