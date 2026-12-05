---
name: webhook-contract
description: Describe an inbound webhook before enabling it.
version: 0.1.0
author: Master Hermes
license: MIT
---
# Webhook contract

Before enabling a webhook:

1. Name the sender and the event types.
2. Require Hermes webhook signature verification. Do not accept unsigned bodies.
3. State the profile that will handle the event and the toolsets it is allowed to use.
4. Keep the route disabled until a secret is stored in the profile `.env`, not in git.
