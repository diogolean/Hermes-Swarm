# Secrets

Hermes Swarm keeps three credential sets apart. A name can exist in more than one environment. The value does not.

| Environment | Where it runs | Where the value lives |
| --- | --- | --- |
| development | Cursor Cloud, or a Windows or Linux checkout | Cursor Environment Secret, or a gitignored `.env` |
| staging | Oracle Cloud instance | OCI Vault secret named `staging-<NAME>` |
| production | A different Oracle Cloud instance | OCI Vault secret named `production-<NAME>` |

The inventory of names, purposes, environments, and permissions is [secrets/inventory.yaml](../secrets/inventory.yaml). It contains no values. Provider credential names from the Hermes catalog are included when you run `python -m hermes_swarm secrets inventory`.

Nothing in the current development phase needs a credential. `python -m hermes_swarm secrets check` passes with every secret unset, as long as the API server is off and no slot selects a provider.

## Cursor Cloud development

Cursor injects an Environment Secret into the agent process. The names that were injected are listed in `CLOUD_AGENT_INJECTED_SECRET_NAMES`. The value is the process environment variable of the same name. `hermes-swarm secrets availability DEEPSEEK_API_KEY` reports whether that name is present and injected. It does not print the value.

Use a Cursor Environment Secret only when a specific development or test integration needs that variable. Leave it unset otherwise.

`DEEPSEEK_API_KEY` is the development credential for the initial DeepSeek provider. It is not an Oracle or production secret. Do not copy it into a vault, a file, or a log.

- Do not request a production or staging credential for this environment.
- Do not print, log, commit, or paste a secret value into chat.
- Do not assume a secret is present. The check command reports the missing name.
- `CURSOR_AGENT` marks the process as Cursor Cloud. Staging and production are refused, including when `HERMES_SWARM_RUNTIME` is set to `oracle` in an attempt to read the vault.
- `deploy/oracle/fetch-secrets.sh` exits before it looks for the OCI CLI when `CURSOR_AGENT` is set.

## Local Windows or Linux development

1. Copy `.env.example` to `.env`. The example lists every control-plane variable and every provider variable from `runtime/providers.json`. Secret assignments are empty.
2. Fill only the development value you need. Use the provider's own model id. Do not reuse a staging or production value.
3. `.env` is gitignored. So are `secrets/hermes.env`, private keys, certificates (`*.pem`, `*.key`, `*.crt`, `*.cer`, `*.p8`, `*.p12`, `*.pfx`), `auth.json`, and `credentials.json`.
4. A non-empty process environment wins over `.env`, so a shell export is not replaced by a blank line in the file.
5. Run `python -m hermes_swarm secrets check`. A missing required name is printed with the environment and where to set it. The value is not printed.

PowerShell:

```powershell
Copy-Item .env.example .env
py -3.11 -m hermes_swarm secrets check
```

## Oracle staging and production

OCI Vault is the production secrets manager. The instance uses an instance principal. Do not put an OCI API private key on the host, in the image, or in the repository.

Create a dynamic group for the instance and grant it `read secret-bundle` on the secrets for that one environment. Do not grant `manage vaults`. Use a separate compartment, or at least a separate set of secret objects, for staging and production.

Secret object names are prefixed:

- `staging-API_SERVER_KEY`
- `production-API_SERVER_KEY`

The same prefix is used for the other vault names printed by `python -m hermes_swarm secrets vault-names`. Add a provider credential, such as `production-OPENROUTER_API_KEY`, only for the provider that environment uses. List those extra names, without values, in `HERMES_SWARM_PROVIDER_SECRETS`.

On the instance, after the CLI and this package are installed:

```bash
export HERMES_SWARM_ENV=production
export HERMES_SWARM_RUNTIME=oracle
export OCI_VAULT_ID=ocid1.vault.oc1.example
export OCI_COMPARTMENT_ID=ocid1.compartment.oc1.example
export HERMES_SWARM_ALLOW_SECRET_FETCH=1
deploy/oracle/fetch-secrets.sh
```

The script writes `secrets/hermes.env` mode `600`, prints names, and refuses to replace the file when `secrets check` fails. It does not run from Cursor Cloud, from CI, or without the opt-in. This repository has not executed it against Oracle.

`OCI_VAULT_ID` and `OCI_COMPARTMENT_ID` are identifiers. `secrets check` requires them for staging and production and does not require them for development.

## Rotation

1. Create a new secret version in the vault for that environment's object.
2. Run `deploy/oracle/fetch-secrets.sh` again. It replaces `secrets/hermes.env`.
3. Recreate the containers so they read the new file: `docker compose --env-file secrets/hermes.env up -d`.
4. Confirm the gateway is healthy, then disable the previous secret version.
5. Revoke the old credential at the provider.

A profile `.env` inside the Hermes data volume is a separate copy. Replace it on the volume and restart the gateway, then revoke the old provider key.

## Revocation

Revoke the credential at the provider first. Then delete or disable the vault version, run the fetch script, and restart. If a value reached git, follow the GitHub exposed-secret process and turn on push protection. Do not open a pull request that contains the value.

Remove an SSH public key from the instance and from cloud-init metadata. Deleting the private key from a laptop does not remove it from the instance.

## Logs and tests

`hermes_swarm.redact` strips credential-shaped text and any configured secret value of 8 characters or more before an error is printed. The router log uses the same helper. Automated tests construct fake values at runtime. They do not contain real credentials.

## What is left for later

No credential is requested in this development phase. When one is needed:

1. Choose the environment. Development never receives a staging or production value.
2. Create the value in the source from the table above.
3. Run `python -m hermes_swarm secrets check` and confirm it prints the name under `configured` and does not print the value.
4. Leave the fetch and deploy scripts unrun until the Oracle host exists. Do not copy the generated env file back into Cursor Cloud.
