"""External systems used by the tools, replaceable in tests."""

from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

import requests
from google.auth.transport.requests import AuthorizedSession
from redis import Redis

from lisa.common import redis_client
from lisa.common.config import Config, ingestion_url, load_config
from lisa.common.gemini import Gemini
from lisa.common.google_auth import load_credentials
from lisa.common.neo4j_client import Neo4jClient


def _google_session(config: Config) -> AuthorizedSession:
    return AuthorizedSession(load_credentials(config))


@dataclass
class Services:
    load_config: Callable[[], Config] = load_config
    redis: Callable[[Config], Redis] = redis_client.connect
    neo4j: Callable[[Config], Neo4jClient] = Neo4jClient
    gemini: Callable[[Config], Gemini] = Gemini
    google: Callable[[Config], Any] = _google_session
    http: Any = requests
    ingestion_url: str = field(default_factory=ingestion_url)
