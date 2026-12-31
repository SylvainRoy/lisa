#!/usr/bin/env bash
set -euo pipefail
source "${BASH_SOURCE[0]%/*}/lisa-vm-common.sh"

timeout="${LISA_IDLE_TIMEOUT_SECONDS:-7200}"
if [[ ! "$timeout" =~ ^[1-9][0-9]{0,8}$ ]]; then
    echo 'LISA_IDLE_TIMEOUT_SECONDS must be a positive integer.' >&2
    exit 1
fi
ready_file="$LISA_SECRETS_DIR/ready"
busy_file="$LISA_SECRETS_DIR/last-busy"
[[ -r "$ready_file" ]] || exit 0
if maintenance_requested; then
    exit 0
else
    [[ "$?" == 1 ]] || exit 1
fi

read -r ready < "$ready_file"
[[ "$ready" =~ ^[0-9]{1,12}$ ]] || exit 1
read -r uptime _ < /proc/uptime
now="$(date +%s)"
uptime="${uptime%%.*}"
if (( uptime < timeout || now - ready < timeout )); then
    exit 0
fi

note_busy() {
    date +%s > "$busy_file"
}

ssh_connections() {
    ss -Htn state established '( sport = :22 )'
}

exec 9>"$LISA_BACKUP_LOCK"
if flock -n -E 75 9; then
    :
else
    if [[ "$?" == 75 ]]; then
        note_busy
        exit 0
    fi
    exit 1
fi
connections="$(ssh_connections)"
if [[ -n "$connections" ]]; then
    note_busy
    exit 0
fi

activity="$(compose exec -T ingestion python -c '
from datetime import datetime
from lisa.common import redis_client
from lisa.common.config import load_config
from lisa.ingestion.runs import LOCK_KEY

client = redis_client.connect(load_config())
if client.exists(LOCK_KEY):
    print("running")
else:
    def epoch(value):
        return int(datetime.fromisoformat(value).timestamp())

    recorded = client.get(redis_client.MCP_ACTIVITY_KEY)
    latest = epoch(recorded) if recorded else 0
    for entry in redis_client.read_logs(client, redis_client.MCP_LOGS_KEY, redis_client.MCP_LOGS_LIMIT):
        if entry.get("authenticated") and entry.get("error") != "Tool not allowed":
            finished = epoch(entry["timestamp"]) + (entry["duration_ms"] + 999) // 1000
            latest = max(latest, finished)
    for run in redis_client.read_logs(client, redis_client.INGESTION_LOGS_KEY, 1):
        latest = max(latest, epoch(run["finished_at"]))
    print(latest)
')"
if [[ "$activity" == running ]]; then
    note_busy
    exit 0
fi
[[ "$activity" =~ ^[0-9]{1,12}$ ]] || exit 1
last_busy=0
if [[ -r "$busy_file" ]]; then
    read -r last_busy < "$busy_file"
    [[ "$last_busy" =~ ^[0-9]{1,12}$ ]] || exit 1
fi
if (( now - activity < timeout || now - last_busy < timeout )); then
    exit 0
fi

connections="$(ssh_connections)"
if [[ -n "$connections" ]]; then
    note_busy
    exit 0
fi
if maintenance_requested; then
    exit 0
else
    [[ "$?" == 1 && -r "$ready_file" ]] || exit 1
fi
echo "Lisa has been idle for at least $timeout seconds; powering off."
systemctl --no-block poweroff
