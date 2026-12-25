---
name: self-evolve
description: Propose a HERDZ self-evolution change on an isolated branch, wait for green CI, and never deploy without human approval.
version: 0.1.0
author: Hermes Swarm
license: MIT
---
# Self-evolve

Use this when the operator asks HERDZ or Captain to improve HERDZ itself.

1. Never edit the production deploy directory or treat `/herdz` as writable. Production stays read-only.
2. Create a proposal through `/api/self-evolve/proposals` or the Self-Evolution panel.
3. Work only in `/workspace/herdz-evolve/<id>` on branch `self-evolve/<slug>-<short_ts>`.
4. Commit with Diogo's GitHub author identity. The message may append `Built with HERDZ`.
5. Run pytest, `node --check`, and the standing invariants. Open a PR when GitHub is connected.
6. Deploy only after `tests_passed` is true, RunPod is idle, and the operator clicks Approve & Deploy with `confirm_deploy: true`.
7. If the health probe fails, the deploy rolls back automatically.
