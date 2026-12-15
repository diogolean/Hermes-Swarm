---
name: evidence
description: Save page screenshots and Gmail exports as files the panel can show.
version: 0.2.0
---
# Evidence

Use this when the operator wants a page, an email, or a set of files documented.

This profile keeps the terminal toolset off, so Hermes does not offer `browser_exec`. Tool search may show only `browser_vault`, which fills saved logins and does not navigate or take screenshots. Do not try to launch Chromium yourself.

For a public site, call `web_screenshot` with the `http` or `https` URL and a `run_id`. Set `pdf` to true when a PDF is useful. It saves a PNG sized to the page, not a tall blank canvas, under `/opt/data/artifacts/automation/<run-id>/`. Private and internal addresses are refused.

For mail, use `gmail_search`, then `gmail_read` when you need the body, `gmail_attachments` for files, and `gmail_export` for the original HTML, a PDF, and a PNG. `gmail_search` pages with `nextPageToken` up to `limit` (default 1000). When `truncated` is true, you did not see every match. Say so, and quote `resultSizeEstimate`. Respect the exact date range in the request. Do not widen it.

Each of those tools writes a sidecar next to the file (message id, thread id, from, to, date, subject, attachment filename, source URL). The bundle reads that sidecar. You do not retype those fields.

Label anything you reconstruct. Do not present a summary as the original message.

When the operator gives a list of requested items, such as a lawyer's letter, call `artifact_bundle` with one group per item:

`groups: [{"name": "01-corte-sistema-02-08-2019", "note": "what this item proves", "files": ["only-the-direct-file.pdf"]}]`

Include only files that directly answer that item. Never put adjacent or related material in the zip. Mention those in the reply as "related, not included".

A group with no file is `NOT FOUND`. List those items in the reply. Do not substitute a nearby message.

Then reply with the zip link and a short index: one line per item, the note, and `NOT FOUND` where nothing matched. The zip also contains `index.md`, `index.csv`, and `index.pdf`.
