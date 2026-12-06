# Secrets

`inventory.yaml` lists control-plane variable names, purposes, environments, and permissions. It has no values.

`hermes.env.example` lists the variables Compose interpolates. The full template for a local shell is `../.env.example`.

The real file is `secrets/hermes.env`. It is gitignored. On Oracle Cloud, generate a staging or production copy from OCI Vault with `deploy/oracle/fetch-secrets.sh`. Do not copy that file into Cursor Cloud.

The procedure is [docs/secrets.md](../docs/secrets.md). Do not put SSH private keys or OCI API private keys in this directory.
