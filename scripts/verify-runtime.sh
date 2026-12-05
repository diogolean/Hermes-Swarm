#!/usr/bin/env bash
# Confirm the official Hermes CLI. Missing CLI is an error only when required.
set -euo pipefail
cd "$(dirname "$0")/.."

expected="$(awk -F': ' '/^version:/ {print $2; exit}' runtime/PIN)"
if ! command -v hermes >/dev/null 2>&1; then
  echo "hermes is not on PATH (expected ${expected})."
  if [[ "${MASTER_HERMES_REQUIRE_RUNTIME:-}" == "1" ]]; then
    exit 1
  fi
  echo "Skipped. Set MASTER_HERMES_REQUIRE_RUNTIME=1 on a machine that should already have Hermes."
  exit 0
fi

version="$(hermes --version)"
printf '%s\n' "${version}" | head -n 1
if ! grep -q "${expected}" <<<"${version}"; then
  echo "Hermes version does not contain ${expected}."
  exit 1
fi
echo "Hermes ${expected} is available."
