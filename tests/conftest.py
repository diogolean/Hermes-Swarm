"""Point tests at this checkout."""

from __future__ import annotations

import os
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
os.environ["HERMES_SWARM_ROOT"] = str(ROOT)
# Never let a test write saved references into the live HERMES home.
os.environ["HERMES_SWARM_TEST_GUARD"] = "1"
if os.environ.get("HERMES_SWARM_HOME", "") in {"", "/srv/hermes", "/opt/data"}:
    os.environ["HERMES_SWARM_HOME"] = str(ROOT / ".test-home")

from hermes_swarm.providers import load_catalog

load_catalog.cache_clear()
