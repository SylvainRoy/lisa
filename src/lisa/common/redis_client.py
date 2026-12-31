"""Redis connection, search index, state keys and capped log lists."""

import json
import os
from typing import Any

import redis
from redis.commands.search.field import NumericField, TagField, TextField, VectorField
from redis.commands.search.index_definition import IndexDefinition, IndexType
from redis.exceptions import ResponseError

from lisa.common.config import Config

CHUNK_PREFIX = "lisa:chunk:"
CHUNK_INDEX = "lisa:idx:chunks"
EMBEDDING_DIM = 3072

STATE_REDIS_LAST_COMMIT = "lisa:state:redis_last_commit"

INGESTION_LOGS_KEY = "lisa:logs:ingestion"
INGESTION_LOGS_LIMIT = 10
MCP_LOGS_KEY = "lisa:logs:mcp"
MCP_LOGS_LIMIT = 50
MCP_ACTIVITY_KEY = "lisa:mcp:last-authenticated-call"


def connect(config: Config, url: str | None = None) -> redis.Redis:
    url = url or os.environ.get("LISA_REDIS_URL") or "redis://127.0.0.1:6379"
    return redis.Redis.from_url(
        url,
        username="default",
        password=config.security.redis_auth,
        decode_responses=True,
    )


def ensure_chunk_index(client: redis.Redis, dim: int = EMBEDDING_DIM) -> None:
    """Create the full-text + vector index over chunk hashes if it does not exist."""
    schema = (
        TagField("doc_path"),
        TextField("title", weight=2.0),
        NumericField("chunk_index"),
        TextField("snippet"),
        VectorField(
            "embedding",
            "HNSW",
            {"TYPE": "FLOAT32", "DIM": dim, "DISTANCE_METRIC": "COSINE"},
        ),
    )
    definition = IndexDefinition(prefix=[CHUNK_PREFIX], index_type=IndexType.HASH)
    try:
        client.ft(CHUNK_INDEX).create_index(schema, definition=definition)
    except ResponseError as exc:
        if "Index already exists" not in str(exc):
            raise


def push_log(client: redis.Redis, key: str, entry: dict[str, Any], limit: int) -> None:
    pipe = client.pipeline()
    pipe.lpush(key, json.dumps(entry, default=str))
    pipe.ltrim(key, 0, limit - 1)
    pipe.execute()


def read_logs(client: redis.Redis, key: str, limit: int) -> list[dict[str, Any]]:
    """Return up to `limit` entries, newest first."""
    if limit <= 0:
        return []
    return [json.loads(item) for item in client.lrange(key, 0, limit - 1)]
