"""Install, discover, and load pinned skills.

The manifest is configuration. A skill becomes usable only after its SKILL.md
exists on disk and the profile link points at the verified cache.
"""

from __future__ import annotations

import base64
import hashlib
import json
import os
import re
import shutil
import subprocess
import tempfile
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,48}$")
_SHA = re.compile(r"^[0-9a-f]{40}$")
_REQUEST = re.compile(
    r"\b(?:use|usar|utilize|utilizar)\s+(?:(?:a|the|uma)\s+)?skill\s+[`\"']?([A-Za-z0-9][A-Za-z0-9._-]{0,48})",
    re.IGNORECASE,
)


class SkillsError(ValueError):
    """A pinned skill could not be installed or loaded safely."""


class SkillNotFound(SkillsError):
    """The operator requested a skill that is not enabled on disk."""

    def __init__(self, name: str):
        super().__init__(f'Skill "{name}" is not installed or not enabled for this agent.')
        self.name = name


def default_manifest(root: Path | None = None) -> Path:
    project = root or Path(os.environ.get("HERMES_SWARM_ROOT", Path.cwd()))
    return project / "skills" / "manifest.yaml"


def load_manifest(path: Path) -> list[dict[str, Any]]:
    try:
        text = path.read_text(encoding="utf-8")
        if path.suffix == ".json" or path.name.endswith(".snapshot.json"):
            raw = json.loads(text) or {}
        else:
            import yaml

            try:
                raw = yaml.safe_load(text) or {}
            except yaml.YAMLError as exc:
                raise SkillsError(f"cannot read skills manifest: {exc}") from exc
    except (OSError, json.JSONDecodeError) as exc:
        raise SkillsError(f"cannot read skills manifest: {exc}") from exc
    rows = raw.get("skills") if isinstance(raw, dict) else None
    if not isinstance(rows, list):
        raise SkillsError("skills manifest must contain a skills list")
    seen: set[str] = set()
    parsed: list[dict[str, Any]] = []
    for item in rows:
        if not isinstance(item, dict):
            raise SkillsError("every skill manifest entry must be an object")
        row = dict(item)
        name = str(row.get("name") or "")
        commit = str(row.get("commit") or "")
        repo = str(row.get("repo") or "")
        skill_path = str(row.get("skill_path") or "")
        profiles = row.get("profiles")
        if not _NAME.fullmatch(name) or name in seen:
            raise SkillsError(f"invalid or duplicate skill name: {name or '(empty)'}")
        if not _SHA.fullmatch(commit):
            raise SkillsError(f"skill {name} must pin a full 40-character commit")
        if not repo.startswith("https://github.com/") or repo.endswith("/"):
            raise SkillsError(f"skill {name} must use a canonical HTTPS GitHub repository")
        if not skill_path or Path(skill_path).is_absolute() or ".." in Path(skill_path).parts:
            raise SkillsError(f"skill {name} has an invalid skill_path")
        if not isinstance(profiles, list) or not profiles or any(not _NAME.fullmatch(str(profile)) for profile in profiles):
            raise SkillsError(f"skill {name} must enable at least one valid profile")
        npm = row.get("npm")
        if npm is not None:
            if not isinstance(npm, dict):
                raise SkillsError(f"skill {name} npm metadata is invalid")
            integrity = str(npm.get("integrity") or "")
            if not str(npm.get("package") or "") or not str(npm.get("version") or "") or not integrity.startswith("sha512-"):
                raise SkillsError(f"skill {name} must pin npm package, version, and SHA-512 integrity")
        row["name"] = name
        row["commit"] = commit
        row["profiles"] = [str(profile) for profile in profiles]
        row["enabled"] = bool(row.get("enabled", True))
        row["note"] = str(row.get("note") or "")
        seen.add(name)
        parsed.append(row)
    return parsed


def sync_skills(home: Path, manifest: Path, project_root: Path) -> list[dict[str, Any]]:
    """Materialize exact git/npm inputs and link enabled profiles. Safe to repeat."""
    entries = load_manifest(manifest)
    cache = home / "skills-cache"
    git_cache = cache / "git"
    wrappers = cache / "wrappers"
    npm_cache = cache / "npm"
    for path in (cache, git_cache, wrappers, npm_cache):
        path.mkdir(parents=True, exist_ok=True)
        path.chmod(0o755)
    installed: list[dict[str, Any]] = []
    for entry in entries:
        name = entry["name"]
        if not entry.get("enabled", True):
            installed.append(
                {
                    "name": name,
                    "commit": entry["commit"],
                    "path": "",
                    "profiles": list(entry["profiles"]),
                    "enabled": False,
                    "status": "disabled",
                    "note": str(entry.get("note") or "adaptador pendente"),
                }
            )
            continue
        clone = git_cache / name
        _sync_git(str(entry["repo"]), str(entry["commit"]), clone)
        if entry.get("source") == "local-wrapper":
            source = (project_root / str(entry["skill_path"])).resolve()
            expected = (project_root / "skills").resolve()
            if expected not in source.parents or not (source / "SKILL.md").is_file():
                raise SkillsError(f"skill {name} wrapper SKILL.md is missing")
            target = wrappers / name
            _copy_wrapper(source, target)
            metadata = {
                "name": name,
                "repo": entry["repo"],
                "commit": entry["commit"],
                "git_root": _path_under_home(home, clone),
            }
            npm = entry.get("npm")
            if isinstance(npm, dict):
                metadata["npm"] = _sync_npm(npm_cache / name, npm)
            (target / ".skill-source.json").write_text(json.dumps(metadata, indent=2) + "\n", encoding="utf-8")
            skill_dir = target
        else:
            skill_dir = (clone / str(entry["skill_path"])).resolve()
            if clone.resolve() not in skill_dir.parents or not (skill_dir / "SKILL.md").is_file():
                raise SkillsError(f"skill {name} has no SKILL.md at {entry['skill_path']}")
        for profile in entry["profiles"]:
            from hermes_swarm.hermes_skills import is_captain

            if is_captain(str(profile)):
                continue
            destination = home / "profiles" / profile / "skills" / name
            _link_skill(home, skill_dir, destination)
        installed.append(
            {
                "name": name,
                "commit": entry["commit"],
                "path": _path_under_home(home, skill_dir / "SKILL.md"),
                "profiles": list(entry["profiles"]),
                "enabled": True,
                "status": "installed",
                "note": str(entry.get("note") or ""),
            }
        )
    state = {"version": 1, "manifest": str(manifest.resolve()), "skills": installed}
    _atomic_json(cache / "registry.json", state)
    snapshot_entries = [dict(entry) for entry in entries]
    for item, entry in zip(installed, snapshot_entries):
        entry["enabled"] = bool(item.get("enabled", True))
        entry.setdefault("note", str(item.get("note") or ""))
    _atomic_json(cache / "manifest.snapshot.json", {"version": 1, "manifest": str(manifest.resolve()), "skills": snapshot_entries})
    return installed


def discover_skills(home: Path, profile: str) -> list[dict[str, Any]]:
    """Return exactly the enabled/parked skills represented on disk."""
    if not _NAME.fullmatch(profile or ""):
        raise SkillsError("profile name is invalid")
    roots = [home / "skills", home / "profiles" / profile / "skills"]
    found: dict[str, dict[str, Any]] = {}
    for root in roots:
        if not root.is_dir():
            continue
        for child in sorted(root.iterdir()):
            parked_link = child.name.startswith(".") and child.name.endswith(".disabled")
            skill_md = child / "SKILL.md"
            is_skill_entry = child.is_dir() or (child.is_symlink() and skill_md.is_file())
            if (child.name.startswith(".") and not parked_link) or not is_skill_entry:
                continue
            display_name = child.name[1:-9] if parked_link else child.name
            live = child / "SKILL.md"
            parked = child / "SKILL.md.disabled"
            if not live.is_file() and not parked.is_file():
                continue
            path = live if live.is_file() else parked
            link = _inspect_skill_link(home, profile, display_name)
            sha, source = _skill_sha(child, home)
            enabled = live.is_file() and not parked_link
            status = "installed" if enabled and not link["error"] else "error"
            error = link["error"]
            if enabled and not (child / "SKILL.md").is_file() and not path.is_file():
                status = "error"
                error = error or "SKILL.md is unreadable"
            found[display_name] = {
                "name": display_name,
                "description": _description(path) if path.is_file() else "",
                "path": str(path.resolve()) if path.is_file() else str(child),
                "sha": sha,
                "source": source,
                "installed": True,
                "enabled": enabled,
                "status": status if enabled else "disabled",
                "error": error,
                "note": "",
                "link_target": link.get("target", ""),
                "resolved": link.get("resolved", ""),
            }
    return [found[name] for name in sorted(found)]


def listed_skills(home: Path, profile: str, manifest: Path | None = None) -> list[dict[str, Any]]:
    """Disk skills plus manifest entries (including disabled pending adapters)."""
    found = {row["name"]: row for row in discover_skills(home, profile)}
    path = manifest if manifest is not None else default_manifest()
    if not path.is_file():
        return [found[name] for name in sorted(found)]
    try:
        entries = load_manifest(path)
    except SkillsError:
        return [found[name] for name in sorted(found)]
    for entry in entries:
        if profile not in entry["profiles"]:
            continue
        current = found.get(entry["name"])
        if current is None:
            note = str(entry.get("note") or "")
            disabled = not entry.get("enabled", True)
            found[entry["name"]] = {
                "name": entry["name"],
                "description": note,
                "path": "",
                "sha": "",
                "source": str(entry.get("repo") or ""),
                "installed": False,
                "enabled": False,
                "status": "disabled" if disabled else "error",
                "error": note if disabled else "SKILL.md not installed",
                "note": note,
                "link_target": "",
                "resolved": "",
            }
            continue
        current["note"] = str(entry.get("note") or current.get("note") or "")
        if not entry.get("enabled", True):
            current["enabled"] = False
            current["status"] = "disabled"
            current["error"] = current.get("note") or current.get("error") or ""
    return [found[name] for name in sorted(found)]


def register_profile_skills(home: Path, profile: str, manifest: Path | None = None, project_root: Path | None = None) -> list[dict[str, Any]]:
    """Link every enabled manifest skill for this profile from the verified cache."""
    from hermes_swarm.hermes_skills import is_captain

    if is_captain(profile or ""):
        return []
    path = manifest if manifest is not None else default_manifest()
    if not path.is_file() or not _NAME.fullmatch(profile or ""):
        return listed_skills(home, profile, path if path.is_file() else None)
    try:
        entries = load_manifest(path)
    except SkillsError:
        return listed_skills(home, profile, path)
    root = project_root or path.parent.parent
    for entry in entries:
        if profile not in entry["profiles"] or not entry.get("enabled", True):
            continue
        source = _cached_skill_dir(home, entry, root)
        if source is None:
            continue
        destination = home / "profiles" / profile / "skills" / entry["name"]
        if destination.is_symlink() or (destination.is_dir() and (destination / "SKILL.md").is_file()):
            continue
        try:
            _link_skill(home, source, destination)
        except SkillsError:
            continue
    return listed_skills(home, profile, path)


def _cached_skill_dir(home: Path, entry: dict[str, Any], project_root: Path) -> Path | None:
    name = str(entry["name"])
    if entry.get("source") == "local-wrapper":
        wrapper = home / "skills-cache" / "wrappers" / name
        if (wrapper / "SKILL.md").is_file():
            return wrapper
        local = (project_root / str(entry["skill_path"])).resolve()
        skills_root = (project_root / "skills").resolve()
        if skills_root in local.parents and (local / "SKILL.md").is_file():
            return local
        return None
    clone = home / "skills-cache" / "git" / name
    skill_dir = (clone / str(entry["skill_path"])).resolve()
    try:
        if clone.resolve() in skill_dir.parents and (skill_dir / "SKILL.md").is_file():
            return skill_dir
    except OSError:
        return None
    return None


def _skill_token(raw: str) -> str:
    token = (raw or "").strip().strip(".,;:!?\"'`")
    return token if _NAME.fullmatch(token or "") else ""


def requested_skill_names(message: str) -> list[str]:
    names: list[str] = []
    for match in _REQUEST.finditer(message or ""):
        name = _skill_token(match.group(1))
        if name and name not in names:
            names.append(name)
    return names


def load_skill(home: Path, profile: str, name: str) -> str:
    if not _NAME.fullmatch(name or ""):
        raise SkillNotFound(name)
    row = next((item for item in discover_skills(home, profile) if item["name"].lower() == name.lower() and item["enabled"]), None)
    if row is None:
        raise SkillNotFound(name)
    try:
        return Path(str(row["path"])).read_text(encoding="utf-8")
    except OSError as exc:
        raise SkillsError(f"skill {name} could not be read: {exc}") from exc


def requested_skills_context(home: Path, profile: str, message: str) -> str:
    chunks = []
    seen: set[str] = set()
    names = requested_skill_names(message)
    if profile == "ui-reverse" and "res" not in {item.lower() for item in names}:
        names = ["res", *names]
    for name in names:
        key = name.lower()
        if key in seen:
            continue
        seen.add(key)
        try:
            body = load_skill(home, profile, name)
        except SkillNotFound:
            if not enable_cached_skill(home, profile, name):
                raise
            body = load_skill(home, profile, name)
        chunks.append(f"<enabled_skill name={name!r}>\n{body}\n</enabled_skill>")
    return "\n\n".join(chunks)


def skill_checklist(text: str) -> str:
    """Keep the checklist-shaped lines from a SKILL.md for the QA judge."""
    lines = []
    grabbing = False
    for raw in (text or "").splitlines():
        stripped = raw.strip()
        lowered = stripped.lower().lstrip("#").strip()
        if lowered.startswith("checklist") or lowered.startswith("aceit") or lowered.startswith("acceptance"):
            grabbing = True
            lines.append(stripped)
            continue
        if grabbing and stripped.startswith("#"):
            break
        if stripped.startswith(("- [", "- ", "* ", "1.", "2.", "3.")) or grabbing:
            if stripped:
                lines.append(stripped)
    if lines:
        return "\n".join(lines[:80])
    return "\n".join(item.strip() for item in (text or "").splitlines() if item.strip().startswith(("- ", "* ")))[:2000]


def enable_cached_skill(home: Path, profile: str, name: str) -> bool:
    from hermes_swarm.hermes_skills import is_captain

    if is_captain(profile or ""):
        return False
    state_path = home / "skills-cache" / "registry.json"
    if not state_path.is_file():
        return False
    try:
        state = json.loads(state_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return False
    row = next((item for item in state.get("skills", []) if isinstance(item, dict) and item.get("name") == name), None)
    if row is None:
        return False
    source = _resolve_under_home(home, str(row.get("path") or "")).parent
    if not (source / "SKILL.md").is_file():
        return False
    _link_skill(home, source, home / "profiles" / profile / "skills" / name)
    return True


def run_skillui(home: Path, input_directory: Path, name: str = "") -> Path:
    """Run the pinned SkillUI binary on a local UI Reverse input directory."""
    source = input_directory.resolve()
    allowed = [(home / "attachments").resolve(), (home / "ui-reverse").resolve()]
    if not source.is_dir() or not any(root == source or root in source.parents for root in allowed):
        raise SkillsError("SkillUI input must be a directory under attachments or ui-reverse")
    label = re.sub(r"[^a-z0-9-]+", "-", (name or source.name).lower()).strip("-")[:48]
    if not label:
        raise SkillsError("SkillUI output name is invalid")
    binary = home / "skills-cache" / "npm" / "skillui" / "node_modules" / ".bin" / "skillui"
    if not binary.is_file():
        raise SkillNotFound("skillui")
    output = home / "ui-reverse" / "skillui-out" / label
    output.parent.mkdir(parents=True, exist_ok=True)
    environment = {
        "PATH": os.environ.get("PATH", "/usr/local/bin:/usr/bin:/bin"),
        "HOME": str(home / "skills-cache" / "npm" / "skillui"),
        "NO_UPDATE_NOTIFIER": "1",
    }
    result = subprocess.run(
        [str(binary), "--dir", str(source), "--out", str(output), "--name", label],
        check=False,
        text=True,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        timeout=180,
        env=environment,
    )
    if result.returncode != 0:
        raise SkillsError(f"SkillUI failed: {_last_line(result.stderr or result.stdout)}")
    generated = output / f"{label}-design"
    if not (generated / "SKILL.md").is_file() or not (generated / "DESIGN.md").is_file():
        raise SkillsError("SkillUI completed without generating SKILL.md and DESIGN.md")
    return generated


def skillui_npm_status(home: Path) -> dict[str, str]:
    stamp = home / "skills-cache" / "npm" / "skillui" / ".verified.json"
    binary = home / "skills-cache" / "npm" / "skillui" / "node_modules" / ".bin" / "skillui"
    row: dict[str, str] = {"npm_version": "", "npm_integrity": "", "verified": "missing"}
    if stamp.is_file():
        try:
            payload = json.loads(stamp.read_text(encoding="utf-8"))
            if isinstance(payload, dict):
                row["npm_version"] = str(payload.get("version") or "")
                row["npm_integrity"] = str(payload.get("integrity") or "")[:20]
                row["verified"] = "ok" if binary.is_file() else "binary missing"
        except (OSError, json.JSONDecodeError):
            row["verified"] = "invalid"
    return row


def doctor_rows(
    home: Path,
    manifest: Path,
    profile: str = "",
    *,
    container_home: Path | None = None,
) -> list[dict[str, Any]]:
    entries = load_manifest(manifest)
    profiles = [profile] if profile else sorted({value for row in entries for value in row["profiles"]})
    mount = container_home or container_data_home(home)
    rows: list[dict[str, Any]] = []
    for current in profiles:
        installed = {row["name"]: row for row in discover_skills(home, current)}
        for entry in entries:
            if current not in entry["profiles"]:
                continue
            row = installed.get(entry["name"])
            link = _inspect_skill_link(home, current, entry["name"])
            container_link = (
                _inspect_skill_link(mount, current, entry["name"]) if mount is not None and mount.is_dir() else {"error": ""}
            )
            if not entry.get("enabled", True):
                rows.append(
                    {
                        "name": entry["name"],
                        "profile": current,
                        "status": "disabled",
                        "path": "",
                        "first_line": "",
                        "sha": "",
                        "expected_sha": entry["commit"],
                        "link_target": "",
                        "error": str(entry.get("note") or "adaptador pendente"),
                    }
                )
                continue
            if row is None:
                rows.append(
                    {
                        "name": entry["name"],
                        "profile": current,
                        "status": "error",
                        "path": "",
                        "first_line": "",
                        "sha": "",
                        "expected_sha": entry["commit"],
                        "link_target": link.get("target", ""),
                        "error": link.get("error") or "SKILL.md not installed",
                    }
                )
                continue
            first = Path(str(row["path"])).read_text(encoding="utf-8").splitlines() if Path(str(row["path"])).is_file() else []
            actual = str(row.get("sha") or "")
            error = str(row.get("error") or "")
            if link.get("error"):
                error = link["error"] if not error else f"{error}; {link['error']}"
            if mount is not None and mount.is_dir() and container_link.get("error"):
                mount_err = f"container: {container_link['error']}"
                error = mount_err if not error else f"{error}; {mount_err}"
            if actual != entry["commit"]:
                sha_err = f"expected {entry['commit']}, got {actual or '(none)'}"
                error = sha_err if not error else f"{error}; {sha_err}"
            item = {
                "name": entry["name"],
                "profile": current,
                "status": "installed" if not error else "error",
                "path": row["path"],
                "first_line": first[0] if first else "",
                "sha": actual,
                "expected_sha": entry["commit"],
                "link_target": link.get("target", ""),
                "resolved": link.get("resolved", ""),
                "container_resolved": container_link.get("resolved", ""),
                "error": error,
            }
            if entry["name"] == "skillui":
                npm = skillui_npm_status(home)
                item["npm_version"] = npm.get("npm_version", "")
                item["npm_verified"] = npm.get("verified", "")
                if npm.get("verified") != "ok" and not error:
                    item["status"] = "error"
                    item["error"] = f"npm {npm.get('verified')}" if not error else f"{error}; npm {npm.get('verified')}"
            rows.append(item)
    return rows


def _sync_git(repo: str, commit: str, destination: Path) -> None:
    if (destination / ".git").is_dir():
        current_url = _run(["git", "-C", str(destination), "remote", "get-url", "origin"]).strip()
        if _repository_identity(current_url) != _repository_identity(repo):
            raise SkillsError(f"cache repository mismatch for {destination.name}")
    elif destination.exists():
        raise SkillsError(f"git cache path is not a repository: {destination}")
    else:
        destination.parent.mkdir(parents=True, exist_ok=True)
        _run(["git", "clone", "--filter=blob:none", "--no-checkout", repo, str(destination)])
    if not _has_commit(destination, commit):
        _run(["git", "-C", str(destination), "fetch", "--depth=1", "origin", commit])
    _run(["git", "-C", str(destination), "checkout", "--detach", "--force", commit])
    actual = _run(["git", "-C", str(destination), "rev-parse", "HEAD"]).strip()
    if actual != commit:
        raise SkillsError(f"skill {destination.name} checked out {actual}, expected {commit}")


def _has_commit(repository: Path, commit: str) -> bool:
    result = subprocess.run(
        ["git", "-C", str(repository), "cat-file", "-e", f"{commit}^{{commit}}"],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        check=False,
    )
    return result.returncode == 0


def _sync_npm(destination: Path, spec: dict[str, Any]) -> dict[str, str]:
    package = str(spec["package"])
    version = str(spec["version"])
    integrity = str(spec["integrity"])
    stamp = destination / ".verified.json"
    binary = destination / "node_modules" / ".bin" / package
    if stamp.is_file() and binary.is_file():
        try:
            saved = json.loads(stamp.read_text(encoding="utf-8"))
        except json.JSONDecodeError:
            saved = {}
        if saved.get("package") == package and saved.get("version") == version and saved.get("integrity") == integrity:
            return {key: str(saved[key]) for key in ("package", "version", "integrity")}
    if shutil.which("node") is None or shutil.which("npm") is None:
        raise SkillsError(f"skill {package} requires Node.js >=18 and npm")
    major = int(_run(["node", "-p", "process.versions.node.split('.')[0]"]).strip())
    if major < 18:
        raise SkillsError(f"skill {package} requires Node.js >=18")
    destination.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="skillui-pack-", dir=str(destination.parent)) as temporary:
        pack = subprocess.run(
            ["npm", "pack", f"{package}@{version}", "--json", "--pack-destination", temporary],
            check=False,
            text=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
        if pack.returncode != 0:
            raise SkillsError(f"npm pack failed for {package}@{version}: {_last_line(pack.stderr)}")
        try:
            packed = json.loads(pack.stdout)
            tarball = Path(temporary) / str(packed[0]["filename"])
        except (json.JSONDecodeError, KeyError, IndexError, TypeError) as exc:
            raise SkillsError(f"npm pack returned invalid metadata for {package}@{version}") from exc
        _verify_integrity(tarball, integrity)
        install = subprocess.run(
            [
                "npm",
                "install",
                "--prefix",
                str(destination),
                "--omit=dev",
                "--ignore-scripts",
                "--no-audit",
                "--no-fund",
                str(tarball),
            ],
            check=False,
            text=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
        if install.returncode != 0:
            raise SkillsError(f"npm install failed for {package}@{version}: {_last_line(install.stderr)}")
    package_json = destination / "node_modules" / package / "package.json"
    installed = json.loads(package_json.read_text(encoding="utf-8"))
    if str(installed.get("version") or "") != version or not binary.is_file():
        raise SkillsError(f"npm installed an unexpected {package} version")
    metadata = {"package": package, "version": version, "integrity": integrity}
    _atomic_json(stamp, metadata)
    return metadata


def _verify_integrity(path: Path, integrity: str) -> None:
    expected = integrity.removeprefix("sha512-")
    digest = base64.b64encode(hashlib.sha512(path.read_bytes()).digest()).decode("ascii")
    if digest != expected:
        raise SkillsError(f"npm package integrity check failed for {path.name}")


def _copy_wrapper(source: Path, destination: Path) -> None:
    temporary = destination.with_name(destination.name + ".tmp")
    if temporary.exists():
        shutil.rmtree(temporary)
    shutil.copytree(source, temporary)
    if destination.exists():
        shutil.rmtree(destination)
    os.replace(temporary, destination)


def container_data_home(host_home: Path) -> Path | None:
    """Return the container mount for a host Hermes home, when known."""
    override = os.environ.get("HERMES_CONTAINER_DATA", "").strip()
    if override:
        return Path(override)
    if host_home.resolve() == Path("/srv/hermes").resolve():
        return Path("/opt/data")
    return None


def _path_under_home(home: Path, path: Path) -> str:
    resolved = path.resolve()
    base = home.resolve()
    try:
        return resolved.relative_to(base).as_posix()
    except ValueError:
        return str(resolved)


def _resolve_under_home(home: Path, spec: str) -> Path:
    path = Path(spec)
    if path.is_absolute():
        return path
    return (home / path).resolve()


def _inspect_skill_link(home: Path, profile: str, name: str) -> dict[str, str]:
    link = home / "profiles" / profile / "skills" / name
    parked = link.with_name(f".{name}.disabled")
    for candidate in (link, parked):
        if not candidate.is_symlink():
            continue
        target = candidate.readlink()
        target_text = target.as_posix()
        resolved = (candidate.parent / target).resolve()
        error = ""
        if target.is_absolute():
            error = "symlink target is absolute"
        elif "/srv/hermes" in target_text or "/opt/data" in target_text:
            error = "symlink embeds a host mount prefix"
        elif not (resolved / "SKILL.md").is_file():
            error = "SKILL.md not found after resolving symlink"
        return {
            "target": target_text,
            "resolved": str(resolved / "SKILL.md"),
            "error": error,
        }
    if link.is_dir() and (link / "SKILL.md").is_file():
        return {
            "target": "",
            "resolved": str((link / "SKILL.md").resolve()),
            "error": "",
        }
    return {"target": "", "resolved": "", "error": "skill symlink missing"}


def _link_skill(home: Path, source: Path, destination: Path) -> None:
    source = source.resolve()
    if not (source / "SKILL.md").is_file():
        raise SkillsError(f"cannot link missing skill at {source}")
    destination.parent.mkdir(parents=True, exist_ok=True)
    temporary = destination.with_name("." + destination.name + ".link.tmp")
    parked = destination.with_name("." + destination.name + ".disabled")
    temporary.unlink(missing_ok=True)
    link_target = os.path.relpath(source, start=destination.parent.resolve())
    temporary.symlink_to(link_target, target_is_directory=True)
    if parked.is_symlink():
        parked.unlink()
    if destination.is_symlink():
        destination.unlink()
    elif destination.exists():
        raise SkillsError(f"refusing to replace non-managed skill at {destination}")
    os.replace(temporary, destination)


def _skill_sha(directory: Path, home: Path) -> tuple[str, str]:
    resolved = directory.resolve()
    metadata = resolved / ".skill-source.json"
    if metadata.is_file():
        try:
            row = json.loads(metadata.read_text(encoding="utf-8"))
            root = _resolve_git_root(home, str(row.get("git_root") or ""))
            if root is None:
                return "", ""
            sha = _run(["git", "-C", str(root), "rev-parse", "HEAD"]).strip()
            return sha, str(row.get("repo") or "")
        except (OSError, json.JSONDecodeError, SkillsError):
            return "", ""
    result = subprocess.run(
        ["git", "-C", str(resolved), "rev-parse", "--show-toplevel"],
        check=False,
        text=True,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
    )
    if result.returncode != 0:
        return "", ""
    root = Path(result.stdout.strip())
    sha = _run(["git", "-C", str(root), "rev-parse", "HEAD"]).strip()
    remote = _run(["git", "-C", str(root), "remote", "get-url", "origin"], allow_failure=True).strip()
    return sha, _safe_repo_url(remote)


def _description(path: Path) -> str:
    text = path.read_text(encoding="utf-8")
    if text.startswith("---"):
        try:
            import yaml

            front = text.split("---", 2)[1]
            row = yaml.safe_load(front) or {}
            if isinstance(row, dict) and row.get("description"):
                return str(row["description"]).strip()
        except (IndexError, yaml.YAMLError):
            pass
    for line in text.splitlines():
        clean = line.strip().lstrip("#").strip()
        if clean and clean != "---" and not clean.startswith(("name:", "description:", "version:", "author:", "license:")):
            return clean
    return ""


def _run(command: list[str], *, allow_failure: bool = False) -> str:
    result = subprocess.run(command, check=False, text=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    if result.returncode != 0 and not allow_failure:
        raise SkillsError(f"{command[0]} failed: {_last_line(result.stderr)}")
    return result.stdout


def _last_line(text: str) -> str:
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    return lines[-1][:300] if lines else "no details"


def _repository_identity(url: str) -> tuple[str, str]:
    parsed = urlsplit(url)
    host = (parsed.hostname or "").lower()
    path = parsed.path.rstrip("/")
    if path.endswith(".git"):
        path = path[:-4]
    return host, path


def _safe_repo_url(url: str) -> str:
    host, path = _repository_identity(url)
    return f"https://{host}{path}" if host and path else ""


def _resolve_git_root(home: Path, spec: str) -> Path | None:
    if not spec:
        return None
    path = Path(spec)
    if not path.is_absolute():
        root = (home / path).resolve()
        return root if (root / ".git").exists() else None
    host_root = Path("/srv/hermes").resolve()
    container_root = Path("/opt/data").resolve()
    if path.is_relative_to(host_root):
        path = home / path.relative_to(host_root)
    elif path.is_relative_to(container_root):
        mount = container_data_home(home)
        if mount is None:
            return None
        path = mount / path.relative_to(container_root)
    root = path.resolve()
    return root if (root / ".git").exists() else None


def _atomic_json(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(path.suffix + ".tmp")
    temporary.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
    os.replace(temporary, path)
    path.chmod(0o644)
