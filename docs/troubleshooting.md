# Troubleshooting

## `hermes` is not on PATH

The official install puts the binary in `~/.local/bin`. Open a new shell or add that directory to `PATH`. `scripts/dev-install.sh` will not download Hermes unless `MASTER_HERMES_INSTALL_RUNTIME=1`.

## `doctor` says the version does not match

`runtime/PIN` expects `0.23.6`. A newer Hermes can be newer than this control plane was tested against. Read the Hermes changelog before changing the pin. Do not force the doctor green by deleting the check.

## `route` returns `unconfigured`

The slot for that task has an empty provider or model. Set both environment variables. The command will not substitute a model.

## `route` returns `rejected` and names the provider

The provider id is not in `runtime/providers.json`. Run `python -m master_hermes catalog`. Aliases such as `or` and `claude` are accepted. Invented gateway names are not.

## `custom` is rejected

Set `OPENAI_COMPATIBLE_BASE_URL` to an `http` or `https` URL with no userinfo and no query secret. Hermes then needs `OPENAI_API_KEY` in the profile `.env`.

## `config get` warns about `delegation.worktree_isolation`

Hermes 0.23.6 reads that key in `agent/subagents/config.py`. `hermes config get` still prints a warning because the CLI schema list does not include it. The value in the developer profile is intentional. The other delegation keys used here do not warn.

## Profile install prompts or refuses

Pass `-y`. `scripts/install-profiles.sh` does. It also refuses to run until `MASTER_HERMES_INSTALL_PROFILES=1` and `HERMES_HOME` are both set, so it does not edit `~/.hermes` by surprise.

## Dashboard or API is unreachable

Compose publishes `127.0.0.1` only. From another computer, use an SSH tunnel or Tailscale. Do not switch the publish address to `0.0.0.0` until the dashboard password and the API key exist and the security list allows only the clients you intend.

`hermes dashboard --insecure` does not turn authentication off.

## API health check fails in development

`scripts/healthcheck.sh` fails while the API server is disabled. That is expected. Enable it only with a real `API_SERVER_KEY`.

## Docker is missing

Development can still run the unit tests and the Hermes CLI. Compose is for the host that will run the containers. This development environment has no Docker daemon.

## WAL database errors on a network volume

Set Hermes `database.journal_mode` to `delete` for that volume, or move the volume to local block storage. The shipped profiles leave the Hermes default (`wal`) in place and assume local disk.

## A secret was committed

Revoke it at the issuer. Do not push a follow-up commit that still contains it. Remove it from history and turn on GitHub push protection if it is still off.
