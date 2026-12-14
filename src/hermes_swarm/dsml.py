"""Panel access to the DSML parser that ships with the swarm-bot plugin.

The gateway container mounts ``/srv/hermes`` at ``/opt/data`` and does not
import ``hermes_swarm``. ``plugins/swarm-bot/dsml.py`` is the implementation.
This module loads that file so the panel and the plugin share one parser.
"""

from __future__ import annotations

import importlib.util
import os
from pathlib import Path


def plugin_dsml_path() -> Path:
    """First DSML parser file the panel or a test can see."""
    override = os.environ.get("HERDZ_DSML_PATH", "").strip()
    candidates = []
    if override:
        candidates.append(Path(override))
    here = Path(__file__).resolve()
    candidates.append(here.parents[2] / "plugins" / "swarm-bot" / "dsml.py")
    candidates.append(Path("/opt/data/plugins/swarm-bot/dsml.py"))
    candidates.append(Path("/srv/hermes/plugins/swarm-bot/dsml.py"))
    for path in candidates:
        if path.is_file():
            return path
    raise ImportError("plugins/swarm-bot/dsml.py was not found")


def load_plugin_dsml():
    path = plugin_dsml_path()
    spec = importlib.util.spec_from_file_location("herdz_swarm_bot_dsml", path)
    if spec is None or spec.loader is None:
        raise ImportError(f"cannot load {path}")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


_parser = load_plugin_dsml()

NOTICE = _parser.NOTICE
contains_dsml = _parser.contains_dsml
recovers_model = _parser.recovers_model
split_dsml = _parser.split_dsml
preview_text = _parser.preview_text
display_assistant_text = _parser.display_assistant_text
install_transport_hook = _parser.install_transport_hook
