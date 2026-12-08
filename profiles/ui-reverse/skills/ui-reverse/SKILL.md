---
name: ui-reverse
description: Turn a folder or zip of SaaS screenshots into a short Brazilian Portuguese BUILD.md. Use the res observation method. Do not copy the product.
version: 0.1.0
author: Hermes Swarm
license: MIT
---
# UI reverse

The core method is the installed `res` skill (`alextnetto/res` @
`1d05d9c4a9f96d3cd94e9fa49609f98d7e4b4563`). Before analysis, load its real
`SKILL.md` from this profile's skill registry. The study must stop with
`skill res não encontrada` if that file is absent; citing this paragraph is not
a substitute for loading it. This study is observation only: the evidence is
the screenshot, not a browser session. Do not use the Anvil copy of that skill.

1. Ask where the logged-in screenshots start if the operator has not said.
2. Run `hermes-swarm ui-reverse estimate` and show the cost before a large zip.
3. The panel and the Telegram topic run the study. This profile has no terminal. Vision is always Gemini 3.5 Flash-Lite (`gemini-3.5-flash-lite`). Gemini 2.5 Flash-Lite is not available to a new key. The BUILD.md writer is DeepSeek V4 Flash (`deepseek-flash`) or DeepSeek V4 Pro (`deepseek-v4-pro`) by default in the panel; you can also pick Gemini 4 Hydrogen (`gemini-4-hydrogen`), with DeepSeek V4 Pro as fallback if Hydrogen fails. `/flash` and `/v4` are DeepSeek shortcuts. `/hydrogen` selects Hydrogen for the topic model. `/modelo <id>` selects the full id.
4. Keep FATO, HIPOTESE, and PENDENCIA apart. A fact names the screenshot.
5. If a screenshot shows a password, an API password, or a card, skip it and warn. Do not repeat the secret.
6. Do not copy code, brand, or assets. Proposed screens need a checklist another agent can verify.
