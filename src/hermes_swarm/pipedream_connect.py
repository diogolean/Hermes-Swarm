"""Pipedream Connect as the managed OAuth layer.

The host stays on the free development environment. Production is a paid
plan and is refused. Client credentials never enter the catalog or a log.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from typing import Callable
from urllib.error import HTTPError, URLError
from urllib.request import Request

from hermes_swarm.connections import DEVELOPMENT, PIPEDREAM_SECRETS, ConnectionError

MCP_URL = "https://remote.mcp.pipedream.net/v3"
API_BASE = "https://api.pipedream.com"
_AGENT = re.compile(r"^[a-z][a-z0-9-]{0,40}$")
_APP = re.compile(r"^[a-z][a-z0-9_]{1,40}$")


@dataclass(frozen=True)
class PipedreamConfig:
    client_id: str
    client_secret: str
    project_id: str
    environment: str


def external_user_id(agent_id: str) -> str:
    """One Pipedream user per Hermes agent. Five agents stay inside the development cap of ten."""
    if not _AGENT.fullmatch(agent_id):
        raise ConnectionError("agent id is invalid")
    return f"hermes-{agent_id}"


def config_from_values(values: Callable[[str], str]) -> PipedreamConfig:
    found = {name: values(name).strip() for name in PIPEDREAM_SECRETS}
    missing = [name for name, value in found.items() if not value]
    if missing:
        raise ConnectionError("missing " + ", ".join(missing))
    environment = found["PIPEDREAM_ENVIRONMENT"]
    if environment != DEVELOPMENT:
        raise ConnectionError("Pipedream stays on the free development environment")
    project_id = found["PIPEDREAM_PROJECT_ID"]
    if not re.fullmatch(r"proj_[A-Za-z0-9]+", project_id):
        raise ConnectionError("Pipedream project id is invalid")
    return PipedreamConfig(
        client_id=found["PIPEDREAM_CLIENT_ID"],
        client_secret=found["PIPEDREAM_CLIENT_SECRET"],
        project_id=project_id,
        environment=DEVELOPMENT,
    )


def connect_link(
    config: PipedreamConfig,
    agent_id: str,
    app_slug: str,
    opener: Callable,
    *,
    api_base: str = API_BASE,
    timeout: float = 20,
) -> str:
    """Mint a development Connect link for one agent and one app. The link is not stored."""
    if config.environment != DEVELOPMENT:
        raise ConnectionError("Pipedream stays on the free development environment")
    if not _APP.fullmatch(app_slug):
        raise ConnectionError("Pipedream app slug is invalid")
    user = external_user_id(agent_id)
    access = _client_access(config, opener, api_base=api_base, timeout=timeout)
    payload = _post(
        opener,
        f"{api_base.rstrip('/')}/v1/connect/{config.project_id}/tokens",
        {"external_user_id": user},
        headers={
            "Authorization": "Bearer " + access,
            "Content-Type": "application/json",
            "x-pd-environment": DEVELOPMENT,
        },
        timeout=timeout,
        hidden=(config.client_secret, access),
    )
    link = str(payload.get("connect_link_url") or "")
    if not link.startswith("https://") or "token=" not in link:
        raise ConnectionError("Pipedream did not return a connect link")
    join = "&" if "?" in link else "?"
    return f"{link}{join}app={app_slug}"


def _client_access(config: PipedreamConfig, opener: Callable, *, api_base: str, timeout: float) -> str:
    payload = _post(
        opener,
        f"{api_base.rstrip('/')}/v1/oauth/token",
        {
            "grant_type": "client_credentials",
            "client_id": config.client_id,
            "client_secret": config.client_secret,
        },
        headers={"Content-Type": "application/json"},
        timeout=timeout,
        hidden=(config.client_secret,),
    )
    access = str(payload.get("access_token") or "")
    if len(access) < 4:
        raise ConnectionError("Pipedream did not return an access token")
    return access


def _post(opener: Callable, url: str, body: dict, *, headers: dict[str, str], timeout: float, hidden: tuple[str, ...]) -> dict:
    request = Request(url, data=json.dumps(body).encode(), headers=headers, method="POST")
    try:
        with opener(request, timeout=timeout) as response:
            raw = response.read().decode("utf-8", "replace")
    except (HTTPError, URLError, TimeoutError, OSError) as exc:
        raise ConnectionError(_safe(str(exc), hidden)) from None
    for value in hidden:
        if value and value in raw:
            raw = raw.replace(value, "")
    try:
        payload = json.loads(raw or "{}")
    except json.JSONDecodeError as exc:
        raise ConnectionError("Pipedream returned an unreadable response") from exc
    if not isinstance(payload, dict):
        raise ConnectionError("Pipedream returned an unreadable response")
    return payload


def _safe(text: str, hidden: tuple[str, ...]) -> str:
    for value in hidden:
        if value:
            text = text.replace(value, "")
    return "Pipedream request failed" if not text.strip() else text[:180]
