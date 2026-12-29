"""Backfill Drive links without converting, embedding or extracting documents."""

import json

from redis import Redis

from lisa.common.neo4j_client import Neo4jClient
from lisa.common.paths import nfc
from lisa.common.redis_client import CHUNK_PREFIX
from lisa.ingestion.index_step import STATE_DOCS
from lisa.ingestion.manifest import ManifestEntry


def repair_graph(neo4j: Neo4jClient, sources: dict[str, ManifestEntry]) -> int:
    missing = neo4j.execute(
        "MATCH (d:Document) "
        "WHERE d.path IS NOT NULL AND (d.source_url IS NULL OR d.source_url = '') "
        "RETURN d.path AS path"
    )
    updates = []
    for record in missing.records:
        path = record["path"]
        entry = sources.get(nfc(path))
        if entry is not None:
            updates.append(
                {"path": path, "source_url": entry.source_url, "source_id": entry.drive_id}
            )
    if not updates:
        return 0
    result = neo4j.execute(
        "UNWIND $updates AS row MATCH (d:Document {path: row.path}) "
        "WHERE d.source_url IS NULL OR d.source_url = '' "
        "SET d.source_url = row.source_url, d.source_id = coalesce(row.source_id, d.source_id) "
        "RETURN count(d) AS updated",
        {"updates": updates},
    )
    return result.records[0]["updated"]


def repair_index(client: Redis, sources: dict[str, ManifestEntry]) -> tuple[int, int]:
    """Return the number of documents and chunks updated."""
    signatures = client.hgetall(STATE_DOCS)
    observed: set[str] = set()
    conflicting: set[str] = set()
    updated_docs: set[str] = set()
    updated_chunks: set[str] = set()
    with client.pipeline() as pipe:
        for key in client.scan_iter(f"{CHUNK_PREFIX}*", count=1000):
            path, url = client.hmget(key, ["doc_path", "source_url"])
            entry = sources.get(nfc(path)) if path else None
            if entry is None:
                continue
            observed.add(path)
            if url:
                if url != entry.source_url:
                    conflicting.add(path)
            elif key not in updated_chunks:
                pipe.hset(key, "source_url", entry.source_url)
                updated_docs.add(path)
                updated_chunks.add(key)

        for path in observed - conflicting:
            if path not in signatures:
                continue
            try:
                signature = json.loads(signatures[path])
            except ValueError:
                continue
            url = sources[nfc(path)].source_url
            if isinstance(signature, list) and len(signature) > 1 and signature[1] != url:
                signature[1] = url
                pipe.hset(STATE_DOCS, path, json.dumps(signature))
                updated_docs.add(path)

        if updated_docs:
            pipe.execute()
    return len(updated_docs), len(updated_chunks)
