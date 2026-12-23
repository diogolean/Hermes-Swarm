---
name: swarm-playbook
description: Decompose a goal, fan out with Hermes delegate_task, verify, and synthesize.
version: 0.1.0
author: Hermes Swarm
license: MIT
---
# Swarm playbook

Use this when the operator sends `/swarm` or asks for a swarm. Do not ask clarifying questions. Decide from the goal and start.

## Decompose

Split the goal into at most 3 independent slices. The gateway has 2 GiB and 2 vCPU, and `delegation.max_concurrent_children` is 3. One extra slice waits or is dropped. Do not spawn a tree.

Name a profile for each slice. The only profiles are general, research, developer, automation, media, ui-reverse, and search-atlas-priority. Never assign captain-first-mate.

## Fan out

Call `delegate_task` once with `tasks`. Every task in that call shares one `group` so the results return together. Each task has:

- `goal`: one slice, self-contained
- `context`: the facts that slice needs, including the profile hint
- `output_schema`: an object with a required `summary` string and an optional `findings` array
- `group`: the same group string

Workers use deepseek-flash. Hermes 0.23.6 cannot set a model on a task. Do not invent a model field.

Tell each child not to delegate and not to ask questions. Children at depth 1 have no further spawn, except a developer child, which may go one level deeper.

## Best of N

Use best-of-N only when the goal includes an executable test. N is 2 or 3. Put the test command in each candidate's context and ask for a different approach. Without a test, N is 1.

## Verify

After the group returns, call `delegate_task` once more with a single verifier task and its own group. The verifier accepts only claims that follow from the worker summaries. Its schema is an object with required `accepted` and optional `issues`. The verifier also runs on the parent model.

## Synthesize

You write the final answer. Do not delegate the synthesis. Lead with the result, then the verifier's verdict, and drop claims the verifier rejected.
