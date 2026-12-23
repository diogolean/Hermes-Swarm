# Feature status

States mean what they say. A row is tested only when this environment ran that check.

| Capability | State | Evidence |
| --- | --- | --- |
| Hermes CLI v0.23.6 | Tested on the development machine | `hermes --version` and `hermes doctor` during this build |
| Provider catalog | Implemented from that install | `runtime/providers.json`, 48 providers |
| Profiles general, developer, research, automation, media | Tested install | `hermes profile install` of all five into a temporary `HERMES_HOME`. The existing `~/.hermes` config was unchanged. `hermes profile list` shows each distribution at 0.1.0 and no model. `delegation.worktree_isolation` is read by the runtime and warned about by `hermes config get` |
| Profile ui-reverse | Implemented | Screenshot study. `hermes-swarm ui-reverse estimate` prices a zip without a model call. `run` sends each image to Gemini 3.5 Flash-Lite and the JSON to DeepSeek. |
| Native memory and sessions | Verified through Hermes | `hermes-swarm session` resumed session `local-d137213ddc5afd2233a1c581c5c62ef674aac7782a99511d5cc8902dd50b2e4d` and the second turn answered `pong`. The profile `state.db` stored the session, model `deepseek-flash`, and provider `deepseek` |
| Delegation | Configured, not spawned | `delegation` is in each profile. No subagent was started |
| MCP | Prepared, empty | `mcp_servers: {}`. Example file is not referenced |
| HERDZ MCP hub and captains | Implemented and unit-tested | `/mcp` Streamable HTTP, hashed bearer tokens, Captains view, outbound connector. `deploy/oracle/install-cloudflared.sh` is idempotent. The tunnel token was not in this environment, so cloudflared was not started |
| Skills | Implemented | One `SKILL.md` per profile |
| Model router auto/manual | Deferred for chat | The CLI classifier remains and is unit-tested. Phase 1 chat uses the Hermes home model, `deepseek` / `deepseek-flash`, and the dashboard model picker |
| DeepSeek execution | Tested | `GET /models` returned `deepseek-flash` and `deepseek-v4-pro`. A fake key returned HTTP 401. One economy completion returned `pong` in 474 ms, 14 tokens, estimated cost $0.000003. Unit tests use a fake transport |
| OpenRouter, Together AI, fal.ai | Declared, not called | Public base URLs are registered. `build_client` refuses them until a tested adapter exists |
| Quality escalation | Implemented and unit-tested | One step to the strong slot, then stop |
| Provider fallback | Implemented and unit-tested | One call to a different provider after a timeout, HTTP 429, or HTTP 5xx. An untested provider is not called |
| Router calling Hermes | Verified | `hermes-swarm session` launched Hermes 0.23.6. General, developer, research, automation, and media each returned `pong` on `deepseek-flash`. `--slot strong` used `deepseek-v4-pro` and returned `strong`. A resume kept the same session id |
| Gateway and OpenAI-compatible API | Documented | Official ports 8642 and `/v1`. Compose does not enable the API until a key is set |
| Dashboard | Verified on the VM | Loopback `127.0.0.1:9119`, healthy, restart count 0. Username `diogo` signed in with HTTP 200. The password file is root-owned mode 600 and is not in git |
| Open WebUI | Not installed | The native dashboard is phase 1. A second chat database is not added. See `docs/phase-1-ui.md` |
| PWA | Not available | The pinned Hermes web tree has no web app manifest or service worker, and this repository does not add one |
| Responsive UI | Native dashboard only | Not modified and not opened in a browser here |
| Webhooks and cron | Documented | Use `hermes webhook` and `hermes cron`. Automation profile enables the cron toolset and denies unattended dangerous commands |
| Compose file | Pulled on the VM | Digest `sha256:0baca7f8fc79c3cac0b06d3537e8d2e98b5ee1283f2d7d73a763d42cabfa579b`, arm64. Docker is not installed in this development environment |
| Container health | Gateway and dashboard healthy | Both containers are healthy on loopback. The dashboard no longer exits. `scripts/healthcheck.sh` still probes `/health` and fails until the API server is on |
| Backups | Tested on the isolated home | `hermes backup -q` did not include `profiles/<name>/state.db`. `scripts/backup.sh` now archives `profiles/` without `.env` or `cache/`, and it skips the default `~/.hermes` |
| Oracle deploy | Official agent only | `docker compose -f deploy/oracle/docker-compose.yml up -d` on the VM. `deploy/oracle/deploy.sh` was not run and still exits 2 without `HERMES_SWARM_ALLOW_DEPLOY=1`. The swarm router was not deployed |
| Ubuntu VM bootstrap | Executed on the VM | `deploy/oracle/bootstrap-ubuntu.sh` from `caf05d4` exited 0. Docker, the Compose plugin, fail2ban, and ufw are active. AllowUsers kept the admin login and `hermes`. The script did not start Hermes |
| Dedicated OCI instance | Official agent and dashboard running | `docs/oci-vm.md`. Gateway and dashboard are healthy on loopback. A DeepSeek turn answered `pong`. Tailscale is joined. Serve waits for one admin click. Telegram is polling. Forum topics wait for the first group message |
| OCI Vault | Scripted, not executed | `fetch-secrets.sh` requires the instance principal, an opt-in, and `HERMES_SWARM_ENV` of staging or production. It refuses Cursor Cloud. It was not run against Oracle |
| Secret inventory and checks | Implemented and unit-tested | `secrets/inventory.yaml`, `.env.example`, `hermes-swarm secrets check`. Development does not require a credential. Staging and production are separate vault names |
| GitHub secret scanning product | Not enabled by this change | CI runs the local scanner. Turn on GitHub secret scanning and push protection in the repository settings |
