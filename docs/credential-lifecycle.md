# Credential lifecycle

## Classes

| Class | Examples | Where it lives |
| --- | --- | --- |
| Development | A provider key used to try the CLI | Cursor Cloud Agent environment secret, or a gitignored local `.env` |
| Runtime | The key Hermes uses on the server | OCI Vault secret, projected to `secrets/hermes.env` mode `600` |
| Host access | SSH | Public key installed by cloud-init or OCI OS Login. Private key stays with the operator |
| Instance | OCI API access | Instance principal. No API private key on disk |

Production values are not required to build or test this repository. Do not paste them into an agent chat.

## Create

1. Pick the environment first. Development, staging, and production use different values. The vault object name is `staging-<NAME>` or `production-<NAME>`. Development is not stored in the vault.
2. Create the secret in OCI Vault in a compartment used only by that host.
3. Grant the instance's dynamic group `read secret-bundles` on those secrets and nothing else. Do not grant `manage vaults`.
4. On the instance, set `HERMES_SWARM_ENV` to `staging` or `production` and `HERMES_SWARM_ALLOW_SECRET_FETCH=1`, then run `deploy/oracle/fetch-secrets.sh`. The script writes `secrets/hermes.env` and prints names, not values. It refuses to run in Cursor Cloud.

Development keys, when a specific integration needs them, go into Cursor's environment secret store or a gitignored `.env`. The cloud agent is not granted the Oracle vault. The full procedure is [secrets.md](secrets.md).

## Use

Compose is started with `--env-file secrets/hermes.env`. Hermes profile keys stay in that profile's `.env` inside the data volume, which is the file `hermes backup` will include. That is another reason the backup zip is a secret.

The router never writes `OPENAI_COMPATIBLE_API_KEY` into YAML. A custom provider still needs `OPENAI_API_KEY` in the Hermes environment. Copy it on the host, from the vault file, without printing it.

## Rotate

1. Create a new secret version in the vault.
2. Run the fetch script again. It replaces `secrets/hermes.env`.
3. `docker compose up -d` so the containers read the new file.
4. Disable the previous secret version after the gateway is healthy.
5. For a key that lived only in a profile `.env`, replace that file on the volume and restart the gateway. Then revoke the old key at the provider.

## Revoke

If a key is exposed, revoke it at the provider before anything else. Then remove the vault version, rewrite the env file, and restart. If it reached git, follow the GitHub exposed-secret process and enable push protection.

SSH keys are revoked by removing the public key from the instance and from cloud-init metadata. Deleting the private key from a laptop does not remove it from the instance.

## What not to do

- Do not bake secrets into the image, the Compose file, or GitHub Actions secrets for production inference keys. Actions secrets would be available to CI, which does not need them.
- Do not use a tenancy administrator API key on the instance.
- Do not commit `secrets/hermes.env`, a backup zip, or `~/.hermes/.env`.
