# Feature status

States mean what they say. A row is tested only when this environment ran that check.

| Capability | State | Evidence |
| --- | --- | --- |
| Hermes CLI v0.23.6 | Tested on the development machine | `hermes --version` and `hermes doctor` during this build |
| Provider catalog | Implemented from that install | `runtime/providers.json`, 48 providers |
| Profiles general, developer, research, automation, media | Tested install | `hermes profile install` of all five into a temporary `HERMES_HOME`. The existing `~/.hermes` config was unchanged. `hermes profile list` shows each distribution at 0.1.0 and no model. `delegation.worktree_isolation` is read by the runtime and warned about by `hermes config get` |
| Native memory and sessions | Verified through Hermes | `hermes-swarm session` resumed session `local-d137213ddc5afd2233a1c581c5c62ef674aac7782a99511d5cc8902dd50b2e4d` and the second turn answered `pong`. The profile `state.db` stored the session, model `deepseek-flash`, and provider `deepseek` |
| Delegation | Configured, not spawned | `delegation` is in each profile. No subagent was started |
| MCP | Prepared, empty | `mcp_servers: {}`. Example file is not referenced |
| Skills | Implemented | One `SKILL.md` per profile |
| Model router auto/manual | Implemented and unit-tested | `python -m pytest` |
| DeepSeek execution | Tested | `GET /models` returned `deepseek-flash` and `deepseek-v4-pro`. A fake key returned HTTP 401. One economy completion returned `pong` in 474 ms, 14 tokens, estimated cost $0.000003. Unit tests use a fake transport |
| OpenRouter, Together AI, fal.ai | Declared, not called | Public base URLs are registered. `build_client` refuses them until a tested adapter exists |
| Quality escalation | Implemented and unit-tested | One step to the strong slot, then stop |
| Provider fallback | Implemented and unit-tested | One call to a different provider after a timeout, HTTP 429, or HTTP 5xx. An untested provider is not called |
| Router calling Hermes | Verified | `hermes-swarm session` launched Hermes 0.23.6. General, developer, research, automation, and media each returned `pong` on `deepseek-flash`. `--slot strong` used `deepseek-v4-pro` and returned `strong`. A resume kept the same session id |
| Gateway and OpenAI-compatible API | Documented | Official ports 8642 and `/v1`. Compose does not enable the API until a key is set |
| Dashboard | Started on loopback | `hermes dashboard --host 127.0.0.1 --port 9119` returned HTTP 200. `/api/sessions` and `/api/config` returned 401. It was left running for this development home only |
| Open WebUI | Not installed | Compatible as an API client. Left out so there is one web UI |
| PWA | Not available | The pinned Hermes web tree has no web app manifest or service worker, and this repository does not add one |
| Responsive UI | Native dashboard only | Not modified and not opened in a browser here |
| Webhooks and cron | Documented | Use `hermes webhook` and `hermes cron`. Automation profile enables the cron toolset and denies unattended dangerous commands |
| Compose file | Written and schema-checked | Image not pulled. Docker is not installed here |
| Container health | Partial | Compose checks that `hermes --version` runs and `/opt/data` exists. It does not call a model. `scripts/healthcheck.sh` probes `/health` and fails until the API server is on |
| Backups | Tested on the isolated home | `hermes backup -q` did not include `profiles/<name>/state.db`. `scripts/backup.sh` now archives `profiles/` without `.env` or `cache/`, and it skips the default `~/.hermes` |
| Oracle deploy | Prepared, not executed | `deploy/oracle/deploy.sh` exits 2 without `HERMES_SWARM_ALLOW_DEPLOY=1` |
| Ubuntu VM bootstrap | Written, not executed | `deploy/oracle/bootstrap-ubuntu.sh` exits 2 in Cursor Cloud and without the opt-in. It does not start Hermes. `validate.sh` checks the compose file and `hermes --version` without reading secrets |
| Dedicated OCI instance | Created, not bootstrapped from here | `docs/oci-vm.md`. Name `hermes-swarm`, public `163.176.215.116`, private `10.0.0.115`. The SSH secrets were not in this environment, so bootstrap and Compose were not run. The Omni host at `10.0.0.30` was not changed |
| OCI Vault | Scripted, not executed | `fetch-secrets.sh` requires the instance principal, an opt-in, and `HERMES_SWARM_ENV` of staging or production. It refuses Cursor Cloud. It was not run against Oracle |
| Secret inventory and checks | Implemented and unit-tested | `secrets/inventory.yaml`, `.env.example`, `hermes-swarm secrets check`. Development does not require a credential. Staging and production are separate vault names |
| GitHub secret scanning product | Not enabled by this change | CI runs the local scanner. Turn on GitHub secret scanning and push protection in the repository settings |
