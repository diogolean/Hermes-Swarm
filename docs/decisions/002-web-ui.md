# ADR 002 — One web interface

Hermes ships a dashboard (`hermes dashboard`, port 9119) and an OpenAI-compatible API on the gateway (`127.0.0.1:8642` when enabled). Hermes documents Open WebUI as a possible client of that API.

Open WebUI is not installed. A second UI would add another account database and another place for API keys. The native dashboard is the browser UI. Its authentication, including the June 2026 rule that a public bind cannot disable auth, stays in Hermes.

The pinned web source has no web app manifest or service worker. A PWA is not claimed. Building one in this repository would be a second frontend, so it is not started.

Rejected: bundling Open WebUI, and writing a custom chat UI.
