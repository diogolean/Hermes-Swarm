# ADR 005 — Secrets stay out of the repository

Committed examples have empty secret fields. Real files are gitignored. CI scans the tree. Production secrets are OCI Vault secrets read with the instance principal into a mode `600` env file on the host.

Development keys, if any, belong in Cursor Cloud Agent environment secrets. The development agent is not granted the production vault.

Rejected: GitHub Actions secrets as the production key store, and a default API key or dashboard password in Compose.
