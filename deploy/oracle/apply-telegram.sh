#!/usr/bin/env bash
# Validate the Telegram env file. Network calls stay behind an opt-in.
# Values are not printed. A discovered chat id is the only id this may show.
set +x
set -euo pipefail

src="${HERMES_SWARM_TELEGRAM_ENV:-/srv/hermes/secrets/telegram.env}"
if [[ ! -s "${src}" ]]; then
  echo "TELEGRAM_BOT_TOKEN is not on this host"
  exit 0
fi

export HERMES_SWARM_TELEGRAM_ENV="${src}"
python3 - << 'PY'
import os
from pathlib import Path

from hermes_swarm.telegram_topics import TelegramPlanError, parse_chat_id, parse_user_ids

text = Path(os.environ["HERMES_SWARM_TELEGRAM_ENV"]).read_text(encoding="utf-8")
env = {}
for line in text.splitlines():
    if not line or line.startswith("#") or "=" not in line:
        continue
    key, value = line.split("=", 1)
    env[key] = value
try:
    users = parse_user_ids(env.get("TELEGRAM_ALLOWED_USER_IDS", ""))
    if not env.get("TELEGRAM_BOT_TOKEN", "").strip():
        raise TelegramPlanError("TELEGRAM_BOT_TOKEN is empty")
except TelegramPlanError as exc:
    raise SystemExit(str(exc))
chat = env.get("TELEGRAM_CHAT_ID", "").strip()
if not chat:
    print(f"telegram plan has {len(users)} allowed users; TELEGRAM_CHAT_ID is not set")
    raise SystemExit(0)
print(f"telegram plan ready chat_id {parse_chat_id(chat)} users {len(users)}")
PY
