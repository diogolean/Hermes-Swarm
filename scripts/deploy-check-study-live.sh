#!/usr/bin/env bash
# Exit 1 only when a UI Reverse study heartbeat is fresh (do not restart bot).
# Does NOT treat gateway-ui-reverse s6 processes as a study.
set -euo pipefail
home="${HERMES_HOME:-/srv/hermes}"
export PYTHONPATH="${PYTHONPATH:-}:$(dirname "$0")/../src"
python3 - <<PY
from pathlib import Path
import sys
sys.path.insert(0, "$(dirname "$0")/../src")
from hermes_swarm.study_activity import deploy_should_skip_bot_restart
skip, note = deploy_should_skip_bot_restart(Path("$home"))
if skip:
    print(note)
    sys.exit(1)
print("no live study heartbeat")
PY