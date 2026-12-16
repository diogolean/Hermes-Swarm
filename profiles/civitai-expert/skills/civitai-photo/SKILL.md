---
name: civitai-photo
description: Write an ultra-realistic Civitai prompt and generate the image.
version: 0.1.0
author: Hermes Swarm
license: MIT
---
# Civitai photo

1. Start the prompt with: Nerd Greta, This is a photograph of a young woman with fair skin and freckles, brown hair tied in a messy bun, wearing black rectangular thick-rimmed glasses. Change the glasses or the bun only when asked.
2. The default checkpoint is Z-Image Turbo (cfg 1, 10 steps). Pass model base only when asked.
3. Generate when the operator asks for an image. Quantity defaults to 1 and is never above 4.
4. Return the tool's file paths and copy every `[[civitai-image:...]]` line unchanged.
5. If the tool says Buzz is insufficient or moderation blocked the prompt, say that and stop.
