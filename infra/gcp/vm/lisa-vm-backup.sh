#!/usr/bin/env bash
set -euo pipefail
umask 077

if [[ "$EUID" != 0 || $# != 2 || ! "$2" =~ ^age1[0-9a-z]+$ ]]; then
    echo 'Expected root and arguments: {running|maintenance} AGE_RECIPIENT' >&2
    exit 2
fi
mode="$1"
recipient="$2"
if [[ -f /etc/lisa/vm.env ]]; then
    source /etc/lisa/vm.env
fi
source "${BASH_SOURCE[0]%/*}/lisa-vm-common.sh"
exec 9>"$LISA_BACKUP_LOCK"
if ! flock -n 9; then
    echo 'Lisa backup is locked by another operation.' >&2
    exit 1
fi

restore_service=0
mounted_here=0
cleanup() {
    local rc=$?
    trap - EXIT
    trap '' HUP INT TERM
    if (( mounted_here )) && ! umount -- "$LISA_DATA_DIR"; then
        echo 'Could not unmount the read-only backup disk.' >&2
        exit 1
    fi
    if (( restore_service )) && ! systemctl start lisa.service >&2; then
        echo 'Could not restart lisa.service after backup.' >&2
        rc=1
    fi
    exit "$rc"
}
trap cleanup EXIT
trap 'exit 129' HUP
trap 'exit 130' INT
trap 'exit 143' TERM

metadata_for_backup() {
    python3 - "$LISA_REPO/.lisa-release" "$LISA_PROJECT" <<'PY'
import json, re, subprocess, sys
from pathlib import Path

try:
    revision = Path(sys.argv[1]).read_text(encoding="utf-8").strip()
except OSError:
    sys.exit("Missing .lisa-release; deploy the VM release using the runbook.")
if not re.fullmatch(r"(?:[a-f0-9]{40}|[a-f0-9]{64})", revision):
    sys.exit("The installed .lisa-release does not contain a Git SHA.")

images = {}
for service, tag in {
    "redis": "docker.io/redis/redis-stack:latest",
    "neo4j": "docker.io/library/neo4j:5-community",
    "ingestion": "localhost/lisa-ingestion:latest",
    "mcp": "localhost/lisa-mcp:latest",
    "web": "localhost/lisa-web:latest",
}.items():
    ids = subprocess.check_output([
        "podman", "ps", "--quiet",
        "--filter", f"label=io.podman.compose.project={sys.argv[2]}",
        "--filter", f"label=com.docker.compose.service={service}",
    ], text=True).split()
    if len(ids) > 1:
        sys.exit(f"More than one running container for {service}.")
    args = (
        ["container", "inspect", "--format", "{{.Image}}", ids[0]] if ids
        else ["image", "inspect", "--format", "{{.Id}}", tag]
    )
    image_id = subprocess.check_output(["podman", *args], text=True).strip()
    if re.fullmatch(r"[a-f0-9]{64}", image_id):
        image_id = f"sha256:{image_id}"
    if not re.fullmatch(r"sha256:[a-f0-9]{64}", image_id):
        sys.exit(f"Invalid image ID for {service}.")
    images[service] = image_id
print("LISA_BACKUP_METADATA " + json.dumps({
    "git_sha": revision, "container_image_digests": images,
}))
PY
}

case "$mode" in
    running)
        if maintenance_requested; then
            echo 'Refusing a live backup while the guest is in maintenance mode.' >&2
            exit 1
        else
            [[ "$?" == 1 ]] || exit 1
        fi
        ;;
    maintenance)
        maintenance_requested || { echo 'The guest is not in maintenance mode.' >&2; exit 1; }
        ;;
    *)
        echo 'Expected backup mode running or maintenance.' >&2
        exit 2
        ;;
esac

metadata="$(metadata_for_backup)"
if [[ "$mode" == running ]]; then
    service_state="$(systemctl show --property=ActiveState --value lisa.service)"
    case "$service_state" in
        active|activating|reloading) restore_service=1 ;;
    esac
    systemctl stop lisa.service >&2
fi
running="$(project_containers)"
if [[ -n "$running" ]]; then
    echo 'Refusing to back up data while Lisa containers are running.' >&2
    exit 1
fi
if [[ ! -b "$LISA_DATA_DEVICE" || "$LISA_DATA_DIR" != /* || "$LISA_DATA_DIR" == / ]]; then
    echo 'A dedicated block device and absolute data mountpoint are required.' >&2
    exit 1
fi
install -d -m 0750 -- "$LISA_DATA_DIR"
if mountpoint -q -- "$LISA_DATA_DIR"; then
    echo 'The data disk is already mounted. Unmount it before backing up.' >&2
    exit 1
fi
mount -o ro,nodev,nosuid -- "$LISA_DATA_DEVICE" "$LISA_DATA_DIR"
mounted_here=1
if ! data_disk_mounted; then
    echo 'The Lisa mountpoint does not contain the configured data disk.' >&2
    exit 1
fi
for directory in config markdown ontology redis neo4j; do
    if [[ ! -d "$LISA_DATA_DIR/$directory" || -L "$LISA_DATA_DIR/$directory" ]]; then
        echo "The data disk is missing the $directory directory." >&2
        exit 1
    fi
done

printf '%s\n' "$metadata" >&2
tar -C "$LISA_DATA_DIR" -cf - . | zstd -q -c | age -r "$recipient"
