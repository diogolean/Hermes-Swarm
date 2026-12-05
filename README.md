# Hermes Swarm

Starting point for Hermes-Swarm, an autonomous AI agent infrastructure project powered by [Hermes Agent](https://github.com/NousResearch/hermes-agent).

This repository does not define an application build yet. `hermes verify` reports `no-recipe` until a build, test, or start manifest exists.

## Development environment

The Cloud Agent environment installs the Hermes Agent CLI from the official stable channel. The install is non-interactive and idempotent. It does not deploy to Oracle Cloud and does not read or write API keys, passwords, or SSH keys.

Run the same setup locally:

```bash
set -euo pipefail
export DEBIAN_FRONTEND=noninteractive
if command -v apt-get >/dev/null 2>&1; then
  sudo apt-get update
  sudo apt-get install -y --no-install-recommends ca-certificates curl git tar coreutils libatomic1
fi
curl -fsSL https://hermes-agent.nousresearch.com/install.sh -o /tmp/hermes-install.sh
bash /tmp/hermes-install.sh --non-interactive --skip-browser --skip-computer-use
sudo ln -sfn "$HOME/.local/bin/hermes" /usr/local/bin/hermes
```

The installer clones Hermes Agent under `~/.hermes/hermes-agent` and puts `hermes` on `PATH` through `~/.local/bin`. The symlink above also exposes it at `/usr/local/bin/hermes`. Browser automation and the computer-use driver are left out; install them later with `hermes pm install chromium` and `hermes pm install cua-driver` when a task needs them.

## Check the toolchain

```bash
hermes --version
hermes doctor
hermes kanban boards list
```

`hermes doctor` reports a missing model API key until you configure a provider with `hermes model`. Keep provider credentials outside this repository.

The local dashboard binds to loopback only:

```bash
hermes dashboard --host 127.0.0.1 --port 9119 --no-open
```

Oracle Cloud deployment is not part of this environment.
