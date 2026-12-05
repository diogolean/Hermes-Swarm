# ADR 006 — Oracle files are inert until an operator opts in

`deploy/oracle/deploy.sh` and `fetch-secrets.sh` exit before Docker or OCI calls unless their opt-in variables are set. Deploy also refuses `CI` and `GITHUB_ACTIONS`. Fetch refuses Cursor Cloud and refuses to run unless `HERMES_SWARM_ENV` is `staging` or `production`.

No instance shape, IP, subnet OCID, or port opening is baked in. Compose defaults are loopback and a small memory budget that the operator overrides.

Rejected: running Terraform or `docker compose up` from the development agent, and a Tailscale container that starts without a key.
