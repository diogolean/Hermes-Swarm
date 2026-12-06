# Model routing

Phase 1 chat does not use this classifier. The Hermes dashboard and gateway use `model.provider` and `model.default` in the Hermes home. On 2026-12-06 the live DeepSeek list for this key was `deepseek-flash` and `deepseek-v4-pro`. `deepseek-chat` and `deepseek-reasoner` were not in that list, so the home default is `deepseek` / `deepseek-flash`. The dashboard can still switch the model for a session. Economy, specialist, and strong remain config slots for the CLI. Automatic classification stays in this module and is not on the chat path.

## Modes

`ROUTING_MODE=auto` classifies the task on this machine:

- Media words (`image`, `video`, `audio`, `transcribe`, and the other terms in `classify.py`) select `specialist`.
- Architecture, threat-model, root-cause, and similar phrases, a fenced code block, or a prompt of 4000 characters or more select `strong`.
- Everything else selects `economy`.

The media profile then rewrites an economy choice to `specialist`. A strong choice stays strong.

`ROUTING_MODE=manual` does not classify. Pass `--slot economy|strong|specialist` or `--provider` and `--model`.

```bash
python -m hermes_swarm route --profile general --task "Summarize this note"
python -m hermes_swarm run --profile general --task "Summarize this note"
python -m hermes_swarm plan --profile general --task "Summarize this note"
```

`route` records the decision and does not call a provider. `run` calls the selected provider once through the Swarm adapter, then at most one escalation to the strong slot. `session` launches the official `hermes` binary with that provider and model, in an isolated `HERMES_HOME`, and resumes with `--resume`. `plan` prints the argv and does not launch Hermes.

```bash
python -m hermes_swarm session --profile general --task "Reply with the single word pong."
```

## Validation and escalation

Pass `--response-file` with an OpenAI chat-completion JSON object, or a simpler `{"content", "finish_reason", "tool_calls"}` object.

| Result | Kind | What happens |
| --- | --- | --- |
| Non-empty answer, valid tool calls | `ok` | Keep the slot |
| Empty answer | `incomplete` | Escalate once to strong |
| `finish_reason` `length` | `incomplete` | Escalate once to strong |
| Tool arguments that are not a JSON object | `tool_call` | Escalate once to strong |
| `--expect-json` and the content is not JSON | `structured` | Escalate once to strong |
| `error` object, HTTP 500, or `finish_reason` `error` | `technical` | Stop, unless `FALLBACK_PROVIDER` is set. A timeout, HTTP 429, or HTTP 5xx may call that other provider once. The same provider is not retried |

`ROUTER_ESCALATE_ON_TECHNICAL=true` is an explicit exception. It still stops after the budget, and it still stops when the current slot is already strong. The budget cannot be set above 3.

This is not a claim that the strong model is correct. It is one extra attempt after a checkable failure. It does not loop.

## DeepSeek slots

`GET https://api.deepseek.com/models` on 2026-12-05 returned two ids. Those are the initial slots when `DEEPSEEK_API_KEY` is present and no slot is set:

| Slot | Provider | Model |
| --- | --- | --- |
| economy | deepseek | `deepseek-flash` |
| specialist | deepseek | `deepseek-flash` |
| strong | deepseek | `deepseek-v4-pro` |

`deepseek-flash` accepts text and image. `deepseek-v4-pro` accepts text. The base URL is `https://api.deepseek.com`. Authentication is `Authorization: Bearer`. Streaming is server-sent events ending in `data: [DONE]`. Tool calls use the OpenAI `tools` array. Usage includes `prompt_cache_hit_tokens` and `prompt_cache_miss_tokens`. The snapshot is `runtime/deepseek-models.json`.

`DEEPSEEK_THINKING=disabled` is sent by default. DeepSeek's own default is enabled. Set `enabled` to opt into thinking mode. `required` tool choice is not available while thinking is enabled.

OpenRouter (`https://openrouter.ai/api/v1`), Together AI (`https://api.together.ai/v1`), and fal.ai (`https://queue.fal.run`, `Authorization: Key`) are declared and refused until one of them is tested. A declared fallback is recorded as `not_verified` and is not called.

## What the router does not do

- It does not invent a model id that was not in the verified list or supplied by the operator.
- It does not retry HTTP 429 on the same provider.
- It does not hide a failed escalation. The log contains each attempt, the latency, the token counts, and the estimated cost.
- It does not start Hermes. `plan` is the argv for a profile, session, memory, and tools. `run` is the completion call.

## Recording

Each line has a timestamp, a truncated redacted task, and the decision. The API key is not a field. Review the log before copying it anywhere, in case a future provider returns a secret in a shape the redactor misses.
