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

- The VM dashboard stays up with a password hash, on loopback only. The home model is direct DeepSeek `deepseek-flash`. Tailscale and Telegram are prepared and stay off until their Cursor secrets exist.

Not in this version: a public URL, Open WebUI, a PWA, or a joined tailnet. `TS_AUTHKEY`, `TELEGRAM_BOT_TOKEN`, and `TELEGRAM_ALLOWED_USER_IDS` were not in this environment.
