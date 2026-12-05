# Architecture

Hermes Swarm is a control plane. Hermes Agent is the process that talks to models, stores sessions, and runs tools.

```text
operator / future Oracle host
        |
        v
Hermes Swarm router  ---- decision log (var/, not committed)
        |
        | hermes -p <profile> --provider <id> -m <model>
        v
Hermes Agent v0.23.6
        |-- profile home (SOUL, memory, sessions, skills)
        |-- gateway (messaging, webhooks, OpenAI-compatible API)
        |-- dashboard (browser UI, auth required off loopback)
        |-- delegation (subagents)
        \-- MCP servers configured with `hermes mcp`
```

## Decisions

1. **Do not vendor Hermes.** The runtime is the official install and, in Compose, the official image. Duplicating it would fork agent behavior and secret handling.
2. **Profiles are native distributions.** `hermes profile install <directory>` copies `distribution.yaml`, `SOUL.md`, `config.yaml`, `mcp.json`, and `skills/`. Each profile has its own home, sessions, and memory.
3. **The router selects and executes the completion.** Auto mode classifies a task with local heuristics and picks a configured slot. `hermes-swarm run` calls that provider. A failed tool call, truncated answer, or invalid JSON payload escalates once to the strong slot. A timeout, HTTP 429, or HTTP 5xx can call a different configured fallback provider once. Hermes Agent still owns profiles, sessions, memory, delegation, MCP, the gateway, and the dashboard. `hermes-swarm plan` prints the Hermes argv for that path and does not launch it.
4. **Model ids are configuration.** Slots are empty until the operator sets them. Provider names must exist in `runtime/providers.json`, which was generated from the installed Hermes 0.23.6 registry.
5. **One web UI.** Hermes dashboard is the browser interface. Open WebUI can point at the gateway API later. It is not installed, because it would be a second account system and a second place secrets appear.
6. **Production is a different machine.** Compose, Caddy, Tailscale, and OCI Vault files describe that machine. Nothing in CI or in the development agent deploys them.

The short records are in [docs/decisions/](docs/decisions/).

## Persistence

| Data | Where it lives | Owner |
| --- | --- | --- |
| Short-term conversation | Hermes `sessions/` and `state.db` per profile | Hermes |
| Long-term notes and user profile | Hermes `memories/MEMORY.md` and `USER.md` | Hermes |
| Routing decisions | `var/routing-decisions.jsonl` | Hermes Swarm |
| Provider keys | profile `.env` or `secrets/hermes.env` | operator / OCI Vault |

SQLite in Hermes uses WAL. On Oracle, put the Compose volume on a local block volume. Network filesystems are a poor fit for WAL.

## Network

Compose publishes the API and the dashboard on `127.0.0.1` only. Inside the container those processes listen on `0.0.0.0` so the publish works. Hermes treats a non-loopback bind as public and requires an auth provider. The optional Caddy service is behind the Compose profile `edge` and also publishes on loopback.

Messaging platform tokens and webhook signing secrets are Hermes platform settings. They are not given default public listeners in this repository.

## What this repository will not do by itself

- Choose a model id.
- Start a provider request during `hermes-swarm route`.
- Deploy to Oracle.
- Enable GitHub secret scanning. That is a repository setting. CI runs `hermes-swarm secret-scan` as the check this repository can enforce.
