# ADR 004 — Router selects, Hermes fallback retries transport

Hermes `fallback` runs when the primary model returns a rate limit, overload, or connection error. That is not a quality escalation.

Master Hermes classifies tasks with local rules and checks tool-call JSON, empty answers, truncated `finish_reason`, and optional JSON content. Those failures move once to the strong slot. Transport failures do not, unless `ROUTER_ESCALATE_ON_TECHNICAL=true`. The budget is capped at 3 and the strong slot is never retried by this layer.

Provider names come from the installed registry. Model ids come only from the environment. The router does not stand in front of the HTTP API. `plan` prints a Hermes command.

Rejected: an LLM-as-judge router (it needs a model id this repository must not invent) and a silent retry loop.
