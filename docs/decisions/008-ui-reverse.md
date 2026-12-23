# ADR 008 — UI reverse is a profile plus a batch command

The study of a SaaS screen is two calls. Gemini 3.5 Flash-Lite (`gemini-3.5-flash-lite`) describes one screenshot as JSON, because that step has to see the image. `gemini-2.5-flash-lite` answers HTTP 404 for a new key. DeepSeek `deepseek-flash` reads those JSON files in filename order and writes `BUILD.md`. The profile `ui-reverse` carries the observation rules from `alextnetto/res` at `1d05d9c`. It does not browse the product and it does not use the Anvil copy of that skill.

A screenshot that shows a password, an API password, or a card is dropped. The warning names the file and not the secret. `GEMINI_API_KEY` stays in the environment. The free tier is the intended bill; the paid Flash-Lite rates are only the ceiling printed by `estimate`.

Rejected: sending the image to DeepSeek, and cloning the product's assets into the plan.
