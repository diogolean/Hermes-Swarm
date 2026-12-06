# Oracle deployment

This is the procedure for a later host. It was not run. The development agent has no Oracle credentials and must not be given them. The dedicated-VM size, subnet, and IAM policy are in [oci-vm.md](oci-vm.md). `deploy/oracle/bootstrap-ubuntu.sh` prepares Ubuntu 24.04 aarch64 and does not start Hermes.

## Target

One Ubuntu or Oracle Linux instance, Docker Engine, and Docker Compose v2. Instance shape, IP, and ports are not chosen here. The Compose file publishes host ports on `127.0.0.1` with a 2 GB / 1 CPU limit as a starting budget, not as a claim about the instance.

Use a local block volume for the `hermes-data` volume. Hermes stores sessions in SQLite with WAL. Do not put that directory on NFS or File Storage until you switch `database.journal_mode` to `delete` and accept the tradeoff.

## Identity

Create a dynamic group for the instance and a policy that allows `read secret-bundles` in the compartment that holds this stack's vault secrets. Use the instance principal. Do not create a user API key for the instance.

SSH: password authentication off, root login off, one operator user. `deploy/oracle/cloud-init.example.yaml` is a template. Supply the public key through OCI. The private key stays off the instance and out of git.

## First boot

1. Clone this repository on the instance.
2. Install Docker from the OS packages. The cloud-init example installs `docker.io` and `docker-compose-v2` on Ubuntu.
3. Create vault secrets for this environment only. Object names are prefixed: `staging-API_SERVER_KEY` or `production-API_SERVER_KEY`, and the same prefix for every name from `python -m hermes_swarm secrets vault-names`.
4. Fetch them on the instance. This command is refused in Cursor Cloud:

```bash
export HERMES_SWARM_ENV=production
export OCI_VAULT_ID=ocid1.vault.oc1...
export OCI_COMPARTMENT_ID=ocid1.compartment.oc1...
export HERMES_SWARM_ALLOW_SECRET_FETCH=1
bash deploy/oracle/fetch-secrets.sh
```

5. Preflight, then start:

```bash
bash deploy/oracle/preflight.sh
HERMES_SWARM_ALLOW_DEPLOY=1 bash deploy/oracle/deploy.sh
```

`deploy.sh` exits 2 unless `HERMES_SWARM_ALLOW_DEPLOY=1`, and it exits 2 when `CI` or `GITHUB_ACTIONS` is set. Running it twice is `docker compose up -d`, which is the idempotent step.

6. Set the dashboard password inside the data volume before tunneling to port 9119:

```bash
docker compose exec dashboard hermes dashboard password
```

That command is interactive. It is not scripted here, and there is no default password.

7. Leave `API_SERVER_ENABLED=false` until `API_SERVER_KEY` is a real random value stored in the vault. Preflight fails the unsafe combination.

## Network

| Path | Default |
| --- | --- |
| API `8642`, dashboard `9119` | Host loopback only |
| Security list | Do not open those ports to the internet |
| Admin access | SSH on a restricted CIDR, or OCI OS Login, or Tailscale |
| TLS | Optional Caddy profile, also loopback until you edit it |

Tailscale is a host service, not a Compose port. `deploy/oracle/enable-tailscale.sh` reads `TS_AUTHKEY` from `/srv/hermes/secrets/ts-authkey` and runs `tailscale up --hostname hermes-swarm`, then `tailscale serve --bg --yes` to `127.0.0.1:9119`. That publishes HTTPS only on the tailnet MagicDNS name. It does not open a public port and it does not enable Funnel. The script does nothing until the key file exists. Do not commit the auth key. Serve also requires the tailnet admin to enable the feature once.

The edge file is:

```bash
docker compose -f docker-compose.yml -f docker-compose.edge.yml --profile edge up -d
```

Caddy proxies HTTP to `dashboard:9119`. It does not request a public certificate. To serve a name you control, replace the site address in `docker/Caddyfile` and publish port 443 on the address your security list allows. That edit is an operator change, not the default.

## Resource limits

`HERMES_MEMORY_LIMIT` and `HERMES_CPU_LIMIT` default to `2g` and `1.0`. Raise them in `secrets/hermes.env` to match the instance you actually created. `pids_limit` is 512. The official image's s6 init was not re-run under extra capability drops, so `no-new-privileges` is not set.

## Recovery

See [operations.md](operations.md). Snapshot the block volume on a schedule you choose in OCI. Keep Hermes zip backups on a second volume or an Object Storage bucket with a short retention and no public access. The upload step is not scripted, because it needs a bucket OCID and a policy this repository does not assume.

## What remains manual

- Creating the instance, VCN, volume, vault, and dynamic group.
- Choosing a model provider and putting its key in the vault.
- Setting the dashboard password.
- Opening any public port.
- Enabling GitHub secret scanning on the repository.
