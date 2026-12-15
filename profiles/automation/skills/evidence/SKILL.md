---
name: evidence
description: Save browser screenshots and Gmail exports as files the panel can show.
version: 0.1.0
---
# Evidence

Use this when the operator wants a page, an email, or a set of files documented.

Browse with the native browser toolset. It is headless and local. Save each screenshot under `/opt/data/artifacts/automation/<run-id>/`. Do not open a remote debugging port.

For mail, use `gmail_search` (it already includes from, subject, and date), then `gmail_read` with `full` or `offset` when the body is long. Use `gmail_attachments` to download files and `gmail_export` for the original HTML, a PDF, and a PNG. Those tools write the same artifacts folder.

Label anything you reconstruct. Do not present a summary as the original message.

When the set is complete, call `artifact_bundle` with that `run_id` and a row for each file (source email id, date, subject, URL). Reply with the image and file links the tools returned so the panel can show them.
