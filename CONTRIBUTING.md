# Contributing

## Setup

Python 3.11 or newer and the official Hermes CLI.

```bash
python3 -m pip install -e ".[dev]"
python -m pytest
python -m master_hermes secret-scan
bash scripts/verify-runtime.sh
```

`scripts/dev-install.sh` installs this package and reuses `hermes` when it is already on `PATH`. It downloads the official installer only when `MASTER_HERMES_INSTALL_RUNTIME=1`.

## Changes

- Keep Hermes as the runtime. Add policy, profiles, and glue in this repository.
- Do not put a real model id in `profiles/*/config.yaml`. Operators set slots in the environment.
- New provider names have to exist in the installed Hermes registry. Refresh `runtime/providers.json` from that registry and record the Hermes version in `runtime/PIN`. Do not add a provider this install does not list.
- Profile toolset names must be Hermes toolset names. `tests/test_profiles.py` lists the ones these profiles use.
- Do not weaken `approvals.mode`, the secret scanner, or the deploy opt-in to make a test pass.
- Shell scripts in `scripts/` and `deploy/` should fail closed.

## Checks

GitHub Actions runs pytest and the secret scan on Ubuntu with Python 3.12. It does not require the Hermes CLI, because the hosted runner does not have it. `scripts/verify-runtime.sh` exits 0 with a skip message in that case.

A machine that is supposed to have Hermes should run:

```bash
MASTER_HERMES_REQUIRE_RUNTIME=1 bash scripts/verify-runtime.sh
```

## Profiles

Install only into an explicit home:

```bash
export HERMES_HOME=/tmp/master-hermes-home
export MASTER_HERMES_INSTALL_PROFILES=1
bash scripts/install-profiles.sh
```

That command mutates `HERMES_HOME`. Do not point it at a home you are not willing to change.
