"""MCP tools exposed by HERDZ over Streamable HTTP.

Read-only tokens can list and read. Full tokens can also message an agent,
register a captain, and dispatch a task. Tool errors stay inside the JSON-RPC
result so a client can show them without treating the HTTP call as a transport
failure.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Callable

from hermes_swarm.captains import CaptainHub
from hermes_swarm.mcp_tokens import scrub

SUPPORTED_PROTOCOLS = ("2024-11-05", "2025-03-26", "2025-06-18")
SERVER_NAME = "herdz"
SERVER_VERSION = "0.1.0"

_EMPTY = {"type": "object", "properties": {}, "additionalProperties": False}


def _schema(properties: dict, required: list[str]) -> dict:
    return {
        "type": "object",
        "properties": properties,
        "required": required,
        "additionalProperties": False,
    }


TOOLS: list[dict[str, Any]] = [
    {
        "name": "list_agents",
        "scope": "readonly",
        "description": "List HERDZ agents the panel can message. Archived agents are omitted.",
        "inputSchema": _EMPTY,
    },
    {
        "name": "read_conversation",
        "scope": "readonly",
        "description": "Read the recent user and assistant turns for one HERDZ agent.",
        "inputSchema": _schema(
            {
                "agent_id": {"type": "string"},
                "limit": {"type": "integer", "minimum": 1, "maximum": 80},
            },
            ["agent_id"],
        ),
    },
    {
        "name": "list_captains",
        "scope": "readonly",
        "description": "List captains that have registered with an outbound connector, plus recent task status.",
        "inputSchema": _EMPTY,
    },
    {
        "name": "get_run_status",
        "scope": "readonly",
        "description": "Status of one agent run, or the latest run when run_id is omitted.",
        "inputSchema": _schema(
            {"agent_id": {"type": "string"}, "run_id": {"type": "string"}},
            ["agent_id"],
        ),
    },
    {
        "name": "get_run_logs",
        "scope": "readonly",
        "description": "Step log for one agent run. Secrets in the stored log are already redacted.",
        "inputSchema": _schema(
            {"agent_id": {"type": "string"}, "run_id": {"type": "string"}},
            ["agent_id", "run_id"],
        ),
    },
    {
        "name": "send_agent_message",
        "scope": "full",
        "description": "Send a message to one HERDZ agent and wait for the reply. The turn is stored in that agent's conversation.",
        "inputSchema": _schema(
            {"agent_id": {"type": "string"}, "message": {"type": "string"}},
            ["agent_id", "message"],
        ),
    },
    {
        "name": "register_captain",
        "scope": "full",
        "description": "Register or refresh a captain record for this token. The connector still has to dial HERDZ to receive tasks.",
        "inputSchema": _schema(
            {
                "name": {"type": "string"},
                "machine": {"type": "string"},
                "capabilities": {"type": "array", "items": {"type": "string"}},
            },
            ["name"],
        ),
    },
    {
        "name": "dispatch_captain_task",
        "scope": "full",
        "description": "Queue a task for a connected captain. The captain's outbound connector picks it up.",
        "inputSchema": _schema(
            {
                "captain": {"type": "string", "description": "Captain id or unique name"},
                "prompt": {"type": "string"},
                "title": {"type": "string"},
            },
            ["captain", "prompt"],
        ),
    },
]


def tools_for(scope: str) -> list[dict[str, Any]]:
    visible = []
    for tool in TOOLS:
        if tool["scope"] == "full" and scope != "full":
            continue
        visible.append(
            {
                "name": tool["name"],
                "description": tool["description"],
                "inputSchema": tool["inputSchema"],
            }
        )
    return visible


def negotiate_protocol(requested: str) -> str:
    if requested in SUPPORTED_PROTOCOLS:
        return requested
    return SUPPORTED_PROTOCOLS[-1]


def tool_result(payload: dict, *, error: bool = False) -> dict:
    return {
        "content": [{"type": "text", "text": json.dumps(payload, ensure_ascii=False)}],
        "structuredContent": payload,
        "isError": error,
    }


def rpc_error(request_id, code: int, message: str) -> dict:
    return {"jsonrpc": "2.0", "id": request_id, "error": {"code": code, "message": scrub(message)}}


def respond(message: dict, *, scope: str, ctx: "HubContext") -> dict | None:
    if not isinstance(message, dict):
        return rpc_error(None, -32600, "invalid request")
    if message.get("jsonrpc") != "2.0" or not isinstance(message.get("method"), str):
        return rpc_error(message.get("id"), -32600, "invalid request")
    method = message["method"]
    request_id = message.get("id")
    params = message.get("params") or {}
    if not isinstance(params, dict):
        return rpc_error(request_id, -32602, "invalid params")
    if request_id is None and method.startswith("notifications/"):
        return None
    if method == "ping":
        return {"jsonrpc": "2.0", "id": request_id, "result": {}}
    if method == "initialize":
        protocol = negotiate_protocol(str(params.get("protocolVersion") or ""))
        return {
            "jsonrpc": "2.0",
            "id": request_id,
            "result": {
                "protocolVersion": protocol,
                "capabilities": {"tools": {"listChanged": False}},
                "serverInfo": {"name": SERVER_NAME, "version": SERVER_VERSION},
                "instructions": (
                    "HERDZ MCP hub. Read-only tokens can list agents, read conversations, "
                    "list captains, and read run status. Full tokens can also message an agent and dispatch captain tasks."
                ),
            },
        }
    if method == "tools/list":
        return {"jsonrpc": "2.0", "id": request_id, "result": {"tools": tools_for(scope)}}
    if method == "tools/call":
        name = str(params.get("name") or "")
        arguments = params.get("arguments") or {}
        if not isinstance(arguments, dict):
            return rpc_error(request_id, -32602, "invalid params")
        try:
            result = call_tool(name, arguments, scope, ctx)
        except Exception as exc:
            result = tool_result({"error": scrub(str(exc))[:400]}, error=True)
        return {"jsonrpc": "2.0", "id": request_id, "result": result}
    if method.startswith("notifications/"):
        return None
    return rpc_error(request_id, -32601, "method not found")


class HubContext:
    def __init__(
        self,
        directory,
        home: Path | None,
        captains: CaptainHub,
        token: dict,
        answer: Callable | None,
    ) -> None:
        self.directory = directory
        self.home = home
        self.captains = captains
        self.token = token
        self.answer = answer


def call_tool(name: str, arguments: dict, scope: str, ctx: HubContext) -> dict:
    tool = next((item for item in TOOLS if item["name"] == name), None)
    if tool is None:
        return tool_result({"error": "unknown tool"}, error=True)
    if tool["scope"] == "full" and scope != "full":
        return tool_result({"error": "this token is read-only"}, error=True)
    handler = _HANDLERS.get(name)
    if handler is None:
        return tool_result({"error": "unknown tool"}, error=True)
    return handler(arguments, ctx)


def _agent(ctx: HubContext, agent_id: str):
    agent = ctx.directory.agents.get(agent_id)
    if agent is None or agent.archived:
        raise ValueError("agent not found")
    return agent


def _list_agents(arguments: dict, ctx: HubContext) -> dict:
    del arguments
    rows = []
    for item in ctx.directory.list_public():
        rows.append(
            {
                "id": item.get("id"),
                "name": item.get("name"),
                "description": item.get("description") or "",
                "model": item.get("active_model") or item.get("model") or "",
            }
        )
    return tool_result({"agents": rows})


def _read_conversation(arguments: dict, ctx: HubContext) -> dict:
    agent = _agent(ctx, str(arguments.get("agent_id") or ""))
    limit = arguments.get("limit") or 40
    try:
        limit = max(1, min(int(limit), 80))
    except (TypeError, ValueError):
        limit = 40
    if ctx.home is None:
        return tool_result({"agent_id": agent.id, "session": "", "messages": []})
    from hermes_swarm.hermes_transcript import db_for_profile, read_transcript, resolve_chat_target

    profile, session_id = resolve_chat_target(ctx.home, agent)
    messages = read_transcript(db_for_profile(ctx.home, profile), session_id, limit=limit)
    return tool_result({"agent_id": agent.id, "session": session_id, "messages": messages})


def _list_captains(arguments: dict, ctx: HubContext) -> dict:
    del arguments
    snap = ctx.captains.snapshot()
    tasks = [
        {
            "id": item["id"],
            "captain_id": item["captain_id"],
            "title": item["title"],
            "status": item["status"],
            "result": (item.get("result") or "")[:500],
        }
        for item in snap["tasks"][:20]
    ]
    return tool_result({"captains": snap["captains"], "tasks": tasks})


def _run_row(row: dict | None) -> dict | None:
    if not row:
        return None
    return {
        "id": row.get("id") or "",
        "agent": row.get("agent") or "",
        "status": row.get("status") or "",
        "model": row.get("model") or "",
        "started": row.get("started") or "",
        "ended": row.get("ended") or "",
        "error": row.get("error") or "",
    }


def _get_run_status(arguments: dict, ctx: HubContext) -> dict:
    agent = _agent(ctx, str(arguments.get("agent_id") or ""))
    if ctx.home is None:
        return tool_result({"agent_id": agent.id, "run": None})
    from hermes_swarm.run_log import list_runs, load_run

    run_id = str(arguments.get("run_id") or "")
    if run_id:
        return tool_result({"agent_id": agent.id, "run": _run_row(load_run(ctx.home, agent.id, run_id))})
    runs = list_runs(ctx.home, agent.id, limit=1)
    return tool_result({"agent_id": agent.id, "run": _run_row(runs[0]) if runs else None})


def _get_run_logs(arguments: dict, ctx: HubContext) -> dict:
    agent = _agent(ctx, str(arguments.get("agent_id") or ""))
    run_id = str(arguments.get("run_id") or "")
    if ctx.home is None:
        return tool_result({"error": "run log is not configured"}, error=True)
    from hermes_swarm.run_log import load_run

    row = load_run(ctx.home, agent.id, run_id)
    if row is None:
        return tool_result({"error": "run not found"}, error=True)
    steps = row.get("steps") if isinstance(row.get("steps"), list) else []
    return tool_result({"agent_id": agent.id, "run_id": run_id, "status": row.get("status") or "", "steps": steps[-80:]})


def _send_agent_message(arguments: dict, ctx: HubContext) -> dict:
    agent = _agent(ctx, str(arguments.get("agent_id") or ""))
    message = str(arguments.get("message") or "").strip()
    if not message:
        return tool_result({"error": "message is empty"}, error=True)
    if len(message) > 8000:
        return tool_result({"error": "message is too long"}, error=True)
    if ctx.answer is None:
        return tool_result({"error": "agent replies are not configured"}, error=True)
    result = ctx.answer(agent, message)
    if not isinstance(result, dict):
        result = {"reply": str(result or "")}
    reply = scrub(str(result.get("reply") or ""))
    return tool_result(
        {
            "agent_id": agent.id,
            "reply": reply,
            "model": str(result.get("model") or ""),
            "session": str(result.get("session") or ""),
        }
    )


def _register_captain(arguments: dict, ctx: HubContext) -> dict:
    registered = ctx.captains.register(
        str(ctx.token.get("id") or ""),
        str(arguments.get("name") or ""),
        str(arguments.get("machine") or ""),
        arguments.get("capabilities") or [],
    )
    return tool_result({"captain": registered})


def _dispatch(arguments: dict, ctx: HubContext) -> dict:
    task = ctx.captains.enqueue(
        str(arguments.get("captain") or ""),
        str(arguments.get("prompt") or ""),
        str(arguments.get("title") or ""),
    )
    return tool_result({"task": {"id": task["id"], "captain_id": task["captain_id"], "title": task["title"], "status": task["status"]}})


_HANDLERS = {
    "list_agents": _list_agents,
    "read_conversation": _read_conversation,
    "list_captains": _list_captains,
    "get_run_status": _get_run_status,
    "get_run_logs": _get_run_logs,
    "send_agent_message": _send_agent_message,
    "register_captain": _register_captain,
    "dispatch_captain_task": _dispatch,
}
