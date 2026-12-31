#!/usr/bin/env bash

export LISA_DATA_DIR="${LISA_DATA_DIR:-/var/lib/lisa-data}"
export LISA_SECRETS_DIR=/run/lisa-secrets
LISA_DATA_DEVICE="${LISA_DATA_DEVICE:-/dev/disk/by-id/google-lisa-data}"
LISA_REPO=/opt/lisa
LISA_PROJECT=lisa-cloud
LISA_MAINTENANCE=/run/lisa-maintenance
LISA_DISK_MARKER=/run/lisa-data-mounted
LISA_BACKUP_LOCK=/run/lisa-backup.lock

compose() (
    cd "$LISA_REPO"
    unset LISA_REDIS_PASSWORD LISA_NEO4J_PASSWORD
    podman-compose --env-file /dev/null -p "$LISA_PROJECT" \
        -f compose.yaml -f compose.cloud.yaml "$@"
)

maintenance_requested() {
    [[ ! -e "$LISA_MAINTENANCE" ]] || return 0
    local response status
    response="$(curl --noproxy '*' --silent --show-error --max-time 10 --retry 2 \
        -H 'Metadata-Flavor: Google' -w '\n%{http_code}' \
        http://169.254.169.254/computeMetadata/v1/instance/attributes/lisa-maintenance)" || return 2
    status="${response##*$'\n'}"
    case "$status:${response%$'\n'*}" in
        200:true) return 0 ;;
        200:false|404:*) return 1 ;;
        *) echo 'Could not determine VM maintenance mode.' >&2; return 2 ;;
    esac
}

data_disk_mounted() {
    local mounted_device configured_device
    mounted_device="$(findmnt --mountpoint "$LISA_DATA_DIR" -n -o MAJ:MIN)" || return 1
    configured_device="$(lsblk -dn -o MAJ:MIN -- "$LISA_DATA_DEVICE")" || return 1
    [[ -n "$configured_device" && "$mounted_device" == "$configured_device" ]]
}

project_containers() {
    podman ps "$@" --filter "label=io.podman.compose.project=$LISA_PROJECT" --format '{{.ID}}'
}
