# Operations

These commands assume the checkout is the working directory and Hermes is on `PATH`. They do not deploy to Oracle.

## Health

`scripts/healthcheck.sh` requests `http://127.0.0.1:${HERMES_API_PORT:-8642}/health`.

Until `API_SERVER_ENABLED=true` and a key is set, that request fails. That failure is the expected development state. The Compose healthcheck is narrower: it checks that the `hermes` binary runs and `/opt/data` exists. It does not prove that a model provider is reachable.

`python -m master_hermes doctor` checks the catalog, the profiles, the router environment, the CLI version, and that `.env` is not sitting in the checkout.

## Logs

Hermes writes logs under the active Hermes home. `hermes logs` reads them. Compose uses the json-file driver with a 10 MB rotation and five files. The router log is `var/routing-decisions.jsonl`.

Do not enable debug logging of HTTP headers. Hermes treats provider header values as secrets; the router should not grow a second copy.

## Backups

```bash
bash scripts/backup.sh
```

This calls `hermes backup -o` into `var/backups/` when the CLI is present, and copies the router log beside it. The directory is gitignored. A Hermes backup includes the home's `.env`. Treat the zip as a secret. Do not attach it to an issue.

Restore is opt-in because it overwrites a Hermes home:

```bash
MASTER_HERMES_ALLOW_RESTORE=1 bash scripts/restore.sh /path/to/hermes-backup.zip
```

On Oracle, also snapshot the block volume that holds the Compose volume. The zip and the volume snapshot are two different recovery paths. Test a restore on a copy of the volume before you need it.

## Upgrading Hermes

On a host install, `hermes update` is the official updater. Do not point it at a fork.

For Compose, change the image digest in `docker-compose.yml` and `runtime/PIN` only after you have read the Hermes release notes and run `hermes --version` inside a temporary container. This repository does not float on `:latest` or on the moving `:stable` tag. The recorded digest is the `stable` digest observed on 2026-12-05. A later `stable` push does not change this file until someone updates the pin.

Regenerate `runtime/providers.json` from the new install when provider plugins change. Keep model ids out of that file.

## Stopping

`hermes pause` stops cron and new gateway turns. `hermes resume` lifts it. `docker compose stop` stops the containers and keeps the volume.

## Monitoring

There is no second metrics stack in this repository. Use `hermes monitoring`, `hermes logs`, the Compose healthcheck, and `scripts/healthcheck.sh`. Adding Prometheus or an external APM is future work and is not described as done.
