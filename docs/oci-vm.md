# Dedicated Hermes VM

This runbook describes a second instance in the existing Sao Paulo VCN. Nothing in this repository creates it. Do not modify the Omni-Engine VM (`VM.Standard.A1.Flex`, 2 OCPU, 12 GB, private address `10.0.0.30`).

The tenancy billing type was not confirmed. Pick the size after checking the A1 quota. Stay at or under US$15 per month.

| | Free quota still available on PAYG | Always Free quota already used |
| --- | --- | --- |
| Shape | `VM.Standard.A1.Flex` | `VM.Standard.A1.Flex` |
| OCPU | 2 | 1 |
| Memory | 12 GB | 6 GB |
| Boot volume | 100 GB | 50 GB |
| Expected cost | US$0 while the free A1 allowance covers it | about US$13.87 per month |

Region `sa-saopaulo-1`, availability domain AD-1, subnet `10.0.0.0/24`. The new address must be a free `10.0.0.x` address so the instance can reach Omni at `10.0.0.30`. Do not create another VCN. Do not add a second block volume; `/srv/hermes` is a directory on the boot disk.

Image: Ubuntu 24.04 aarch64. Put the instance and its boot volume in a compartment used only by this stack. Attach the existing subnet. Do not grant this user manage rights on the Omni instance.

## Network

Security list and network security group ingress: TCP 22 from the operator address only. No ingress for 8642 or 9119. Those ports are published on the host loopback by Compose. Egress TCP 443 is enough for the image pull and the DeepSeek API. Private traffic to `10.0.0.30` stays inside the VCN.

## Identity

Create group `hermes-swarm-admins` and one user in that group. Do not use a tenancy administrator.

```text
Allow group hermes-swarm-admins to manage instance-family in compartment hermes-swarm
Allow group hermes-swarm-admins to manage volume-family in compartment hermes-swarm
Allow group hermes-swarm-admins to use virtual-network-family in compartment <vcn-compartment>
```

Replace `<vcn-compartment>` with the compartment that already holds the subnet. `use` lets the instance attach. It does not allow changes to the VCN or to Omni. Add no API key for this user to the instance. Vault reads, when you enable them later, stay on an instance principal in this compartment.

## First login

SSH as the operator user with a key. Password login and root login are turned off by `deploy/oracle/bootstrap-ubuntu.sh`.

```bash
sudo HERMES_SWARM_ALLOW_BOOTSTRAP=1 HERMES_SSH_PUBLIC_KEY='ssh-ed25519 AAAA... operator' \
  bash deploy/oracle/bootstrap-ubuntu.sh
bash deploy/oracle/validate.sh
```

The bootstrap installs Docker, the Compose plugin, fail2ban, and ufw. ufw allows SSH and `10.0.0.0/24`, and denies other inbound traffic. It creates `/srv/hermes/secrets/hermes.env` mode `600`, owned by root, with no secret value. It does not start Hermes.

After the key exists only on that host, a later `docker compose -f deploy/oracle/docker-compose.yml up -d` is a separate operator step. Do not run it until the swarm is ready to serve. `deploy/oracle/deploy.sh` still refuses without `HERMES_SWARM_ALLOW_DEPLOY=1`.

`validate.sh` checks the compose file and `hermes --version` when the binary is installed. It does not read the env file.

The image digest in `deploy/oracle/docker-compose.yml` is the multi-arch manifest `sha256:0baca7f8fc79c3cac0b06d3537e8d2e98b5ee1283f2d7d73a763d42cabfa579b`. It includes `linux/arm64`. Compose restarts with `unless-stopped`. Gateway and dashboard share `/srv/hermes` mounted at `/opt/data`.
