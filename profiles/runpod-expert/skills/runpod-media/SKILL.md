---
name: runpod-media
description: Generate a RunPod image or video and return the media lines.
version: 0.1.0
author: Hermes Swarm
license: MIT
---
# RunPod media

1. Check the pod with `runpod_status` before a long job.
2. Start the pod only when the operator asks, and only after the cost is confirmed.
3. Use `runpod_generate_image` or `runpod_generate_video`.
4. Reply with the count and the media lines. Do not mention file paths.
