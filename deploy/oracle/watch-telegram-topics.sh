#!/usr/bin/env bash
# Create the agent forum topics after the first group message.
# The bot token is never printed. Stdout is the numeric chat id and topic ids.
set +x
set -euo pipefail

env_file="${HERMES_SWARM_TELEGRAM_ENV:-/srv/hermes/secrets/telegram.env}"
state_file="${HERMES_SWARM_TOPIC_STATE:-/srv/hermes/telegram-topics.json}"
compose="${HERMES_SWARM_COMPOSE:-/home/ubuntu/hermes-deploy/deploy/oracle/docker-compose.yml}"
export PYTHONPATH="${PYTHONPATH:-/home/ubuntu/hermes-deploy/src}"

topics_ready() {
  python3 - "$state_file" << 'PY'
import json, sys
from pathlib import Path
path = Path(sys.argv[1])
if not path.is_file():
    raise SystemExit(1)
topics = json.loads(path.read_text(encoding="utf-8")).get("topics") or {}
needed = {"General", "Developer", "Research", "Automation", "Media"}
raise SystemExit(0 if needed.issubset(topics) else 1)
PY
}

if topics_ready; then
  echo "telegram topics already bound"
  exit 0
fi

while true; do
  chat_id="$(python3 - << 'PY'
import re
import sqlite3
import subprocess
from pathlib import Path

found = []
db = Path("/srv/hermes/state.db")
if db.is_file():
    con = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
    query = "select chat_id, chat_type from sessions"
    for chat_id, chat_type in con.execute(query):
        text = str(chat_id or "")
        kind = str(chat_type or "")
        if kind in {"group", "supergroup"} or text.startswith("-100"):
            found.append(text)
if not found:
    logs = subprocess.run(
        ["docker", "logs", "--since", "20m", "hermes-swarm-gateway-1"],
        capture_output=True, text=True, check=False,
    )
    safe = "\n".join(line for line in (logs.stdout + logs.stderr).splitlines() if "api.telegram.org" not in line)
    found.extend(re.findall(r"-100\d{6,}", safe))
unique = list(dict.fromkeys(found))
if len(unique) == 1:
    print(unique[0])
PY
)"
  if [[ -n "${chat_id}" ]]; then
    python3 - "$env_file" "$chat_id" << 'PY'
import sys
from pathlib import Path
path, chat_id = Path(sys.argv[1]), sys.argv[2]
lines = path.read_text(encoding="utf-8").splitlines() if path.is_file() else []
kept = [line for line in lines if not line.startswith("TELEGRAM_CHAT_ID=")]
kept.append(f"TELEGRAM_CHAT_ID={chat_id}")
path.write_text("\n".join(kept) + "\n", encoding="utf-8")
path.chmod(0o600)
PY
    python3 /home/ubuntu/hermes-deploy/deploy/oracle/sync-telegram-topics.py
    docker compose -f "${compose}" up -d --no-deps --force-recreate gateway
    echo "telegram topics bound chat_id ${chat_id}"
    exit 0
  fi
  sleep 15
done
