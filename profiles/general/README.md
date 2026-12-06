# general

Everyday questions, summaries, and light coordination across the other profiles.

| | |
| --- | --- |
| Distribution name | `general` |
| Router bias | `economy` |
| Hermes requirement | `>=0.23.0` |

## Responsibilities

Answer ordinary questions, keep session notes, and hand specialized work to the matching profile.

## Tools

Web, files, memory, skills, todos, clarify, session search, and delegation. Terminal, media generation, cron, and computer use are disabled.

## Permissions

No shell. File tools may read and write inside the profile workspace. Dangerous command patterns are denied. Messaging platforms, if later enabled, get web, memory, todo, and clarify only.

## Configuration

`config.yaml` enables Hermes memory and session search, sets `approvals.mode` to `manual`, and denies dangerous command patterns for cron and unattended runs. It does not set `model.provider` or `model.default`.

Install into an isolated Hermes home:

```bash
HERMES_HOME=/path/to/hermes-home hermes profile install /path/to/profiles/general -y
```

MCP servers are empty. Add them with `hermes mcp add` on the installed profile after reviewing `mcp/README.md`.
