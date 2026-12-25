"""Safe self-evolution: proposal gates, backups, finish_run preserve, rollback."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest

from hermes_swarm.self_evolve import (
    SelfEvolveError,
    approve_proposal,
    branch_name,
    create_proposal,
    load_ledger,
    preserve_finish_run,
    reject_proposal,
    verify_proposal,
)


LIVE_BOT = '''"""panel"""
from hermes_swarm.run_log import add_step, begin_run, finish_run

def boom():
    finish_run(Path(home), profile, progress, ok=False, model=display_model, error=err_msg, secrets=secrets)
    finish_run(Path(home), profile, progress, ok=True, model=display_model, secrets=secrets)
    finish_run(home, "ui-reverse", run_id, ok=False, error=reason)
'''


def _git(cwd: Path, *args: str) -> None:
    subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True, text=True)


def _mini_repo(root: Path) -> Path:
    (root / "src" / "hermes_swarm").mkdir(parents=True)
    (root / "web" / "swarm-bot").mkdir(parents=True)
    (root / "tests").mkdir()
    (root / "src" / "hermes_swarm" / "profiles.py").write_text(
        'PROFILE_NAMES = ("civitai-expert", "runpod-expert", "paid-media-expert")\n',
        encoding="utf-8",
    )
    (root / "src" / "hermes_swarm" / "bot_ui.py").write_text(LIVE_BOT, encoding="utf-8")
    (root / "web" / "swarm-bot" / "app.js").write_text('const gpu = "CLOUD GPU ON";\nconst off = "CLOUD GPU OFF";\n', encoding="utf-8")
    (root / "web" / "swarm-bot" / "sw.js").write_text('const CACHE = "swarm-bot-80";\n', encoding="utf-8")
    (root / "web" / "swarm-bot" / "index.html").write_text("<span>CLOUD GPU OFF</span>\n", encoding="utf-8")
    for name in (
        "test_repair_guard.py",
        "test_paid_media.py",
        "test_secrets_vault.py",
        "test_creative_studio.py",
        "test_self_evolve.py",
        "test_captain_cockpit.py",
    ):
        (root / "tests" / name).write_text("def test_ok():\n    assert True\n", encoding="utf-8")
    _git(root, "init")
    _git(root, "config", "user.name", "Seed")
    _git(root, "config", "user.email", "seed@example.com")
    _git(root, "add", "-A")
    _git(root, "commit", "-m", "seed")
    return root


def _env(tmp_path: Path, monkeypatch) -> tuple[Path, Path, Path]:
    home = tmp_path / "home"
    source = _mini_repo(tmp_path / "source")
    deploy = tmp_path / "deploy"
    deploy.mkdir()
    for path in source.rglob("*"):
        if path.is_file() and ".git" not in path.parts:
            target = deploy / path.relative_to(source)
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(path.read_bytes())
    (home / "swarm-bot").mkdir(parents=True)
    monkeypatch.setenv("HERMES_SWARM_HOME", str(home))
    monkeypatch.setenv("HERDZ_EVOLVE_ROOT", str(tmp_path / "evolve"))
    monkeypatch.setenv("HERDZ_EVOLVE_SOURCE", str(source))
    monkeypatch.setenv("HERDZ_DEPLOY_DIR", str(deploy))
    monkeypatch.setenv("HERMES_SWARM_ROOT", str(source))
    return home, source, deploy


def test_branch_name_uses_self_evolve_prefix():
    name = branch_name("Improve Captain Chrome")
    assert name.startswith("self-evolve/improve-captain-chrome-")


def test_create_verify_and_reject(tmp_path: Path, monkeypatch):
    home, _source, _deploy = _env(tmp_path, monkeypatch)
    proposal = create_proposal(home, {"title": "Safer deploy", "goal": "Keep production read-only"})
    assert proposal["branch"].startswith("self-evolve/")
    assert proposal["status"] in {"pr_ready", "failed"}
    verified = verify_proposal(home, proposal["id"])
    assert verified["tests_passed"] is True
    rejected = reject_proposal(home, proposal["id"], "not now")
    assert rejected["status"] == "rejected"
    assert load_ledger(home)["proposals"][0]["status"] == "rejected"


def test_approve_hard_gates(tmp_path: Path, monkeypatch):
    home, _source, _deploy = _env(tmp_path, monkeypatch)
    proposal = create_proposal(home, {"title": "Gate check", "goal": "Verify gates"})
    with pytest.raises(SelfEvolveError, match="confirm_deploy"):
        approve_proposal(home, proposal["id"], confirm_deploy=False)
    ledger = load_ledger(home)
    ledger["proposals"][0]["tests_passed"] = False
    from hermes_swarm.self_evolve import save_ledger

    save_ledger(home, ledger)
    with pytest.raises(SelfEvolveError, match="tests_passed"):
        approve_proposal(home, proposal["id"], confirm_deploy=True)
    ledger["proposals"][0]["tests_passed"] = True
    save_ledger(home, ledger)
    (home / "swarm-bot" / "runpod-activity.json").write_text(json.dumps({"pod": {"running": True}}) + "\n", encoding="utf-8")
    with pytest.raises(SelfEvolveError, match="RunPod"):
        approve_proposal(home, proposal["id"], confirm_deploy=True)


def test_approve_backs_up_preserves_finish_run_and_rolls_back(tmp_path: Path, monkeypatch):
    home, _source, deploy = _env(tmp_path, monkeypatch)
    proposal = create_proposal(home, {"title": "Preserve lines", "goal": "Keep finish_run"})
    tree = Path(proposal["worktree"])
    candidate = tree / "src" / "hermes_swarm" / "bot_ui.py"
    candidate.write_text('"""candidate without finish_run"""\nVALUE = 2\n', encoding="utf-8")
    ledger = load_ledger(home)
    ledger["proposals"][0]["changed_files"] = ["src/hermes_swarm/bot_ui.py"]
    ledger["proposals"][0]["tests_passed"] = True
    from hermes_swarm.self_evolve import save_ledger

    save_ledger(home, ledger)
    deployed = approve_proposal(home, proposal["id"], confirm_deploy=True)
    assert deployed["status"] == "deployed"
    backup = Path(deployed["backup_dir"])
    assert (backup / "src" / "hermes_swarm" / "bot_ui.py").is_file()
    text = (deploy / "src" / "hermes_swarm" / "bot_ui.py").read_text(encoding="utf-8")
    assert 'finish_run(home, "ui-reverse"' in text
    assert "from hermes_swarm.run_log import add_step, begin_run, finish_run" in text

    proposal2 = create_proposal(home, {"title": "Rollback", "goal": "Fail health"})
    tree2 = Path(proposal2["worktree"])
    (tree2 / "src" / "hermes_swarm" / "bot_ui.py").write_text("VALUE = 3\n", encoding="utf-8")
    ledger = load_ledger(home)
    row = next(item for item in ledger["proposals"] if item["id"] == proposal2["id"])
    row["changed_files"] = ["src/hermes_swarm/bot_ui.py"]
    row["tests_passed"] = True
    save_ledger(home, ledger)
    before = (deploy / "src" / "hermes_swarm" / "bot_ui.py").read_text(encoding="utf-8")
    rolled = approve_proposal(home, proposal2["id"], confirm_deploy=True, healthcheck=lambda _deploy: False)
    assert rolled["status"] == "rolled_back"
    assert (deploy / "src" / "hermes_swarm" / "bot_ui.py").read_text(encoding="utf-8") == before


def test_preserve_finish_run_appends_missing_live_lines():
    live = LIVE_BOT
    candidate = "VALUE = 1\n"
    merged = preserve_finish_run(live, candidate)
    assert 'finish_run(home, "ui-reverse"' in merged
    assert "finish_run(Path(home), profile, progress, ok=True" in merged
