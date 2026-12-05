"""Point tests at this checkout."""

from __future__ import annotations

import os
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
os.environ["MASTER_HERMES_ROOT"] = str(ROOT)

from master_hermes.providers import load_catalog

load_catalog.cache_clear()
