#!/bin/bash
# Install cloudflared as a systemd service for the HERDZ tunnel.
#
# Token tunnels take their ingress from the Cloudflare dashboard, not from
# this file. The dashboard route must be:
#   herdz.diogolean.com  ->  HTTP  ->  127.0.0.1:9120
#
# The token is read from CLOUDFLARE_TUNNEL_TOKEN or from an existing
# EnvironmentFile. It is never printed and never placed on the command line.
# Do not run this on the Omni-Engine host (10.0.0.30).

set -euo pipefail
umask 077

if command -v ip >/dev/null 2>&1; then
  if ip -4 -o addr show | awk '{print $4}' | cut -d/ -f1 | grep -qx '10.0.0.30'; then
    echo "Refusing to run on the Omni-Engine host." >&2
    exit 3
  fi
fi

SECRETS_DIR="${HERDZ_SECRETS_DIR:-/srv/hermes/secrets}"
ENV_FILE="${SECRETS_DIR}/cloudflared.env"
UNIT_PATH="${HERDZ_UNIT_PATH:-/etc/systemd/system/cloudflared-herdz.service}"
BIN="${HERDZ_CLOUDFLARED_BIN:-/usr/bin/cloudflared}"

mkdir -p "$SECRETS_DIR"
state="$(python3 - "$ENV_FILE" <<'PY'
import os
import sys
from pathlib import Path

path = Path(sys.argv[1])
token = os.environ.get("CLOUDFLARE_TUNNEL_TOKEN", "")
if not token:
    if path.is_file() and path.stat().st_size > 0:
        print("kept")
        raise SystemExit(0)
    print("missing", file=sys.stderr)
    raise SystemExit(2)
if any(char in token for char in "\r\n\x00"):
    print("tunnel token must be a single line", file=sys.stderr)
    raise SystemExit(2)
path.parent.mkdir(parents=True, exist_ok=True)
previous = path.read_text(encoding="utf-8") if path.is_file() else ""
path.write_text("TUNNEL_TOKEN=" + token + "\n", encoding="utf-8")
os.chmod(path, 0o600)
print("unchanged" if previous == path.read_text(encoding="utf-8") else "changed")
PY
)"

if [[ "${HERDZ_SKIP_INSTALL:-}" != "1" ]]; then
  if [[ ! -x "$BIN" ]]; then
    arch="$(uname -m)"
    case "$arch" in
      aarch64|arm64) pkg="cloudflared-linux-arm64.deb" ;;
      x86_64|amd64) pkg="cloudflared-linux-amd64.deb" ;;
      *)
        echo "Unsupported architecture: $arch" >&2
        exit 1
        ;;
    esac
    tmp="$(mktemp --suffix=.deb)"
    curl -fsSL "https://github.com/cloudflare/cloudflared/releases/latest/download/${pkg}" -o "$tmp"
    if [[ "$(id -u)" -eq 0 ]]; then
      dpkg -i "$tmp"
    else
      sudo dpkg -i "$tmp"
    fi
    rm -f "$tmp"
  fi
fi

cat > "$UNIT_PATH" <<EOF
[Unit]
Description=Cloudflare Tunnel for HERDZ
After=network-online.target
Wants=network-online.target

[Service]
Type=notify
EnvironmentFile=${ENV_FILE}
ExecStart=${BIN} tunnel --no-autoupdate --loglevel info run
Restart=on-failure
RestartSec=5s
NoNewPrivileges=true

[Install]
WantedBy=multi-user.target
EOF
chmod 644 "$UNIT_PATH"

echo "cloudflared unit written (${state}). Ingress is herdz.diogolean.com -> http://127.0.0.1:9120 in the Cloudflare dashboard."
echo "Configure the Access application before the hostname is public. See docs/herdz-online.md."

if [[ "${HERDZ_SKIP_SYSTEMCTL:-}" == "1" ]]; then
  exit 0
fi

if [[ "$(id -u)" -eq 0 ]]; then
  systemctl daemon-reload
  systemctl enable cloudflared-herdz.service
  if [[ "$state" == "unchanged" || "$state" == "kept" ]] && systemctl is-active --quiet cloudflared-herdz.service; then
    echo "cloudflared-herdz already running"
    exit 0
  fi
  systemctl restart cloudflared-herdz.service
else
  sudo systemctl daemon-reload
  sudo systemctl enable cloudflared-herdz.service
  if [[ "$state" == "unchanged" || "$state" == "kept" ]] && sudo systemctl is-active --quiet cloudflared-herdz.service; then
    echo "cloudflared-herdz already running"
    exit 0
  fi
  sudo systemctl restart cloudflared-herdz.service
fi
