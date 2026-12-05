#!/usr/bin/env bash
# Pull named secrets from OCI Vault with the instance principal.
# Prints names and statuses only. Does not print secret values.
set -euo pipefail
cd "$(dirname "$0")/../.."

if [[ "${MASTER_HERMES_ALLOW_SECRET_FETCH:-}" != "1" ]]; then
  echo "Refusing to fetch secrets. Set MASTER_HERMES_ALLOW_SECRET_FETCH=1 on the Oracle instance."
  exit 2
fi
if ! command -v oci >/dev/null 2>&1; then
  echo "OCI CLI is not installed. Install it on the instance, not in the development agent."
  exit 1
fi

vault_id="${OCI_VAULT_ID:-}"
if [[ -z "${vault_id}" ]]; then
  echo "OCI_VAULT_ID is required. It is the vault OCID, not a secret value."
  exit 2
fi

out="${MASTER_HERMES_ENV_FILE:-secrets/hermes.env}"
umask 077
tmp="$(mktemp)"
trap 'rm -f "${tmp}"' EXIT

# Names only. Add a secret in the vault before adding it here.
names=(
  ECONOMY_PROVIDER
  ECONOMY_MODEL
  STRONG_PROVIDER
  STRONG_MODEL
  SPECIALIST_PROVIDER
  SPECIALIST_MODEL
  OPENAI_COMPATIBLE_BASE_URL
  OPENAI_COMPATIBLE_API_KEY
  API_SERVER_KEY
)

{
  echo "# Generated on the instance from OCI Vault. Do not copy this file back to git."
  echo "API_SERVER_ENABLED=${API_SERVER_ENABLED:-false}"
} > "${tmp}"

auth=(--auth instance_principal)
for name in "${names[@]}"; do
  secret_id="$(oci vault secret list "${auth[@]}" --all \
    --compartment-id "${OCI_COMPARTMENT_ID:?set OCI_COMPARTMENT_ID}" \
    --vault-id "${vault_id}" \
    --name "${name}" \
    --query 'data[0].id' --raw-output 2>/dev/null || true)"
  if [[ -z "${secret_id}" || "${secret_id}" == "null" ]]; then
    echo "missing vault secret ${name}"
    continue
  fi
  bundle="$(oci secrets secret-bundle get "${auth[@]}" --secret-id "${secret_id}" \
    --query 'data."secret-bundle-content".content' --raw-output)"
  value="$(printf '%s' "${bundle}" | base64 -d)"
  printf '%s=%s\n' "${name}" "${value}" >> "${tmp}"
  echo "fetched ${name}"
done

install -m 600 "${tmp}" "${out}"
echo "wrote ${out}"
