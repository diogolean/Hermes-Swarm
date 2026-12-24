"""Prompt budget: peer gating, compact history, cache-friendly order."""

from __future__ import annotations

from hermes_swarm.bot_agents import Agent
from hermes_swarm.prompt_budget import (
    assemble_user_prompt,
    history_turns,
    is_one_step_request,
    peer_chars,
    routing_guardrail,
    wants_peer_context,
)


def test_history_and_peer_defaults_are_tight(monkeypatch):
    monkeypatch.delenv("HERDZ_HISTORY_TURNS", raising=False)
    monkeypatch.delenv("HERDZ_PEER_CHARS", raising=False)
    assert history_turns() == 14
    assert peer_chars() == 1500
    assert peer_chars(8000) == 1500


def test_peer_context_only_when_another_agent_is_mentioned():
    agents = [
        Agent(id="general", name="HERDZ", description="", instructions=""),
        Agent(id="research", name="Research", description="", instructions=""),
        Agent(id="developer", name="Developer", description="", instructions=""),
    ]
    assert wants_peer_context("What is the weather?", agents) is False
    assert wants_peer_context("Connect Gmail", agents) is False
    assert wants_peer_context("What did research find?", agents) is True
    assert wants_peer_context("Ask developer to check the logs", agents) is True
    assert wants_peer_context("fleet status please", agents) is True


def test_one_step_requests_get_a_swarm_guardrail():
    assert is_one_step_request("Connect Gmail") is True
    assert is_one_step_request("What time is it?") is True
    assert is_one_step_request("/swarm compare three sources") is False
    guard = routing_guardrail("Connect Gmail")
    assert "delegate_task" in guard
    assert "[[herdz-connect:ID]]" in guard
    assert routing_guardrail("/swarm research this") == ""


def test_dynamic_snippets_are_placed_after_the_operator_text():
    prompt = assemble_user_prompt(
        preamble="<hermes_skills>index</hermes_skills>",
        roster="You are HERDZ",
        operator_text="Connect Gmail",
        guardrail="Answer directly.",
        peer_digest="[research] found it",
        health_digest="Fleet health: failing",
    )
    assert prompt.index("You are HERDZ") < prompt.index("Connect Gmail")
    assert prompt.index("Connect Gmail") < prompt.index("[research] found it")
    assert prompt.index("[research] found it") < prompt.index("Fleet health: failing")
