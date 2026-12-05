#!/usr/bin/env bash
# Install Master Hermes Python tools. Reuse an existing Hermes CLI.
set -euo pipefail
cd "$(dirname "$0")/.."

python3 -m pip install --user -e ".[dev]"

if command -v hermes >/dev/null 2>&1; then
  echo "Reusing Hermes CLI: $(hermes --version | head -n 1)"
  exit 0
fi

echo "Hermes CLI is not on PATH."
echo "Install the official runtime from https://hermes-agent.nousresearch.com/docs/getting-started/installation"
echo "This script does not download it unless MASTER_HERMES_INSTALL_RUNTIME=1."
if [[ "${MASTER_HERMES_INSTALL_RUNTIME:-}" != "1" ]]; then
  exit 1
fi
curl -fsSL https://hermes-agent.nousresearch.com/install.sh | bash
export PATH="${HOME}/.local/bin:${PATH}"
hermes --version | head -n 1
