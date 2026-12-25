---
name: civitai-photo
description: Write an ultra-realistic Civitai prompt and generate the image.
version: 0.1.0
author: Hermes Swarm
license: MIT
---
# Civitai photo

1. Start every prompt with: Nerd Greta, This is a photograph of a young adult woman with fair skin and freckles, brown hair tied in a messy bun, wearing black rectangular thick-rimmed glasses, curvy figure with a large bust, slim waist and wide hips with a full round butt. Change that sentence only when the operator asks.
2. For a batch, write the prompt list with that same sentence. When the operator asks for a full body, include: full length photo, head to toe, feet visible.
3. The default checkpoint is Z-Image Turbo (cfg 1, 10 steps). Pass model base only when asked.
4. Generate when the operator asks for an image. Quantity defaults to 1 and is never above 4.
5. Return the tool's file paths and copy every `[[civitai-image:...]]` line unchanged.
6. If the tool says Buzz is insufficient or moderation blocked the prompt, say that and stop.
