# ADR 005 — Secrets stay out of the repository

Committed examples have empty secret fields. Real files are gitignored. CI scans the tree. Staging and production use different OCI Vault objects, named `staging-<NAME>` and `production-<NAME>`, read with the instance principal into a mode `600` env file on that host.

Development keys, if a specific integration needs one, belong in Cursor Environment Secrets or a gitignored `.env`. Cursor Cloud refuses to load staging or production. The development agent is not granted the vault.

Rejected: GitHub Actions secrets as the production key store, and a default API key or dashboard password in Compose.
