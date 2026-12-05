"""Model routing. `run` executes the selected model. Hermes keeps profiles and sessions."""

from hermes_swarm.router.classify import classify_task
from hermes_swarm.router.config import ConfigError, RouterSettings, load_settings
from hermes_swarm.router.decide import Decision, decide
from hermes_swarm.router.escalate import escalate
from hermes_swarm.router.plan import invocation_plan
from hermes_swarm.router.record import record_decision
from hermes_swarm.router.validate import Validation, validate_response

__all__ = [
    "ConfigError",
    "Decision",
    "RouterSettings",
    "Validation",
    "classify_task",
    "decide",
    "escalate",
    "invocation_plan",
    "load_settings",
    "record_decision",
    "validate_response",
]
