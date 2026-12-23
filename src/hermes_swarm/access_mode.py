"""Per-agent access, stored as Hermes approvals config.

Supervised is ``approvals.mode: manual``. Full access is ``approvals.mode: off``.
``always`` on an approval is Hermes's own permanent ``command_allowlist``; this
module does not keep a second allowlist. ``confirm_sends`` is the one HERDZ
exception: Gmail send and delete still ask unless the owner turns it off.
"""

from __future__ import annotations

import re
from pathlib import Path

import yaml

from hermes_swarm.hermes_skills import HermesSkillError, config_path, is_captain

_MODE = {"supervised": "manual", "full": "off"}


class AccessModeError(ValueError):
    """The profile cannot take this access change."""


def read_access(home: Path, agent_id: str) -> dict:
    if is_captain(agent_id):
        return {"available": False, "agent": agent_id, "mode": "supervised", "hermes_mode": "manual", "confirm_sends": True}
    try:
        path = config_path(home, agent_id)
    except HermesSkillError as exc:
        raise AccessModeError(str(exc)) from exc
    mode, confirm = _read_pair(path)
    return {
        "available": True,
        "agent": "general" if agent_id in {"", "default"} else agent_id,
        "mode": "full" if mode == "off" else "supervised",
        "hermes_mode": mode,
        "confirm_sends": confirm,
    }


def write_access(home: Path, agent_id: str, mode: str, confirm_sends: bool | None = None) -> dict:
    if is_captain(agent_id):
        raise AccessModeError("That profile is not available.")
    hermes = _MODE.get((mode or "").strip().lower())
    if hermes is None:
        raise AccessModeError("Choose supervised or full access.")
    try:
        path = config_path(home, agent_id)
    except HermesSkillError as exc:
        raise AccessModeError(str(exc)) from exc
    current_mode, current_confirm = _read_pair(path) if path.is_file() else ("smart", True)
    confirm = current_confirm if confirm_sends is None else bool(confirm_sends)
    text = path.read_text(encoding="utf-8") if path.is_file() else ""
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(_upsert(text, hermes, confirm), encoding="utf-8")
    saved_mode, saved_confirm = _read_pair(path)
    if saved_mode != hermes or saved_confirm is not confirm:
        raise AccessModeError("Could not save access for this agent.")
    del current_mode
    return read_access(home, agent_id)


def _send_or_trash(tool: str, summary: str) -> bool:
    blob = f"{tool} {summary}".lower()
    return any(token in blob for token in ("gmail_send", "gmail_trash", "gmail send", "gmail trash"))


def auto_approval_choice(home: Path | None, agent_id: str, tool: str = "", summary: str = "") -> str | None:
    """Return ``once`` when Full access should answer an approval without a card.

    Supervised stays ``None`` so the panel asks. Confirm sends still asks for
    Gmail send and trash. A missing profile asks, too.
    """
    if home is None or is_captain(agent_id):
        return None
    try:
        mode, confirm = _read_pair(config_path(home, agent_id))
    except (HermesSkillError, OSError):
        return None
    if mode != "off":
        return None
    if confirm and _send_or_trash(tool, summary):
        return None
    return "once"


def confirm_gmail_action(home: Path, agent_id: str) -> bool:
    """True when gmail_send and gmail_trash must still wait for the owner."""
    if is_captain(agent_id):
        return True
    try:
        mode, confirm = _read_pair(config_path(home, agent_id))
    except (HermesSkillError, OSError):
        return True
    if mode != "off":
        return True
    return confirm


def _read_pair(path: Path) -> tuple[str, bool]:
    if not path.is_file():
        return "smart", True
    try:
        loaded = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    except yaml.YAMLError:
        return "smart", True
    approvals = loaded.get("approvals") if isinstance(loaded, dict) else None
    if not isinstance(approvals, dict):
        return "smart", True
    raw_mode = approvals.get("mode")
    # YAML 1.1 reads an unquoted off as boolean false. Hermes treats that as mode off.
    if raw_mode is False:
        mode = "off"
    elif raw_mode is True:
        mode = "manual"
    else:
        mode = str(raw_mode or "smart").strip().lower()
    if mode not in {"manual", "smart", "off"}:
        mode = "smart"
    if "confirm_sends" not in approvals:
        confirm = True
    else:
        confirm = bool(approvals.get("confirm_sends"))
    return mode, confirm


def _upsert(text: str, mode: str, confirm: bool) -> str:
    lines = text.splitlines()
    start = next((index for index, line in enumerate(lines) if re.match(r"^approvals:\s*(#.*)?$", line)), None)
    confirm_text = "true" if confirm else "false"
    if start is None:
        block = f"approvals:\n  mode: {mode}\n  confirm_sends: {confirm_text}\n"
        base = text if not text or text.endswith("\n") else text + "\n"
        if base and not base.endswith("\n\n"):
            base += "\n"
        return base + block
    end = start + 1
    while end < len(lines):
        line = lines[end]
        if line.strip() and not line[0].isspace() and not line.lstrip().startswith("#"):
            break
        end += 1
    body = lines[start + 1 : end]

    def put(key: str, value: str) -> None:
        for index, line in enumerate(body):
            if re.match(rf"^\s*{key}:", line):
                indent = re.match(r"^\s*", line).group(0) or "  "
                body[index] = f"{indent}{key}: {value}"
                return
        body.append(f"  {key}: {value}")

    put("mode", mode)
    put("confirm_sends", confirm_text)
    updated = "\n".join(lines[: start + 1] + body + lines[end:])
    return updated if updated.endswith("\n") else updated + "\n"
