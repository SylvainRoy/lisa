"""Central configuration stored in $LISA_DATA_DIR/config/config.toml."""

import hmac
import json
import os
import re
import secrets
import tempfile
from dataclasses import asdict, dataclass, field, fields
from ipaddress import ip_address
from pathlib import Path
from urllib.parse import urlsplit

import tomlkit

CONFIG_FILE = "config.toml"
RUNTIME_FIELDS = {
    "security": ("redis_password", "neo4j_password"),
    "google": ("gemini_api_key", "oauth_client_id", "oauth_client_secret"),
}
RUNTIME_DISABLED_SECURITY = ("db_password", "mcp_bearer_token", "mcp_token")


def runtime_config_path() -> Path | None:
    path = os.getenv("LISA_RUNTIME_CONFIG")
    return Path(path) if path else None

HEADER = (
    "Lisa configuration, auto-generated on first start. Contains secrets.",
    "Neo4j keeps the password it was first started with: changing it later",
    "requires changing it in Neo4j too.",
)


@dataclass
class SecurityConfig:
    db_password: str = ""
    mcp_bearer_token: str = ""
    redis_password: str = ""
    neo4j_password: str = ""

    @property
    def redis_auth(self) -> str:
        return self.redis_password or self.db_password

    @property
    def neo4j_auth(self) -> str:
        return self.neo4j_password or self.db_password


READONLY_TOOLS = frozenset({
    "search_vector", "search_fulltext", "read_document", "get_ontology",
    "gmail_search", "gmail_read", "gmail_read_attachment", "gmail_get_attachment",
    "contacts_search", "calendar_list_events", "drive_list_files", "drive_get_file",
    "drive_read_file", "ingestion_status",
})


@dataclass
class MCPClientConfig:
    token: str = field(repr=False)
    allowed_tools: list[str] | None = None
    mode: str | None = None
    denied_tools: list[str] = field(default_factory=list)

    def allows(self, tool: str) -> bool:
        if tool in self.denied_tools:
            return False
        if self.mode == "full" or tool in (self.allowed_tools or ()):
            return True
        return (self.mode == "readonly" or self.allowed_tools is None) and tool in READONLY_TOOLS


@dataclass
class GoogleConfig:
    oauth_client_id: str = ""
    oauth_client_secret: str = ""
    drive_root_folder_id: str = ""
    gemini_api_key: str = ""


# No longer served to new Gemini API users, but written into earlier config files.
RETIRED_MODELS = {"gemini-2.5-flash"}


@dataclass
class ModelsConfig:
    ocr_model: str = "gemini-3.5-flash-lite"
    embedding_model: str = "gemini-embedding-001"
    extraction_model: str = "gemini-3.5-flash-lite"


@dataclass
class IngestionConfig:
    chunk_size: int = 2000
    chunk_overlap: int = 200
    ontology_file: str = "personal_life.yaml"
    enable_neo4j: bool = True


@dataclass
class UrlsConfig:
    web_ui_url: str = "http://127.0.0.1:8080"
    neo4j_browser_url: str = "http://127.0.0.1:7474"
    redis_ui_url: str = "http://127.0.0.1:8001"


@dataclass
class NetworkConfig:
    bind_ip: str = "127.0.0.1"
    mcp_port: int = 8000
    web_port: int = 8080
    redis_ui_port: int = 8001
    neo4j_http_port: int = 7474
    neo4j_bolt_port: int = 7687

    def errors(self) -> list[str]:
        errors = []
        try:
            ip_address(self.bind_ip)
            if "%" in self.bind_ip:
                raise ValueError
        except ValueError:
            errors.append("network.bind_ip must be an IPv4 or IPv6 address")
        for item in fields(self):
            if item.name != "bind_ip" and not 1 <= getattr(self, item.name) <= 65535:
                errors.append(f"network.{item.name} must be between 1 and 65535")
        return errors


@dataclass
class Config:
    security: SecurityConfig = field(default_factory=SecurityConfig)
    google: GoogleConfig = field(default_factory=GoogleConfig)
    models: ModelsConfig = field(default_factory=ModelsConfig)
    ingestion: IngestionConfig = field(default_factory=IngestionConfig)
    urls: UrlsConfig = field(default_factory=UrlsConfig)
    network: NetworkConfig = field(default_factory=NetworkConfig)
    mcp_clients: dict[str, MCPClientConfig] = field(default_factory=dict)

    def mcp_client_id(self, token: str) -> str | None:
        if not token:
            return None
        supplied = token.encode()
        if self.mcp_clients:
            matched = None
            for name, client in self.mcp_clients.items():
                if hmac.compare_digest(supplied, client.token.encode()):
                    matched = name
            return matched
        if hmac.compare_digest(supplied, self.security.mcp_bearer_token.encode()):
            return "legacy-local"
        return None

    def allows_mcp_tool(self, client_id: str | None, tool: str) -> bool:
        if self.mcp_clients:
            client = self.mcp_clients.get(client_id) if client_id is not None else None
            return client is not None and client.allows(tool)
        if tool == "update_document":
            return client_id == "legacy-local"
        return True

    def network_hosts(self) -> set[str]:
        hosts = set()
        bind_ip = (os.getenv("LISA_BIND_IP") or self.network.bind_ip).strip("[]")
        ip = ip_address(bind_ip)
        if not ip.is_unspecified:
            hosts.update((bind_ip.lower(), str(ip)))
        if hostname := urlsplit(self.urls.web_ui_url).hostname:
            hosts.add(hostname)
        return hosts


def data_dir() -> Path:
    return Path(os.environ.get("LISA_DATA_DIR") or "lisa-data")


def config_dir() -> Path:
    return data_dir() / "config"


def markdown_dir() -> Path:
    return data_dir() / "markdown"


def ontology_dir() -> Path:
    return data_dir() / "ontology"


def config_path() -> Path:
    return config_dir() / CONFIG_FILE


def ingestion_url() -> str:
    return os.environ.get("LISA_INGESTION_URL", "http://127.0.0.1:8081")


def write_private(path: Path, content: str, *, overwrite: bool = True) -> None:
    """Atomically write an owner-only file. With overwrite=False an existing file wins."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(content)
        if overwrite:
            os.replace(tmp, path)
        else:
            try:
                os.link(tmp, path)
            except FileExistsError:
                pass
    finally:
        Path(tmp).unlink(missing_ok=True)


def _new_password() -> str:
    # Hex only: the value is passed through shell commands and NEO4J_AUTH (user/password).
    return secrets.token_hex(24)


def _default_document() -> tomlkit.TOMLDocument:
    config = Config()
    if runtime_config_path() is None:
        config.security.db_password = _new_password()
        config.security.redis_password = _new_password()
        config.security.neo4j_password = _new_password()
    document = tomlkit.document()
    for line in HEADER:
        document.add(tomlkit.comment(line))
    for section, values in asdict(config).items():
        if section != "mcp_clients":
            if runtime_config_path() is not None:
                for key in _runtime_fields(section):
                    values.pop(key, None)
            document.add(section, values)
    return document


def _parse_mcp_clients(section: object) -> dict[str, MCPClientConfig]:
    if not isinstance(section, dict):
        raise ValueError("[mcp_clients] must be a table")
    clients = {}
    tokens = set()
    for name, values in section.items():
        if not re.fullmatch(r"[A-Za-z0-9_.-]+", name) or not isinstance(values, dict):
            raise ValueError("Each MCP client must have a named configuration table")
        token = values.get("token")
        if not isinstance(token, str) or not token or any(c.isspace() for c in token):
            raise ValueError(f"MCP client {name} requires a non-empty token without whitespace")
        if token in tokens:
            raise ValueError("MCP client tokens must be unique")
        tokens.add(token)
        mode = values.get("mode")
        if "mode" in values and mode not in ("readonly", "full"):
            raise ValueError(f'MCP client {name}: mode must be "readonly" or "full"')
        for key in ("allowed_tools", "denied_tools"):
            if key in values and (
                not isinstance(values[key], list)
                or not all(isinstance(tool, str) and tool for tool in values[key])
            ):
                raise ValueError(f"MCP client {name}: {key} must be a list of tool names")
        clients[name] = MCPClientConfig(
            token, values.get("allowed_tools"), mode, values.get("denied_tools", [])
        )
    return clients


def _parse(data: dict) -> Config:
    config = Config()
    for section_field in fields(Config):
        if section_field.name == "mcp_clients":
            continue
        section = getattr(config, section_field.name)
        values = data.get(section_field.name, {})
        for item in fields(section):
            if item.name not in values:
                continue
            value = values[item.name]
            expected = type(getattr(section, item.name))
            if type(value) is not expected:
                raise ValueError(
                    f"[{section_field.name}] {item.name} must be of type {expected.__name__}"
                )
            setattr(section, item.name, value)
    legacy = data.get("security", {})
    if "mcp_bearer_token" not in legacy and "mcp_token" in legacy:
        if not isinstance(legacy["mcp_token"], str):
            raise ValueError("[security] mcp_token must be of type str")
        config.security.mcp_bearer_token = legacy["mcp_token"]
    config.mcp_clients = _parse_mcp_clients(data.get("mcp_clients", {}))
    if errors := config.network.errors():
        raise ValueError("; ".join(errors))
    for name in ("ocr_model", "extraction_model"):
        if getattr(config.models, name) in RETIRED_MODELS:
            setattr(config.models, name, getattr(ModelsConfig(), name))
    return config


def _runtime_fields(section: str) -> tuple[str, ...]:
    return RUNTIME_FIELDS.get(section, ()) + (
        RUNTIME_DISABLED_SECURITY if section == "security" else ()
    )


def _apply_runtime(data: dict, path: Path) -> None:
    try:
        runtime = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise ValueError("Cannot read Lisa runtime secrets") from exc
    if not isinstance(runtime, dict):
        raise ValueError("Lisa runtime secrets must be a JSON object")
    for section, keys in RUNTIME_FIELDS.items():
        values = runtime.get(section)
        if not isinstance(values, dict) or any(
            not isinstance(values.get(key), str) or not values[key] for key in keys
        ):
            raise ValueError(f"Lisa runtime secrets are missing required {section} values")
        target = data.setdefault(section, {})
        for key in _runtime_fields(section):
            target.pop(key, None)
        target.update((key, values[key]) for key in keys)
    clients = runtime.get("mcp_clients")
    if not isinstance(clients, dict) or not clients:
        raise ValueError("Lisa runtime secrets require at least one named MCP client")
    data["mcp_clients"] = clients


def load_config(path: Path | None = None) -> Config:
    """Read the configuration, generating the file and db_password if missing."""
    path = path or config_path()
    if not path.exists():
        write_private(path, tomlkit.dumps(_default_document()), overwrite=False)
    data = tomlkit.parse(path.read_text(encoding="utf-8")).unwrap()
    runtime = runtime_config_path()
    if runtime is not None:
        _apply_runtime(data, runtime)
    config = _parse(data)
    if runtime is None and not config.security.db_password:
        config.security.db_password = _new_password()
        save_config(config, path)
    return config


def save_config(config: Config, path: Path | None = None) -> None:
    """Write the configuration, keeping comments and unknown keys of the existing file."""
    path = path or config_path()
    if path.exists():
        document = tomlkit.parse(path.read_text(encoding="utf-8"))
    else:
        document = _default_document()
    runtime = runtime_config_path() is not None
    for section, values in asdict(config).items():
        if section == "mcp_clients":
            continue
        if section not in document:
            document.add(section, tomlkit.table())
        for key, value in values.items():
            if not runtime or key not in _runtime_fields(section):
                document[section][key] = value
        if runtime:
            for key in _runtime_fields(section):
                document[section].pop(key, None)
    if runtime:
        document.pop("mcp_clients", None)
    elif config.mcp_clients or "mcp_clients" in document:
        if "mcp_clients" not in document:
            document.add("mcp_clients", tomlkit.table())
        clients = document["mcp_clients"]
        for name in list(clients):
            if name not in config.mcp_clients:
                del clients[name]
        for name, client in config.mcp_clients.items():
            if name not in clients:
                clients.add(name, tomlkit.table())
            for key, value in asdict(client).items():
                if value is None or (key == "denied_tools" and not value):
                    clients[name].pop(key, None)
                else:
                    clients[name][key] = value
    write_private(path, tomlkit.dumps(document))
