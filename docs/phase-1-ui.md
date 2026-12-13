# Phase 1 UI

The native Hermes dashboard stays the root chat UI. It is already in the official image, it uses the same Hermes home as the gateway, and a forum topic in that gateway is the same session store the dashboard reads. Open WebUI is not added. Hermes Swarm Bot is a second tailnet site, described below. It does not replace the dashboard.

The dashboard process listens on `0.0.0.0` inside the container so Docker can publish `127.0.0.1:9119`. Hermes treats that bind as public and exits unless a password hash exists. `deploy/oracle/set-dashboard-password.sh` writes the hash. The password file is `/srv/hermes/secrets/dashboard-password`, mode `600`, owner root. The username is `diogo`. The script does not print the password.

The dashboard container cannot see the gateway process. `GATEWAY_HEALTH_URL=http://gateway:8642/health` is how it learns the gateway is up after a gateway recreate. The host publishes `8642` only on `127.0.0.1`. Tailscale does not serve that port. The API process still binds `0.0.0.0` inside its container, which is what Docker publishes, and Hermes logs a warning because the terminal backend stays `local`. A Docker terminal sandbox would need the host Docker socket. That socket is refused, and a nested daemon does not fit this 2 OCPU host, so the backend stays local.

## Tailscale

The OCI security list stays TCP 22 and ICMP. Tailscale Serve stays the private path. A Cloudflare Tunnel can publish the same loopback panel at `https://herdz.diogolean.com` without an inbound port. Access, the MCP hub, and the captain connector are in [herdz-online.md](herdz-online.md).

When `/srv/hermes/secrets/ts-authkey` exists:

```bash
sudo HERMES_SWARM_ALLOW_TAILSCALE=1 bash deploy/oracle/enable-tailscale.sh
```

The script joins the tailnet as `hermes-swarm` and runs `tailscale serve --bg --yes` to the loopback dashboard. `--yes` is required. Without it, the command waits on stdin. ufw gains an inbound allow only on `tailscale0`. Ports 8642 and 9119 stay off the public interface. Funnel is not used.

The node is online as `hermes-swarm`. Its MagicDNS name is:

```text
https://hermes-swarm.tail4bd83a.ts.net
```

Serve is active. The root URL proxies to the native dashboard on `127.0.0.1:9119`. `hermes-tailscale-serve.timer` keeps that proxy, and also proxies port 8443 to the Swarm Bot UI. A machine outside the tailnet cannot resolve the name. The dashboard login on the VM loopback returned HTTP 200 for username `diogo`. The password is only in the file above.

Install the Tailscale app, sign in to Diogo's tailnet, then open that URL in the browser.

## Telegram

The native Hermes gateway already keeps a session per `message_thread_id`, replies on that thread, and can pin a thread to a profile with `gateway.profile_routes`. A separate bot process is not added.

The forum supergroup is the only group. `TELEGRAM_ALLOWED_USER_IDS` becomes `TELEGRAM_ALLOWED_USERS` and `TELEGRAM_GROUP_ALLOWED_USERS`. `TELEGRAM_CHAT_ID` becomes `TELEGRAM_GROUP_ALLOWED_CHATS`. An empty allowlist is refused. Direct messages from an allowed user use the General profile. The built-in General topic (`message_thread_id` 1) is General. Calling `createForumTopic` for that name would add a second General tab, so it is not called. Developer, Research, Automation, and Media are created once with `createForumTopic`.

The five profiles are installed in the Hermes home. The gateway is connected to `@HermesSwarmCoreBot` in polling mode, with `GATEWAY_ALLOW_ALL_USERS=false` and one allowed user. The forum chat id is `-1005653289971`. Topics are bound: General `1`, Developer `5`, Research `6`, Automation `7`, Media `8`. The watcher has finished and is inactive.

```bash
sudo PYTHONPATH=src python3 deploy/oracle/sync-telegram-topics.py
```

## Model

The live model list is `deepseek-flash` and `deepseek-v4-pro`. The Hermes home default is `deepseek` / `deepseek-flash` at `https://api.deepseek.com/v1`. The image's initial `model.base_url` was OpenRouter, and that host rejected the DeepSeek key. After the correction, one live turn answered `pong`. Automatic slot classification is not used by the dashboard. The CLI router remains for later.

`/v4` switches the current Telegram topic to `deepseek-v4-pro`. `/flash` returns that topic to `deepseek-flash`. Neither command writes the home default. The Swarm Bot panel has the same toggle per chat.

Every installed profile, including agents created later from the panel or `/novoagente`, gets the same provider block: `deepseek`, default `deepseek-flash`, base URL `https://api.deepseek.com/v1`. The key is copied from `/srv/hermes/secrets/hermes.env` into that profile's `.env` (mode `600`). It is not written into `config.yaml` or git. `hermes-swarm profile-health --home /srv/hermes --secret-file /srv/hermes/secrets/hermes.env` rewrites that block and exits non-zero if any profile cannot complete a `deepseek-flash` turn.

## Hermes Swarm Bot

The native dashboard stays at the root URL. Swarm Bot is a second tailnet site:

```text
https://hermes-swarm.tail4bd83a.ts.net:8443
```

The process is `hermes-swarm-bot.service` on `127.0.0.1:9120`. The browser never receives the gateway API key. Login uses the same username and password file as the dashboard. Agent definitions live in `/srv/hermes/swarm-bot/agents.json`, not in git. The transcript is read and written in that profile's Hermes `state.db`. A forum topic and the panel agent for that topic use the same session row. Archiving an agent closes its forum topic and leaves the history in place. General cannot be archived.

The native dashboard chat socket checks the Host and Origin against `dashboard.public_url`. On this host that value is `https://hermes-swarm.tail4bd83a.ts.net`. The dashboard image is not changed. `deploy/oracle/set-dashboard-public-url.py` writes the key into the live config.

Conexões keeps one catalog at `/srv/hermes/swarm-bot/connections.json`, mode 600. Gmail uses the same Web OAuth client as panel login (`HERDZ_GOOGLE_CLIENT_ID` / `HERDZ_GOOGLE_CLIENT_SECRET`) and the public callback `/oauth/google/callback`. The consent state starts with `hg_` so it is not a login (`hl_`). Tokens are stored only in the encrypted file `/srv/hermes/secrets/connection-tokens.bin`. The panel does not write `/srv/hermes/google_token.json`. Calendar and Drive still accept a Desktop client at `/srv/hermes/secrets/google-client.json` when that file is present; that redirect stays `http://127.0.0.1:53682/oauth/google/callback`. The privacy policy is `https://diogolean.com/privacy`. Remote MCP connectors that use dynamic registration return to `/oauth/callback`. Telegram personal takes the API id, API hash, and phone in masked fields. Those values are written to `/srv/hermes/secrets/telegram-user.env` at mode 600 and are not returned. The one-time login then takes the code and the cloud password, and writes the session under `/srv/hermes/secrets` without returning it. GitHub uses a fine-grained `GITHUB_PAT`. Notion, Slack, Linear, and the other remote MCP presets use OAuth dynamic registration. Each agent is scoped on the row. Send, delete, and publish still wait for approval; five minutes with no answer denies them. WhatsApp's personal account cannot be turned on.
