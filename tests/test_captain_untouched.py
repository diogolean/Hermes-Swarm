"""Profile write loops leave profiles/captain-first-mate byte-for-byte alone."""

from __future__ import annotations

import importlib.util
from pathlib import Path

from hermes_swarm.access_mode import AccessModeError, write_access
from hermes_swarm.gmail_mcp import sync_gmail_profiles
from hermes_swarm.hermes_skills import EXCLUDED_PROFILES, ensure_defaults
from hermes_swarm.nous_connectors import NousError, set_grant
from hermes_swarm.profile_grants import sync_connection
from hermes_swarm.profile_provider import (
    apply_installed_profiles,
    ensure_profile_gateway_key,
    ensure_profile_provider,
    sync_profile_gateway_keys,
)
from hermes_swarm.skills import enable_cached_skill, register_profile_skills


def _config_script():
    path = Path(__file__).resolve().parents[1] / "scripts" / "herdz-swarm-config.py"
    spec = importlib.util.spec_from_file_location("herdz_swarm_config_captain", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _stamp(root: Path) -> dict[str, tuple[int, bytes | None]]:
    rows: dict[str, tuple[int, bytes | None]] = {}
    for path in [root, *sorted(root.rglob("*"))]:
        stat = path.stat()
        rows[path.relative_to(root).as_posix()] = (stat.st_mtime_ns, path.read_bytes() if path.is_file() else None)
    return rows


def test_profile_write_loops_do_not_touch_captain(tmp_path: Path):
    assert "captain-first-mate" in EXCLUDED_PROFILES
    home = tmp_path / "home"
    captain = home / "profiles" / "captain-first-mate"
    captain.mkdir(parents=True)
    (captain / "config.yaml").write_text("marker: captain\napprovals:\n  mode: manual\n", encoding="utf-8")
    (captain / ".env").write_text("API_SERVER_KEY=leave-me\n", encoding="utf-8")
    (captain / "SOUL.md").write_text("Captain stays independent.\n", encoding="utf-8")
    automation = home / "profiles" / "automation"
    automation.mkdir()
    (automation / "config.yaml").write_text("memory:\n  memory_enabled: true\n", encoding="utf-8")
    (home / "config.yaml").write_text("memory:\n  memory_enabled: true\n", encoding="utf-8")
    before = _stamp(captain)

    sync_profile_gateway_keys(home, "gateway-key-for-other-profiles")
    ensure_profile_gateway_key(home, "captain-first-mate", "gateway-key-for-other-profiles")
    ensure_profile_provider(home, "captain-first-mate", "deepseek-key-for-other-profiles")
    apply_installed_profiles(home, "deepseek-key-for-other-profiles")
    sync_gmail_profiles(home, ["automation"])
    ensure_defaults(home, "diogo")
    try:
        write_access(home, "captain-first-mate", "full", False)
    except AccessModeError:
        pass

    class _Connection:
        id = "notion"
        enabled = True
        agents = ["automation"]
        provider = "dcr"
        target = "https://example.com"
        app_slug = "notion"

    sync_connection(home, _Connection())
    try:
        set_grant(home, "gmail", "captain-first-mate", True)
    except NousError:
        pass
    register_profile_skills(home, "captain-first-mate")
    enable_cached_skill(home, "captain-first-mate", "anything")
    _config_script().apply_home(home, repair_toolsets=True)

    assert _stamp(captain) == before
