# Installation

## Development machine

Requirements: Python 3.11+, git, and the official Hermes Agent.

The Cursor Cloud environment used for the first build already had Hermes Agent v0.23.6. Keep that install.

```bash
git clone https://github.com/diogolean/hermes-swarm.git
cd hermes-swarm
bash scripts/dev-install.sh
bash scripts/verify-runtime.sh
python -m pytest
python -m master_hermes doctor
```

If `hermes` is missing, install it from the official instructions:

https://hermes-agent.nousresearch.com/docs/getting-started/installation

Linux and macOS:

```bash
curl -fsSL https://hermes-agent.nousresearch.com/install.sh | bash
```

`scripts/dev-install.sh` runs that installer only when `MASTER_HERMES_INSTALL_RUNTIME=1`.

Copy `.env.example` to `.env` and leave the secret fields empty until you have real values. Cursor Cloud Agent environment secrets are the right place for development keys. Do not put Oracle production keys there.

## Profiles

Profiles install into a Hermes home. Use a throwaway home until you mean to change the default one.

```bash
export HERMES_HOME="${PWD}/.hermes-home"
export MASTER_HERMES_INSTALL_PROFILES=1
bash scripts/install-profiles.sh
```

Then, inside that home, set the provider with `hermes model` or with `master-hermes render` after the slots in `.env` are filled. Rendered profiles land in `var/rendered-profiles/` and are gitignored.

## Docker

Docker is optional for development and required on the future Oracle host. The development environment used here does not have Docker, so the image was not pulled.

```bash
cp secrets/hermes.env.example secrets/hermes.env
chmod 600 secrets/hermes.env
docker compose --env-file secrets/hermes.env up -d
```

See [operations.md](operations.md) before starting the API server.
