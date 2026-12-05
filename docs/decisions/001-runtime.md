# ADR 001 — Hermes is the runtime

The official Hermes Agent v0.23.6 is installed in the development environment and its CLI works. Master Hermes does not vendor that tree and does not reinstall it when `hermes` is already on `PATH`.

Compose uses the published image `nousresearch/hermes-agent` pinned to the Docker Hub `stable` digest observed on 2026-12-05. The container was not started here, so the version string inside the image is not claimed to equal the CLI version. `runtime/PIN` records both facts.

Rejected: copying Hermes into this repository, and building a second agent loop.
