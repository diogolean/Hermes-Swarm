# Changelog

## 0.1.0

First Master Swarm control-plane drop.

- Added the five Hermes profile distributions and their skills.
- Added the auto/manual model router, response checks, escalation cap, and decision log.
- Pinned the verified Hermes CLI version and the observed Docker Hub digests.
- Added Compose for the official Hermes image and an opt-in Caddy profile.
- Added Oracle preflight, deploy, and vault-fetch scripts that refuse to run unless opted in.
- Added unit tests, a secret scan, and CI.

Not in this version: a running Oracle deployment, Open WebUI, a PWA, or a proxy that sits in front of the Hermes API.
