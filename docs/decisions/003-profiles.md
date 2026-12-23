# ADR 003 — Native profile isolation

Hermes profiles are separate homes: config, soul, skills, memory, and sessions. `hermes profile install` loads a directory that contains `distribution.yaml`.

The five profiles are distributions in `profiles/`. Tool permissions are Hermes toolsets plus `agent.disabled_toolsets`, so a delegated child does not get back a tool the profile removed. Delegation limits use the native `delegation` block, including worktree isolation on the developer profile.

Rejected: a custom process-per-agent supervisor that would hide Hermes' own profile and kanban tools.
