# Infrastructure coordination

Grokbot owns the Oracle VM. This repository does not create, start, or resize it, and it does not change the Omni-Engine host.

No separate Grokbot thread was available from this development environment. The requirements below are the software side of the handoff already recorded in [oci-vm.md](oci-vm.md).

## What the VM must provide

- Ubuntu 24.04 aarch64, Docker Engine, and the Compose v2 plugin. `deploy/oracle/bootstrap-ubuntu.sh` installs those and does not start Hermes.
- A directory at `/srv/hermes`, mounted by `deploy/oracle/docker-compose.yml` at `/opt/data`.
- Gateway `8642` and dashboard `9119` published on the host loopback only.
- Private reachability toward Omni. The subnet and the protected host address are `HERMES_SWARM_PRIVATE_CIDR` (default `10.0.0.0/24`) and `HERMES_SWARM_PROTECTED_HOST` (default `10.0.0.30`). The bootstrap refuses to run on the protected host.
- `DEEPSEEK_API_KEY` in `/srv/hermes/secrets/hermes.env`, mode `600`, owned by root. The compose file does not contain the value.

## What is verified here

- Hermes Agent v0.23.6 accepts `--provider deepseek` and `-m deepseek-flash` or `deepseek-v4-pro`.
- The pinned image digest lists `linux/arm64` and `linux/amd64`. The arm64 image was pulled on the VM. Docker is not installed in this development environment.
- `hermes dashboard --host 127.0.0.1 --port 9119` answered HTTP 200 on loopback. `/api/sessions` and `/api/config` answered 401.

## Instance

`hermes-swarm` exists in `sa-saopaulo-1`: 2 OCPU, 12 GB, 100 GB boot, Ubuntu 24.04.5 aarch64, public `163.176.215.116`, private `10.0.0.115`. The security list allows TCP 22 and ICMP. Bootstrap from commit `caf05d4` completed, and the official agent Compose is up. The gateway container is healthy on `127.0.0.1:8642`. The dashboard is healthy on `127.0.0.1:9119` after a password hash was set. Tailscale is joined as `hermes-swarm` (`https://hermes-swarm.tail4bd83a.ts.net`); Serve is not enabled on the tailnet yet. Telegram polling is on for one allowed user. The group chat id is still unknown. A TCP connect to `10.0.0.30:22` succeeded. No other traffic was sent to that host. The swarm router was not deployed.
