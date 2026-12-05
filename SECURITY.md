# Security

Hermes Swarm is secure only when the host, Hermes, and the secret store are. This file is the policy. The three environments and the later configuration steps are in [docs/secrets.md](docs/secrets.md). The lifecycle steps are in [docs/credential-lifecycle.md](docs/credential-lifecycle.md).

## Rules

- No production credential belongs in git, in a Docker image, in a workflow log, or in a chat transcript.
- `.env`, `secrets/hermes.env`, private keys, certificates, and `auth.json` are gitignored. `secrets/inventory.yaml` is tracked and contains names only.
- `.env.example` and `secrets/hermes.env.example` contain empty secret values.
- Profile `config.yaml` files do not contain API keys. The renderer writes provider and model only, and only into `var/rendered-profiles/`.
- The router log redacts credential-shaped strings. Do not point `ROUTER_LOG_PATH` at a committed path.
- Profile approvals use `manual`. Cron, single-query, and unattended surfaces deny dangerous commands.
- Research and general profiles do not get a shell. Developer does, with manual approval.
- Compose does not mount the Docker socket and does not publish ports on `0.0.0.0`.
- The dashboard command binds `0.0.0.0` inside the network namespace. Hermes requires authentication for that bind. Set it with `hermes dashboard password` before the port is reachable beyond the host.
- The API server stays off until `API_SERVER_ENABLED=true` and `API_SERVER_KEY` is non-empty. `deploy/oracle/preflight.sh` rejects the unsafe combination.
- Deploy and secret-fetch scripts exit before acting unless their opt-in variables are set. Deploy also exits when `GITHUB_ACTIONS` or `CI` is set. Fetch exits in Cursor Cloud, and it exits unless `HERMES_SWARM_ENV` is `staging` or `production`.
- Error text and the router log pass through redaction. A configured secret value is removed as well as credential-shaped patterns.

## Development, staging, and production

| | Development | Staging and production |
| --- | --- | --- |
| Where | Cursor Cloud, or a local Windows/Linux checkout | Separate Oracle Linux instances |
| Secrets | Cursor Environment Secret, or a gitignored `.env` | OCI Vault, read with the instance principal. Object names are `staging-<NAME>` and `production-<NAME>` |
| Hermes home | The existing `~/.hermes` or a directory you pass as `HERMES_HOME` | The `hermes-data` volume |
| Who can deploy | Nobody from CI or from Cursor Cloud | An operator on that instance, after preflight |

Do not copy the development `.env` onto the instance. Do not put the instance's vault secrets into Cursor Cloud.

## GitHub

CI has `contents: read` and runs the unit tests plus `hermes-swarm secret-scan`.

Enable GitHub secret scanning and push protection on the repository. This change cannot turn those settings on. Secret scanning is the backstop for credentials the local scanner does not know.

## Reporting

If a credential reaches git, revoke it at the provider, rewrite it in the vault, and remove it from history with the GitHub procedure for exposed secrets. Do not open a pull request whose diff contains the value.
