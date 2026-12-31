import hashlib
import io
import json
import os
import subprocess
import sys
import tarfile
from pathlib import Path
from types import SimpleNamespace

import pytest

CLI = Path(__file__).resolve().parents[1] / "lisa-cloud"
AGE_HEADER = b"age-encryption.org/v1\n"
DIRS = {"config", "markdown", "ontology", "redis", "neo4j"}
DIGESTS = {name: f"sha256:{'a' * 64}" for name in ("redis", "neo4j", "ingestion", "mcp", "web")}
GIT_SHA = "b" * 40

GCLOUD = r"""
import json, os, sys
from pathlib import Path

args = sys.argv[1:]
log = Path(os.environ["MOCK_LOG"])
state_file = Path(os.environ["MOCK_STATE"])
state = json.loads(state_file.read_text())
with log.open("a") as output:
    print(json.dumps(args), file=output)
if args[:2] == ["compute", "instances"]:
    operation = args[2]
    if operation == "describe":
        if "--format=value(status)" in args:
            print(state["status"])
        else:
            print(json.dumps(state))
    elif operation == "start":
        assert state["status"] == "TERMINATED"
        state["status"] = "RUNNING"
    elif operation == "stop":
        state["status"] = "TERMINATED"
    elif operation == "add-metadata":
        assert "--metadata=lisa-maintenance=true" in args
        state["metadata"]["items"] = [{"key": "lisa-maintenance", "value": "true"}]
    elif operation == "remove-metadata":
        assert "--keys=lisa-maintenance" in args
        state["metadata"]["items"] = []
    else:
        sys.exit("unexpected instance subcommand")
    state_file.write_text(json.dumps(state))
elif args[:2] == ["compute", "ssh"]:
    assert "--tunnel-through-iap" in args
    assert state["status"] == "RUNNING"
    command = next((arg.removeprefix("--command=") for arg in args
                    if arg.startswith("--command=")), "")
    if "lisa-vm-backup.sh" in command:
        parts = command.split()
        mode = parts[-2]
        assert parts[-1] == "age1publictest"
        assert mode == ("maintenance" if state["metadata"]["items"] else "running")
        archive = Path(os.environ["MOCK_ARCHIVE"]).read_bytes()
        if os.environ.get("MOCK_BACKUP_FAIL") == "1":
            print("remote stream failed", file=sys.stderr)
            sys.stdout.buffer.write(archive[:40])
            sys.exit(1)
        metadata = json.loads(os.environ["MOCK_METADATA"])
        if os.environ.get("MOCK_BAD_METADATA"):
            metadata = {}
        print("LISA_BACKUP_METADATA " + json.dumps(metadata), file=sys.stderr)
        sys.stdout.buffer.write(archive)
    elif command.startswith("uptime"):
        print("up 1 hour\nId=lisa.service\nActiveState=active\nId=lisa-cloudflared.service")
    elif "127.0.0.1:8080/health" in command:
        if os.environ.get("MOCK_UNHEALTHY"):
            sys.exit(1)
    elif command != "sudo -n true":
        assert "-N" in args and not command
else:
    sys.exit("unexpected gcloud invocation")
"""

AGE = r"""
import sys
from pathlib import Path

assert sys.argv[1:3] == ["-d", "-i"]
if Path(sys.argv[3]).read_text() != "test identity":
    sys.exit("wrong age identity")
data = Path(sys.argv[4]).read_bytes()
header = b"age-encryption.org/v1\n"
if not data.startswith(header):
    sys.exit("not an age archive")
sys.stdout.buffer.write(data[len(header):])
"""

ZSTD = r"""
import sys

data = sys.stdin.buffer.read()
if not data.startswith(b"ZSTUB"):
    sys.exit("not a zstd stream")
if "-t" not in sys.argv:
    assert "-d" in sys.argv
    sys.stdout.buffer.write(data[len(b"ZSTUB"):])
"""


def backup_bytes(dirs=DIRS):
    out = io.BytesIO()
    with tarfile.open(fileobj=out, mode="w") as tar:
        for directory in sorted(dirs):
            info = tarfile.TarInfo(f"./{directory}")
            info.type = tarfile.DIRTYPE
            tar.addfile(info)
    return AGE_HEADER + b"ZSTUB" + out.getvalue()


@pytest.fixture
def cli(tmp_path, monkeypatch):
    home = tmp_path / "home"
    bin_dir = tmp_path / "bin"
    log = tmp_path / "calls"
    state = tmp_path / "state.json"
    source = tmp_path / "remote archive"
    identity = tmp_path / "age identity"
    config = home / ".config" / "lisa-cloud.env"
    destination = home / "my backups"
    home.mkdir()
    bin_dir.mkdir()
    config.parent.mkdir()
    identity.write_text("test identity")
    source.write_bytes(backup_bytes())
    config.write_text(
        f"LISA_GCP_PROJECT=config-project\nLISA_GCP_ZONE=us-central1-a\n"
        f"LISA_GCP_INSTANCE=lisa\nLISA_BACKUP_DIR='{destination}'\n"
        f"LISA_AGE_RECIPIENT=age1publictest\nLISA_AGE_IDENTITY='{identity}'\n"
    )
    for name, program in (("gcloud", GCLOUD), ("age", AGE), ("zstd", ZSTD)):
        path = bin_dir / name
        path.write_text(f"#!{sys.executable}\n" + program)
        path.chmod(0o755)
    for name in (
        "LISA_GCP_PROJECT", "LISA_GCP_ZONE", "LISA_GCP_INSTANCE", "LISA_BACKUP_DIR",
        "LISA_AGE_RECIPIENT", "LISA_AGE_IDENTITY",
    ):
        monkeypatch.delenv(name, raising=False)
    for key, value in {
        "HOME": str(home), "PATH": f"{bin_dir}:{os.environ['PATH']}", "MOCK_LOG": str(log),
        "MOCK_STATE": str(state), "MOCK_ARCHIVE": str(source),
        "MOCK_METADATA": json.dumps({"git_sha": GIT_SHA, "container_image_digests": DIGESTS}),
    }.items():
        monkeypatch.setenv(key, value)

    def set_state(status, *, maintenance=False):
        state.write_text(json.dumps({
            "status": status,
            "metadata": {"items": [{"key": "lisa-maintenance"}] if maintenance else []},
        }))

    def run(*args):
        return subprocess.run(
            [str(CLI), *args], cwd=tmp_path, text=True, capture_output=True, timeout=15,
        )

    def calls():
        return [json.loads(line) for line in log.read_text().splitlines()] if log.exists() else []

    set_state("RUNNING")
    return SimpleNamespace(
        run=run, calls=calls, set_state=set_state, directory=destination,
        state=state, source=source, identity=identity, home=home,
    )


@pytest.mark.parametrize("args", [
    (), ("unknown",), ("up", "--bogus"), ("down", "extra"), ("backup", "--bogus"),
    ("backup", "a", "b"), ("restore-check",), ("restore-check", "a", "b"),
])
def test_invalid_arguments_do_not_call_gcloud(cli, args):
    result = cli.run(*args)
    assert result.returncode == 2
    assert "Usage:" in result.stderr
    assert cli.calls() == []


def test_help_is_offline(cli):
    result = cli.run("--help")
    assert result.returncode == 0
    assert "restore-check" in result.stdout
    assert cli.calls() == []


def test_up_clears_stale_metadata_before_starting_and_opens_loopback_tunnels(cli, monkeypatch):
    cli.set_state("TERMINATED", maintenance=True)
    monkeypatch.setenv("LISA_GCP_PROJECT", "env-project")
    result = cli.run("up")
    assert result.returncode == 0, result.stderr
    assert "Lisa is ready." in result.stdout
    calls = cli.calls()
    assert [args[2] for args in calls if args[1] == "instances"] == [
        "describe", "remove-metadata", "start",
    ]
    assert all("--project=env-project" in args for args in calls)
    assert all("--zone=us-central1-a" in args for args in calls)
    assert any("/health" in arg for arg in calls[-2])
    assert calls[-1][-4:] == [
        "-L", "127.0.0.1:8080:127.0.0.1:8080", "-L", "127.0.0.1:8000:127.0.0.1:8000",
    ]


def test_up_no_tunnel_and_down_use_existing_vm(cli):
    up = cli.run("up", "--no-tunnel")
    assert up.returncode == 0, up.stderr
    assert not any("-N" in args for args in cli.calls())
    assert [args[2] for args in cli.calls() if args[1] == "instances"] == ["describe"]
    assert cli.run("down").returncode == 0
    assert cli.calls()[-1][2] == "stop"


def test_unhealthy_vm_does_not_open_tunnels(cli, monkeypatch):
    monkeypatch.setenv("MOCK_UNHEALTHY", "1")
    assert cli.run("up").returncode != 0
    assert not any("-N" in args for args in cli.calls())


@pytest.mark.parametrize("status", ["RUNNING", "TERMINATED"])
def test_status_uses_ssh_only_when_running(cli, status):
    cli.set_state(status)
    result = cli.run("status")
    assert result.returncode == 0, result.stderr
    assert f"VM status: {status}" in result.stdout
    assert ("up 1 hour" in result.stdout) == (status == "RUNNING")
    assert ("lisa-cloudflared.service" in result.stdout) == (status == "RUNNING")


def assert_backup(directory, expected_archive):
    archive, = directory.glob("*.tar.zst.age")
    manifest, = directory.glob("*.manifest.json")
    assert manifest.name == archive.name.removesuffix(".tar.zst.age") + ".manifest.json"
    assert archive.read_bytes() == expected_archive
    data = json.loads(manifest.read_text())
    assert data["sha256"] == hashlib.sha256(expected_archive).hexdigest()
    assert data["git_sha"] == GIT_SHA
    assert data["container_image_digests"] == DIGESTS
    assert data["timestamp"].endswith("Z")
    assert not list(directory.glob(".lisa-backup.*"))
    assert archive.stat().st_mode & 0o777 == 0o600
    return archive


def test_running_backup_creates_manifest_without_power_changes(cli, tmp_path):
    output = tmp_path / "custom backup"
    result = cli.run("backup", str(output))
    assert result.returncode == 0, result.stderr
    assert_backup(output, cli.source.read_bytes())
    assert [args[2] for args in cli.calls() if args[1] == "instances"] == ["describe"]
    assert any("lisa-vm-backup.sh running age1publictest" in arg for arg in cli.calls()[-1])


@pytest.mark.parametrize("stream_failure", [False, True])
def test_offline_backup_always_clears_maintenance_and_stops(cli, monkeypatch, stream_failure):
    cli.set_state("TERMINATED")
    if stream_failure:
        monkeypatch.setenv("MOCK_BACKUP_FAIL", "1")
    result = cli.run("backup")
    assert result.returncode == int(stream_failure), result.stderr
    assert [args[2] for args in cli.calls() if args[1] == "instances"] == [
        "describe", "add-metadata", "start", "remove-metadata", "stop",
    ]
    assert any(
        "lisa-vm-backup.sh maintenance age1publictest" in arg
        for call in cli.calls() for arg in call
    )
    assert json.loads(cli.state.read_text()) == {"status": "TERMINATED", "metadata": {"items": []}}
    if stream_failure:
        assert "remote stream failed" in result.stderr
        assert not any(cli.directory.iterdir())
    else:
        assert_backup(cli.directory, cli.source.read_bytes())


def test_invalid_backup_metadata_does_not_publish_archive(cli, monkeypatch):
    monkeypatch.setenv("MOCK_BAD_METADATA", "1")
    result = cli.run("backup")
    assert result.returncode != 0
    assert "invalid backup metadata" in result.stderr
    assert not any(cli.directory.iterdir())


def test_restore_checks_encrypted_hash_tar_and_never_extracts(cli):
    backup = cli.run("backup")
    assert backup.returncode == 0, backup.stderr
    archive = assert_backup(cli.directory, cli.source.read_bytes())
    restored = cli.run("restore-check", str(archive))
    assert restored.returncode == 0, restored.stderr
    assert "Manifest SHA-256 verified" in restored.stdout
    assert "no files were extracted" in restored.stdout
    assert not (cli.home.parent / "config").exists()
    calls = len(cli.calls())
    archive.write_bytes(archive.read_bytes() + b"corruption")
    invalid = cli.run("restore-check", str(archive))
    assert invalid.returncode != 0
    assert "SHA-256 does not match" in invalid.stderr
    assert len(cli.calls()) == calls


@pytest.mark.parametrize(("archive_bytes", "message"), [
    (backup_bytes(), "Restore check passed"),
    (backup_bytes(DIRS - {"neo4j"}), "missing required directories: neo4j/"),
    (AGE_HEADER + b"bad compression", "not a zstd stream"),
    (b"bad age file", "not an age archive"),
])
def test_restore_without_manifest(cli, tmp_path, archive_bytes, message):
    archive = tmp_path / "standalone.tar.zst.age"
    archive.write_bytes(archive_bytes)
    result = cli.run("restore-check", str(archive))
    assert "No companion manifest" in result.stderr
    assert message in result.stdout + result.stderr
    assert (result.returncode == 0) == (message == "Restore check passed")


def test_local_cli_avoids_gnu_specific_flags():
    for command in ("realpath", "mv -T", "-printf", "-quit", "--quoting-style"):
        assert command not in CLI.read_text()
