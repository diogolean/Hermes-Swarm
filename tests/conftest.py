"""Point tests at this checkout."""

from __future__ import annotations

import os
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
os.environ["HERMES_SWARM_ROOT"] = str(ROOT)
os.environ["HERDZ_PROFILE_RUNNER"] = "skip"

from hermes_swarm.providers import load_catalog

load_catalog.cache_clear()
