# Feature status

States mean what they say. A row is tested only when this environment ran that check.

| Capability | State | Evidence |
| --- | --- | --- |
| Hermes CLI v0.23.6 | Tested on the development machine | `hermes --version` and `hermes doctor` during this build |
| Provider catalog | Implemented from that install | `runtime/providers.json`, 48 providers |
| Profiles general, developer, research, automation, media | Tested install | `hermes profile install` of all five into a temporary `HERMES_HOME`. The existing `~/.hermes` config was unchanged. `hermes profile list` shows each distribution at 0.1.0 and no model. `delegation.worktree_isolation` is read by the runtime and warned about by `hermes config get` |
| Native memory and sessions | Configured, not exercised through Hermes | `memory.memory_enabled` and Hermes session storage. The smoke completion used the Swarm adapter, not a Hermes session |
| Delegation | Configured | `delegation` in each profile `config.yaml`. No subagent was spawned |
| MCP | Prepared, empty | `mcp_servers: {}`. Example file is not referenced |
| Skills | Implemented | One `SKILL.md` per profile |
| Model router auto/manual | Implemented and unit-tested | `python -m pytest` |
| DeepSeek execution | Tested | `GET /models` returned `deepseek-flash` and `deepseek-v4-pro`. A fake key returned HTTP 401. One economy completion returned `pong` in 474 ms, 14 tokens, estimated cost $0.000003. Unit tests use a fake transport |
| OpenRouter, Together AI, fal.ai | Declared, not called | Public base URLs are registered. `build_client` refuses them until a tested adapter exists |
| Quality escalation | Implemented and unit-tested | One step to the strong slot, then stop |
| Provider fallback | Implemented and unit-tested | One call to a different provider after a timeout, HTTP 429, or HTTP 5xx. An untested provider is not called |
| Router calling Hermes | Plan only | `hermes-swarm plan` prints argv. `hermes-swarm run` calls the provider adapter instead of launching Hermes |
| Gateway and OpenAI-compatible API | Documented | Official ports 8642 and `/v1`. Compose does not enable the API until a key is set |
| Dashboard | Documented, not started | `hermes dashboard`, port 9119. Auth is Hermes's, not a second login |
| Open WebUI | Not installed | Compatible as an API client. Left out so there is one web UI |
| PWA | Not available | The pinned Hermes web tree has no web app manifest or service worker, and this repository does not add one |
| Responsive UI | Native dashboard only | Not modified and not opened in a browser here |
| Webhooks and cron | Documented | Use `hermes webhook` and `hermes cron`. Automation profile enables the cron toolset and denies unattended dangerous commands |
| Compose file | Written and schema-checked | Image not pulled. Docker is not installed here |
| Container health | Partial | Compose checks that `hermes --version` runs and `/opt/data` exists. It does not call a model. `scripts/healthcheck.sh` probes `/health` and fails until the API server is on |
| Backups | Scripted, not run | `scripts/backup.sh` calls `hermes backup`. It was not run, because a backup of the existing home would copy that home's secrets into `var/` |
| Oracle deploy | Prepared, not executed | `deploy/oracle/deploy.sh` exits 2 without `HERMES_SWARM_ALLOW_DEPLOY=1` |
| Ubuntu VM bootstrap | Written, not executed | `deploy/oracle/bootstrap-ubuntu.sh` exits 2 in Cursor Cloud and without the opt-in. It does not start Hermes. `validate.sh` checks the compose file and `hermes --version` without reading secrets |
| Dedicated OCI instance | Documented, not created | `docs/oci-vm.md`. No instance, volume, or policy was created. The Omni host at `10.0.0.30` was not changed |
| OCI Vault | Scripted, not executed | `fetch-secrets.sh` requires the instance principal, an opt-in, and `HERMES_SWARM_ENV` of staging or production. It refuses Cursor Cloud. It was not run against Oracle |
| Secret inventory and checks | Implemented and unit-tested | `secrets/inventory.yaml`, `.env.example`, `hermes-swarm secrets check`. Development does not require a credential. Staging and production are separate vault names |
| GitHub secret scanning product | Not enabled by this change | CI runs the local scanner. Turn on GitHub secret scanning and push protection in the repository settings |
