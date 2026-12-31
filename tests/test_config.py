import json
import re
import stat

import pytest
import tomlkit

from lisa.common import config as config_module
from lisa.common.config import MCPClientConfig, NetworkConfig, config_path, load_config, save_config


@pytest.fixture(autouse=True)
def data_dir(tmp_path, monkeypatch):
    monkeypatch.setenv("LISA_DATA_DIR", str(tmp_path))
    return tmp_path


def test_first_load_generates_file_with_password(data_dir):
    config = load_config()

    assert config_path() == data_dir / "config" / "config.toml"
    assert re.fullmatch(r"[0-9a-f]{48}", config.security.db_password)
    assert config.security.mcp_bearer_token == ""
    assert config.models.ocr_model == "gemini-3.5-flash-lite"
    assert config.ingestion.enable_neo4j is True
    assert config.urls.web_ui_url == "http://127.0.0.1:8080"
    assert config.network == NetworkConfig("127.0.0.1", 8000, 8080, 8001, 7474, 7687)
    assert stat.S_IMODE(config_path().stat().st_mode) == 0o600
    assert [p.name for p in config_path().parent.iterdir()] == ["config.toml"]
    assert len({config.security.redis_auth, config.security.neo4j_auth,
                config.security.db_password}) == 3


def test_password_is_stable_across_loads():
    assert load_config().security.db_password == load_config().security.db_password


def test_concurrent_generation_keeps_the_first_file():
    config_module.write_private(config_path(), "first", overwrite=False)
    config_module.write_private(config_path(), "second", overwrite=False)

    assert config_path().read_text() == "first"


def test_save_round_trip_keeps_comments_and_unknown_keys():
    config = load_config()
    config_path().write_text(config_path().read_text() + "\n[custom]\nkeep = 1 # mine\n")
    config.google.gemini_api_key = 'key with "quotes"'
    config.ingestion.chunk_size = 500
    config.network = NetworkConfig("192.0.2.10", 18000, 18080, 18001, 17474, 17687)

    save_config(config)

    assert load_config() == config
    text = config_path().read_text()
    assert "keep = 1 # mine" in text
    assert "# Lisa configuration" in text


def test_partial_file_gets_defaults_and_a_persisted_password():
    config_path().parent.mkdir(parents=True)
    config_path().write_text("[google]\ndrive_root_folder_id = 'abc'\n")

    config = load_config()

    assert config.google.drive_root_folder_id == "abc"
    assert config.ingestion.ontology_file == "personal_life.yaml"
    assert config.network == NetworkConfig()
    stored = tomlkit.parse(config_path().read_text()).unwrap()
    assert stored["security"]["db_password"] == config.security.db_password != ""


def test_wrong_type_is_rejected():
    config_path().parent.mkdir(parents=True)
    config_path().write_text("[ingestion]\nenable_neo4j = 'false'\n")

    with pytest.raises(ValueError, match="enable_neo4j must be of type bool"):
        load_config()


def test_named_clients_and_separate_database_passwords_round_trip():
    config = load_config()
    config.security.redis_password = "redis-secret"
    config.security.neo4j_password = "graph-secret"
    config.mcp_clients = {
        "reader": MCPClientConfig("reader-token"),
        "editor": MCPClientConfig("editor-token", ["read_document", "update_document"]),
        "paused": MCPClientConfig("paused-token", []),
        "custom": MCPClientConfig(
            "custom-token", ["update_document"], "readonly", ["drive_list_files", "update_document"]
        ),
        "full": MCPClientConfig("full-token", mode="full", denied_tools=["drive_delete_file"]),
        "extended": MCPClientConfig("extended-token", ["update_document"], "readonly"),
    }
    save_config(config)

    assert load_config() == config
    assert config.security.redis_auth == "redis-secret"
    assert config.security.neo4j_auth == "graph-secret"
    assert config.allows_mcp_tool("reader", "read_document")
    assert not config.allows_mcp_tool("reader", "query_graph")
    assert config.allows_mcp_tool("editor", "update_document")
    assert not config.allows_mcp_tool("editor", "search_vector")
    assert not config.allows_mcp_tool("paused", "read_document")
    assert config.allows_mcp_tool("custom", "read_document")
    assert not config.allows_mcp_tool("custom", "drive_list_files")
    assert not config.allows_mcp_tool("custom", "update_document")
    assert config.allows_mcp_tool("full", "query_graph")
    assert not config.allows_mcp_tool("full", "drive_delete_file")
    assert config.allows_mcp_tool("extended", "update_document")
    assert config.allows_mcp_tool("extended", "read_document")


def test_legacy_mcp_token_alias():
    load_config()
    config_path().write_text('[security]\nmcp_token = "legacy-secret"\n')

    assert load_config().mcp_client_id("legacy-secret") == "legacy-local"


@pytest.fixture
def runtime_config(data_dir, monkeypatch):
    file = data_dir / "runtime.json"
    payload = {
        "security": {"redis_password": "runtime-redis", "neo4j_password": "runtime-neo4j"},
        "google": {
            "oauth_client_id": "runtime-id",
            "oauth_client_secret": "runtime-oauth-secret",
            "gemini_api_key": "runtime-gemini",
        },
        "mcp_clients": {"reader": {"token": "runtime-mcp-token"}},
    }
    file.write_text(json.dumps(payload))
    monkeypatch.setenv("LISA_RUNTIME_CONFIG", str(file))
    return file, payload


def test_cloud_config_prefers_runtime_secrets_and_never_saves_them(runtime_config):
    path = config_path()
    path.parent.mkdir()
    path.write_text(
        '[security]\ndb_password = "old-password"\nmcp_token = "old-token"\n'
        '[mcp_clients.old]\ntoken = "old-token"\n'
        '[google]\ngemini_api_key = "old-key"\ndrive_root_folder_id = "drive-folder"\n'
    )

    config = load_config()
    assert config.security.redis_auth == "runtime-redis"
    assert config.security.neo4j_auth == "runtime-neo4j"
    assert config.google.gemini_api_key == "runtime-gemini"
    assert config.google.drive_root_folder_id == "drive-folder"
    assert config.mcp_client_id("runtime-mcp-token") == "reader"
    assert config.mcp_client_id("old-token") is None
    config.ingestion.chunk_size = 1000
    save_config(config)

    stored = path.read_text()
    assert all(value not in stored for value in ("runtime-", "old-", "mcp_clients"))
    assert load_config().ingestion.chunk_size == 1000


@pytest.mark.parametrize("problem", ["missing", "empty", "malformed"])
def test_cloud_config_fails_closed_without_runtime_secrets(runtime_config, problem):
    file, payload = runtime_config
    if problem == "missing":
        file.unlink()
    elif problem == "empty":
        payload["mcp_clients"] = {}
        file.write_text(json.dumps(payload))
    else:
        file.write_text("[not JSON")

    with pytest.raises(ValueError, match="runtime secrets"):
        load_config()


@pytest.mark.parametrize(
    ("data", "error"),
    [
        ('mcp_clients = "invalid"', "must be a table"),
        ('[mcp_clients.reader]\ntoken = ""', "non-empty token"),
        ('[mcp_clients.reader]\ntoken = "a b"', "without whitespace"),
        ('[mcp_clients.reader]\ntoken = "a"\nallowed_tools = [1]', "list of tool names"),
        ('[mcp_clients.reader]\ntoken = "a"\ndenied_tools = [1]', "list of tool names"),
        ('[mcp_clients.reader]\ntoken = "a"\nmode = "admin"', "mode must be"),
        ('[mcp_clients.reader]\ntoken = "a"\n[mcp_clients.other]\ntoken = "a"', "unique"),
    ],
)
def test_rejects_invalid_named_clients(data, error):
    load_config()
    config_path().write_text(data)

    with pytest.raises(ValueError, match=error):
        load_config()


def test_removed_git_settings_are_ignored():
    config_path().parent.mkdir(parents=True)
    config_path().write_text(
        '[security]\ngithub_token = "old"\n[ingestion]\ngit_auto_push = false\nchunk_size = 900\n'
    )

    assert load_config().ingestion.chunk_size == 900


@pytest.mark.parametrize(
    ("setting", "name"), [('bind_ip = "example.com"', "bind_ip"), ("mcp_port = 65536", "mcp_port")]
)
def test_invalid_network_values_are_rejected(setting, name):
    config_path().parent.mkdir(parents=True)
    config_path().write_text(f"[network]\n{setting}\n")

    with pytest.raises(ValueError, match=rf"network\.{name}"):
        load_config()
