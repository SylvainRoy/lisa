"""Central configuration stored in $LISA_DATA_DIR/config/config.toml."""

import os
import secrets
import tempfile
from dataclasses import asdict, dataclass, field, fields
from ipaddress import ip_address
from pathlib import Path
from urllib.parse import urlsplit

import tomlkit

CONFIG_FILE = "config.toml"

HEADER = (
    "Lisa configuration, auto-generated on first start. Contains secrets.",
    "Neo4j keeps the db_password it was first started with: changing it later",
    "requires changing it in Neo4j too.",
)


@dataclass
class SecurityConfig:
    db_password: str = ""
    mcp_bearer_token: str = ""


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
    config.security.db_password = _new_password()
    document = tomlkit.document()
    for line in HEADER:
        document.add(tomlkit.comment(line))
    for section, values in asdict(config).items():
        document.add(section, values)
    return document


def _parse(document: tomlkit.TOMLDocument) -> Config:
    data = document.unwrap()
    config = Config()
    for section_field in fields(Config):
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
    if errors := config.network.errors():
        raise ValueError("; ".join(errors))
    for name in ("ocr_model", "extraction_model"):
        if getattr(config.models, name) in RETIRED_MODELS:
            setattr(config.models, name, getattr(ModelsConfig(), name))
    return config


def load_config(path: Path | None = None) -> Config:
    """Read the configuration, generating the file and db_password if missing."""
    path = path or config_path()
    if not path.exists():
        write_private(path, tomlkit.dumps(_default_document()), overwrite=False)
    config = _parse(tomlkit.parse(path.read_text(encoding="utf-8")))
    if not config.security.db_password:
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
    for section, values in asdict(config).items():
        if section not in document:
            document.add(section, tomlkit.table())
        for key, value in values.items():
            document[section][key] = value
    write_private(path, tomlkit.dumps(document))
