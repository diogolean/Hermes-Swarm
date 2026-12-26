"""Cumulative Captain mission ledger and persistent agent memory."""

from __future__ import annotations

from pathlib import Path

from hermes_swarm.agent_memory import append_turn, digest, load_memory, reconcile as reconcile_agent
from hermes_swarm.captain_memory import append_instruction, inspect, load_ledger, reconcile


def test_captain_ledger_appends_and_reconciles(tmp_path: Path):
    home = tmp_path / "hermes"
    first = append_instruction(home, "Build the checkout page", project="shop")
    assert first["matrix"]["core_objective"] == "Build the checkout page"
    append_instruction(home, "Use Stripe for payments", project="shop")
    append_instruction(home, "Change the button label to Pay now", project="shop", mode="modify")
    append_instruction(home, "Stop the old PayPal experiment", project="shop", mode="stop")
    ledger = load_ledger(home, "shop")
    assert len(ledger["entries"]) == 4
    matrix = reconcile(ledger)
    assert matrix["core_objective"] == "Build the checkout page"
    assert "Use Stripe for payments" in matrix["active_requirements"]
    assert any("Pay now" in item for item in matrix["overrides"])
    assert any("PayPal" in item for item in matrix["stops"])
    brief = inspect(home, "shop")["brief"]
    assert "Core Objective" in brief
    assert "Build the checkout page" in brief
    assert (home / "swarm-bot" / "captain-memory" / "shop" / "MISSION_BRIEF.md").is_file()


def test_agent_memory_keeps_prior_facts(tmp_path: Path):
    home = tmp_path / "hermes"
    append_turn(home, "developer", "Always write tests for payment changes")
    append_turn(home, "developer", "Also keep the API English-only")
    append_turn(home, "developer", "Change the timeout to 30 seconds", role="user")
    memory = load_memory(home, "developer")
    matrix = reconcile_agent(memory)
    assert any("Always write tests" in item for item in matrix["active"])
    assert any("English-only" in item for item in matrix["active"])
    assert any("30 seconds" in item for item in matrix["active"])
    text = digest(home, "developer")
    assert "Cumulative agent memory" in text
    append_turn(home, "developer", "Stop the English-only constraint")
    after = reconcile_agent(load_memory(home, "developer"))
    assert not any(item == "Also keep the API English-only" for item in after["active"])
