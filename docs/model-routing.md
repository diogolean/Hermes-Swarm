# Model routing

## Modes

`ROUTING_MODE=auto` classifies the task on this machine:

- Media words (`image`, `video`, `audio`, `transcribe`, and the other terms in `classify.py`) select `specialist`.
- Architecture, threat-model, root-cause, and similar phrases, a fenced code block, or a prompt of 4000 characters or more select `strong`.
- Everything else selects `economy`.

The media profile then rewrites an economy choice to `specialist`. A strong choice stays strong.

`ROUTING_MODE=manual` does not classify. Pass `--slot economy|strong|specialist` or `--provider` and `--model`.

```bash
python -m master_hermes route --profile general --task "Summarize this note"
python -m master_hermes route --profile developer --task "Threat model the gateway"
python -m master_hermes plan --profile general --task "Summarize this note"
```

`route` appends a redacted JSON line to the decision log. `plan` prints the Hermes argv and does not launch it.

## Validation and escalation

Pass `--response-file` with an OpenAI chat-completion JSON object, or a simpler `{"content", "finish_reason", "tool_calls"}` object.

| Result | Kind | What happens |
| --- | --- | --- |
| Non-empty answer, valid tool calls | `ok` | Keep the slot |
| Empty answer | `incomplete` | Escalate once to strong |
| `finish_reason` `length` | `incomplete` | Escalate once to strong |
| Tool arguments that are not a JSON object | `tool_call` | Escalate once to strong |
| `--expect-json` and the content is not JSON | `structured` | Escalate once to strong |
| `error` object, HTTP 500, or `finish_reason` `error` | `technical` | Stop. Hermes fallback owns transport retries |

`ROUTER_ESCALATE_ON_TECHNICAL=true` is an explicit exception. It still stops after the budget, and it still stops when the current slot is already strong. The budget cannot be set above 3.

This is not a claim that the strong model is correct. It is one extra attempt after a checkable failure. It does not loop.

## What the router does not do

- It does not read `/v1/models` and it does not store a model catalog.
- It does not treat an HTTP 429 as a reason to switch to the strong model unless you opt in.
- It does not hide a failed escalation. The log contains both decisions.
- It does not start Hermes. Run the argv from `plan` yourself, or ignore it and use `hermes -p <profile>` with the provider already set in that profile.

## Recording

Each line has a timestamp, a truncated redacted task, and the decision. The API key is not a field. Review the log before copying it anywhere, in case a future provider returns a secret in a shape the redactor misses.
