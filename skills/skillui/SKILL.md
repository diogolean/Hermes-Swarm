---
name: skillui
description: Extract a reusable design system from a local UI project or a public URL with the pinned SkillUI CLI.
version: 1.0.0
author: Hermes Swarm
license: MIT
---
# SkillUI wrapper

This is a Hermes Swarm wrapper around Amaan's open-source
[`amaancoderx/npxskillui`](https://github.com/amaancoderx/npxskillui) package,
licensed under MIT. The wrapper is maintained here; it is not an upstream
SkillUI skill.

## When to use

Use SkillUI during UI Reverse work when the operator wants design tokens,
typography, colors, spacing, components, or a reusable design-system document
extracted from a local frontend. Prefer local directory mode because it is
deterministic and does not require browser automation. This wrapper does not
expose URL, repository-clone, or Ultra mode.

## Inputs and outputs

- Input: a readable local frontend directory already stored under this Hermes
  home's `attachments` or `ui-reverse` tree.
- Output: a new directory containing generated `SKILL.md`, `DESIGN.md`,
  references, and token files. Never overwrite the source project.
- No API key, paid service, or secret is required. Never pass credentials,
  private URLs, cookies, or environment values to the tool.

## Invocation

The constrained Hermes Swarm command is:

`hermes-swarm skills run skillui --input INPUT_DIRECTORY --output-name NAME`

It accepts only local directories under the persistent `attachments` or
`ui-reverse` trees, passes no provider secrets to the child process, and writes
under `ui-reverse/skillui-out`.

The underlying pinned executable is:

`/opt/data/skills-cache/npm/skillui/node_modules/.bin/skillui`

For a local project:

`hermes-swarm skills run skillui --input INPUT_DIRECTORY --output-name NAME`

The Hermes Swarm host installation uses package `skillui` version `1.3.4`,
verified with the exact npm SHA-512 integrity stored in
`skills/manifest.yaml`. The matching upstream source is pinned to commit
`d49998afcbc98260da88da91a5282352ad64a983`.

## UI Reverse handoff

Read the generated `SKILL.md` and `DESIGN.md`, compare their claims with the
screenshots, and label unsupported conclusions as hypotheses. SkillUI assists
with structure; Gemini remains the only visual-analysis engine for uploaded
images. Do not claim SkillUI inspected an image.
