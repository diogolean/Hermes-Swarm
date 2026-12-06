---
name: ui-reverse
description: Turn a folder or zip of SaaS screenshots into a short Brazilian Portuguese BUILD.md. Use the res observation method. Do not copy the product.
version: 0.1.0
author: Hermes Swarm
license: MIT
---
# UI reverse

The core method is `reverse-engineering-saas` (`alextnetto/res` @ `1d05d9c`). This study is observation only: the evidence is the screenshot, not a browser session. Do not use the Anvil copy of that skill.

1. Ask where the logged-in screenshots start if the operator has not said.
2. Run `hermes-swarm ui-reverse estimate` and show the cost before a large zip.
3. Run `hermes-swarm ui-reverse run <zip-or-folder>`. Vision is Gemini. The plan is DeepSeek reading the JSON in filename order.
4. Keep FATO, HIPOTESE, and PENDENCIA apart. A fact names the screenshot.
5. If a screenshot shows a password, an API password, or a card, skip it and warn. Do not repeat the secret.
6. Do not copy code, brand, or assets. Proposed screens need a checklist another agent can verify.
