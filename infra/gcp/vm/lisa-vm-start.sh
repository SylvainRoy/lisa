#!/usr/bin/env bash
set -euo pipefail
source "${BASH_SOURCE[0]%/*}/lisa-vm-common.sh"

if maintenance_requested; then
    echo 'Lisa is in maintenance mode; runtime not started.'
    exit 0
else
    [[ "$?" == 1 ]] || exit 1
fi

udevadm settle --timeout=20
if [[ ! -b "$LISA_DATA_DEVICE" || "$LISA_DATA_DIR" != /* || "$LISA_DATA_DIR" == / ]]; then
    echo 'A dedicated block device and absolute Lisa data mountpoint are required.' >&2
    exit 1
fi
install -d -m 0750 -- "$LISA_DATA_DIR"
if ! mountpoint -q -- "$LISA_DATA_DIR"; then
    mount -o nodev,nosuid -- "$LISA_DATA_DEVICE" "$LISA_DATA_DIR"
fi
if ! data_disk_mounted; then
    echo 'The Lisa mountpoint does not contain the configured data disk.' >&2
    exit 1
fi
touch "$LISA_DISK_MARKER"
install -d -m 0700 -o 1000 -g 1000 -- "$LISA_DATA_DIR/config"
for worktree in markdown ontology; do
    if [[ ! -d "$LISA_DATA_DIR/$worktree" ]]; then
        install -d -m 0750 -o 1000 -g 1000 -- "$LISA_DATA_DIR/$worktree"
    fi
done
mkdir -p -- "$LISA_DATA_DIR"/{redis,neo4j/data,neo4j/logs}

if [[ "$(stat -f -c '%T' /run)" != tmpfs ]]; then
    echo 'Refusing to fetch runtime secrets: /run is not tmpfs.' >&2
    exit 1
fi
umask 077
install -d -m 0700 -- "$LISA_SECRETS_DIR"
python3 "$LISA_REPO/infra/gcp/vm/lisa-vm-secrets.py" "$LISA_SECRETS_DIR"

compose build
compose up -d
for port in 8000 8080; do
    curl --noproxy '*' --fail --silent --show-error --connect-timeout 2 --max-time 5 \
        --retry 12 --retry-delay 2 --retry-connrefused "http://127.0.0.1:$port/health" >/dev/null
done
date +%s > "$LISA_SECRETS_DIR/ready"
