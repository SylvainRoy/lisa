# Lisa VM runtime

Use this with the [private GCP VM](../README.md) and Ubuntu 24.04. The runtime uses
rootful Podman under systemd; Lisa's application containers still run as UID/GID
1000. The cloud override publishes only MCP on `127.0.0.1:8000` and Web on
`127.0.0.1:8080`; Redis, RedisInsight, Neo4j and ingestion are internal.
Systemd controls startup at boot, so maintenance mode cannot be bypassed by
the container restart policy. Always use both Compose files for this deployment.
Podman Compose 1.5.0 and Docker Compose 2.24.4+ understand the port
reset/replacement tags.

## Install and start

On the VM, deploy a trusted, committed tree to a root-owned `/opt/lisa`, without
local data or `.git`. For example, from a checked-out release on the VM:

```sh
sudo install -d -m 0755 /opt/lisa
git archive HEAD | sudo tar -x -C /opt/lisa
git rev-parse HEAD | sudo tee /opt/lisa/.lisa-release >/dev/null
sudo bash /opt/lisa/infra/gcp/vm/install-vm.sh
```

Configure the attached disk first. The service expects an existing filesystem
on `/dev/disk/by-id/google-lisa-data` (see the Terraform `data_disk_device`
output). Inspect it with `lsblk -f` and format **only a confirmed empty new disk**
before first use. Mounting an already initialized disk is supported; the script
does not format anything. The data directory defaults to `/var/lib/lisa-data`.
Existing config, Markdown and ontology worktrees must be readable by UID/GID
1000, with write access where ingestion requires it. Keep database data on this
disk as well.

Set any overrides in the root-owned file `/etc/lisa/vm.env`:

```ini
LISA_DATA_DEVICE=/dev/disk/by-id/google-lisa-data
LISA_DATA_DIR=/var/lib/lisa-data
LISA_IDLE_TIMEOUT_SECONDS=7200
```

If changing the mountpoint, also add its systemd mount unit to `After=` in a
`lisa.service` drop-in (find the name using `systemd-escape -p --suffix=mount`).
Do not persistently auto-mount the disk via `fstab` if a maintenance boot must
leave its mount under operator control.

Populate the required [Secret Manager versions](../README.md#set-secret-versions-outside-terraform).
Supply distinct Redis and Neo4j passwords of at least eight characters using
letters, digits, dots, dashes or underscores. Supply `lisa-mcp-clients-json` as a
nonempty object keyed by client ID, with the same client fields as
`[mcp_clients]` in TOML. For example, the shape is
`{"reader":{"token":"<unique-token>","mode":"readonly"}}`. No unauthenticated
or legacy-token fallback is permitted in cloud mode. The Google OAuth client
ID, secret and Gemini key are also required. The Cloudflare token can be absent.
The backup encryption recipient is reserved for the backup tooling.

```sh
sudo systemctl start lisa.service lisa-idle-shutdown.timer
sudo systemctl status lisa.service lisa-cloudflared.service lisa-idle-shutdown.timer
sudo journalctl -u lisa.service -u lisa-cloudflared.service -u lisa-idle-shutdown.service
```

Startup uses the VM's metadata identity to fetch the secrets into the mode-0700
`/run/lisa-secrets` directory on tmpfs. App containers get a read-only runtime
configuration; each database receives only its own password file. The runtime
does not write Secret Manager payloads to the data disk. The Google OAuth
refresh token obtained after consent is application state on the encrypted disk.
Do not enable unencrypted swap. If migrating a previous configuration, rotate
previous credentials; old files, logs, or snapshots may already contain them.

## Cloudflare Tunnel and local Web access

Use a **remotely managed** Cloudflare Tunnel. Its token authenticates the
connector, but its hostname/path routing policy lives in Cloudflare, not in a
local `cloudflared` YAML file. Before adding the token as a secret version,
configure the tunnel with [the exact ingress policy template](cloudflared-ingress.json.example)
via the Cloudflare dashboard or the tunnel configurations API:

1. Use your dedicated MCP hostname and match only path `^/mcp$`.
2. Set the HTTP origin service to `http://127.0.0.1:8000` with an HTTP Host header
   override of `localhost:8000`. Cloudflare preserves the incoming `/mcp` path,
   giving the effective origin URL `http://127.0.0.1:8000/mcp`.
3. End with `http_status:404`. Do not configure additional routes or reuse a
   tunnel that publishes other services. Keep the Cloudflare configuration
   privileges separate from Lisa's runtime identity.

Clients use `https://<mcp-hostname>/mcp` with their individual bearer token.
Verify a request without a token to `/mcp` is unauthorized and a request to
`/health` or any other path returns 404 at the public hostname. Check your
specific client before giving it access; browser clients may send an Origin
header that Lisa intentionally rejects. No Web UI or database route is needed.
For Web and initial OAuth consent, forward loopback over IAP SSH as described
in the [GCP runbook](../README.md#operator-access-and-mobile-power).

## Maintenance and idle shutdown

Set VM metadata `lisa-maintenance=true` **before boot** for a maintenance/backup
boot. On a running VM, creating `/run/lisa-maintenance` blocks any subsequent
startup and the idle timer; it does not stop services already running. Use
`sudo systemctl stop lisa.service` to drain and stop them. A maintenance boot
leaves the application, tunnel, and automatic disk mount off. Clear both
maintenance mechanisms after work. A mounted filesystem under maintenance is
the operator's responsibility. Backup tooling should hold an exclusive
`flock` on `/run/lisa-backup.lock` for the complete operation.

The timer runs every five minutes. It protects recent startup, authenticated
MCP tool calls, active or recently finished ingestion runs, open SSH connections
on port 22 (including forwarding), and the backup lock. Health probes do not
refresh activity. Redis or metadata errors prevent an automatic poweroff.
After the timeout, systemd initiates the same clean shutdown as a VM Stop
request: stop the tunnel, drain ingestion before either DB stops, flush and
unmount the disk, and clear the tmpfs secrets. Monitor the first real Stop test
in the guest journal before using personal data.
