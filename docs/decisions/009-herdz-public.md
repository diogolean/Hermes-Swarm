# ADR 009 — HERDZ on a public hostname, MCP on a bearer token

The panel stays bound to `127.0.0.1:9120`. Tailscale Serve on port 8443 stays. A Cloudflare Tunnel is an outbound connection from the same VM to `https://herdz.diogolean.com`. The OCI security list does not gain a port. The Omni-Engine host is not part of this path.

Cloudflare Access with Google login covers the panel. `/mcp` and `/captains` bypass that browser login because machine clients cannot follow it. Those paths still require a HERDZ bearer token. The plaintext token is shown once. Storage keeps a SHA-256 hash.

Captains dial out. HERDZ does not listen for them on a public port of their own, and it does not connect inbound to a laptop or a WSL guest.

Rejected: publishing the panel on an Oracle ingress port, putting the tunnel token in the unit argv, and accepting the panel session cookie as an MCP credential.
