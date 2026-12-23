# Backups

`scripts/backup.sh` writes into `var/backups/`, which is gitignored.

- When `hermes` is on `PATH`, it runs `hermes backup --output` for the active Hermes home.
- It copies `var/routing-decisions.jsonl` when that file exists.

A Hermes backup contains `.env` and session text. Store it like a secret.

`scripts/restore.sh` calls `hermes import` only when `HERMES_SWARM_ALLOW_RESTORE=1`.

On Oracle, snapshot the block volume that holds `hermes-data` as well. That snapshot is not created by these scripts.

`hermes backup -q` writes a snapshot of the root home. On Hermes 0.23.6 that snapshot did not include `profiles/<name>/state.db`, which is where a named profile stores sessions. `scripts/backup.sh` therefore also archives `profiles/` and excludes `.env` and `cache/`. It refuses the default `~/.hermes` home.

The isolated development home was backed up this way. The default Hermes home was not.
