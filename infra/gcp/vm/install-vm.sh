#!/usr/bin/env bash
set -euo pipefail

release=/opt/lisa
if [[ "$EUID" != 0 || "$(realpath "${BASH_SOURCE[0]}")" != "$release/infra/gcp/vm/install-vm.sh" ]]; then
    echo 'Run sudo bash /opt/lisa/infra/gcp/vm/install-vm.sh from the trusted release.' >&2
    exit 1
fi
if [[ -n "$(find "$release" \( ! -user root -o -perm /022 -o -type l \) -print -quit)" ]]; then
    echo 'The Lisa release must be root-owned, without writable-by-others entries or symlinks.' >&2
    exit 1
fi

export DEBIAN_FRONTEND=noninteractive
apt-get update
apt-get install -y ca-certificates curl podman python3-venv age zstd
install -d -m 0755 /usr/share/keyrings /etc/apt/sources.list.d
key="$(mktemp)"
trap 'rm -f -- "$key"' EXIT
curl --fail --silent --show-error --location --retry 3 \
    https://pkg.cloudflare.com/cloudflare-main.gpg --output "$key"
install -m 0644 "$key" /usr/share/keyrings/cloudflare-main.gpg
printf '%s\n' 'deb [signed-by=/usr/share/keyrings/cloudflare-main.gpg] https://pkg.cloudflare.com/cloudflared any main' \
    > /etc/apt/sources.list.d/cloudflared.list
apt-get update
apt-get install -y cloudflared

python3 -m venv /opt/lisa-compose
/opt/lisa-compose/bin/pip install --disable-pip-version-check 'podman-compose==1.5.0'
ln -sfn /opt/lisa-compose/bin/podman-compose /usr/local/bin/podman-compose
install -d -m 0755 /etc/lisa
for unit in lisa.service lisa-cloudflared.service lisa-idle-shutdown.service lisa-idle-shutdown.timer; do
    install -m 0644 "$release/infra/gcp/vm/$unit" "/etc/systemd/system/$unit"
done
systemctl daemon-reload
systemctl enable lisa.service lisa-idle-shutdown.timer
echo 'Lisa units installed. Configure the disk and secrets before starting Lisa.'
