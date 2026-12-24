"""Files the panel can show from a Hermes run.

Artifacts live under ``<home>/artifacts/<agent>/<run>/``. The gateway sees the
same tree at ``/opt/data/artifacts`` because ``/srv/hermes`` is mounted there.
Nothing in this module opens a port.
"""

from __future__ import annotations

import csv
import hashlib
import html
import io
import json
import os
import re
import zipfile
from pathlib import Path

_AGENT = re.compile(r"^[a-z][a-z0-9-]{0,40}$")
_RUN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,80}$")
_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,120}$")


class ArtifactError(ValueError):
    """The requested artifact is not a file this panel may serve."""


def artifacts_root(home: Path) -> Path:
    return Path(home) / "artifacts"


def own_path(path: Path, *, directory: bool) -> None:
    """Panel runs as root. Hermes in the gateway is uid 10000."""
    uid = int(os.environ.get("HERMES_ARTIFACT_UID") or os.environ.get("HERMES_UID") or "10000")
    gid = int(os.environ.get("HERMES_ARTIFACT_GID") or os.environ.get("HERMES_GID") or "10000")
    try:
        os.chown(path, uid, gid)
    except OSError:
        pass
    path.chmod(0o755 if directory else 0o644)


def run_dir(home: Path, agent: str, run_id: str) -> Path:
    _check(agent, run_id, "index.md")
    root = artifacts_root(home)
    agent_dir = root / agent
    folder = agent_dir / run_id
    root.mkdir(parents=True, exist_ok=True)
    agent_dir.mkdir(parents=True, exist_ok=True)
    folder.mkdir(parents=True, exist_ok=True)
    for path in (root, agent_dir, folder):
        own_path(path, directory=True)
    return folder


def public_url(agent: str, run_id: str, name: str) -> str:
    _check(agent, run_id, name)
    return f"/api/artifacts/file?agent={agent}&run={run_id}&name={name}"


def container_path(agent: str, run_id: str, name: str) -> str:
    _check(agent, run_id, name)
    return f"/opt/data/artifacts/{agent}/{run_id}/{name}"


def meta_name(filename: str) -> str:
    """Sidecar next to an artifact. A long filename keeps a short hashed name."""
    candidate = filename + ".meta.json"
    if _NAME.fullmatch(candidate):
        return candidate
    digest = hashlib.sha256(filename.encode()).hexdigest()[:12]
    return f"meta-{digest}.json"


def is_meta_name(name: str) -> bool:
    if name.endswith(".meta.json"):
        return True
    return bool(re.fullmatch(r"meta-[0-9a-f]{12}\.json", name))


def write_meta(home: Path, agent: str, run_id: str, filename: str, meta: dict) -> None:
    payload = {
        "message_id": str(meta.get("message_id") or ""),
        "thread_id": str(meta.get("thread_id") or ""),
        "from": str(meta.get("from") or ""),
        "to": str(meta.get("to") or ""),
        "date": str(meta.get("date") or ""),
        "subject": str(meta.get("subject") or ""),
        "attachment_filename": str(meta.get("attachment_filename") or ""),
        "source_url": str(meta.get("source_url") or ""),
    }
    write_bytes(home, agent, run_id, meta_name(filename), json.dumps(payload, ensure_ascii=False).encode())


def read_meta(folder: Path, filename: str) -> dict:
    path = folder / meta_name(filename)
    if not path.is_file():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}
    return data if isinstance(data, dict) else {}


def write_bytes(home: Path, agent: str, run_id: str, name: str, data: bytes) -> dict[str, str]:
    path = resolve_artifact(home, agent, run_id, name, create=True)
    path.write_bytes(data)
    own_path(path, directory=False)
    return {"name": name, "path": container_path(agent, run_id, name), "url": public_url(agent, run_id, name)}


def resolve_artifact(home: Path, agent: str, run_id: str, name: str, *, create: bool = False) -> Path:
    """Return a file under the artifacts tree. ``..`` and absolute names are refused."""
    _check(agent, run_id, name)
    if is_captain_agent(agent):
        raise ArtifactError("that profile is not available")
    root = (artifacts_root(home) / agent / run_id).resolve()
    if create:
        root.mkdir(parents=True, exist_ok=True)
        for path in (artifacts_root(home), artifacts_root(home) / agent, root):
            if path.exists():
                own_path(path, directory=True)
    target = (root / name).resolve()
    if target != root and root not in target.parents:
        raise ArtifactError("artifact path is not allowed")
    if not create and not target.is_file():
        raise ArtifactError("artifact was not found")
    return target


def is_captain_agent(agent: str) -> bool:
    folded = (agent or "").lower()
    return "captain" in folded or "first-mate" in folded or "firstmate" in folded


_INDEX_FILES = {"index.md", "index.csv", "index.pdf", "index.html", "bundle.zip"}
_INDEX_FIELDS = ["group", "note", "status", "name", "source", "from", "date", "subject", "attachment", "url"]


def bundle_run(
    home: Path,
    agent: str,
    run_id: str,
    rows: list[dict] | None = None,
    groups: list[dict] | None = None,
) -> dict[str, str]:
    """Zip the run, with index.md, index.csv, and index.pdf filled from sidecars."""
    folder = run_dir(home, agent, run_id)
    by_name = {str(item.get("name") or ""): item for item in (rows or []) if isinstance(item, dict)}
    sections = _sections(folder, by_name, groups)
    missing = [section["group"] for section in sections if section["status"] == "NOT FOUND" and section["group"]]
    _write_index(folder, sections)
    _write_index_pdf(home, folder, sections)
    archive = folder / "bundle.zip"
    with zipfile.ZipFile(archive, "w", compression=zipfile.ZIP_DEFLATED) as zipped:
        for name in ("index.md", "index.csv", "index.pdf"):
            path = folder / name
            if path.is_file():
                zipped.write(path, arcname=name)
        if groups is None:
            for path in sorted(folder.iterdir()):
                if path.is_file() and path.name not in _INDEX_FILES and not is_meta_name(path.name):
                    zipped.write(path, arcname=path.name)
                    meta = folder / meta_name(path.name)
                    if meta.is_file():
                        zipped.write(meta, arcname=meta.name)
        else:
            for section in sections:
                if section["status"] != "found":
                    continue
                group = section["group"]
                for row in section["rows"]:
                    path = folder / row["name"]
                    if path.is_file():
                        zipped.write(path, arcname=f"{group}/{path.name}")
                    meta = folder / meta_name(row["name"])
                    if meta.is_file():
                        zipped.write(meta, arcname=f"{group}/{meta.name}")
    own_path(archive, directory=False)
    saved = {"name": "bundle.zip", "path": container_path(agent, run_id, "bundle.zip"), "url": public_url(agent, run_id, "bundle.zip")}
    if missing:
        saved["missing"] = ",".join(missing)
    return saved


def _sections(folder: Path, by_name: dict, groups: list[dict] | None) -> list[dict]:
    if groups is None:
        names = sorted(
            path.name
            for path in folder.iterdir()
            if path.is_file() and path.name not in _INDEX_FILES and not is_meta_name(path.name)
        )
        return [{"group": "", "note": "", "status": "found" if names else "NOT FOUND", "rows": [_index_row(folder, by_name, name) for name in names]}]
    sections = []
    for item in groups:
        if not isinstance(item, dict):
            raise ArtifactError("artifact path is not allowed")
        group = _group_name(str(item.get("name") or ""))
        note = " ".join(str(item.get("note") or "").split())[:1000]
        files = item.get("files") if isinstance(item.get("files"), list) else []
        names = []
        for raw in files:
            name = str(raw or "")
            _check("automation", "run", name)
            if (folder / name).is_file() and not is_meta_name(name):
                names.append(name)
        if not names:
            sections.append({"group": group, "note": note, "status": "NOT FOUND", "rows": []})
        else:
            sections.append(
                {
                    "group": group,
                    "note": note,
                    "status": "found",
                    "rows": [_index_row(folder, by_name, name, group=group, note=note) for name in names],
                }
            )
    return sections


def _group_name(name: str) -> str:
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,80}", name):
        raise ArtifactError("artifact path is not allowed")
    return name


def _index_row(folder: Path, by_name: dict, name: str, *, group: str = "", note: str = "") -> dict:
    meta = read_meta(folder, name)
    item = by_name.get(name, {})
    return {
        "group": group,
        "note": note,
        "status": "found",
        "name": name,
        "source": str(item.get("source") or meta.get("message_id") or ""),
        "from": str(item.get("from") or meta.get("from") or ""),
        "date": str(item.get("date") or meta.get("date") or ""),
        "subject": str(item.get("subject") or meta.get("subject") or ""),
        "attachment": str(item.get("attachment") or meta.get("attachment_filename") or ""),
        "url": str(item.get("url") or meta.get("source_url") or ""),
    }


def _cell(value: str) -> str:
    return value.replace("|", "/").replace("\n", " ").strip()


def _write_index(folder: Path, sections: list[dict]) -> None:
    md = ["# Artifacts", ""]
    flat: list[dict] = []
    for section in sections:
        if section["group"]:
            md.append(f"## {_cell(section['group'])}")
            md.append("")
        if section["note"]:
            md.append(_cell(section["note"]))
            md.append("")
        if section["status"] == "NOT FOUND":
            md.append("NOT FOUND")
            md.append("")
            flat.append(
                {
                    "group": section["group"],
                    "note": section["note"],
                    "status": "NOT FOUND",
                    "name": "NOT FOUND",
                    "source": "",
                    "from": "",
                    "date": "",
                    "subject": "",
                    "attachment": "",
                    "url": "",
                }
            )
            continue
        md.extend(
            [
                "| File | Source | From | Date | Subject | Attachment | URL |",
                "| --- | --- | --- | --- | --- | --- | --- |",
            ]
        )
        for row in section["rows"]:
            flat.append(row)
            md.append(
                "| {name} | {source} | {from} | {date} | {subject} | {attachment} | {url} |".format(**{key: _cell(row[key]) for key in ("name", "source", "from", "date", "subject", "attachment", "url")})
            )
        md.append("")
    index_md = folder / "index.md"
    index_md.write_text("\n".join(md).rstrip() + "\n", encoding="utf-8")
    own_path(index_md, directory=False)
    buffer = io.StringIO()
    writer = csv.DictWriter(buffer, fieldnames=_INDEX_FIELDS)
    writer.writeheader()
    writer.writerows(flat)
    index_csv = folder / "index.csv"
    index_csv.write_text(buffer.getvalue(), encoding="utf-8")
    own_path(index_csv, directory=False)


def _index_document(sections: list[dict]) -> str:
    parts = [
        "<!DOCTYPE html><html><head><meta charset=\"utf-8\"><title>Artifacts</title>",
        "<style>",
        "body{font-family:Georgia,serif;margin:32px;color:#1a1a1a}",
        "h1{font-size:22px;font-weight:600;margin:0 0 18px}",
        "h2{font-size:16px;margin:28px 0 8px}",
        "p{margin:0 0 12px}",
        "table{border-collapse:collapse;width:100%;margin:0 0 8px}",
        "th,td{border:1px solid #ccc;padding:6px 8px;text-align:left;font-size:12px;vertical-align:top}",
        "th{background:#f4f4f4}",
        ".missing{color:#8a3b3b;font-weight:600}",
        "</style></head><body><h1>Artifacts</h1>",
    ]
    for section in sections:
        if section["group"]:
            parts.append(f"<h2>{html.escape(section['group'])}</h2>")
        if section["note"]:
            parts.append(f"<p>{html.escape(section['note'])}</p>")
        if section["status"] == "NOT FOUND":
            parts.append("<p class=\"missing\">NOT FOUND</p>")
            continue
        parts.append("<table><thead><tr>")
        for label in ("File", "Source", "From", "Date", "Subject", "Attachment", "URL"):
            parts.append(f"<th>{label}</th>")
        parts.append("</tr></thead><tbody>")
        for row in section["rows"]:
            parts.append("<tr>")
            for key in ("name", "source", "from", "date", "subject", "attachment", "url"):
                parts.append(f"<td>{html.escape(row[key])}</td>")
            parts.append("</tr>")
        parts.append("</tbody></table>")
    parts.append("</body></html>")
    return "".join(parts)


def _write_index_pdf(home: Path, folder: Path, sections: list[dict]) -> None:
    from hermes_swarm.chromium_render import RenderError, render_documents

    document = _index_document(sections)
    html_path = folder / "index.html"
    html_path.write_text(document, encoding="utf-8")
    own_path(html_path, directory=False)
    pdf_path = folder / "index.pdf"
    try:
        render_documents(html_path, pdf_path, None, home=home)
    except RenderError as exc:
        raise ArtifactError(str(exc)) from None
    if pdf_path.is_file():
        own_path(pdf_path, directory=False)


def _check(agent: str, run_id: str, name: str) -> None:
    if not _AGENT.fullmatch(agent or "") or not _RUN.fullmatch(run_id or "") or not _NAME.fullmatch(name or ""):
        raise ArtifactError("artifact path is not allowed")
    if name in {".", ".."} or "/" in name or "\\" in name:
        raise ArtifactError("artifact path is not allowed")


def content_type(name: str) -> str:
    suffix = Path(name).suffix.lower()
    return {
        ".png": "image/png",
        ".jpg": "image/jpeg",
        ".jpeg": "image/jpeg",
        ".gif": "image/gif",
        ".webp": "image/webp",
        ".pdf": "application/pdf",
        ".html": "text/html; charset=utf-8",
        ".md": "text/markdown; charset=utf-8",
        ".csv": "text/csv; charset=utf-8",
        ".zip": "application/zip",
        ".txt": "text/plain; charset=utf-8",
    }.get(suffix, "application/octet-stream")
