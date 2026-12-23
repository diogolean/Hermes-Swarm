#!/usr/bin/env bash
# Prepare a fresh Ubuntu 24.04 aarch64 host for Hermes Swarm.
# Idempotent. Does not start Hermes, does not call OCI, and does not write a secret value.
set +x
set -euo pipefail

if [[ -n "${CURSOR_AGENT:-}" && "${CURSOR_AGENT}" != "0" ]]; then
  echo "Refusing to bootstrap in Cursor Cloud. Run this on the Ubuntu VM."
  exit 2
fi
if [[ -n "${GITHUB_ACTIONS:-}" || -n "${CI:-}" ]]; then
  echo "Refusing to bootstrap from CI."
  exit 2
fi
if [[ "${HERMES_SWARM_ALLOW_BOOTSTRAP:-}" != "1" ]]; then
  echo "Refusing to bootstrap. Set HERMES_SWARM_ALLOW_BOOTSTRAP=1 on the Ubuntu VM."
  exit 2
fi
if [[ "$(id -u)" -ne 0 ]]; then
  echo "Bootstrap must run as root on the VM."
  exit 1
fi

protected_host="${HERMES_SWARM_PROTECTED_HOST:-10.0.0.30}"
private_cidr="${HERMES_SWARM_PRIVATE_CIDR:-10.0.0.0/24}"
if ip -4 addr show 2>/dev/null | grep -F -q "inet ${protected_host}/"; then
  echo "Refusing to bootstrap the protected host at ${protected_host}."
  exit 2
fi

arch="$(uname -m)"
case "${arch}" in
  aarch64|arm64) ;;
  *)
    echo "This bootstrap is for aarch64. Found ${arch}."
    exit 1
    ;;
esac
if [[ ! -r /etc/os-release ]]; then
  echo "Cannot read /etc/os-release."
  exit 1
fi
# shellcheck disable=SC1091
. /etc/os-release
if [[ "${ID:-}" != "ubuntu" || "${VERSION_ID:-}" != "24.04" ]]; then
  echo "This bootstrap is for Ubuntu 24.04. Found ${ID:-unknown} ${VERSION_ID:-unknown}."
  exit 1
fi

if [[ -n "${HERMES_SSH_PUBLIC_KEY:-}" && "${HERMES_SSH_PUBLIC_KEY}" == *"PRIVATE KEY"* ]]; then
  echo "HERMES_SSH_PUBLIC_KEY looks like a private key. It was not written."
  exit 2
fi

export DEBIAN_FRONTEND=noninteractive
apt-get update
apt-get install -y --no-install-recommends \
  ca-certificates \
  curl \
  docker-compose-v2 \
  docker.io \
  fail2ban \
  git \
  nodejs \
  npm \
  ufw \
  unattended-upgrades

if ! id hermes >/dev/null 2>&1; then
  useradd --create-home --shell /bin/bash hermes
fi
passwd -l hermes >/dev/null
passwd -l root >/dev/null || true
usermod -aG docker hermes

install -d -m 700 -o hermes -g hermes /home/hermes/.ssh
if [[ -n "${HERMES_SSH_PUBLIC_KEY:-}" ]]; then
  touch /home/hermes/.ssh/authorized_keys
  if ! grep -qxF "${HERMES_SSH_PUBLIC_KEY}" /home/hermes/.ssh/authorized_keys; then
    printf '%s\n' "${HERMES_SSH_PUBLIC_KEY}" >> /home/hermes/.ssh/authorized_keys
  fi
  echo "installed the operator public key for hermes"
fi
chown -R hermes:hermes /home/hermes/.ssh
chmod 700 /home/hermes/.ssh
if [[ -f /home/hermes/.ssh/authorized_keys ]]; then
  chmod 600 /home/hermes/.ssh/authorized_keys
fi

install -d -m 755 /etc/ssh/sshd_config.d
admin_user="${SUDO_USER:-ubuntu}"
if [[ "${admin_user}" == "root" || -z "${admin_user}" ]]; then
  admin_user="ubuntu"
fi
if [[ "${admin_user}" == "hermes" ]]; then
  allow_users="hermes"
else
  allow_users="${admin_user} hermes"
fi
cat > /etc/ssh/sshd_config.d/hermes-swarm.conf << EOF
PasswordAuthentication no
KbdInteractiveAuthentication no
PermitRootLogin no
AllowUsers ${allow_users}
EOF
systemctl reload ssh || systemctl reload sshd

install -d -m 755 /etc/fail2ban/jail.d
cat > /etc/fail2ban/jail.d/hermes-swarm.local << 'EOF'
[sshd]
enabled = true
port = ssh
backend = systemd
EOF
systemctl enable --now fail2ban
systemctl restart fail2ban

ufw default deny incoming
ufw default allow outgoing
ufw allow 22/tcp comment hermes-swarm-ssh
ufw allow from "${private_cidr}" comment hermes-swarm-private
ufw --force enable

install -d -m 755 /etc/docker
daemon_json='{"log-driver":"json-file","log-opts":{"max-size":"10m","max-file":"5"}}'
if [[ ! -f /etc/docker/daemon.json ]]; then
  printf '%s\n' "${daemon_json}" > /etc/docker/daemon.json
  systemctl restart docker
else
  current="$(tr -d '[:space:]' < /etc/docker/daemon.json)"
  wanted="$(printf '%s' "${daemon_json}" | tr -d '[:space:]')"
  if [[ "${current}" != "${wanted}" ]]; then
    echo "leaving existing /etc/docker/daemon.json"
  fi
fi
systemctl enable --now docker

install -d -m 755 /etc/systemd/journald.conf.d
journal_conf='/etc/systemd/journald.conf.d/hermes-swarm.conf'
cat > "${journal_conf}.new" << 'EOF'
[Journal]
SystemMaxUse=200M
EOF
if [[ ! -f "${journal_conf}" ]] || ! cmp -s "${journal_conf}.new" "${journal_conf}"; then
  mv "${journal_conf}.new" "${journal_conf}"
  systemctl restart systemd-journald
else
  rm -f "${journal_conf}.new"
fi

install -d -m 700 -o root -g root /srv/hermes /srv/hermes/secrets
env_file=/srv/hermes/secrets/hermes.env
if [[ ! -f "${env_file}" ]]; then
  printf '%s\n' '# Root-only Hermes env file. Set DEEPSEEK_API_KEY on this host. Do not commit this file.' > "${env_file}"
fi
chown root:root "${env_file}"
chmod 600 "${env_file}"

echo "bootstrap complete. Hermes was not started."
echo "persistence: /srv/hermes"
echo "env file: ${env_file} (mode 600, value not printed)"
if systemctl is-active --quiet docker && systemctl is-active --quiet fail2ban && ufw status | grep -q 'Status: active'; then
  echo "health: docker, fail2ban, and ufw are active"
else
  echo "health: a required host service is not active"
  exit 1
fi
