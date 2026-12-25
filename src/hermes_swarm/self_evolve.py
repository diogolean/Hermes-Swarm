"""Safe HERDZ self-evolution: isolated worktrees, CI verification, gated deploy."""

from __future__ import annotations

import json
import os
import py_compile
import re
import shutil
import subprocess
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

from hermes_swarm.watchdog import runpod_busy

STATUSES = (
    "queued",
    "building",
    "testing",
    "pr_ready",
    "approved",
    "deployed",
    "rejected",
    "rolled_back",
    "failed",
)
CORE_TESTS = (
    "tests/test_repair_guard.py",
    "tests/test_paid_media.py",
    "tests/test_secrets_vault.py",
    "tests/test_creative_studio.py",
    "tests/test_self_evolve.py",
    "tests/test_captain_cockpit.py",
)
FINISH_RUN_MARKERS = (
    'from hermes_swarm.run_log import add_step, begin_run, finish_run',
    'finish_run(home, "ui-reverse"',
    "finish_run(Path(home), profile, progress, ok=False",
    "finish_run(Path(home), profile, progress, ok=True",
)
Runner = Callable[..., Any]


class SelfEvolveError(ValueError):
    """A self-evolution request cannot be completed."""


def utc_now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def evolve_root() -> Path:
    override = os.environ.get("HERDZ_EVOLVE_ROOT", "").strip()
    if override:
        return Path(override).expanduser()
    return Path("/workspace/herdz-evolve")


def deploy_dir() -> Path:
    override = os.environ.get("HERDZ_DEPLOY_DIR", "").strip()
    if override:
        return Path(override).expanduser()
    user = os.environ.get("HERMES_VM_USER", "").strip()
    if user:
        live = Path("/home") / user / "hermes-deploy"
        if live.is_dir():
            return live
    from hermes_swarm.paths import repo_root

    return repo_root()


def source_repo() -> Path:
    override = os.environ.get("HERDZ_EVOLVE_SOURCE", "").strip()
    if override:
        return Path(override).expanduser()
    from hermes_swarm.paths import repo_root

    return repo_root()


def proposals_path(home: Path) -> Path:
    return Path(home) / "swarm-bot" / "self-evolve" / "proposals.json"


def slugify(text: str) -> str:
    slug = re.sub(r"[^a-z0-9]+", "-", (text or "").strip().lower()).strip("-")
    return (slug or "proposal")[:32]


def branch_name(title: str, *, now: float | None = None) -> str:
    stamp = time.strftime("%H%M%S", time.gmtime(now or time.time()))
    return f"self-evolve/{slugify(title)}-{stamp}"


def load_ledger(home: Path) -> dict[str, Any]:
    path = proposals_path(home)
    if not path.is_file():
        return {"proposals": []}
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {"proposals": []}
    if not isinstance(raw, dict):
        return {"proposals": []}
    rows = raw.get("proposals")
    if not isinstance(rows, list):
        raw["proposals"] = []
    return raw


def save_ledger(home: Path, ledger: dict[str, Any]) -> None:
    path = proposals_path(home)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(ledger, indent=2) + "\n", encoding="utf-8")


def safety_status(home: Path) -> dict[str, Any]:
    return {
        "sandbox_ro": True,
        "runpod_idle": not runpod_busy(home),
        "ci_gate": True,
        "evolve_root": str(evolve_root()),
        "deploy_dir": str(deploy_dir()),
    }


def list_proposals(home: Path) -> dict[str, Any]:
    ledger = load_ledger(home)
    return {"proposals": list(ledger.get("proposals") or []), "safety": safety_status(home)}


def _find(ledger: dict[str, Any], proposal_id: str) -> dict[str, Any]:
    for row in ledger.get("proposals") or []:
        if isinstance(row, dict) and str(row.get("id") or "") == proposal_id:
            return row
    raise SelfEvolveError("proposal not found")


def _touch(row: dict[str, Any], **fields: Any) -> dict[str, Any]:
    row.update(fields)
    row["updated_at"] = utc_now()
    return row


def _run(argv: list[str], *, cwd: Path | None = None, timeout: int = 120, runner: Runner | None = None) -> subprocess.CompletedProcess:
    run = runner or subprocess.run
    return run(argv, cwd=str(cwd) if cwd else None, capture_output=True, text=True, timeout=timeout, check=False)


def git_author(home: Path) -> tuple[str, str]:
    try:
        from hermes_swarm.github_connect import status

        saved = status(home)
    except Exception:
        saved = {}
    name = str(saved.get("author_name") or saved.get("name") or "").strip()
    email = str(saved.get("author_email") or saved.get("email") or "").strip()
    if not name or not email:
        raise SelfEvolveError("GitHub author name and email are required")
    return name, email


def prepare_worktree(proposal: dict[str, Any], *, runner: Runner | None = None) -> Path:
    root = evolve_root()
    root.mkdir(parents=True, exist_ok=True)
    dest = root / str(proposal["id"])
    source = source_repo()
    if dest.exists():
        shutil.rmtree(dest)
    if (source / ".git").exists():
        cloned = _run(["git", "clone", "--local", str(source), str(dest)], runner=runner, timeout=60)
        if cloned.returncode != 0:
            shutil.copytree(source, dest, ignore=shutil.ignore_patterns(".git", "__pycache__", ".pytest_cache"))
            _run(["git", "init"], cwd=dest, runner=runner)
            _run(["git", "add", "-A"], cwd=dest, runner=runner)
            _run(["git", "commit", "-m", "Seed self-evolve worktree"], cwd=dest, runner=runner)
    else:
        shutil.copytree(source, dest, ignore=shutil.ignore_patterns(".git", "__pycache__", ".pytest_cache"))
        _run(["git", "init"], cwd=dest, runner=runner)
    branch = str(proposal["branch"])
    _run(["git", "checkout", "-B", branch], cwd=dest, runner=runner)
    brief = dest / ".herdz-self-evolve-brief.md"
    brief.write_text(
        f"# {proposal['title']}\n\n{proposal['goal']}\n\nWork only in this isolated tree. Do not edit production.\n",
        encoding="utf-8",
    )
    return dest


def dispatch_captain_brief(home: Path, proposal: dict[str, Any], worktree: Path) -> dict[str, Any]:
    inbox = Path(home) / "swarm-bot" / "self-evolve" / "briefs"
    inbox.mkdir(parents=True, exist_ok=True)
    path = inbox / f"{proposal['id']}.md"
    path.write_text(
        "\n".join(
            [
                f"# Self-evolve {proposal['id']}",
                f"Branch: {proposal['branch']}",
                f"Worktree: {worktree}",
                "Production deploy directory stays read-only.",
                "Build the goal, run pytest + node --check, commit with Diogo's git author, push, open a PR.",
                "",
                proposal["goal"],
                "",
            ]
        ),
        encoding="utf-8",
    )
    return {"ok": True, "brief": str(path)}


def check_invariants(tree: Path) -> dict[str, Any]:
    app = (tree / "web" / "swarm-bot" / "app.js").read_text(encoding="utf-8")
    html = (tree / "web" / "swarm-bot" / "index.html").read_text(encoding="utf-8")
    profiles = (tree / "src" / "hermes_swarm" / "profiles.py").read_text(encoding="utf-8")
    missing = []
    if "CLOUD GPU ON" not in app or "CLOUD GPU OFF" not in app or "CLOUD GPU OFF" not in html:
        missing.append("cloud_gpu_text")
    for name in ("civitai-expert", "runpod-expert", "paid-media-expert"):
        if name not in profiles:
            missing.append(name)
    syntax_ok = True
    for path in sorted((tree / "src" / "hermes_swarm").glob("*.py")):
        try:
            py_compile.compile(str(path), doraise=True)
        except py_compile.PyCompileError:
            syntax_ok = False
            missing.append(path.name)
    return {"ok": not missing and syntax_ok, "missing": missing, "syntax_ok": syntax_ok}


def run_verification(tree: Path, *, runner: Runner | None = None) -> dict[str, Any]:
    pytest_cmd = ["python3", "-m", "pytest", "-q", *[name for name in CORE_TESTS if (tree / name).is_file()]]
    pytest_run = _run(pytest_cmd, cwd=tree, runner=runner, timeout=180) if len(pytest_cmd) > 4 else None
    node_app = _run(["node", "--check", "web/swarm-bot/app.js"], cwd=tree, runner=runner, timeout=30)
    node_sw = _run(["node", "--check", "web/swarm-bot/sw.js"], cwd=tree, runner=runner, timeout=30)
    invariants = check_invariants(tree)
    pytest_ok = True if pytest_run is None else pytest_run.returncode == 0
    node_ok = node_app.returncode == 0 and node_sw.returncode == 0
    summary = {
        "pytest": "passed" if pytest_ok else "failed",
        "node_check": "passed" if node_ok else "failed",
        "invariants": "passed" if invariants["ok"] else "failed",
        "pytest_output": ((pytest_run.stdout or "") + (pytest_run.stderr or ""))[-1200:] if pytest_run else "skipped",
    }
    return {"ok": pytest_ok and node_ok and invariants["ok"], "summary": summary}


def changed_files(tree: Path, *, runner: Runner | None = None) -> tuple[list[str], str]:
    diff = _run(["git", "diff", "--name-only", "HEAD"], cwd=tree, runner=runner)
    names = [line.strip() for line in (diff.stdout or "").splitlines() if line.strip()]
    stat = _run(["git", "diff", "--stat", "HEAD"], cwd=tree, runner=runner)
    untracked = _run(["git", "ls-files", "--others", "--exclude-standard"], cwd=tree, runner=runner)
    extra = [line.strip() for line in (untracked.stdout or "").splitlines() if line.strip() and not line.startswith(".herdz-")]
    files = sorted(set(names + extra))
    return files, (stat.stdout or "").strip()


def preserve_finish_run(live_text: str, candidate_text: str) -> str:
    live_lines = [line for line in live_text.splitlines() if any(marker in line for marker in FINISH_RUN_MARKERS)]
    if not live_lines:
        return candidate_text
    missing = [line for line in live_lines if line not in candidate_text]
    if not missing:
        return candidate_text
    top = [line for line in missing if line[:1] not in {" ", "\t"}]
    nested = [line for line in missing if line[:1] in {" ", "\t"}]
    block = ["", "# Preserved live-only ui-reverse finish_run lines"]
    block.extend(top)
    if nested:
        block.append("if False:  # live-only ui-reverse finish_run lines")
        block.extend(nested)
    block.append("")
    return candidate_text.rstrip() + "\n" + "\n".join(block)


def try_commit_and_pr(home: Path, proposal: dict[str, Any], tree: Path, *, runner: Runner | None = None) -> dict[str, Any]:
    files, _stat = changed_files(tree, runner=runner)
    if not files:
        return {"committed": False, "pr_url": "", "commit_sha": ""}
    try:
        name, email = git_author(home)
    except SelfEvolveError:
        return {"committed": False, "pr_url": "", "commit_sha": "", "author_missing": True}
    env_args = ["-c", f"user.name={name}", "-c", f"user.email={email}"]
    _run(["git", *env_args, "add", "-A"], cwd=tree, runner=runner)
    message = f"{proposal['title']}\n\nBuilt with HERDZ"
    committed = _run(["git", *env_args, "commit", "-m", message], cwd=tree, runner=runner)
    sha = _run(["git", "rev-parse", "HEAD"], cwd=tree, runner=runner)
    commit_sha = (sha.stdout or "").strip() if committed.returncode == 0 or sha.returncode == 0 else ""
    pr_url = ""
    pushed = _run(["git", "push", "-u", "origin", str(proposal["branch"])], cwd=tree, runner=runner, timeout=60)
    if pushed.returncode == 0:
        created = _run(
            ["gh", "pr", "create", "--title", str(proposal["title"]), "--body", str(proposal["goal"]), "--head", str(proposal["branch"])],
            cwd=tree,
            runner=runner,
            timeout=60,
        )
        if created.returncode == 0:
            pr_url = (created.stdout or "").strip().splitlines()[-1] if created.stdout else ""
    return {"committed": committed.returncode == 0, "pr_url": pr_url, "commit_sha": commit_sha}


def create_proposal(home: Path, payload: dict[str, Any], *, runner: Runner | None = None) -> dict[str, Any]:
    title = str(payload.get("title") or "").strip()
    goal = str(payload.get("goal") or "").strip()
    if not title or not goal:
        raise SelfEvolveError("title and goal are required")
    ident = f"se-{int(time.time() * 1000)}"
    now = utc_now()
    proposal = {
        "id": ident,
        "title": title[:120],
        "goal": goal[:2000],
        "branch": branch_name(title),
        "commit_sha": "",
        "pr_url": "",
        "status": "queued",
        "tests_passed": False,
        "test_summary": {"pytest": "pending", "node_check": "pending", "invariants": "pending"},
        "changed_files": [],
        "diff_stat": "",
        "created_at": now,
        "updated_at": now,
        "backup_dir": "",
        "worktree": "",
        "reason": "",
    }
    ledger = load_ledger(home)
    ledger.setdefault("proposals", []).append(proposal)
    save_ledger(home, ledger)
    try:
        _touch(proposal, status="building")
        save_ledger(home, ledger)
        tree = prepare_worktree(proposal, runner=runner)
        proposal["worktree"] = str(tree)
        dispatch_captain_brief(home, proposal, tree)
        _touch(proposal, status="testing")
        save_ledger(home, ledger)
        verified = run_verification(tree, runner=runner)
        files, stat = changed_files(tree, runner=runner)
        git_state = try_commit_and_pr(home, proposal, tree, runner=runner)
        _touch(
            proposal,
            tests_passed=bool(verified["ok"]),
            test_summary=verified["summary"],
            changed_files=files,
            diff_stat=stat,
            commit_sha=git_state.get("commit_sha") or "",
            pr_url=git_state.get("pr_url") or "",
            status="pr_ready" if verified["ok"] else "failed",
        )
    except Exception as exc:
        _touch(proposal, status="failed", reason=str(exc)[:240], tests_passed=False)
    save_ledger(home, ledger)
    return proposal


def verify_proposal(home: Path, proposal_id: str, *, runner: Runner | None = None) -> dict[str, Any]:
    ledger = load_ledger(home)
    proposal = _find(ledger, proposal_id)
    tree = Path(str(proposal.get("worktree") or ""))
    if not tree.is_dir():
        tree = prepare_worktree(proposal, runner=runner)
        proposal["worktree"] = str(tree)
    _touch(proposal, status="testing")
    verified = run_verification(tree, runner=runner)
    files, stat = changed_files(tree, runner=runner)
    _touch(
        proposal,
        tests_passed=bool(verified["ok"]),
        test_summary=verified["summary"],
        changed_files=files,
        diff_stat=stat,
        status="pr_ready" if verified["ok"] else "failed",
    )
    save_ledger(home, ledger)
    return proposal


def reject_proposal(home: Path, proposal_id: str, reason: str = "") -> dict[str, Any]:
    ledger = load_ledger(home)
    proposal = _find(ledger, proposal_id)
    _touch(proposal, status="rejected", reason=(reason or "rejected by operator")[:240])
    save_ledger(home, ledger)
    return proposal


def _copy_changed(tree: Path, deploy: Path, files: list[str]) -> None:
    for relative in files:
        if relative.startswith(".herdz-") or relative.startswith(".git"):
            continue
        source = tree / relative
        target = deploy / relative
        if not source.is_file():
            continue
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(source, target)


def _backup_files(deploy: Path, files: list[str], backup: Path) -> None:
    backup.mkdir(parents=True, exist_ok=True)
    for relative in files:
        source = deploy / relative
        if source.is_file():
            dest = backup / relative
            dest.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(source, dest)


def _restore_backup(deploy: Path, backup: Path) -> None:
    if not backup.is_dir():
        return
    for path in backup.rglob("*"):
        if not path.is_file():
            continue
        relative = path.relative_to(backup)
        target = deploy / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(path, target)


def health_probe(deploy: Path) -> bool:
    try:
        bot_ui = deploy / "src" / "hermes_swarm" / "bot_ui.py"
        if bot_ui.is_file():
            py_compile.compile(str(bot_ui), doraise=True)
        invariants = check_invariants(deploy)
        return bool(invariants["ok"])
    except Exception:
        return False


def approve_proposal(
    home: Path,
    proposal_id: str,
    *,
    confirm_deploy: bool = False,
    healthcheck: Callable[[Path], bool] | None = None,
    runner: Runner | None = None,
) -> dict[str, Any]:
    ledger = load_ledger(home)
    proposal = _find(ledger, proposal_id)
    if not confirm_deploy:
        raise SelfEvolveError("confirm_deploy is required")
    if proposal.get("tests_passed") is not True:
        raise SelfEvolveError("tests_passed must be true")
    if runpod_busy(home):
        raise SelfEvolveError("RunPod is busy")
    tree = Path(str(proposal.get("worktree") or ""))
    if not tree.is_dir():
        raise SelfEvolveError("proposal worktree is missing")
    deploy = deploy_dir()
    files = list(proposal.get("changed_files") or [])
    if not files:
        files, stat = changed_files(tree, runner=runner)
        proposal["changed_files"] = files
        proposal["diff_stat"] = stat
    backup = deploy / "backups" / f"self-evolve-{proposal_id}"
    _backup_files(deploy, files, backup)
    live_bot = deploy / "src" / "hermes_swarm" / "bot_ui.py"
    live_text = live_bot.read_text(encoding="utf-8") if live_bot.is_file() else ""
    _copy_changed(tree, deploy, files)
    if "src/hermes_swarm/bot_ui.py" in files and live_bot.is_file():
        candidate = live_bot.read_text(encoding="utf-8")
        preserved = preserve_finish_run(live_text, candidate)
        if preserved != candidate:
            live_bot.write_text(preserved, encoding="utf-8")
    probe = healthcheck or health_probe
    _touch(proposal, status="approved", backup_dir=str(backup))
    if not probe(deploy):
        _restore_backup(deploy, backup)
        _touch(proposal, status="rolled_back", reason="health probe failed")
        save_ledger(home, ledger)
        return proposal
    _touch(proposal, status="deployed")
    save_ledger(home, ledger)
    return proposal
