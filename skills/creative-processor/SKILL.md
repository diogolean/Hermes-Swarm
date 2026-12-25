---
name: creative-processor
description: Process HERDZ images with metadata strip, blur, and optional play-button overlays. Zero LLM cost.
version: 0.1.0
author: Hermes Swarm
license: MIT
---
# Creative processor

Use Creative Studio for image cleanup. Do not invent processed files.

1. Pick source images from HERDZ media (`runpod-expert`, `civitai-expert`, or `processed`).
2. Apply combinable effects: `strip_metadata`, `blur_radius` 0-30, `blur_mode`, optional play button.
3. Write outputs only under `media/processed/`. Never overwrite or delete the original.
4. Natural language example: "take the latest 5 images from RunPod Expert, apply blur 12 + strip metadata without play button".
5. Paid Media Expert can send a processed file into the Creative Test Launcher after processing.

CLI:

```bash
python3 -m hermes_swarm.creative_studio --source runpod-expert --latest 5 --blur 12
```
