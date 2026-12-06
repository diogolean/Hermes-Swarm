"""Launch a real Hermes Agent session with the model the router selected.

The API key stays in the process environment. It is never placed on the
command line. The default ``~/.hermes`` directory is not used.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Mapping

from hermes_swarm.paths import profiles_dir, state_dir
from hermes_swarm.redact import redact
from hermes_swarm.router.decide import Decision
from hermes_swarm.secrets import configured_secret_values

_SESSION_ID = re.compile(r"session_id:\s*(\S+)")


class SessionError(RuntimeError):
    """Hermes could not be started for this turn."""


@dataclass(frozen=True)
class HermesTurn:
    returncode: int
    session_id: str
    response: str
    provider: str
    model: str
    profile: str
    argv: tuple[str, ...]
    tool_names: tuple[str, ...] = ()

    @property
    def ok(self) -> bool:
        return self.returncode == 0 and bool(self.response.strip())

    def as_dict(self) -> dict[str, object]:
        return {
            "ok": self.ok,
            "returncode": self.returncode,
            "session_id": self.session_id,
            "response": self.response,
            "provider": self.provider,
            "model": self.model,
            "profile": self.profile,
            "argv": list(self.argv),
            "tool_names": list(self.tool_names),
        }


def swarm_home() -> Path:
    return state_dir() / "hermes-home"


def assert_isolated_home(home: Path) -> Path:
    resolved = home.expanduser().resolve()
    protected = (Path.home() / ".hermes").resolve()
    if resolved == protected:
        raise SessionError("refusing to use the default Hermes home")
    if resolved == Path("/opt/data").resolve() or str(resolved).startswith("/srv/omini"):
        raise SessionError("refusing to use an Omni data directory")
    return resolved


def build_argv(
    decision: Decision,
    *,
    profile: str,
    query_file: Path,
    resume: str = "",
    image: Path | None = None,
    max_turns: int = 2,
    hermes_bin: str = "hermes",
    output_format: str = "text",
) -> list[str]:
    if decision.status != "selected":
        raise SessionError(f"decision status is {decision.status}: {decision.reason}")
    name = profile.strip()
    if not name:
        raise SessionError("a Hermes profile name is required")
    if max_turns < 1 or max_turns > 8:
        raise SessionError("max turns must be from 1 to 8")
    argv = [
        hermes_bin,
        "-p",
        name,
        "--provider",
        decision.provider,
        "-m",
        decision.model,
        "chat",
        "-Q",
        "--oneshot",
        "--max-turns",
        str(max_turns),
        "--reasoning",
        "none",
        "--query-file",
        str(query_file),
    ]
    if output_format == "stream-json":
        argv.extend(["--format", "stream-json"])
    elif output_format != "text":
        raise SessionError("output format must be text or stream-json")
    if resume.strip():
        argv.extend(["--resume", resume.strip()])
    if image is not None:
        image_path = image.expanduser().resolve()
        if not image_path.is_file():
            raise SessionError("image file was not found")
        argv.extend(["--image", str(image_path)])
    if any(arg in {"--api-key", "--base-url"} for arg in argv):
        raise SessionError("the Hermes argv must not carry a credential or endpoint")
    return argv


def parse_session_id(stderr: str) -> str:
    match = _SESSION_ID.search(stderr or "")
    return match.group(1) if match else ""


_PROVIDER_ENV = {"deepseek": "DEEPSEEK_API_KEY"}


def seed_profile_credential(home: Path, profile: str, provider: str, env: Mapping[str, str] | None = None) -> None:
    """Copy one provider key into the profile env file. The value is not returned."""
    name = _PROVIDER_ENV.get(provider)
    if not name:
        return
    source = env if env is not None else os.environ
    value = (source.get(name) or "").strip()
    if not value or "\n" in value:
        return
    target = assert_isolated_home(home) / "profiles" / profile / ".env"
    if not target.parent.is_dir():
        return
    text = target.read_text(encoding="utf-8") if target.is_file() else ""
    prefix = name + "="
    lines = [line for line in text.splitlines() if not line.startswith(prefix) and not line.startswith("export " + prefix)]
    lines.append(prefix + value)
    target.write_text("\n".join(lines) + "\n", encoding="utf-8")
    target.chmod(0o600)


def ensure_profile(home: Path, profile: str, *, hermes_bin: str = "hermes", runner: Any | None = None) -> None:
    """Install one shipped profile into an isolated Hermes home."""
    isolated = assert_isolated_home(home)
    distribution = profiles_dir() / profile
    if not (distribution / "distribution.yaml").is_file():
        raise SessionError(f"unknown profile {profile!r}")
    installed = isolated / "profiles" / profile / "distribution.yaml"
    if installed.is_file():
        return
    isolated.mkdir(parents=True, exist_ok=True)
    env = dict(os.environ)
    env["HERMES_HOME"] = str(isolated)
    command = [hermes_bin, "profile", "install", str(distribution), "--name", profile, "-y"]
    run = runner or subprocess.run
    completed = run(
        command,
        cwd=str(isolated),
        env=env,
        check=False,
        capture_output=True,
        text=True,
    )
    if completed.returncode != 0:
        detail = redact(completed.stderr or completed.stdout or "profile install failed", extra=configured_secret_values(env))
        raise SessionError(detail.strip() or "profile install failed")


def run_turn(
    decision: Decision,
    prompt: str,
    *,
    profile: str,
    home: Path | None = None,
    resume: str = "",
    image: Path | None = None,
    max_turns: int = 2,
    output_format: str = "text",
    timeout: float = 120,
    hermes_bin: str | None = None,
    runner: Any | None = None,
    install_profile: bool = True,
) -> HermesTurn:
    if not prompt.strip():
        raise SessionError("prompt is empty")
    binary = hermes_bin or shutil.which("hermes") or ""
    if not binary:
        raise SessionError("hermes is not on PATH")
    isolated = assert_isolated_home(home or swarm_home())
    isolated.mkdir(parents=True, exist_ok=True)
    env = dict(os.environ)
    env["HERMES_HOME"] = str(isolated)
    if install_profile and runner is None:
        ensure_profile(isolated, profile, hermes_bin=binary)
    seed_profile_credential(isolated, profile, decision.provider, env)
    query = isolated / "query.txt"
    query.write_text(prompt, encoding="utf-8")
    argv = build_argv(
        decision,
        profile=profile,
        query_file=query,
        resume=resume,
        image=image,
        max_turns=max_turns,
        hermes_bin=binary,
        output_format=output_format,
    )
    run = runner or subprocess.run
    if runner is None:
        completed = run(
            argv,
            cwd=str(isolated),
            env=env,
            check=False,
            capture_output=True,
            text=True,
            timeout=timeout,
        )
    else:
        completed = run(argv, env=env)
    secrets = configured_secret_values(env)
    stdout = redact(getattr(completed, "stdout", "") or "", extra=secrets)
    stderr = redact(getattr(completed, "stderr", "") or "", extra=secrets)
    response, tool_names = _interpret_output(stdout, output_format)
    if not response and completed.returncode != 0:
        response = stderr.strip()
    return HermesTurn(
        returncode=int(completed.returncode),
        session_id=parse_session_id(stderr),
        response=response,
        provider=decision.provider,
        model=decision.model,
        profile=profile.strip(),
        argv=tuple(argv),
        tool_names=tool_names,
    )


def _interpret_output(stdout: str, output_format: str) -> tuple[str, tuple[str, ...]]:
    if output_format != "stream-json":
        return stdout.strip(), ()
    parts: list[str] = []
    result_text: str | None = None
    tools: list[str] = []
    for line in stdout.splitlines():
        try:
            event = json.loads(line)
        except json.JSONDecodeError:
            continue
        kind = event.get("type")
        if kind == "tool_use" and event.get("name"):
            tools.append(str(event["name"]))
        elif kind == "result":
            result_text = str(event.get("text") or "")
        elif kind == "text":
            parts.append(str(event.get("text") or ""))
    text = result_text if result_text is not None else "".join(parts)
    return text.strip(), tuple(tools)


def session_files(home: Path) -> tuple[Path, ...]:
    """Session databases written by Hermes under an isolated home."""
    root = assert_isolated_home(home)
    return tuple(sorted(root.rglob("*.db")))
