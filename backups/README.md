# Backups

`scripts/backup.sh` writes into `var/backups/`, which is gitignored.

- When `hermes` is on `PATH`, it runs `hermes backup --output` for the active Hermes home.
- It copies `var/routing-decisions.jsonl` when that file exists.

A Hermes backup contains `.env` and session text. Store it like a secret.

`scripts/restore.sh` calls `hermes import` only when `MASTER_HERMES_ALLOW_RESTORE=1`.

On Oracle, snapshot the block volume that holds `hermes-data` as well. That snapshot is not created by these scripts.

Neither script was executed in the development environment. Backing up the existing Hermes home would have copied its credentials into this workspace.
