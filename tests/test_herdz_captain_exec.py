"""The WSL helper diffs the captain pane and maps fm-say.sh failures."""

from __future__ import annotations

import os
import stat
import subprocess
import textwrap
from pathlib import Path

ROOT = Path(__file__).parents[1]
SCRIPT = ROOT / "connectors" / "herdz-captain-exec.sh"


def _write(path: Path, text: str) -> None:
    path.write_text(textwrap.dedent(text).lstrip("\n"), encoding="utf-8")
    path.chmod(path.stat().st_mode | stat.S_IEXEC)


def _layout(tmp_path: Path) -> dict[str, str]:
    home = tmp_path / "firstmate"
    bindir = home / ".local" / "bin"
    bindir.mkdir(parents=True, exist_ok=True)
    (home / "bin").mkdir(exist_ok=True)
    log = tmp_path / "log"
    log.mkdir(exist_ok=True)
    _write(
        bindir / "herdr",
        f"""
        #!/bin/bash
        printf '%s\\n' "$HERDR_SESSION" > "{log}/session"
        printf '%s\\n' "$*" > "{log}/argv"
        if [[ -n "${{HERDZ_TOKEN:-}}" ]]; then printf '%s\\n' leaked > "{log}/leaked"; fi
        if [[ "${{HERDR_MODE:-stable}}" == "grow" ]]; then
          n=0
          [[ -f "{log}/n" ]] && n=$(cat "{log}/n")
          n=$((n + 1))
          printf '%s\\n' "$n" > "{log}/n"
          i=1
          while [[ "$i" -le "$n" ]]; do printf 'line %s\\n' "$i"; i=$((i + 1)); done
          exit 0
        fi
        if [[ -f "{log}/sent" ]]; then
          printf 'OLD LINE\\n\\033[32mNEW reply\\033[0m\\n'
        else
          printf 'OLD LINE\\n'
        fi
        """,
    )
    _write(
        home / "bin" / "fm-say.sh",
        f"""
        #!/bin/bash
        printf '%s\\n' "$1" > "{log}/from"
        printf '%s\\n' "$2" > "{log}/text"
        printf '%s\\n' "${{HERDR_SESSION:-}}" > "{log}/say-session"
        if [[ -n "${{HERDZ_TOKEN:-}}" ]]; then printf '%s\\n' leaked > "{log}/leaked"; fi
        if [[ -n "${{FM_EXIT:-}}" ]]; then exit "$FM_EXIT"; fi
        touch "{log}/sent"
        exit 0
        """,
    )
    env = os.environ.copy()
    env.update(
        {
            "HOME": str(tmp_path),
            "FM_HOME": str(home),
            "HERDR_BIN": str(bindir / "herdr"),
            "HERDZ_TOKEN": "super-secret-token-value",
            "HERDZ_CAPTAIN_POLL_SECONDS": "0.15",
            "HERDZ_CAPTAIN_QUIET_SECONDS": "0.35",
            "HERDZ_CAPTAIN_TIMEOUT_SECONDS": "3",
            "PATH": "/usr/bin:/bin",
        }
    )
    env.pop("HERDR_SESSION", None)
    env.pop("HERDZ_CAPTAIN_AGENT", None)
    return {"env": env, "log": str(log)}


def _run(tmp_path: Path, payload: str, **extra: str) -> subprocess.CompletedProcess[str]:
    layout = _layout(tmp_path)
    env = layout["env"]
    env.update(extra)
    return subprocess.run(
        ["bash", str(SCRIPT)],
        input=payload,
        text=True,
        capture_output=True,
        env=env,
        check=False,
    )


def test_exec_returns_only_the_new_reply(tmp_path: Path):
    done = _run(tmp_path, '{"id":"task_1","title":"telegram","prompt":"hello \\"mate\\""}\n')
    log = tmp_path / "log"
    assert done.returncode == 0, done.stderr
    assert done.stdout.strip() == "NEW reply"
    assert "OLD LINE" not in done.stdout
    assert "super-secret-token-value" not in done.stdout
    assert "super-secret-token-value" not in done.stderr
    assert (log / "from").read_text(encoding="utf-8").strip() == "telegram"
    assert (log / "text").read_text(encoding="utf-8").strip() == 'hello "mate"'
    assert (log / "session").read_text(encoding="utf-8").strip() == "firstmate-searchatlas"
    assert (log / "say-session").read_text(encoding="utf-8").strip() == "firstmate-searchatlas"
    assert (log / "argv").read_text(encoding="utf-8").strip() == "agent read captain"
    assert not (log / "leaked").exists()


def test_exec_maps_pane_and_herdr_failures(tmp_path: Path):
    missing = _run(tmp_path, '{"prompt":"hello"}\n', FM_EXIT="3")
    assert missing.returncode == 3
    assert missing.stdout.strip() == "captain pane not found"
    herdr = _run(tmp_path, '{"prompt":"hello"}\n', FM_EXIT="4")
    assert herdr.returncode == 4
    assert herdr.stdout.strip() == "herdr error"


def test_exec_timeout_returns_partial_output(tmp_path: Path):
    done = _run(
        tmp_path,
        '{"prompt":"keep going"}\n',
        HERDR_MODE="grow",
        HERDZ_CAPTAIN_QUIET_SECONDS="10",
        HERDZ_CAPTAIN_TIMEOUT_SECONDS="1",
        HERDZ_CAPTAIN_POLL_SECONDS="0.2",
    )
    assert done.returncode == 0, done.stderr
    assert "line 2" in done.stdout
    assert "captain still working" in done.stdout
    assert "super-secret-token-value" not in done.stdout
