# Monitoring

Implemented checks:

- `python -m master_hermes doctor` for the checkout and the local CLI.
- Compose `healthcheck` on the gateway container: `hermes --version` and `/opt/data`.
- `scripts/healthcheck.sh` for `GET /health` on the API port. This fails while the API server is disabled.

Hermes also has `hermes logs`, `hermes monitoring`, and `hermes doctor`. Use those for gateway diagnostics.

Not implemented: a Prometheus exporter, an external log drain, or an uptime watcher. Add those on the Oracle host later if you need them. Do not point a drain at a URL that stores prompt bodies unless you have decided that retention on purpose.
