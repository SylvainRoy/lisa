# Lisa on Google Cloud: infrastructure

This root module provisions a single-owner Compute Engine deployment in an existing,
billing-enabled project. Use a dedicated project so existing IAM, firewall policies,
and networks do not broaden access. It creates:

- One dedicated IPv4 VPC and subnet with Private Google Access, Cloud Router and public
  Cloud NAT for outbound connections. The VM has no public IPv4 or IPv6 address. The
  only ingress rule permits IAP TCP forwarding from `35.235.240.0/20` to this VM's
  service account on TCP 22 (SSH), 8000 (MCP) and 8080 (Web).
- An AMD Milan SEV Confidential VM with Shielded VM Secure Boot, vTPM and integrity
  monitoring, and OS Login. A separate zonal data disk uses a regional Cloud KMS key.
  The boot disk uses Google-managed encryption; put Lisa data on the data disk.
- Eight Secret Manager secret containers (no versions or payloads), a dedicated VM
  service account, and IAM for the specified operators.

This does not install Lisa or Podman, format or mount the disk, configure a Cloudflare
tunnel, fetch secrets onto the VM, or implement auto-shutdown or backup. Do not place
personal data on the VM before setting up the data mount and the runtime securely.
After provisioning, follow the [VM runtime runbook](vm/README.md).

## Validate and provision

Use OpenTofu or Terraform 1.6+ (substitute `terraform` for `tofu` below), and install
the Google Cloud CLI. Confirm the chosen zone supports N2D on AMD Milan, SEV, and the
selected image. Check Compute Engine and regional NAT quotas. The provisioning identity
needs permissions to enable APIs and manage these resources and IAM policies, including
permission to attach the VM service account. It is separate from the day-to-day operator.

```sh
cd infra/gcp
cp terraform.tfvars.example terraform.tfvars
# Edit the project ID and operator IAM principals.
tofu init -backend=false
tofu fmt -check
tofu validate
```

Before provisioning, configure a restricted, versioned remote backend outside this
module, or protect and back up local state. Never commit state, plan files, input
variables, or credentials. Authenticate the provisioning identity via Application
Default Credentials. If the Compute Engine service agent has not been created yet,
enable the Compute Engine API and [create the service agent][service-agent] before
provisioning. That agent (not the VM's runtime identity) needs access to the data
key. API activation and IAM changes can take time to propagate.

[service-agent]: https://cloud.google.com/iam/docs/create-service-agents

```sh
gcloud auth application-default login
tofu init
tofu plan -out=lisa.tfplan
tofu apply lisa.tfplan
```

Review the plan for exactly one IAP ingress rule, no external address, SEV and all three
Shielded VM controls, use of the dedicated service account, and a CMEK-backed data
disk. `prevent_destroy` guards the key and disk against accidental replacement or
destruction. For a restore or decommission, preserve the disk and every KMS key
version still needed to read it or its backups; key rotation does not rewrite
existing disks. When setting up the runtime, use the `data_disk_device` output to
identify the disk, format it only if it is new, and ensure the mount is present
before starting Lisa with `LISA_DATA_DIR` on that filesystem.

## Set secret versions outside Terraform

An authorized secret publisher can use the Cloud Console, or add versions from
protected input files. For example, after provisioning:

```sh
gcloud secrets versions add lisa-redis-password \
  --project=PROJECT_ID --data-file=/secure/path/redis-password
```

Repeat for each applicable secret ID (see `tofu output secret_ids`):

| Secret ID | Value supplied by the operator |
| --- | --- |
| `lisa-gemini-api-key` | Gemini API key |
| `lisa-google-oauth-client-id` | Google OAuth client ID |
| `lisa-google-oauth-client-secret` | Google OAuth client secret |
| `lisa-redis-password` | Redis password |
| `lisa-neo4j-password` | Neo4j password, distinct from Redis |
| `lisa-mcp-clients-json` | Named MCP client configuration, including their tokens |
| `lisa-cloudflared-token` | Cloudflare Tunnel token, if used |
| `lisa-backup-age-pubkey` | Backup encryption recipient (public key only) |

Do not create Terraform secret version resources or pass payloads as Terraform inputs.
The VM can read only these secrets and write logs and metrics. It cannot populate
secret versions. The backup private key stays with the owner, off the VM.

## Operator access and mobile power

Operators have on-instance IAP tunnel access restricted to the three ports, OS
Admin Login, start/stop, and metadata updates on this VM only. The CLI needs
metadata updates to set and clear maintenance mode for backup. The narrowly scoped
project-level discovery role lets the CLI and mobile app find the instance and
check zonal operations. OS Login requires Service Account User on the attached
runtime account; an administrator on the VM should be trusted with its runtime
credentials. Operators outside the project's organization may also need an
organization-level OS Login External User grant from their administrator.

```sh
gcloud compute ssh INSTANCE --project=PROJECT_ID --zone=ZONE --tunnel-through-iap
gcloud compute start-iap-tunnel INSTANCE 8000 --project=PROJECT_ID --zone=ZONE \
  --local-host-port=127.0.0.1:8000
```

Direct IAP TCP forwarding to 8000 or 8080 works only if the guest listens on its
internal IP for that port. Lisa binds to loopback by default. To keep it that way,
forward the loopback listeners over the IAP SSH connection instead:

```sh
gcloud compute ssh INSTANCE --project=PROJECT_ID --zone=ZONE --tunnel-through-iap -- \
  -N -L 8000:127.0.0.1:8000 -L 8080:127.0.0.1:8080
```

Do not publish RedisInsight, Neo4j, or ingestion as remote endpoints. Sign in to
the Google Cloud mobile app with the operator identity, select the project and
VM under Compute Engine, and use **Start** / **Stop**. Stopping avoids VM compute
charges, not charges for disks, networking resources such as Cloud NAT, or retained
secrets and logs. Install the guest lifecycle units before stopping Lisa from
the CLI or the mobile app so the stop request drains ingestion.

## Run Lisa and back it up from your computer

Install the Google Cloud CLI and Python 3, and sign in using `gcloud auth login`.
Install `age` and `zstd` for local restore checking (on macOS:
`brew install age zstd`). Update the deployed guest using the
[VM runbook](vm/README.md#install-and-start) and apply the instance metadata IAM
permission above before using backup. Generate an age key locally; keep the
private key in a protected file and in a separate recovery location. The VM
receives only the public recipient from the CLI.

Create `~/.config/lisa-cloud.env` (a trusted Bash file; use mode 0600), or
export these variables. Nonempty environment settings take precedence.

```sh
LISA_GCP_PROJECT='my-lisa-project'
LISA_GCP_ZONE='us-central1-a'
LISA_GCP_INSTANCE='lisa'
LISA_BACKUP_DIR="$HOME/Lisa Backups"
LISA_AGE_RECIPIENT='age1...'
LISA_AGE_IDENTITY="$HOME/.config/lisa-backup.agekey"
```

```sh
./lisa-cloud up                # Start; keep this terminal open for Web and MCP tunnels
./lisa-cloud up --no-tunnel    # Start and wait for health, then exit
./lisa-cloud status
./lisa-cloud down
./lisa-cloud backup            # Or: ./lisa-cloud backup "/path/to/backup folder"
./lisa-cloud restore-check "/path/to/lisa-backup-YYYYMMDDTHHMMSSZ.tar.zst.age"
```

The tunnels forward loopback ports 8080 and 8000 over IAP SSH. Ctrl-C closes
the tunnels without stopping Lisa. Backup briefly stops an active Lisa
service and restarts it afterward. If the VM was off, backup boots in
maintenance mode and returns it to the off state. Do not run simultaneous
power or metadata commands (including from the mobile app) during a backup.
If a failed or interrupted maintenance boot leaves stale metadata, use
`up` to clear it before retrying. Guest SSH uses noninteractive sudo.

The VM mounts the quiesced data disk read-only and streams
`tar | zstd | age` over IAP SSH; no plaintext archive is written on the VM.
The companion `.manifest.json` records UTC time, the deployed Git SHA, local
container image IDs (SHA-256 digests), and the encrypted archive's SHA-256.
Keep the archive and manifest together. Old VM releases must have their
five runtime images present so the backup can inventory them. Secret Manager
versions and infrastructure are not in the data archive; retain access to
those separately for recovery. `restore-check` compares the encrypted hash
when the manifest is present, checks the compression and tar structure, and
does not extract or overwrite files.
