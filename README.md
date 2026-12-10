# Hermes Swarm

Hermes Swarm is the control plane for a persistent [Hermes Agent](https://hermes-agent.nousresearch.com/) deployment. The official Hermes Agent is the runtime. This repository holds profiles, routing policy, Compose files, tests, and the Oracle deployment procedure.

The product name is Hermes Swarm. The GitHub repository is `hermes-swarm`. Hermes Agent remains the runtime underneath it.

## What is implemented

| Area | State |
| --- | --- |
| Profile distributions for general, developer, research, automation, and media | Implemented |
| Model router (`auto` and `manual`) with DeepSeek execution | Implemented. `hermes-swarm session` launches Hermes with the selected model. `run` calls the API directly |
| DeepSeek `deepseek-flash` and `deepseek-v4-pro` | Verified against the live model list and one smoke completion |
| Docker Compose for the official image, loopback ports, healthcheck | Running on the dedicated VM. Gateway and dashboard are healthy |
| Oracle deploy, vault fetch, Ubuntu bootstrap, and the dedicated-VM runbook | Bootstrap and the official agent ran on the existing VM. Vault fetch has not |
| Secret inventory for development, staging, and production | Implemented and unit-tested. Tests use fake keys. The live smoke used the injected development key |
| Secret scanning in CI | Implemented |
| Native Hermes dashboard, gateway, sessions, memory, delegation, MCP, webhooks | Configured or documented. Not replaced |
| Native dashboard on the VM, Tailscale serve, Telegram forum topics | Dashboard login verified on loopback. Tailscale is joined. Serve and the forum topics still need one admin click and one group message. No PWA |

Details and limits are in [docs/feature-status.md](docs/feature-status.md).

## Runtime

Development on this environment used Hermes Agent **v0.23.6 (2026.9.24)**, already installed at `~/.hermes/hermes-agent`. Setup scripts reuse that CLI. They do not reinstall it.

```bash
hermes --version
bash scripts/verify-runtime.sh
```

The Compose file pins `nousresearch/hermes-agent` to the Docker Hub `stable` digest recorded in [runtime/PIN](runtime/PIN). Docker is not installed in this development environment, so that image was not run.

## Local use

```bash
git clone https://github.com/diogolean/hermes-swarm.git
cd hermes-swarm
python3 -m pip install -e ".[dev]"
cp .env.example .env
python -m pytest
python -m hermes_swarm doctor
python -m hermes_swarm profiles
```

Fill provider and model values in `.env` from your provider's own catalog. The router rejects unknown provider ids and refuses to invent a model id.

Windows notes are in [docs/local-windows.md](docs/local-windows.md). Installation, routing, operations, and Oracle steps are under [docs/](docs/).

## Pinned skills

`skills/manifest.yaml` is the source of truth. To add or enable a skill:

1. Add its HTTPS Git repository, full 40-character commit, `SKILL.md`
   subdirectory, and enabled profiles to the manifest.
2. Run `scripts/skills-sync.sh`. The command verifies the exact commit and
   links the real skill into each profile.
3. Run `hermes-swarm skills doctor --profile PROFILE` and confirm the path,
   first line, and `git rev-parse HEAD`.

The persistent cache is `/srv/hermes/skills-cache`; profile links are under
`/srv/hermes/profiles/PROFILE/skills` as relative symlinks into that cache so
they resolve both on the host (`/srv/hermes`) and in containers (`/opt/data`).
SkillUI is installed locally in that cache with its exact npm version and
SHA-512 integrity; it is never installed globally.

## Layout

```text
profiles/          Hermes profile distributions
src/hermes_swarm/ Router, profile renderer, doctor, secret checks
runtime/           Pinned Hermes version and provider catalog
docker/            Caddyfile for the optional edge profile
deploy/oracle/     Host scripts that do not run unless you opt in
```

## HERDZ online e capitães

O painel segue em `127.0.0.1:9120`. O Tailscale (`https://hermes-swarm.tail4bd83a.ts.net:8443`) continua. O hostname público é `https://herdz.diogolean.com`, via Cloudflare Tunnel de saída, com Access (Google) no painel. O detalhe, inclusive as regras de bypass de `/mcp` e `/captains`, está em [docs/herdz-online.md](docs/herdz-online.md).

| Ferramenta | Como liga |
| --- | --- |
| captao (WSL, omp) | `connectors/herdz_captain.py` dentro do WSL, token Full, `HERDZ_EXEC` conforme `docs/how-bots-use-the-captain.md` do clone. O alerta `bin/fm-needs-diogo-alert.sh` continua local. |
| DevBox e firstmate | O mesmo conector, outro `HERDZ_NAME` e outro `HERDZ_EXEC`. |
| t3code | Cliente MCP em `https://herdz.diogolean.com/mcp` com header `Authorization: Bearer`. |
| Borg (Search Atlas) | Só um token Read-only, criado no painel. Sem código no repositório deles. |

O token aparece uma vez em Settings. Não entra no git.

## Security

Development secrets stay in `.env` or in Cursor Environment Secrets. Staging and production secrets stay in OCI Vault under separate names. None of those values are in git. Read [docs/secrets.md](docs/secrets.md) and [SECURITY.md](SECURITY.md) before copying this repository onto a server.
