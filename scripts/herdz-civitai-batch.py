#!/usr/bin/env python3
"""Submit a list of Civitai prompts with no model call.

Each prompt should start with the fixed Greta description unless the operator
asked to change her look: Nerd Greta, This is a photograph of a young adult
woman with fair skin and freckles, brown hair tied in a messy bun, wearing
black rectangular thick-rimmed glasses, curvy figure with a large bust, slim
waist and wide hips with a full round butt. The submit path adds that sentence
when it is missing. For a full body, include: full length photo, head to toe, feet visible.

Reads CIVITAI_API_KEY from the environment. Does not print it.

    PYTHONPATH=src python3 scripts/herdz-civitai-batch.py --home /srv/hermes --prompts prompts.json --buzz-cap 40
"""

from __future__ import annotations

import argparse
import json
import sys
import urllib.request
from pathlib import Path

from hermes_swarm.civitai_gen import CivitaiError, run_batch


def main() -> int:
    parser = argparse.ArgumentParser(description="Run a Civitai image batch")
    parser.add_argument("--home", required=True)
    parser.add_argument("--prompts", required=True, help="JSON list of prompt strings")
    parser.add_argument("--buzz-cap", required=True, type=float)
    parser.add_argument("--agent", default="civitai-expert")
    args = parser.parse_args()
    raw = json.loads(Path(args.prompts).read_text(encoding="utf-8"))
    prompts = [str(item.get("prompt") if isinstance(item, dict) else item).strip() for item in raw]
    try:
        result = run_batch(
            Path(args.home),
            [item for item in prompts if item],
            opener=urllib.request.urlopen,
            agent=args.agent,
            buzz_cap=args.buzz_cap,
        )
    except CivitaiError as exc:
        print(str(exc), file=sys.stderr)
        return 1
    print(result.get("text") or result.get("status") or "")
    return 0 if result.get("status") in {"done", "capped"} else 1


if __name__ == "__main__":
    raise SystemExit(main())
