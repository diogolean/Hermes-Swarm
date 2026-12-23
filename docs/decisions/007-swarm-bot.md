# ADR 007 — Hermes Swarm Bot on a separate tailnet port

ADR 002 keeps the native Hermes dashboard as the root Tailscale site. That decision still stands for `https://hermes-swarm.tail4bd83a.ts.net`.

Hermes Swarm Bot is a second surface on the same tailnet, at `https://hermes-swarm.tail4bd83a.ts.net:8443`. It is loopback `127.0.0.1:9120` behind `tailscale serve`. It is not a public funnel and it does not replace or rebrand the dashboard on port 443.

The browser talks only to this UI. The UI calls the Hermes API on `127.0.0.1:8642` with a key that stays in `/srv/hermes/secrets`. Login reuses the dashboard username and the password file already on the host.

Connections stay on that same site. Gmail uses the panel Web OAuth client and the public callback. Calendar and Drive still use a Desktop client when that file is present. Telegram personal and GitHub are native. Notion, Slack, and Linear use OAuth dynamic registration and return to `/oauth/callback`. Send, delete, and publish still wait for approval.

The saved model default remains `deepseek-flash`. `deepseek-v4-pro` is a per-session choice: `/v4` and `/flash` in the current Telegram topic, and the model toggle in each Swarm Bot chat. A new agent profile receives that same provider. The API key stays in the profile `.env` under the Hermes home, copied from the host secret file, and is never stored in the profile `config.yaml`.
