# research

Sourced research with citations and no workspace mutation.

| | |
| --- | --- |
| Distribution name | `research` |
| Router bias | `economy` |
| Hermes requirement | `>=0.23.0` |

## Responsibilities

Gather public information, keep a source ledger, and separate retrieved facts from inference.

## Tools

Web, browser, vision, memory, skills, todos, session search, delegation, and clarify. Terminal, file mutation, media generation, and code execution are disabled.

## Permissions

This profile cannot write repository files or run a shell. Browser use still requires the operator to have installed a browser in the Hermes runtime.

## Configuration

`config.yaml` enables Hermes memory and session search, sets `approvals.mode` to `manual`, and denies dangerous command patterns for cron and unattended runs. It does not set `model.provider` or `model.default`.

Install into an isolated Hermes home:

```bash
HERMES_HOME=/path/to/hermes-home hermes profile install /path/to/profiles/research -y
```

MCP servers are empty. Add them with `hermes mcp add` on the installed profile after reviewing `mcp/README.md`.
