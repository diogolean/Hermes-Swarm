# Dedicated Hermes VM

The instance exists. It was not created by this repository. Do not modify the Omni-Engine VM (`VM.Standard.A1.Flex`, 2 OCPU, 12 GB, private address `10.0.0.30`).

| | hermes-swarm |
| --- | --- |
| Shape | `VM.Standard.A1.Flex` |
| Size | 2 OCPU, 12 GB memory, 100 GB boot |
| Image | Ubuntu 24.04.5 aarch64 |
| Region | `sa-saopaulo-1` |
| Subnet | `10.0.0.0/24` |
| Public address | `163.176.215.116` |
| Private address | `10.0.0.115` |
| Login | `ubuntu`, SSH key only |
| Cost | Free tier |

SSH to `163.176.215.116` was tested by the operator. On 6 December 2026 this environment logged in with `HERMES_VM_HOST`, `HERMES_VM_USER`, and `HERMES_VM_SSH_KEY`, ran `deploy/oracle/bootstrap-ubuntu.sh` from commit `caf05d4`, and started the official Hermes Agent with `docker compose -f deploy/oracle/docker-compose.yml up -d`. The swarm router was not deployed, and `deploy/oracle/deploy.sh` was not used. A TCP connect from this VM to `10.0.0.30:22` succeeded. No other traffic was sent to that host.

## Network

The security list allows only TCP 22 and ICMP. Do not add a public rule for 8642 or 9119. Compose publishes those ports on the host loopback. Private traffic to `10.0.0.30` stays inside the VCN.

## Identity

Create group `hermes-swarm-admins` and one user in that group. Do not use a tenancy administrator.

```text
Allow group hermes-swarm-admins to manage instance-family in compartment hermes-swarm
Allow group hermes-swarm-admins to manage volume-family in compartment hermes-swarm
Allow group hermes-swarm-admins to use virtual-network-family in compartment <vcn-compartment>
```

Replace `<vcn-compartment>` with the compartment that already holds the subnet. `use` lets the instance attach. It does not allow changes to the VCN or to Omni. Add no API key for this user to the instance. Vault reads, when you enable them later, stay on an instance principal in this compartment.

## First login

SSH as `ubuntu` with the dedicated key. Password login and root login are turned off by `deploy/oracle/bootstrap-ubuntu.sh`. The script keeps the invoking sudo user, default `ubuntu`, in `AllowUsers` together with `hermes`, so that login is not removed.

```bash
sudo HERMES_SWARM_ALLOW_BOOTSTRAP=1 HERMES_SSH_PUBLIC_KEY='ssh-ed25519 AAAA... operator' \
  bash deploy/oracle/bootstrap-ubuntu.sh
bash deploy/oracle/validate.sh
```

The bootstrap installs Docker, the Compose plugin, fail2ban, and ufw. ufw allows SSH and `10.0.0.0/24`, and denies other inbound traffic. It creates `/srv/hermes/secrets/hermes.env` mode `600`, owned by root, with no secret value. It does not start Hermes.

After the key exists only on that host, `docker compose -f deploy/oracle/docker-compose.yml up -d` starts the official agent. That command has been run on this instance. It does not deploy the swarm router. `deploy/oracle/deploy.sh` still refuses without `HERMES_SWARM_ALLOW_DEPLOY=1`.

`validate.sh` checks the compose file and `hermes --version` when the binary is installed. It does not read the env file.

The image digest in `deploy/oracle/docker-compose.yml` is the multi-arch manifest `sha256:0baca7f8fc79c3cac0b06d3537e8d2e98b5ee1283f2d7d73a763d42cabfa579b`. It includes `linux/arm64`. Compose restarts with `unless-stopped`. Gateway and dashboard share `/srv/hermes` mounted at `/opt/data`.

## Runtime

Bootstrap finished and left Hermes stopped. The later Compose start pulled `nousresearch/hermes-agent` digest `sha256:0baca7f8fc79c3cac0b06d3537e8d2e98b5ee1283f2d7d73a763d42cabfa579b` for arm64.

`deploy/oracle/validate.sh` on the VM printed:

```text
ok compose
hermes is not on PATH; version check skipped
validate passed
```

The host has no `hermes` binary. Inside the gateway container, `hermes --version` printed `Hermes Agent v0.23.6 (2026.9.24)`. The gateway container is healthy. It listens on `127.0.0.1:8642`. A request to `http://127.0.0.1:8642/` returned HTTP 404.

The dashboard listens on `127.0.0.1:9119` and is healthy. A password hash is stored for username `diogo`. The password file is `/srv/hermes/secrets/dashboard-password`, mode `600`, owner root. Sign-in returned HTTP 200. The container restart count stayed at 0.

The Hermes home model is `deepseek` / `deepseek-flash` at `https://api.deepseek.com/v1`. The image's first config pointed that block at OpenRouter, which rejected the DeepSeek key. One live turn answered `pong` in session `local-14ad9f7d012e655882d88e183eb141eb211f77bc6d001c27fb811882ed882be0`.

Tailscale is joined as `hermes-swarm`. The MagicDNS name is `https://hermes-swarm.tail4bd83a.ts.net`. Serve is waiting on one tailnet admin click, documented in [phase-1-ui.md](phase-1-ui.md). Funnel is off. The security list stays TCP 22 and ICMP. The Telegram gateway is polling as `@HermesSwarmCoreBot` for one allowed user. The group chat id is not known yet because `getUpdates` was empty, so the forum topics are created by `hermes-telegram-watch.service` after the first group message.

`/srv/hermes/secrets/hermes.env` is mode `600`, owner root, and names `DEEPSEEK_API_KEY`. The value is not in this repository.

ufw is active: deny incoming, allow `22/tcp`, allow from `10.0.0.0/24`. The security list is still TCP 22 and ICMP. The host also listens on port 111. That listener was already present, and ufw does not allow it from the public side. The private-subnet rule does reach it.
