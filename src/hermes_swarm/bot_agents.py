"""Agent definitions for Hermes Swarm Bot.

Definitions live on the Hermes host, never in git. The cheap model is the
default. The stronger model is a per-session choice.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Mapping

FLASH_MODEL = "deepseek-flash"
PRO_MODEL = "deepseek-v4-pro"
MODELS = (FLASH_MODEL, PRO_MODEL)
TOOL_CATALOG = ("web", "memory", "todo", "clarify", "file", "terminal", "vision")
BUILTIN_IDS = ("general", "developer", "research", "automation", "media")
_SLUG = re.compile(r"^[a-z][a-z0-9-]{0,31}$")
_NOVO = re.compile(
    r"^/novoagente\s+(.+?)\s+(?:—|--|-)\s+(\S.*)$",
    re.IGNORECASE,
)


class AgentError(ValueError):
    """An agent definition cannot be saved."""


@dataclass
class Agent:
    id: str
    name: str
    description: str
    instructions: str
    model: str = FLASH_MODEL
    tools: list[str] = field(default_factory=lambda: ["web", "memory", "todo", "clarify"])
    avatar_seed: str = ""
    archived: bool = False
    topic_id: str = ""
    builtin: bool = False

    def public(self) -> dict[str, Any]:
        data = asdict(self)
        data["avatar"] = cadu_mark() if self.id == "general" else polygon_svg(self.avatar_seed or self.id)
        data["active_model"] = self.model if self.model in MODELS else FLASH_MODEL
        return data


def slugify(name: str) -> str:
    text = name.strip().lower()
    text = re.sub(r"[^a-z0-9]+", "-", text).strip("-")
    text = re.sub(r"-{2,}", "-", text)
    if not text or not _SLUG.match(text):
        raise AgentError("agent name must become a short lowercase id")
    return text


def builtin_agents() -> list[Agent]:
    seeds = {
        "general": "Orchestrator. Coordinates the other agents and suggests who should do each job.",
        "developer": "Software changes, debugging, and review.",
        "research": "Sourced research with citations.",
        "automation": "Scheduled jobs and webhooks.",
        "media": "Image, video, and speech tasks.",
    }
    return [
        Agent(
            id=name,
            name="🧠⚡HERDZ" if name == "general" else name.title(),
            description=blurb,
            instructions=(
                "You are HERDZ, the orchestrator. You coordinate the other agents and can suggest which one should do the work. You do not delegate on your own yet. " + blurb
                if name == "general"
                else f"You are the Hermes Swarm {name} agent. {blurb}"
            ),
            avatar_seed=name,
            builtin=True,
        )
        for name, blurb in seeds.items()
    ]


def _avatar_seed(path: Path, fallback: str) -> str:
    dist = path / "distribution.yaml"
    if not dist.is_file():
        return fallback
    for line in dist.read_text(encoding="utf-8", errors="replace").splitlines():
        if line.startswith("avatar_seed:"):
            value = line.split(":", 1)[1].strip().strip("'\"")
            return value or fallback
    return fallback


def profile_title(profile_id: str, heading: str = "") -> str:
    """Human title for a Hermes profile. The id stays the registry key.

    The orchestrator can be renamed like any other agent. The old titles Cadu
  / HERDZ and an empty heading both show as 🧠⚡HERDZ until someone saves a new name.
    """
    clean = heading.strip()
    folded = clean.casefold()
    generic = {profile_id.casefold(), profile_id.replace("-", " ").casefold()}
    if profile_id == "general":
        if clean and folded not in generic | {"cadu", "cadu ai", "herdz"} and len(clean) <= 48:
            return clean
        return "🧠⚡HERDZ"
    if profile_id == "ui-reverse" and (not clean or folded in generic):
        return "UI Reverse"
    if profile_id == "paid-media-expert" and (not clean or folded in generic):
        return "Paid Media Expert"
    if clean and folded not in generic and len(clean) <= 48:
        return clean
    return profile_id.replace("-", " ").title()


def _profile_text(path: Path) -> tuple[str, str, str]:
    """Name, description, and instructions from a profile directory. Config is not read."""
    heading = ""
    instructions = ""
    description = ""
    soul = path / "SOUL.md"
    if soul.is_file():
        text = soul.read_text(encoding="utf-8", errors="replace")
        instructions = text.strip()[:4000]
        for line in text.splitlines():
            if line.startswith("# "):
                heading = line[2:].strip()
                break
    readme = path / "README.md"
    if readme.is_file():
        first = readme.read_text(encoding="utf-8", errors="replace").strip().splitlines()
        if first:
            description = first[0][:240]
    dist = path / "distribution.yaml"
    if dist.is_file():
        for line in dist.read_text(encoding="utf-8", errors="replace").splitlines():
            if line.startswith("description:"):
                description = line.split(":", 1)[1].strip().strip("'\"")[:240]
                break
    return heading, description, instructions


def discover_agents(home: Path) -> dict[str, Agent]:
    """Agents installed on this Hermes host. The panel does not keep its own list.

    ``default`` is the root profile and is shown as General. Every other
    directory under ``profiles/`` is an agent, including ones created by the
    Hermes CLI. An ``ARCHIVED`` file hides the agent.
    """
    agents: dict[str, Agent] = {}
    profiles = home / "profiles"
    general_dir = profiles / "general"
    source = general_dir if (general_dir / "SOUL.md").is_file() or (general_dir / "config.yaml").is_file() else home
    heading, description, instructions = _profile_text(source)
    agents["general"] = Agent(
        id="general",
        name=profile_title("general", heading),
        description=description or "Everyday questions and coordination.",
        instructions=instructions,
        avatar_seed=_avatar_seed(source, "general"),
        builtin=True,
        archived=(general_dir / "ARCHIVED").is_file(),
    )
    if not profiles.is_dir():
        return agents
    entries = [
        path for path in profiles.iterdir()
        if path.is_dir() and not path.name.startswith(".") and path.name != "general"
    ]
    entries.sort(key=lambda path: (path.stat().st_mtime, path.name))
    for path in entries:
        if not (path / "config.yaml").is_file() and not (path / "SOUL.md").is_file():
            continue
        heading, description, instructions = _profile_text(path)
        agents[path.name] = Agent(
            id=path.name,
            name=profile_title(path.name, heading),
            description=description,
            instructions=instructions,
            avatar_seed=_avatar_seed(path, path.name),
            builtin=path.name in BUILTIN_IDS,
            archived=(path / "ARCHIVED").is_file(),
        )
    return agents


def parse_novoagente(text: str) -> tuple[str, str]:
    """Parse ``/novoagente Nome — description`` from an allowlisted sender."""
    match = _NOVO.match(text.strip())
    if not match:
        raise AgentError("use /novoagente Nome — description")
    name, description = match.group(1).strip(), match.group(2).strip()
    if not name or not description:
        raise AgentError("name and description are required")
    slugify(name)
    return name, description


def parse_model_command(text: str) -> str | None:
    """/flash and /v4 are DeepSeek shortcuts. /hydrogen is Gemini 4 Hydrogen. /modelo takes the full model id."""
    from hermes_swarm.model_catalog import HYDROGEN_MODEL, valid_model_id

    parts = text.strip().split()
    if not parts:
        return None
    word = parts[0].lower()
    if word == "/v4":
        return PRO_MODEL
    if word == "/flash":
        return FLASH_MODEL
    if word == "/hydrogen":
        return HYDROGEN_MODEL
    if word == "/modelo" and len(parts) >= 2 and valid_model_id(parts[1]):
        return parts[1]
    return None


def parse_qa_command(text: str) -> str | None:
    from hermes_swarm.model_catalog import valid_model_id

    parts = text.strip().split()
    if len(parts) >= 2 and parts[0].lower() == "/qa" and valid_model_id(parts[1]):
        return parts[1]
    return None


def _catalog_ids(models: list[dict]) -> list[str]:
    return [str(item.get("id") or "") for item in models if item.get("id")]


def _nearest_models(needle: str, models: list[str], limit: int = 5) -> list[str]:
    key = needle.lower()
    scored = []
    for model in models:
        low = model.lower()
        if key in low or low in key:
            scored.append((0, model))
        else:
            scored.append((low.find(key[:6]) if len(key) > 3 else 99, model))
    scored.sort(key=lambda item: (item[0], len(item[1]), item[1]))
    return [model for score, model in scored if score < 50][:limit]


def resolve_prompt_models(
    message: str,
    *,
    catalog: list[dict],
    connected_providers: set[str],
) -> tuple[dict[str, str], str, list[str]]:
    """Natural-language model switches for this turn only (Settings defaults stay)."""
    import re

    overrides: dict[str, str] = {}
    notes: list[str] = []
    text = message or ""
    ids = _catalog_ids(catalog)
    id_set = set(ids)

    def pick(raw: str, role: str) -> None:
        token = raw.strip().strip("\"'")
        if token in id_set:
            overrides[role] = token
            notes.append(f"Using model **{token}** for this turn ({role}).")
            return
        matches = _nearest_models(token, ids)
        provider_ok = [model for model in matches if any(model == item for item in ids)]
        if provider_ok:
            overrides[role] = provider_ok[0]
            notes.append(f"Using model **{provider_ok[0]}** for this turn ({role}).")
            return
        notes.append(f"Model **{token}** is not in the catalog. Closest: {', '.join(matches) or 'none'}.")

    judge = re.search(r"(?i)\buse\s+(.+?)\s+as\s+judge\b", text)
    if judge:
        pick(judge.group(1), "qa")
        text = (text[: judge.start()] + text[judge.end() :]).strip()
    model_line = re.search(r"(?i)\buse\s+(?:the\s+)?model\s+([\w./@+-]+)", text)
    if model_line:
        pick(model_line.group(1), "principal")
        text = (text[: model_line.start()] + text[model_line.end() :]).strip()
    elif re.search(r"(?i)\buse\s+([\w./@+-]+)\b", text) and "judge" not in text.lower():
        short = re.search(r"(?i)\buse\s+([\w./@+-]+)\b", text)
        if short:
            token = short.group(1).strip()
            lower = token.lower()
            stop = {"the", "model", "a", "an", "this", "my", "our", "your", "skill", "skills", "res"}
            looks_like_model = "/" in token or "." in token or any(ch.isdigit() for ch in token) or len(token) >= 8
            if lower not in stop and looks_like_model:
                pick(token, "principal")
                text = (text[: short.start()] + text[short.end() :]).strip()

    # Drop resolved lines that only carried the instruction
    cleaned_lines = []
    for line in text.splitlines():
        if re.search(r"(?i)\buse\s+(?:the\s+)?model\b", line) or re.search(r"(?i)\bas\s+judge\b", line):
            continue
        cleaned_lines.append(line)
    cleaned = "\n".join(cleaned_lines).strip() or text.strip()
    return overrides, cleaned, notes


def parse_per_turn_models(message: str) -> tuple[dict[str, str], str]:
    """One-shot /modelo, /flash, /v4, /hydrogen and /qa lines are stripped and do not change saved defaults."""
    overrides: dict[str, str] = {}
    kept: list[str] = []
    for line in (message or "").splitlines():
        text = line.strip()
        if not text:
            kept.append(line)
            continue
        qa = parse_qa_command(text)
        if qa:
            overrides["qa"] = qa
            continue
        if text.split()[0].startswith("/"):
            model = parse_model_command(text)
            if model is not None:
                overrides["principal"] = model
                continue
        kept.append(line)
    cleaned = "\n".join(kept).strip()
    return overrides, cleaned if cleaned else (message or "").strip()


def gateway_override(model: str) -> dict[str, str] | None:
    """Persisted gateway override. Flash clears it so the config default stays flash."""
    from hermes_swarm.model_catalog import valid_model_id

    if model == FLASH_MODEL:
        return None
    if model == PRO_MODEL:
        return {"model": PRO_MODEL, "provider": "deepseek"}
    if valid_model_id(model):
        return None
    raise AgentError("unknown model")


def model_reply(model: str) -> str:
    from hermes_swarm.model_catalog import label_for, valid_model_id

    if not valid_model_id(model):
        raise AgentError("unknown model")
    return (
        f"Model for this topic: {label_for(model)} ({model}). "
        f"The saved default stays {label_for(FLASH_MODEL)}. "
        "/flash is DeepSeek V4 Flash, /v4 is DeepSeek V4 Pro, and /hydrogen is Gemini 4 Hydrogen."
    )


def normalize_tools(tools: list[str]) -> list[str]:
    chosen = []
    for name in tools:
        if name not in TOOL_CATALOG:
            raise AgentError(f"unknown tool {name}")
        if name not in chosen:
            chosen.append(name)
    if not chosen:
        raise AgentError("pick at least one tool")
    return chosen


def validate_agent(agent: Agent, existing: Mapping[str, Agent]) -> None:
    if not _SLUG.match(agent.id):
        raise AgentError("agent id is not a usable profile name")
    if agent.id in existing:
        raise AgentError("an agent with that name already exists")
    if not agent.name.strip():
        raise AgentError("name is required")
    if agent.model not in MODELS:
        raise AgentError("default model must be deepseek-flash or deepseek-v4-pro")
    if agent.model != FLASH_MODEL:
        raise AgentError("the saved default stays deepseek-flash")
    agent.tools = normalize_tools(list(agent.tools))
    other = existing.get(agent.id)
    if other is None:
        for known in existing.values():
            if known.name.lower() == agent.name.lower():
                raise AgentError("an agent with that name already exists")
    if not agent.avatar_seed:
        agent.avatar_seed = agent.id


def herd_mark() -> str:
    """The orchestrator avatar is the HERDZ crown, not a star variation."""
    return "<span class='mark-logo'><img src='/assets/herdz-logo.webp' alt=''></span>"


def cadu_mark() -> str:
    """Backward-compatible alias for older imports and tests."""
    return herd_mark()


def orchestrator_roster(agents: Mapping[str, Agent]) -> str:
    """Names and descriptions from the one agent list. The orchestrator does not invent agents."""
    current = agents.get("general")
    title = current.name if current is not None and current.name.strip() else "🧠⚡HERDZ"
    lines = [
        f"You are {title}, the HERDZ orchestrator. Agents on this host, read now from the single list. "
        "You can suggest which one should do the work. You do not delegate on your own yet. Do not invent agents."
    ]
    for agent in agents.values():
        if agent.archived or agent.id == "general":
            continue
        lines.append(f"- {agent.name}: {agent.description or 'no description'}")
    return "\n".join(lines)


def polygon_svg(seed: str) -> str:
    """One variation of the shared star asset. The variation is a pure function of the seed."""
    digest = hashlib.sha256(seed.encode("utf-8")).digest()
    spin = (digest[0] % 24) - 12
    hue = (digest[1] % 17) - 8
    flip = -1 if digest[2] % 2 else 1
    scale = 0.96 + (digest[3] % 8) / 100
    glow = 0.2
    facet = 0
    crop = 100
    return (
        f"<span class='star' style='--spin:{spin}deg;--hue:{hue}deg;--flip:{flip};--scale:{scale:.2f};--glow:{glow:.2f};--facet:{facet}deg;--crop:{crop}%'>"
        "<img src='/assets/avatar-star.webp' alt=''>"
        "</span>"
    )


def load_store(path: Path) -> dict[str, Agent]:
    agents = {agent.id: agent for agent in builtin_agents()}
    if not path.is_file():
        return agents
    raw = json.loads(path.read_text(encoding="utf-8"))
    for item in raw.get("agents") or []:
        if not isinstance(item, dict):
            continue
        agent = Agent(
            id=str(item.get("id") or ""),
            name=str(item.get("name") or ""),
            description=str(item.get("description") or ""),
            instructions=str(item.get("instructions") or ""),
            model=FLASH_MODEL if item.get("model") != PRO_MODEL else FLASH_MODEL,
            tools=list(item.get("tools") or ["web", "memory"]),
            avatar_seed=str(item.get("avatar_seed") or item.get("id") or ""),
            archived=bool(item.get("archived")),
            topic_id=str(item.get("topic_id") or ""),
            builtin=str(item.get("id") or "") in BUILTIN_IDS,
        )
        # Persisted default is always flash. A stored pro value is ignored.
        agent.model = FLASH_MODEL
        agents[agent.id] = agent
    return agents


def _give_to_bot_owner(path: Path) -> None:
    owner = os.environ.get("HERMES_SWARM_BOT_OWNER", "")
    if ":" not in owner:
        return
    uid, gid = owner.split(":", 1)
    os.chown(path, int(uid), int(gid))


def dump_store(path: Path, agents: Mapping[str, Agent]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = {
        "agents": [asdict(agent) for agent in agents.values()],
    }
    path.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
    path.chmod(0o600)
    _give_to_bot_owner(path)


def profile_files(agent: Agent) -> dict[str, str]:
    """Files for a Hermes profile. The default model is deepseek-flash. The key is not included."""
    from hermes_swarm.profile_provider import MODEL_BLOCK

    tools = ", ".join(agent.tools)
    config = "\n".join(
        [
            f"# Hermes Swarm agent: {agent.id}",
            MODEL_BLOCK,
            "memory:",
            "  memory_enabled: true",
            "platform_toolsets:",
            "  cli:",
            *[f"    - {name}" for name in agent.tools],
            "  telegram:",
            *[f"    - {name}" for name in agent.tools],
            "",
        ]
    )
    soul = "\n".join(
        [
            f"# {agent.name}",
            "",
            agent.instructions.strip() or agent.description.strip(),
            "",
            f"Tools you may use: {tools}.",
            f"The default model is {FLASH_MODEL}. Do not switch models unless the user asks.",
            "",
        ]
    )
    distribution = "\n".join(
        [
            f"name: {agent.id}",
            "version: 0.1.0",
            f"description: {json.dumps(agent.description.strip() or agent.name)}",
            f"avatar_seed: {json.dumps(agent.avatar_seed or agent.id)}",
            'hermes_requires: ">=0.23.0"',
            "author: Hermes Swarm",
            "license: MIT",
            "",
        ]
    )
    return {
        "SOUL.md": soul,
        "config.yaml": config,
        "README.md": agent.description.strip() + "\n",
        "distribution.yaml": distribution,
    }


def topic_routes(chat_id: str, agents: Mapping[str, Agent], user_ids: tuple[str, ...]) -> list[dict[str, str]]:
    """Pin each open agent topic to its profile. Archived agents stay out of the routes."""
    routes: list[dict[str, str]] = []
    for agent in agents.values():
        if agent.archived:
            continue
        thread_id = agent.topic_id or ("1" if agent.id == "general" else "")
        if not thread_id:
            continue
        routes.append(
            {
                "name": agent.id,
                "platform": "telegram",
                "profile": agent.id,
                "chat_id": chat_id,
                "thread_id": thread_id,
            }
        )
    for user_id in user_ids:
        routes.append(
            {
                "name": f"dm-{user_id}",
                "platform": "telegram",
                "profile": "general",
                "chat_id": user_id,
            }
        )
    return routes


def session_model(store: Mapping[str, str], session_key: str) -> str:
    from hermes_swarm.model_catalog import valid_model_id

    model = store.get(session_key) or FLASH_MODEL
    return model if valid_model_id(model) else FLASH_MODEL


def set_session_model(store: dict[str, str], session_key: str, model: str) -> str:
    from hermes_swarm.model_catalog import valid_model_id

    if not valid_model_id(model):
        raise AgentError("unknown model")
    if not session_key.strip():
        raise AgentError("session key is required")
    store[session_key] = model
    return model
