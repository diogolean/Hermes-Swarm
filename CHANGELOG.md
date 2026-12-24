# Changelog

## 0.1.0

First Hermes Swarm control-plane drop.

- Added the five Hermes profile distributions and their skills.
- Added the auto/manual model router, response checks, escalation cap, and decision log.
- Pinned the verified Hermes CLI version and the observed Docker Hub digests.
- Added Compose for the official Hermes image and an opt-in Caddy profile.
- Added Oracle preflight, deploy, and vault-fetch scripts that refuse to run unless opted in.
- Added unit tests, a secret scan, and CI.
- Named the product Hermes Swarm.
- Execute DeepSeek chat, streaming, and tool-call responses from the router. Economy and specialist use `deepseek-flash`. Strong uses `deepseek-v4-pro`. OpenRouter, Together AI, and fal.ai are declared and not called.
- Added the development, staging, and production secret inventory. Cursor Cloud refuses staging and production. The vault fetch script was not run.
- Added an opt-in Ubuntu 24.04 aarch64 bootstrap, a loopback Compose file that bind-mounts `/srv/hermes`, and the dedicated-VM runbook. No OCI resource was created.
- `hermes-swarm session` launches the official Hermes Agent with the routed provider and model, in an isolated home, and can resume that session.

- The VM dashboard stays up with a password hash, on loopback only. The home model is direct DeepSeek `deepseek-flash`.
- The VM joined the tailnet as `hermes-swarm`. MagicDNS is `https://hermes-swarm.tail4bd83a.ts.net`. Serve stays off until the tailnet admin enables it. Funnel is not used.
- The native Telegram gateway polls as `@HermesSwarmCoreBot` for one allowed user. Forum topics are created after the first group message, because `getUpdates` had no chat id.
- Added the `ui-reverse` profile and `hermes-swarm ui-reverse run`. Gemini Flash-Lite describes each screenshot. DeepSeek writes `BUILD.md`. A visible password or card skips that file.

- Tailscale Serve is on for the native dashboard at the MagicDNS root. Funnel is not used.
- Hermes Swarm Bot is a separate tailnet site on port 8443. The saved model stays `deepseek-flash`. `deepseek-v4-pro` is chosen per topic with `/v4` and `/flash`, and per chat with the panel toggle.
- Named profiles inherit the DeepSeek provider and key from the host secret file. `hermes-swarm profile-health` fails if any installed profile cannot reach `deepseek-flash`.
- The dashboard probes the gateway over the Compose network, so a gateway recreate no longer leaves Gateway Status stopped. Host port 8642 stays on loopback.
- Swarm Bot has a Conexões catalog for presets, a remote MCP URL, a pinned stdio command, and a REST token name. Agents start with no connection. Send, delete, and publish wait for approval, and a five-minute timeout denies them. Secret values are refused.
- The panel transcript is the Hermes `state.db` session for that agent's Telegram topic. A reply is requested from Hermes and written back onto that same row. The browser does not keep a copy.
- Conexões accepts the Desktop Google client JSON and the Telegram API id, hash, and phone from the panel. The files are mode 600 and the values are not returned.
- Google, Telegram personal, and GitHub connect natively. Calendar and Drive can still use a Desktop OAuth client with the loopback redirect `http://127.0.0.1:53682/oauth/google/callback`. Gmail uses the panel Web client, the public callback, and the encrypted connection store. Notion, Slack, and Linear use OAuth dynamic registration and return to `/oauth/callback`. Pipedream is not used. The panel chat creates a Hermes session before it asks the model to reply.

- Panel chat streams tokens by default over SSE. JSON callers stay on `/api/chat` without `stream`. History is 14 turns, peer context is gated and capped at 1,500 characters, and enabled skills inject an index until the operator names a skill.
- A host watchdog timer writes `/srv/hermes/swarm-bot/health-status.json` with no model tokens when healthy. The allowlisted repair helper backs up, validates, and never restarts the panel or gateway without operator approval.

Not in this version: a public URL, Open WebUI, or Tailscale Funnel.
