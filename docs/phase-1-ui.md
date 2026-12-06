# Phase 1 UI

The chat UI is the native Hermes dashboard. It is already in the official image, it uses the same Hermes home as the gateway, and a forum topic in that gateway is the same session store the dashboard reads. Open WebUI would add a second account database and another container on a 12 GB host. The pinned dashboard has a mobile viewport and no web app manifest, so a PWA is not claimed. A custom frontend waits until this path is in daily use.

The dashboard process listens on `0.0.0.0` inside the container so Docker can publish `127.0.0.1:9119`. Hermes treats that bind as public and exits unless a password hash exists. `deploy/oracle/set-dashboard-password.sh` writes the hash. The password file is `/srv/hermes/secrets/dashboard-password`, mode `600`, owner root. The username is `diogo`. The script does not print the password.

## Tailscale

Cloudflare is not used. Nothing is published on the public internet. The OCI security list stays TCP 22 and ICMP.

When `/srv/hermes/secrets/ts-authkey` exists:

```bash
sudo HERMES_SWARM_ALLOW_TAILSCALE=1 bash deploy/oracle/enable-tailscale.sh
```

The script joins the tailnet as `hermes-swarm` and runs `tailscale serve` to the loopback dashboard. ufw gains an inbound allow only on `tailscale0`. Ports 8642 and 9119 stay off the public interface.

From a PC or phone that is on the same tailnet, open the MagicDNS name:

```text
https://hermes-swarm.<tailnet>.ts.net
```

Install the Tailscale app, sign in to Diogo's tailnet, then open that URL in the browser. The page still asks for the dashboard username and password. The password is only on the VM, in the file above.

`TS_AUTHKEY` was not in this environment, so the script was not run.

## Telegram

The native Hermes gateway already keeps a session per `message_thread_id`, replies on that thread, and can pin a thread to a profile with `gateway.profile_routes`. A separate bot process is not added.

The forum supergroup is the only group. `TELEGRAM_ALLOWED_USER_IDS` becomes `TELEGRAM_ALLOWED_USERS` and `TELEGRAM_GROUP_ALLOWED_USERS`. `TELEGRAM_CHAT_ID` becomes `TELEGRAM_GROUP_ALLOWED_CHATS`. An empty allowlist is refused. Direct messages from an allowed user use the General profile. The built-in General topic (`message_thread_id` 1) is General. Developer, Research, Automation, and Media get one forum topic each, created once with `createForumTopic` when the token and chat id are both present.

```bash
bash deploy/oracle/apply-telegram.sh
```

`TELEGRAM_BOT_TOKEN`, `TELEGRAM_ALLOWED_USER_IDS`, and `TELEGRAM_CHAT_ID` were not in this environment. The script reports that and does not call Telegram. When the token arrives without a chat id, discovery reads `getUpdates` and reports only the numeric forum id so it can be saved as `TELEGRAM_CHAT_ID`.

## Model

The live model list is `deepseek-flash` and `deepseek-v4-pro`. The Hermes home default is `deepseek` / `deepseek-flash` at `https://api.deepseek.com/v1`. The image's initial `model.base_url` was OpenRouter, and that host rejected the DeepSeek key. After the correction, one live turn answered `pong`. Automatic slot classification is not used by the dashboard. The CLI router remains for later.
