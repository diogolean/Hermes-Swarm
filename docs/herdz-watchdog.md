# HERDZ watchdog and auto-fixer

The host watchdog is a systemd timer. It writes `/srv/hermes/swarm-bot/health-status.json` and spends no model tokens when the fleet is healthy or the issue fingerprint is unchanged.

The agent container does not receive SSH keys, root, or `/var/run/docker.sock`. Repairs go through `deploy/oracle/herdz-repair.py` on the host.

## Safe install

Set `ROOT` to the live deploy checkout, then take a timestamped backup:

```bash
ROOT="${HERMES_SWARM_ROOT:-$PWD}"
STAMP=$(date -u +%Y%m%dT%H%M%SZ)
mkdir -p "$ROOT/backups/$STAMP"
cp -a "$ROOT/src" "$ROOT/web" "$ROOT/deploy" "$ROOT/backups/$STAMP/"
```

Install the timer. This does not restart the panel or the gateway:

```bash
HERMES_SWARM_ALLOW_WATCHDOG=1 bash "$ROOT/deploy/oracle/install-watchdog.sh"
```

Confirm:

```bash
systemctl status herdz-watchdog.timer
cat /srv/hermes/swarm-bot/health-status.json
```

Restart `hermes-swarm-bot` only after the operator approves it, and only when `chat-turns.json` is empty and `runpod-activity.json` has no `running: true`.
