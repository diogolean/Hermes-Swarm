# media

Image, video, and speech tasks that stay inside the media toolsets.

| | |
| --- | --- |
| Distribution name | `media` |
| Router bias | `specialist` |
| Hermes requirement | `>=0.23.0` |

## Responsibilities

Prepare media briefs and use Hermes vision, image, video, and speech tools when those providers are configured.

## Tools

Web, vision, image generation, video analysis, video generation, speech, files, memory, skills, todos, and clarify. Terminal, browser, cron, and computer use are disabled.

## Permissions

Generation tools do nothing until the operator configures a Hermes media provider. This profile does not embed a provider endpoint. Ordinary media tasks use the specialist router slot.

## Configuration

`config.yaml` enables Hermes memory and session search, sets `approvals.mode` to `manual`, and denies dangerous command patterns for cron and unattended runs. It does not set `model.provider` or `model.default`.

Install into an isolated Hermes home:

```bash
HERMES_HOME=/path/to/hermes-home hermes profile install /path/to/profiles/media -y
```

MCP servers are empty. Add them with `hermes mcp add` on the installed profile after reviewing `mcp/README.md`.
