#!/usr/bin/env bash
# Check the VM compose file and, when present, the local Hermes binary.
# Does not read secret files, does not start containers, and does not call OCI.
set +x
set -euo pipefail
cd "$(dirname "$0")/../.."

compose="deploy/oracle/docker-compose.yml"
if [[ ! -f "${compose}" ]]; then
  echo "missing ${compose}"
  exit 1
fi

python3 - "${compose}" << 'PY'
import sys
from pathlib import Path

import yaml

path = Path(sys.argv[1])
text = path.read_text(encoding="utf-8")
for forbidden in ("docker.sock", "privileged:", "DEEPSEEK_API_KEY", "sk-"):
    if forbidden in text:
        sys.exit(f"compose contains {forbidden}")
compose = yaml.safe_load(text)
gateway = compose["services"]["gateway"]
dashboard = compose["services"]["dashboard"]
digest = "sha256:0baca7f8fc79c3cac0b06d3537e8d2e98b5ee1283f2d7d73a763d42cabfa579b"
if digest not in gateway["image"] or gateway["image"] != dashboard["image"]:
    sys.exit("official image digest is not pinned on both services")
if gateway["restart"] != "unless-stopped" or dashboard["restart"] != "unless-stopped":
    sys.exit("restart policy is not unless-stopped")
if gateway["volumes"] != ["/srv/hermes:/opt/data"] or dashboard["volumes"] != ["/srv/hermes:/opt/data"]:
    sys.exit("persistence must be the host directory /srv/hermes")
for service in (gateway, dashboard):
    for port in service["ports"]:
        if not str(port).startswith("127.0.0.1:"):
            sys.exit(f"port is not loopback-only: {port}")
health = dashboard.get("environment", {}).get("GATEWAY_HEALTH_URL")
if health != "http://gateway:8642/health":
    sys.exit("dashboard is missing the compose-network gateway health URL")
print("ok compose")
PY

if command -v hermes >/dev/null 2>&1; then
  version="$(hermes --version)"
  echo "ok hermes ${version}"
elif [[ "${HERMES_SWARM_REQUIRE_RUNTIME:-}" == "1" ]]; then
  echo "hermes is not on PATH"
  exit 1
else
  echo "hermes is not on PATH; version check skipped"
fi

echo "validate passed"
