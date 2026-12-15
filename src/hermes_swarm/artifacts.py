"""Files the panel can show from a Hermes run.

Artifacts live under ``<home>/artifacts/<agent>/<run>/``. The gateway sees the
same tree at ``/opt/data/artifacts`` because ``/srv/hermes`` is mounted there.
Nothing in this module opens a port.
"""

from __future__ import annotations

import csv
import io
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


def bundle_run(home: Path, agent: str, run_id: str, rows: list[dict[str, str]] | None = None) -> dict[str, str]:
    """Zip every file in the run folder plus index.md and index.csv."""
    folder = run_dir(home, agent, run_id)
    listed = rows if rows is not None else []
    known = {path.name for path in folder.iterdir() if path.is_file() and path.name not in {"index.md", "index.csv", "bundle.zip"}}
    by_name = {str(item.get("name") or ""): item for item in listed if isinstance(item, dict)}
    index_rows = []
    for name in sorted(known):
        item = by_name.get(name, {})
        index_rows.append(
            {
                "name": name,
                "source": str(item.get("source") or ""),
                "date": str(item.get("date") or ""),
                "subject": str(item.get("subject") or ""),
                "url": str(item.get("url") or ""),
            }
        )
    md = ["# Artifacts", "", "| File | Source | Date | Subject | URL |", "| --- | --- | --- | --- | --- |"]
    for row in index_rows:
        md.append(
            "| {name} | {source} | {date} | {subject} | {url} |".format(
                name=row["name"].replace("|", "/"),
                source=row["source"].replace("|", "/"),
                date=row["date"].replace("|", "/"),
                subject=row["subject"].replace("|", "/"),
                url=row["url"].replace("|", "/"),
            )
        )
    index_md = folder / "index.md"
    index_md.write_text("\n".join(md) + "\n", encoding="utf-8")
    own_path(index_md, directory=False)
    buffer = io.StringIO()
    writer = csv.DictWriter(buffer, fieldnames=["name", "source", "date", "subject", "url"])
    writer.writeheader()
    writer.writerows(index_rows)
    index_csv = folder / "index.csv"
    index_csv.write_text(buffer.getvalue(), encoding="utf-8")
    own_path(index_csv, directory=False)
    archive = folder / "bundle.zip"
    with zipfile.ZipFile(archive, "w", compression=zipfile.ZIP_DEFLATED) as zipped:
        for path in sorted(folder.iterdir()):
            if path.is_file() and path.name != "bundle.zip":
                zipped.write(path, arcname=path.name)
    own_path(archive, directory=False)
    return {"name": "bundle.zip", "path": container_path(agent, run_id, "bundle.zip"), "url": public_url(agent, run_id, "bundle.zip")}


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
