"""External systems used by the pages, replaceable in tests."""

from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

import requests
from google.oauth2.credentials import Credentials
from redis import Redis

from lisa.common import redis_client
from lisa.common.config import Config, ingestion_url, load_config
from lisa.common.google_auth import load_credentials
from lisa.common.neo4j_client import Neo4jClient


@dataclass
class Services:
    load_config: Callable[[], Config] = load_config
    redis: Callable[[Config], Redis] = redis_client.connect
    neo4j: Callable[[Config], Neo4jClient] = Neo4jClient
    google: Callable[[Config], Credentials] = load_credentials
    http: Any = requests
    ingestion_url: str = field(default_factory=ingestion_url)
