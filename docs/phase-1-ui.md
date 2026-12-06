# Phase 1 UI

The chat UI is the native Hermes dashboard. It is already in the official image, it uses the same Hermes home as the gateway, and a forum topic in that gateway is the same session store the dashboard reads. Open WebUI would add a second account database and another container on a 12 GB host. The pinned dashboard has a mobile viewport and no web app manifest, so a PWA is not claimed. A custom frontend waits until this path is in daily use.

The dashboard process listens on `0.0.0.0` inside the container so Docker can publish `127.0.0.1:9119`. Hermes treats that bind as public and exits unless a password hash exists. `deploy/oracle/set-dashboard-password.sh` writes the hash. The password file is `/srv/hermes/secrets/dashboard-password`, mode `600`, owner root. The username is `diogo`. The script does not print the password.

## Tailscale

Cloudflare is not used. Nothing is published on the public internet. The OCI security list stays TCP 22 and ICMP.

When `/srv/hermes/secrets/ts-authkey` exists:

```bash
sudo HERMES_SWARM_ALLOW_TAILSCALE=1 bash deploy/oracle/enable-tailscale.sh
```

The script joins the tailnet as `hermes-swarm` and runs `tailscale serve --bg --yes` to the loopback dashboard. `--yes` is required. Without it, the command waits on stdin. ufw gains an inbound allow only on `tailscale0`. Ports 8642 and 9119 stay off the public interface. Funnel is not used.

The node is online as `hermes-swarm`. Its MagicDNS name is:

```text
https://hermes-swarm.tail4bd83a.ts.net
```

Serve is not active yet. The tailnet has not enabled Tailscale Serve, so the command stops and prints an admin link. Diogo opens this once, while signed in to the tailnet admin account:

```text
https://login.tailscale.com/f/serve?node=nxAJZbQBiM11CNTRL
```

`hermes-tailscale-serve.timer` retries the serve command every two minutes. After that click, the same URL opens the dashboard over HTTPS on the tailnet. A machine outside the tailnet cannot resolve the name. The dashboard login on the VM loopback returned HTTP 200 for username `diogo`. The password is only in the file above.

Install the Tailscale app, sign in to Diogo's tailnet, then open that URL in the browser.

## Telegram

The native Hermes gateway already keeps a session per `message_thread_id`, replies on that thread, and can pin a thread to a profile with `gateway.profile_routes`. A separate bot process is not added.

The forum supergroup is the only group. `TELEGRAM_ALLOWED_USER_IDS` becomes `TELEGRAM_ALLOWED_USERS` and `TELEGRAM_GROUP_ALLOWED_USERS`. `TELEGRAM_CHAT_ID` becomes `TELEGRAM_GROUP_ALLOWED_CHATS`. An empty allowlist is refused. Direct messages from an allowed user use the General profile. The built-in General topic (`message_thread_id` 1) is General. Calling `createForumTopic` for that name would add a second General tab, so it is not called. Developer, Research, Automation, and Media are created once with `createForumTopic`.

The five profiles are installed in the Hermes home. The gateway is connected to `@HermesSwarmCoreBot` in polling mode, with `GATEWAY_ALLOW_ALL_USERS=false` and one allowed user. `getUpdates` returned an empty queue, so the group chat id is not known yet and the topics have not been created. `hermes-telegram-watch.service` watches the Hermes session database for the first group chat id, runs `deploy/oracle/sync-telegram-topics.py`, and restarts the gateway once. An outbound DM from the bot to the allowed user was accepted. No inbound group message or topic reply has been observed.

```bash
sudo PYTHONPATH=src python3 deploy/oracle/sync-telegram-topics.py
```

## Model

The live model list is `deepseek-flash` and `deepseek-v4-pro`. The Hermes home default is `deepseek` / `deepseek-flash` at `https://api.deepseek.com/v1`. The image's initial `model.base_url` was OpenRouter, and that host rejected the DeepSeek key. After the correction, one live turn answered `pong`. Automatic slot classification is not used by the dashboard. The CLI router remains for later.
