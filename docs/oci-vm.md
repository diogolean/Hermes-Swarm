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

SSH to `163.176.215.116` was tested by the operator. The private path from `10.0.0.115` to `10.0.0.30:22` is open. This repository has not logged in: `HERMES_VM_HOST`, `HERMES_VM_USER`, and `HERMES_VM_SSH_KEY` were not in the development environment. Bootstrap and Compose have not been run.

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

After the key exists only on that host, a later `docker compose -f deploy/oracle/docker-compose.yml up -d` is a separate operator step. Do not run it until the swarm is ready to serve. `deploy/oracle/deploy.sh` still refuses without `HERMES_SWARM_ALLOW_DEPLOY=1`.

`validate.sh` checks the compose file and `hermes --version` when the binary is installed. It does not read the env file.

The image digest in `deploy/oracle/docker-compose.yml` is the multi-arch manifest `sha256:0baca7f8fc79c3cac0b06d3537e8d2e98b5ee1283f2d7d73a763d42cabfa579b`. It includes `linux/arm64`. Compose restarts with `unless-stopped`. Gateway and dashboard share `/srv/hermes` mounted at `/opt/data`.
