---
name: evidence
description: Save page screenshots and Gmail exports as files the panel can show.
version: 0.1.1
---
# Evidence

Use this when the operator wants a page, an email, or a set of files documented.

This profile keeps the terminal toolset off, so Hermes does not offer `browser_exec`. Tool search may show only `browser_vault`, which fills saved logins and does not navigate or take screenshots. Do not try to launch Chromium yourself.

For a public site, call `web_screenshot` with the `http` or `https` URL and a `run_id`. Set `pdf` to true when a PDF is useful. It saves a full-page PNG (and the PDF) under `/opt/data/artifacts/automation/<run-id>/`. Private and internal addresses are refused.

For mail, use `gmail_search`, then `gmail_read` when you need the body, `gmail_attachments` for files, and `gmail_export` for the original HTML, a PDF, and a full-page PNG.

Label anything you reconstruct. Do not present a summary as the original message.

Then call `artifact_bundle` with that `run_id` and a row for each file (source email id, date, subject, URL). Reply with the zip link and a short index of the files.
