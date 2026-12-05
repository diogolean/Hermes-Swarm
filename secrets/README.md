# Secrets

`hermes.env.example` lists the variables Compose interpolates.

The real file is `secrets/hermes.env`. It is gitignored. Create it on the machine that runs Compose. On Oracle Cloud, generate it from OCI Vault with `deploy/oracle/fetch-secrets.sh` instead of copying production values into the development environment.

Do not put SSH private keys or OCI API private keys in this directory.
