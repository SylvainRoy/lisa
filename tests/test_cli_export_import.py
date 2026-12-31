import io
import os
import subprocess
import tarfile
from pathlib import Path

import pytest

LISA = Path(__file__).resolve().parents[1] / "lisa"


@pytest.fixture
def cli(tmp_path, monkeypatch):
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    data = tmp_path / "lisa-data"
    services = tmp_path / "services"
    log = tmp_path / "compose.log"
    archive = tmp_path / "backup file.tar.gz"
    monkeypatch.setenv("PATH", f"{bin_dir}:{os.environ['PATH']}")
    monkeypatch.setenv("LISA_DATA_DIR", "lisa-data")
    monkeypatch.setenv("SERVICE_STATE", str(services))
    monkeypatch.setenv("COMPOSE_LOG", str(log))
    stubs = {
        "podman": r"""#!/usr/bin/env bash
set -eu
case "$*" in
    'ps --quiet --filter id=lisa-container'|\
    'ps --quiet --filter id=lisa-container --filter label=com.docker.compose.service=ingestion')
        if [ "$(cat "$SERVICE_STATE")" = running ]; then echo lisa-container; fi
        ;;
    unshare\ *)
        if [ "${REMOTE_PODMAN:-}" = yes ]; then
            echo 'Error: cannot use command "podman unshare" with the remote podman client' >&2
            exit 125
        fi
        shift
        if [ "$1" = tar ] && [ "$2" = "${FAIL_TAR:-}" ]; then exit 1; fi
        exec "$@"
        ;;
    *) exit 2 ;;
esac
""",
        "podman-compose": r"""#!/usr/bin/env bash
set -eu
if [[ "$*" == 'run --rm --no-deps -T -v '* ]]; then
    printf '%s\n' 'prepare database credentials' >> "$COMPOSE_LOG"
    printf '%s\n' "${PREPARE_REDIS_PASSWORD-redis-secret}" \
        "${PREPARE_NEO4J_PASSWORD-neo4j-secret}" \
        > "${6%:/run/lisa-bootstrap:z}/passwords"
    exit
fi
printf '%s\n' "$*" >> "$COMPOSE_LOG"
case "$*" in
    'ps -q')
        if [ -f "$SERVICE_STATE" ]; then echo lisa-container; fi
        ;;
    down) rm -f "$SERVICE_STATE" ;;
    'stop ingestion') echo stopped > "$SERVICE_STATE" ;;
    build) ;;
    'up -d')
        [ "$LISA_REDIS_PASSWORD" = redis-secret ] && [ "$LISA_NEO4J_PASSWORD" = neo4j-secret ]
        echo running > "$SERVICE_STATE"
        if [ "$(head -n 1 "$COMPOSE_LOG")" = build ]; then
            printf '%s\n' "$LISA_BIND_IP" "$LISA_MCP_PORT" "$LISA_WEB_PORT" "$LISA_REDIS_UI_PORT" \
                "$LISA_NEO4J_HTTP_PORT" "$LISA_NEO4J_BOLT_PORT" >> "$COMPOSE_LOG"
        fi
        ;;
    *) exit 2 ;;
esac
""",
        "mv": """#!/usr/bin/env bash
set -eu
if [ "${FAIL_SWAP:-}" = yes ] && [[ "$2" == *.import.* && "$2" != *.old ]]; then
    exit 1
fi
exec "$(command -p -v mv)" "$@"
""",
    }
    for name, script in stubs.items():
        stub = bin_dir / name
        stub.write_text(script)
        stub.chmod(0o755)

    def run(*args, answer=""):
        return subprocess.run(
            [LISA, *args], cwd=tmp_path, input=answer, capture_output=True, text=True, check=False
        )

    return run, data, archive, services, log


def write_archive(path, name="new.txt"):
    payload = b"backup content"
    with tarfile.open(path, "w:gz") as backup:
        member = tarfile.TarInfo(name)
        member.size = len(payload)
        backup.addfile(member, io.BytesIO(payload))


def test_round_trip_replaces_entire_directory(cli):
    run, data, archive, _, _ = cli
    files = {
        "markdown/.git/HEAD": "ref: refs/heads/main",
        "markdown/.pdftomd-manifest.json": "{}",
        "neo4j/data/graph": "graph",
        "redis/appendonly.aof": "index",
        "config/config.toml": "test data",
        ".hidden": "root dotfile",
    }
    for name, contents in files.items():
        file = data / name
        file.parent.mkdir(parents=True, exist_ok=True)
        file.write_text(contents)
    (data / "ontology").mkdir()
    (data / "config").chmod(0o755)
    result = run("export", archive.name)
    assert result.returncode == 0, result.stderr
    assert archive.stat().st_mode & 0o777 == 0o600

    (data / ".hidden").unlink()
    (data / "redis/appendonly.aof").write_text("changed")
    (data / "delete-me").write_text("previous state")
    (data / "markdown/.git/extra").touch()
    result = run("import", "--yes", archive.name)
    assert result.returncode == 0, result.stderr
    assert "Replace all data" not in result.stderr
    assert {str(path.relative_to(data)) for path in data.rglob("*") if path.is_file()} == set(files)
    assert {name: (data / name).read_text() for name in files} == files
    assert not list((data / "ontology").iterdir())
    assert (data / "config").stat().st_mode & 0o777 == 0o700
    assert not list(data.parent.glob("lisa-data.import.*"))


def test_export_and_import_with_remote_podman(cli, monkeypatch):
    run, data, archive, _, _ = cli
    monkeypatch.setenv("REMOTE_PODMAN", "yes")
    config = data / "config"
    config.mkdir(parents=True)
    config.chmod(0o755)
    saved = config / "state.toml"
    saved.write_text("saved state")

    result = run("export", archive)
    assert result.returncode == 0, result.stderr
    assert result.stderr == ""
    assert archive.stat().st_mode & 0o777 == 0o600

    saved.write_text("changed state")
    previous = data / ".previous"
    previous.touch()
    result = run("import", archive, answer="y\n")
    assert result.returncode == 0, result.stderr
    assert "Replace all data" in result.stderr
    assert "podman unshare" not in result.stderr
    assert saved.read_text() == "saved state"
    assert config.stat().st_mode & 0o777 == 0o700
    assert not previous.exists()
    assert not list(data.parent.glob("lisa-data.import.*"))


def test_export_without_data_fails_before_stopping_services(cli):
    run, _, archive, _, log = cli
    result = run("export", archive)
    assert result.returncode != 0
    assert "No data directory" in result.stderr
    assert not archive.exists()
    assert not log.exists()


def test_export_resolves_parent_relative_to_caller(cli):
    run, data, archive, _, _ = cli
    data.mkdir()
    destination = archive.parent / "other-material"
    destination.mkdir()

    result = run("export", f"{data.name}/../{destination.name}/{archive.name}")
    assert result.returncode == 0, result.stderr
    assert (destination / archive.name).is_file()


def test_export_requires_existing_destination_parent(cli):
    run, data, archive, _, log = cli
    data.mkdir()
    destination = archive.parent / "missing" / archive.name

    result = run("export", destination)
    assert result.returncode != 0
    assert "No archive destination directory" in result.stderr
    assert not destination.parent.exists()
    assert not log.exists()


def test_export_refuses_to_overwrite_without_force(cli):
    run, data, archive, _, log = cli
    data.mkdir()
    archive.write_bytes(b"original archive")
    result = run("export", archive)
    assert result.returncode != 0
    assert "already exists" in result.stderr
    assert archive.read_bytes() == b"original archive"
    assert not log.exists()

    result = run("export", "--force", archive)
    assert result.returncode == 0, result.stderr
    with tarfile.open(archive) as backup:
        assert backup.getnames() == ["."]


@pytest.mark.parametrize("answer", ["", "\n", "n\n", "y\n", "Y\n"])
def test_import_confirmation(cli, answer):
    run, data, archive, _, log = cli
    data.mkdir()
    previous = data / ".hidden"
    previous.write_text("previous state")
    write_archive(archive)

    result = run("import", archive.name, answer=answer)
    assert "Replace all data" in result.stderr
    if answer.lower() == "y\n":
        assert result.returncode == 0, result.stderr
        assert not previous.exists()
        assert (data / "new.txt").read_bytes() == b"backup content"
    else:
        assert result.returncode != 0
        assert "Import cancelled" in result.stderr
        assert previous.read_text() == "previous state"
        assert not log.exists()


@pytest.mark.parametrize("existing", [False, True])
def test_import_does_not_prompt_for_missing_or_empty_data(cli, existing):
    run, data, archive, _, _ = cli
    if existing:
        data.mkdir()
    write_archive(archive)
    result = run("import", archive)
    assert result.returncode == 0, result.stderr
    assert "Replace all data" not in result.stderr
    assert (data / "new.txt").read_bytes() == b"backup content"


@pytest.mark.parametrize(
    ("member", "error"),
    [
        (None, "Invalid tar.gz archive"),
        ("../outside.txt", "Unsafe path"),
        ("nested/../nested.txt", "Unsafe path"),
        ("/absolute.txt", "Unsafe path"),
    ],
)
def test_import_rejects_invalid_archive_before_stopping_services(cli, member, error):
    run, data, archive, services, log = cli
    data.mkdir()
    previous = data / "existing.txt"
    previous.write_text("previous state")
    services.write_text("running\n")
    if member is None:
        archive.write_bytes(b"corrupt archive")
    else:
        write_archive(archive, member)
    result = run("import", archive, "-y")
    assert result.returncode != 0
    assert error in result.stderr
    assert list(data.iterdir()) == [previous]
    assert previous.read_text() == "previous state"
    assert services.read_text() == "running\n"
    assert not log.exists()


@pytest.mark.parametrize("command", ["export", "import"])
@pytest.mark.parametrize("state", ["running", "stopped", None])
def test_archive_stops_services_and_only_restarts_running_services(cli, command, state):
    run, data, archive, services, log = cli
    data.mkdir()
    if state is not None:
        services.write_text(f"{state}\n")
    args = [command, archive]
    if command == "import":
        write_archive(archive)
        (data / "existing.txt").touch()
        args.append("-y")
    result = run(*args)
    assert result.returncode == 0, result.stderr
    assert "Replace all data" not in result.stderr
    expected = ["ps -q"]
    if state is not None:
        expected.append("ps -q")
        if state == "running":
            expected.append("stop ingestion")
        expected.append("down")
    if state == "running":
        expected.extend(["prepare database credentials", "up -d"])
        assert services.read_text() == "running\n"
    else:
        assert not services.exists()
    assert log.read_text().splitlines() == expected


@pytest.mark.parametrize(("command", "tar_mode"), [("export", "-czf"), ("import", "-xpzf")])
def test_archive_failure_cleans_staging_and_restarts_services(cli, monkeypatch, command, tar_mode):
    run, data, archive, services, log = cli
    data.mkdir()
    previous = data / "existing.txt"
    previous.write_text("previous state")
    services.write_text("running\n")
    monkeypatch.setenv("FAIL_TAR", tar_mode)
    args = [command, archive]
    if command == "import":
        write_archive(archive)
        args.append("--yes")
    result = run(*args)
    assert result.returncode != 0
    assert list(data.iterdir()) == [previous]
    assert previous.read_text() == "previous state"
    assert archive.exists() == (command == "import")
    assert not list(archive.parent.glob("*.tmp.*"))
    assert not list(data.parent.glob("lisa-data.import.*"))
    assert log.read_text().splitlines() == [
        "ps -q", "ps -q", "stop ingestion", "down", "prepare database credentials", "up -d",
    ]
    assert services.read_text() == "running\n"


def test_start_uses_default_network(cli):
    run, _, _, _, log = cli
    result = run("start")
    assert result.returncode == 0, result.stderr
    assert log.read_text().splitlines() == [
        "build", "prepare database credentials", "up -d",
        "127.0.0.1", "8000", "8080", "8001", "7474", "7687",
    ]
    assert "http://127.0.0.1:8000/mcp" in result.stdout


def test_start_reads_network_and_respects_env_overrides(cli, monkeypatch):
    run, data, _, _, log = cli
    (data / "config").mkdir(parents=True)
    (data / "config/config.toml").write_text(
        "[ network ] # LAN\n"
        "bind_ip = '2001:db8::2'\n"
        "mcp_port = 18_000 # custom\n"
        "web_port = +18080\n"
        "redis_ui_port = 18001\n"
        "neo4j_http_port = 17474\n"
        "neo4j_bolt_port = 17687\n"
        "[other]\n"
        "mcp_port = 9\n"
    )
    monkeypatch.setenv("LISA_MCP_PORT", "28000")
    result = run("start")
    assert result.returncode == 0, result.stderr
    assert log.read_text().splitlines() == [
        "build", "prepare database credentials", "up -d",
        "[2001:db8::2]", "28000", "18080", "18001", "17474", "17687",
    ]
    assert "http://[2001:db8::2]:28000/mcp" in result.stdout
    assert "http://[2001:db8::2]:18080" in result.stdout


def test_invalid_network_blocks_start_but_not_stop(cli):
    run, data, _, _, log = cli
    (data / "config").mkdir(parents=True)
    (data / "config/config.toml").write_text("[network]\nmcp_port = 70000\n")
    result = run("start")
    assert result.returncode != 0
    assert "Invalid [network] value" in result.stderr
    assert not log.exists()
    assert run("stop").returncode == 0


def test_import_rolls_back_if_replacement_fails(cli, monkeypatch):
    run, data, archive, services, log = cli
    data.mkdir()
    previous = data / "existing.txt"
    previous.write_text("previous state")
    services.write_text("running\n")
    write_archive(archive)
    monkeypatch.setenv("FAIL_SWAP", "yes")

    result = run("import", archive, "--yes")
    assert result.returncode != 0
    assert list(data.iterdir()) == [previous]
    assert previous.read_text() == "previous state"
    assert not list(data.parent.glob("lisa-data.import.*"))
    assert log.read_text().splitlines() == [
        "ps -q", "ps -q", "stop ingestion", "down", "prepare database credentials", "up -d",
    ]


@pytest.mark.parametrize("password", ["", "invalid password"])
def test_start_rejects_unusable_database_passwords(cli, monkeypatch, password):
    run, data, _, services, log = cli
    monkeypatch.setenv("PREPARE_REDIS_PASSWORD", password)

    result = run("start")

    assert result.returncode != 0
    assert "Invalid database credentials" in result.stderr
    assert log.read_text().splitlines() == ["build", "prepare database credentials"]
    assert not list(data.glob(".db-auth.*"))
    assert not services.exists()
