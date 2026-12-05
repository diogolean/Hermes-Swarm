# MCP

Hermes loads MCP servers from `mcp_servers` in the profile `config.yaml`. `hermes mcp add` is the supported way to add one. The profile distributions in this repository ship with an empty server map.

`filesystem.example.yaml` shows the shape of a stdio filesystem server. Nothing in Compose or the profiles references it, so it cannot start by accident. Set `MASTER_HERMES_MCP_ROOT` to a directory you intend the agent to read before enabling it.

Remote MCP servers should use Hermes OAuth or a header taken from the profile `.env`. Do not put bearer tokens in `config.yaml`.

Hermes can also run as an MCP server through the official `mcp-serve` plugin (`hermes plugins install mcp-serve`). That plugin is not installed by this repository.
