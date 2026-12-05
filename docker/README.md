# Docker

`../docker-compose.yml` runs the official Hermes image:

- `gateway` with `gateway run`
- `dashboard` with `dashboard --host 0.0.0.0 --no-open --skip-build`

Both share the `hermes-data` volume mounted at `/opt/data`, which is the image's Hermes home. Ports are published on `127.0.0.1`.

`Caddyfile` is used only by `../docker-compose.edge.yml`, and only when Compose profile `edge` is selected. It proxies to `dashboard:9119` over HTTP.

The image digest and the reason `no-new-privileges` is absent are in [../docs/decisions/001-runtime.md](../docs/decisions/001-runtime.md) and [../docs/oracle-deployment.md](../docs/oracle-deployment.md).

This development environment does not have a Docker daemon. The Compose files were parsed in unit tests and were not started.
