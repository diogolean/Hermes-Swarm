# ui-reverse

Screenshot study of a public SaaS experience. The batch command writes `BUILD.md`.

| | |
| --- | --- |
| Distribution name | `ui-reverse` |
| Router bias | `economy` |
| Hermes requirement | `>=0.23.0` |
| Telegram topic | `UI Reverse` |

## Command

```bash
hermes-swarm ui-reverse estimate <zip-or-folder>
hermes-swarm ui-reverse run <zip-or-folder> --output <dir> --logged-in-from <filename>
```

`estimate` prices the zip and does not call a model. `run` describes each screenshot with Gemini 3.5 Flash-Lite (`gemini-3.5-flash-lite`), then asks DeepSeek for the plan. `--logged-in-from` is the filename where the logged-in product starts.

## Skills

The method is `reverse-engineering-saas` from `alextnetto/res` at `1d05d9c4a9f96d3cd94e9fa49609f98d7e4b4563`, observation only. `frontend-design` and SkillUI stay available to the agent that builds the new panel. Do not use the Anvil copy.

## Tools

Web, memory, skills, todos, session search, and clarify. Terminal, files, and the browser stay off, so this profile cannot type a password or open a live account.

Install:

```bash
HERMES_HOME=/path/to/hermes-home hermes profile install /path/to/profiles/ui-reverse -y
```
