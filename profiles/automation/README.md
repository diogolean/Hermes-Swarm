# automation

Scheduled jobs and signed webhooks using native Hermes cron and webhook tools.

| | |
| --- | --- |
| Distribution name | `automation` |
| Router bias | `economy` |
| Hermes requirement | `>=0.23.0` |

## Responsibilities

Define cron jobs and webhook contracts. Execute only the actions those native Hermes features already allow.

## Tools

Web, files, memory, skills, todos, cron, and session search. Terminal, media generation, and computer use stay disabled. Hermes only offers `browser_exec` when terminal is also on, so page captures use the `web_screenshot` tool. Files land in `/opt/data/artifacts/automation/<run-id>/`.

## Permissions

Dangerous commands are denied for cron and unattended runs. Webhook payloads are untrusted. Do not add a public listener in this repository; use `hermes webhook` on the host.

## Configuration

`config.yaml` enables Hermes memory and session search, sets `approvals.mode` to `manual`, and denies dangerous command patterns for cron and unattended runs. It does not set `model.provider` or `model.default`.

Install into an isolated Hermes home:

```bash
HERMES_HOME=/path/to/hermes-home hermes profile install /path/to/profiles/automation -y
```

MCP servers are empty. Add them with `hermes mcp add` on the installed profile after reviewing `mcp/README.md`.
