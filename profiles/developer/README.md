# developer

Software changes, debugging, and review inside an explicit workspace.

| | |
| --- | --- |
| Distribution name | `developer` |
| Router bias | `economy` |
| Hermes requirement | `>=0.23.0` |

## Responsibilities

Implement and review code changes in the workspace the operator named. Delegate isolated subtasks with native Hermes delegation.

## Tools

Hermes coding toolset plus delegation. Image, video, speech, cron, computer use, and kanban are disabled.

## Permissions

Terminal is available and approvals stay in manual mode. Cron and unattended surfaces deny dangerous commands. Subagents use worktree isolation when the workspace is a git checkout.

## Configuration

`config.yaml` enables Hermes memory and session search, sets `approvals.mode` to `manual`, and denies dangerous command patterns for cron and unattended runs. It does not set `model.provider` or `model.default`.

Install into an isolated Hermes home:

```bash
HERMES_HOME=/path/to/hermes-home hermes profile install /path/to/profiles/developer -y
```

MCP servers are empty. Add them with `hermes mcp add` on the installed profile after reviewing `mcp/README.md`.
