#!/usr/bin/env python3
"""Skills doctor for Hermes gateway containers (stdlib only, reads JSON snapshot).

Reads HERMES_SWARM_HOME/skills-cache/manifest.snapshot.json written by skills sync.
Prints the same line format as `hermes-swarm skills doctor`.
"""

from __future__ import annotations

import argparse
import json
import subprocess
import sys
from pathlib import Path

_SHA_LEN = 40


def _git_head(repo: Path) -> str:
    if not (repo / ".git").is_dir():
        return ""
    result = subprocess.run(
        ["git", "-C", str(repo), "rev-parse", "HEAD"],
        check=False,
        text=True,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
    )
    return result.stdout.strip() if result.returncode == 0 else ""


def _inspect_link(home: Path, profile: str, name: str) -> dict[str, str]:
    link = home / "profiles" / profile / "skills" / name
    if not link.exists():
        return {"target": "", "resolved": "", "error": "skill symlink missing"}
    if link.is_symlink():
        target_text = str(link.readlink())
        target = Path(target_text)
        if not target.is_absolute():
            target = (link.parent / target).resolve()
        resolved = target / "SKILL.md"
        error = ""
        if target.is_absolute() and str(home) not in str(target):
            error = "symlink target is absolute"
        elif "/srv/hermes" in target_text or "/opt/data" in target_text:
            error = "symlink embeds a host mount prefix"
        elif not resolved.is_file():
            error = "SKILL.md not found after resolving symlink"
        return {"target": target_text, "resolved": str(resolved), "error": error}
    skill_md = link / "SKILL.md"
    if link.is_dir() and skill_md.is_file():
        return {"target": "", "resolved": str(skill_md.resolve()), "error": ""}
    return {"target": "", "resolved": "", "error": "skill symlink missing"}


def _skill_sha(skill_root: Path, home: Path) -> str:
    meta = skill_root / ".skill-source.json"
    if meta.is_file():
        try:
            row = json.loads(meta.read_text(encoding="utf-8"))
            git_root = row.get("git_root") or ""
            if git_root:
                root = home / git_root if not Path(git_root).is_absolute() else Path(git_root)
                if (root / ".git").is_dir():
                    return _git_head(root)
        except (OSError, json.JSONDecodeError):
            pass
    result = subprocess.run(
        ["git", "-C", str(skill_root), "rev-parse", "--show-toplevel"],
        check=False,
        text=True,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
    )
    if result.returncode != 0:
        return ""
    return _git_head(Path(result.stdout.strip()))


def _npm_skillui(home: Path) -> dict[str, str]:
    base = home / "skills-cache" / "npm" / "skillui"
    stamp = base / ".verified.json"
    binary = base / "node_modules" / ".bin" / "skillui"
    row = {"npm_version": "", "npm_verified": "missing"}
    if stamp.is_file():
        try:
            payload = json.loads(stamp.read_text(encoding="utf-8"))
            if isinstance(payload, dict):
                row["npm_version"] = str(payload.get("version") or "")
                row["npm_verified"] = "ok" if binary.is_file() else "binary missing"
        except (OSError, json.JSONDecodeError):
            row["npm_verified"] = "invalid"
    return row


def _cached_skill_md(home: Path, entry: dict) -> Path | None:
    name = str(entry["name"])
    if entry.get("source") == "local-wrapper":
        wrapper = home / "skills-cache" / "wrappers" / name / "SKILL.md"
        return wrapper if wrapper.is_file() else None
    clone = home / "skills-cache" / "git" / name
    skill_path = entry.get("skill_path") or ""
    candidate = (clone / str(skill_path) / "SKILL.md").resolve()
    try:
        if clone.resolve() in candidate.parents or clone.resolve() == candidate.parent:
            return candidate if candidate.is_file() else None
    except OSError:
        return None
    return candidate if candidate.is_file() else None


def doctor(home: Path, profile: str, snapshot: Path) -> list[dict]:
    raw = json.loads(snapshot.read_text(encoding="utf-8"))
    entries = raw.get("skills") if isinstance(raw, dict) else None
    if not isinstance(entries, list):
        raise SystemExit("manifest.snapshot.json must contain a skills list")
    rows: list[dict] = []
    for entry in entries:
        if not isinstance(entry, dict):
            continue
        name = str(entry.get("name") or "")
        if profile not in (entry.get("profiles") or []):
            continue
        if not entry.get("enabled", True):
            rows.append(
                {
                    "name": name,
                    "profile": profile,
                    "status": "disabled",
                    "path": "",
                    "link_target": "",
                    "first_line": "",
                    "sha": "",
                    "error": str(entry.get("note") or "disabled"),
                }
            )
            continue
        expected = str(entry.get("commit") or "")
        link = _inspect_link(home, profile, name)
        cache_md = _cached_skill_md(home, entry)
        path = link.get("resolved") or (str(cache_md) if cache_md else "")
        error = link.get("error") or ""
        if not path:
            error = error or "SKILL.md not installed"
        skill_root = Path(path).parent if path else Path()
        sha = _skill_sha(skill_root, home) if path else ""
        if expected and sha and sha != expected:
            sha_err = f"expected {expected}, got {sha or '(none)'}"
            error = sha_err if not error else f"{error}; {sha_err}"
        first_line = ""
        if path and Path(path).is_file():
            first_line = Path(path).read_text(encoding="utf-8").splitlines()[:1]
            first_line = first_line[0] if first_line else ""
        status = "installed" if path and not error else "error"
        row = {
            "name": name,
            "profile": profile,
            "status": status,
            "path": path,
            "link_target": link.get("target") or "",
            "first_line": first_line,
            "sha": sha or "-",
            "error": error,
        }
        if name == "skillui":
            npm = _npm_skillui(home)
            row["npm_version"] = npm["npm_version"]
            row["npm_verified"] = npm["npm_verified"]
            if npm["npm_verified"] != "ok" and status == "installed":
                row["status"] = "error"
                row["error"] = (row["error"] + f"; npm {npm['npm_verified']}").strip("; ")
        rows.append(row)
    return rows


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Skills doctor for /opt/data (container)")
    parser.add_argument("--home", default="/opt/data", help="HERMES_SWARM_HOME inside the container")
    parser.add_argument("--profile", default="ui-reverse")
    parser.add_argument(
        "--manifest",
        default="",
        help="manifest.snapshot.json (default: HOME/skills-cache/manifest.snapshot.json)",
    )
    args = parser.parse_args(argv)
    home = Path(args.home).resolve()
    snapshot = Path(args.manifest).resolve() if args.manifest else home / "skills-cache" / "manifest.snapshot.json"
    if not snapshot.is_file():
        print(f"error: missing snapshot {snapshot}", file=sys.stderr)
        return 2
    rows = doctor(home, args.profile, snapshot)
    exit_code = 0
    for row in rows:
        detail = (
            f"name={row['name']} profile={row['profile']} status={row['status']} "
            f"path={row['path'] or '-'} link_target={row.get('link_target') or '-'} "
            f"first_line={json.dumps(row['first_line'], ensure_ascii=False)} "
            f"git_rev_parse_HEAD={row['sha'] or '-'}"
        )
        if row.get("npm_version"):
            detail += f" npm_version={row['npm_version']} npm_verified={row.get('npm_verified') or '-'}"
        if row.get("error"):
            detail += f" error={row['error']}"
        print(detail)
        if row["status"] == "error":
            exit_code = 2
    return exit_code


if __name__ == "__main__":
    raise SystemExit(main())