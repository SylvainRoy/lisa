#!/usr/bin/env bash
set -euo pipefail
source "${BASH_SOURCE[0]%/*}/lisa-vm-common.sh"

trap 'rm -rf -- "$LISA_SECRETS_DIR"' EXIT
if [[ -d "$LISA_SECRETS_DIR" ]]; then
    rm -f -- "$LISA_SECRETS_DIR/ready"
fi
containers="$(project_containers --all)"
if [[ -n "$containers" ]]; then
    running="$(project_containers --filter 'label=com.docker.compose.service=ingestion')"
    if [[ -n "$running" ]]; then
        compose stop -t 40 ingestion
    fi
    compose down
    running="$(project_containers)"
    if [[ -n "$running" ]]; then
        echo 'Some Lisa containers are still running; refusing to unmount the data disk.' >&2
        exit 1
    fi
fi
if [[ -f "$LISA_DISK_MARKER" ]] && data_disk_mounted; then
    sync -f -- "$LISA_DATA_DIR"
    umount -- "$LISA_DATA_DIR"
fi
rm -f -- "$LISA_DISK_MARKER"
