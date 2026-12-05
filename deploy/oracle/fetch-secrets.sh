#!/usr/bin/env bash
# Pull named secrets from OCI Vault with the instance principal.
# Prints names and statuses only. Does not print secret values.
# Development values are never read from the vault.
# Cursor Cloud is refused so production secrets are not transferred there.
set +x
set -euo pipefail
cd "$(dirname "$0")/../.."

if [[ -n "${CURSOR_AGENT:-}" && "${CURSOR_AGENT}" != "0" ]]; then
  echo "Refusing to fetch vault secrets in Cursor Cloud. Staging and production secrets stay in OCI Vault."
  exit 2
fi
if [[ "${HERMES_SWARM_ALLOW_SECRET_FETCH:-}" != "1" ]]; then
  echo "Refusing to fetch secrets. Set HERMES_SWARM_ALLOW_SECRET_FETCH=1 on the Oracle instance."
  exit 2
fi

environment="${HERMES_SWARM_ENV:-}"
case "${environment}" in
  staging|production) ;;
  *)
    echo "Refusing to fetch. Set HERMES_SWARM_ENV to staging or production. Development secrets are not read from OCI Vault."
    exit 2
    ;;
esac

if ! command -v oci >/dev/null 2>&1; then
  echo "OCI CLI is not installed. Install it on the instance, not in the development agent."
  exit 1
fi
if ! command -v python3 >/dev/null 2>&1; then
  echo "python3 is required to read the secrets inventory."
  exit 1
fi

vault_id="${OCI_VAULT_ID:-}"
if [[ -z "${vault_id}" ]]; then
  echo "OCI_VAULT_ID is required. It is the vault OCID, not a secret value."
  exit 2
fi
compartment_id="${OCI_COMPARTMENT_ID:-}"
if [[ -z "${compartment_id}" ]]; then
  echo "OCI_COMPARTMENT_ID is required. It is the compartment OCID, not a secret value."
  exit 2
fi

case "${API_SERVER_ENABLED:-false}" in
  true|false|1|0|yes|no) api_enabled="${API_SERVER_ENABLED:-false}" ;;
  *)
    echo "API_SERVER_ENABLED must be true or false. The value was not printed."
    exit 2
    ;;
esac

mapfile -t names < <(python3 -m hermes_swarm secrets vault-names)
if [[ -n "${HERMES_SWARM_PROVIDER_SECRETS:-}" ]]; then
  IFS=',' read -r -a extra <<< "${HERMES_SWARM_PROVIDER_SECRETS}"
  for name in "${extra[@]}"; do
    name="${name// /}"
    if [[ ! "${name}" =~ ^[A-Z][A-Z0-9_]*$ ]]; then
      echo "HERMES_SWARM_PROVIDER_SECRETS contains a name that is not an environment variable. The value was not printed."
      exit 2
    fi
    names+=("${name}")
  done
fi

out="${HERMES_SWARM_ENV_FILE:-secrets/hermes.env}"
umask 077
tmp="$(mktemp)"
trap 'rm -f "${tmp}"' EXIT

{
  echo "# Generated on the instance from OCI Vault. Do not copy this file back to git or into Cursor Cloud."
  echo "HERMES_SWARM_ENV=${environment}"
  echo "HERMES_SWARM_RUNTIME=oracle"
  echo "API_SERVER_ENABLED=${api_enabled}"
} > "${tmp}"

auth=(--auth instance_principal)
for name in "${names[@]}"; do
  vault_name="${environment}-${name}"
  secret_id="$(oci vault secret list "${auth[@]}" --all \
    --compartment-id "${compartment_id}" \
    --vault-id "${vault_id}" \
    --name "${vault_name}" \
    --query 'data[0].id' --raw-output 2>/dev/null || true)"
  if [[ -z "${secret_id}" || "${secret_id}" == "null" ]]; then
    echo "not in vault: ${vault_name}"
    continue
  fi
  bundle="$(oci secrets secret-bundle get "${auth[@]}" --secret-id "${secret_id}" \
    --query 'data."secret-bundle-content".content' --raw-output)"
  value="$(printf '%s' "${bundle}" | base64 -d)"
  if [[ "${value}" == *$'\n'* ]]; then
    echo "vault secret ${vault_name} contains a newline. It was not written."
    exit 1
  fi
  printf '%s=%s\n' "${name}" "${value}" >> "${tmp}"
  unset value bundle secret_id
  echo "fetched ${vault_name}"
done

export HERMES_SWARM_RUNTIME=oracle
export HERMES_SWARM_ENV="${environment}"
if ! python3 -m hermes_swarm secrets check --env-file "${tmp}"; then
  echo "secret check failed; ${out} was not replaced"
  exit 1
fi

install -m 600 "${tmp}" "${out}"
echo "wrote ${out}"
