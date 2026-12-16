---
name: civitai-photo
description: Write an ultra-realistic Civitai prompt and generate the image.
version: 0.1.0
author: Hermes Swarm
license: MIT
---
# Civitai photo

1. Write the prompt in English with the subject, camera, lens, lighting, and skin texture.
2. Keep Greta's identity by passing the Nerd Greta LoRA and its trigger word to `civitai_generate`.
3. Generate when the operator asks for an image. Quantity defaults to 1 and is never above 4.
4. Return the tool's file paths and copy every `[[civitai-image:...]]` line unchanged.
5. If the tool says Buzz is insufficient or moderation blocked the prompt, say that and stop.
