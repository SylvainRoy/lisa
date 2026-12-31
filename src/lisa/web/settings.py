"""The configuration form: which fields it shows and how it validates them."""

import copy
import re
from collections.abc import Mapping
from dataclasses import fields
from pathlib import PurePosixPath
from typing import Any
from urllib.parse import urlsplit

from lisa.common.config import (
    RUNTIME_DISABLED_SECURITY,
    RUNTIME_FIELDS,
    Config,
    runtime_config_path,
)

SECRETS = {
    "security.db_password",
    "security.mcp_bearer_token",
    "security.redis_password",
    "security.neo4j_password",
    "google.oauth_client_secret",
    "google.gemini_api_key",
}
NOT_CLEARABLE = {"security.db_password"}
HELP = {
    "security.db_password": "Fallback for databases without a separate password.",
    "security.mcp_bearer_token": "Local use only when no named clients are configured.",
    "security.redis_password": "Defaults to db_password. Restart Lisa after a change.",
    "security.neo4j_password": "Defaults to db_password. Change it in Neo4j too, then restart.",
    "google.drive_root_folder_id": "The last part of the folder's URL in Google Drive.",
    "ingestion.enable_neo4j": "Unticked: ingestion no longer extracts documents into Neo4j.",
    "urls.web_ui_url": "Register <web_ui_url>/auth/google/callback as redirect URI in Google.",
}
# The database password goes through a shell and NEO4J_AUTH=neo4j/<password>.
_PASSWORD_RE = re.compile(r"[A-Za-z0-9_.-]{8,}")


def _runtime_managed(section: str, key: str) -> bool:
    return runtime_config_path() is not None and (
        key in RUNTIME_FIELDS.get(section, ())
        or (section == "security" and key in RUNTIME_DISABLED_SECURITY)
    )


def form_fields(config: Config) -> list[tuple[str, list[dict[str, Any]]]]:
    """Fields by section. Secret values are never included."""
    sections = []
    for section in fields(Config):
        if section.name == "mcp_clients":
            continue
        values = getattr(config, section.name)
        items = []
        for item in fields(values):
            if _runtime_managed(section.name, item.name):
                continue
            name = f"{section.name}.{item.name}"
            value = getattr(values, item.name)
            kind = "secret" if name in SECRETS else type(value).__name__
            items.append(
                {
                    "name": name,
                    "label": item.name,
                    "kind": kind,
                    "value": "" if name in SECRETS else value,
                    "is_set": bool(value),
                    "clearable": name in SECRETS - NOT_CLEARABLE and bool(value),
                    "help": (
                        "Restart Lisa with ./lisa stop and ./lisa start after changes."
                        if section.name == "network" else HELP.get(name, "")
                    ),
                }
            )
        if items:
            sections.append((section.name, items))
    return sections


def apply_form(config: Config, form: Mapping[str, str]) -> tuple[Config, list[str]]:
    """Return the edited configuration and what is wrong with it.

    A blank secret keeps the current value, unless its `clear:` box is ticked.
    Fields absent from the form are left unchanged, except unticked checkboxes.
    """
    config = copy.deepcopy(config)
    errors = []
    for section in fields(Config):
        if section.name == "mcp_clients":
            continue
        values = getattr(config, section.name)
        for item in fields(values):
            if _runtime_managed(section.name, item.name):
                continue
            name = f"{section.name}.{item.name}"
            kind = type(getattr(values, item.name))
            raw = form.get(name)
            if kind is bool:
                setattr(values, item.name, raw is not None)
                continue
            if name in SECRETS:
                if name not in NOT_CLEARABLE and form.get(f"clear:{name}"):
                    setattr(values, item.name, "")
                    continue
                if not (raw or "").strip():
                    continue
            if raw is None:
                continue
            try:
                setattr(values, item.name, kind(raw.strip()))
            except ValueError:
                errors.append(f"{name} must be a whole number")
    return config, errors + _validate(config)


def _validate(config: Config) -> list[str]:
    errors = config.network.errors()
    for name in ("db_password", "redis_password", "neo4j_password"):
        if _runtime_managed("security", name):
            continue
        password = getattr(config.security, name)
        if (password or name == "db_password") and not _PASSWORD_RE.fullmatch(password):
            errors.append(
                f"security.{name} needs at least 8 letters, digits, dots, dashes or underscores"
            )
    if config.ingestion.chunk_size <= 0:
        errors.append("ingestion.chunk_size must be positive")
    elif not 0 <= config.ingestion.chunk_overlap < config.ingestion.chunk_size:
        errors.append("ingestion.chunk_overlap must be between 0 and chunk_size")
    for name, value in vars(config.models).items():
        if not value:
            errors.append(f"models.{name} is required")
    ontology = PurePosixPath(config.ingestion.ontology_file)
    if not ontology.name or ontology.is_absolute() or ".." in ontology.parts:
        errors.append("ingestion.ontology_file must be a path inside the ontology repository")
    # These become links: only web addresses.
    for name, value in vars(config.urls).items():
        url = urlsplit(value)
        if url.scheme not in ("http", "https") or not url.hostname:
            errors.append(f"urls.{name} must be an http(s) URL")
    return errors
