#!/usr/bin/env bash
# Install the HERDZ host watchdog timer. Does not restart the panel or gateway.
set -euo pipefail

if [[ "${HERMES_SWARM_ALLOW_WATCHDOG:-}" != "1" ]]; then
  echo "Refusing to install the watchdog without HERMES_SWARM_ALLOW_WATCHDOG=1" >&2
  exit 2
fi
if [[ -n "${CI:-}" || -n "${GITHUB_ACTIONS:-}" || -n "${CURSOR_AGENT:-}" ]]; then
  echo "Refusing to install the watchdog in CI or Cursor Cloud" >&2
  exit 2
fi

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
ROOT="${HERMES_SWARM_ROOT:-$(cd "${SCRIPT_DIR}/../.." && pwd)}"
STAMP="$(date -u +%Y%m%dT%H%M%SZ)"
BACKUP="${ROOT}/backups/${STAMP}-watchdog"
mkdir -p "${BACKUP}" /srv/hermes/swarm-bot

if [[ -f /etc/systemd/system/herdz-watchdog.service ]]; then
  cp -a /etc/systemd/system/herdz-watchdog.service "${BACKUP}/"
fi
if [[ -f /etc/systemd/system/herdz-watchdog.timer ]]; then
  cp -a /etc/systemd/system/herdz-watchdog.timer "${BACKUP}/"
fi
if [[ -f /srv/hermes/swarm-bot/health-status.json ]]; then
  cp -a /srv/hermes/swarm-bot/health-status.json "${BACKUP}/"
fi

sed "s|__HERMES_SWARM_ROOT__|${ROOT}|g" "${ROOT}/deploy/oracle/herdz-watchdog.service" > /etc/systemd/system/herdz-watchdog.service
chmod 0644 /etc/systemd/system/herdz-watchdog.service
install -m 0644 "${ROOT}/deploy/oracle/herdz-watchdog.timer" /etc/systemd/system/herdz-watchdog.timer
chmod 0755 "${ROOT}/deploy/oracle/herdz-watchdog.py" "${ROOT}/deploy/oracle/herdz-repair.py"
systemctl daemon-reload
systemctl enable --now herdz-watchdog.timer
systemctl start herdz-watchdog.service || true
echo "Watchdog timer installed. Backup: ${BACKUP}"
echo "Panel and gateway were not restarted."
