# Configuration

## Router environment

| Variable | Purpose |
| --- | --- |
| `ROUTING_MODE` | `auto` or `manual` |
| `ECONOMY_PROVIDER`, `ECONOMY_MODEL` | Ordinary tasks |
| `STRONG_PROVIDER`, `STRONG_MODEL` | Complex tasks and the single escalation target |
| `SPECIALIST_PROVIDER`, `SPECIALIST_MODEL` | Media-class tasks, and the media profile's ordinary tasks |
| `OPENAI_COMPATIBLE_BASE_URL` | Required only when a slot uses the Hermes provider `custom` |
| `OPENAI_COMPATIBLE_API_KEY` | Read by the process that launches Hermes. Never written into rendered YAML |
| `ROUTER_MAX_ESCALATIONS` | `0` to `3`. Default `1` |
| `ROUTER_ESCALATE_ON_TECHNICAL` | Default `false` |
| `ROUTER_LOG_PATH` | Default `var/routing-decisions.jsonl` |

Provider values must be a name or alias from `runtime/providers.json`. `or` resolves to `openrouter`. `custom` is the Hermes provider for an OpenAI-compatible base URL you supply. When every slot is empty and `DEEPSEEK_API_KEY` is set, the router fills the verified DeepSeek ids: `deepseek-flash` for economy and specialist, `deepseek-v4-pro` for strong. Those ids were returned by `GET https://api.deepseek.com/models` on 2026-12-05. Other model values stay operator-supplied.

A slot must set both fields or neither. An empty slot produces status `unconfigured` and no model id.

## Profiles

Each profile directory is a Hermes distribution.

| Profile | Owns | Shell | Router bias |
| --- | --- | --- | --- |
| `general` | Everyday questions and hand-off | No | economy |
| `developer` | Code in a named workspace | Yes, manual approval, worktree isolation for subagents | economy |
| `research` | Sourced notes | No file tools, no shell | economy |
| `automation` | Cron definitions and webhook contracts | No | economy |
| `media` | Image, video, and speech briefs | No | specialist |

Bias replaces the economy class only. A threat-model prompt on the media profile still selects the strong slot.

`config.yaml` sets memory, toolsets, delegation limits, and approvals. It does not set `model`. Hermes' own default model is an empty string, so an installed profile does not start with a hidden model id from this repository. The running Hermes home you already have may still contain a model, because the official installer seeds one. That value is outside this repository.

## Hermes keys

Put provider keys in the profile `.env` using the variable names in the catalog (`OPENROUTER_API_KEY`, `ANTHROPIC_API_KEY`, and the others). Development, staging, and production each have their own value. The names and the place each one is stored are in [secrets.md](secrets.md). For `custom`, Hermes reads `OPENAI_BASE_URL` and `OPENAI_API_KEY`. The plan command maps `OPENAI_COMPATIBLE_BASE_URL` onto `OPENAI_BASE_URL` and tells the caller to map the key. It does not print the key.

Per-session overrides are the Hermes flags `--provider` and `-m`. Manual mode requires `--slot` or both `--provider` and `--model`. Auto mode ignores those overrides so a caller cannot quietly leave auto.

## API server

```text
API_SERVER_ENABLED=false
API_SERVER_KEY=
```

When you enable it, Hermes listens for OpenAI-compatible clients at `http://127.0.0.1:8642/v1`. The model name clients send is still executed by Hermes; this router does not intercept that HTTP port. Wiring the router in front of the API is planned and not built.

Set the dashboard password with `hermes dashboard password` before using the UI from another machine. `--insecure` does not disable authentication.

## MCP

Add servers on the installed profile:

```bash
hermes -p research mcp add ...
```

Keep the committed `mcp.json` empty unless the server definition contains no secret. Review [../mcp/README.md](../mcp/README.md).
