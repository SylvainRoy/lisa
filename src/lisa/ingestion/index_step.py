"""Step 2: chunk, embed and index the markdown documents in Redis."""

import hashlib
import json
import re
from array import array
from collections.abc import Callable
from pathlib import Path, PurePosixPath

import redis

from lisa.common import redis_client
from lisa.common.config import Config
from lisa.common.gemini import Gemini
from lisa.common.paths import nfc
from lisa.ingestion.changes import pending_work, read_document, source_urls
from lisa.ingestion.chunker import chunk_markdown

# Hash of indexed document path -> signature, so that an interrupted run resumes.
STATE_DOCS = "lisa:state:redis_docs"
STATE_PENDING = "lisa:state:redis_pending"
# RediSearch does not split words on newlines.
_NEWLINES_RE = re.compile(r"[\r\n]+")


def doc_hash(path: str) -> str:
    return hashlib.sha256(path.encode("utf-8", "surrogateescape")).hexdigest()[:24]


def _delete_chunks(client: redis.Redis, path: str) -> None:
    keys = list(client.scan_iter(f"{redis_client.CHUNK_PREFIX}{doc_hash(path)}:*", count=1000))
    if keys:
        client.delete(*keys)
    client.hdel(STATE_DOCS, path)


def _title(text: str, path: str) -> str:
    for line in text.splitlines():
        if line.startswith("# ") and line[2:].strip():
            return line[2:].strip()
    return PurePosixPath(path).stem


def index_documents(
    repo: Path,
    head: str,
    client: redis.Redis,
    gemini: Gemini,
    config: Config,
    progress: Callable[[str], None],
) -> tuple[dict[str, int], dict[str, str]]:
    """Return (counts, failures)."""
    redis_client.ensure_chunk_index(client)
    indexed = client.hgetall(STATE_DOCS)
    work = pending_work(
        repo,
        head,
        client.get(redis_client.STATE_REDIS_LAST_COMMIT),
        indexed,
        client.smembers(STATE_PENDING),
    )
    counts = {"indexed": 0, "deindexed": 0, "chunks": 0}
    for path in work.removed:
        progress(f"removing {path} from Redis")
        _delete_chunks(client, path)
        client.srem(STATE_PENDING, path)
        counts["deindexed"] += 1

    urls = source_urls(repo)
    settings = config.ingestion
    failed: dict[str, str] = {}
    for number, path in enumerate(work.updated, 1):
        try:
            text, sha = read_document(repo, path)
            url = urls.get(nfc(path), "")
            signature = json.dumps(
                [
                    sha,
                    url,
                    settings.chunk_size,
                    settings.chunk_overlap,
                    config.models.embedding_model,
                ]
            )
            if indexed.get(path) != signature:
                progress(f"indexing {path}")
                title = _title(text, path)
                chunks = chunk_markdown(text, settings.chunk_size, settings.chunk_overlap)
                vectors = gemini.embed(
                    [f"{title}\n\n{chunk}" for chunk in chunks], dim=redis_client.EMBEDDING_DIM
                )
                _delete_chunks(client, path)
                pipe = client.pipeline()
                for index, (chunk, vector) in enumerate(zip(chunks, vectors, strict=True)):
                    pipe.hset(
                        f"{redis_client.CHUNK_PREFIX}{doc_hash(path)}:{index}",
                        mapping={
                            "doc_path": path,
                            "source_url": url,
                            "title": title,
                            "chunk_index": index,
                            "snippet": _NEWLINES_RE.sub(" \n ", chunk),
                            "embedding": array("f", vector).tobytes(),
                        },
                    )
                pipe.hset(STATE_DOCS, path, signature)
                pipe.execute()
                counts["indexed"] += 1
                counts["chunks"] += len(chunks)
                progress(f"[{number}/{len(work.updated)}] indexed {path} ({len(chunks)} chunks)")
            client.srem(STATE_PENDING, path)
        except Exception as exc:
            failed[path] = str(exc)
            client.sadd(STATE_PENDING, path)
            progress(f"[{number}/{len(work.updated)}] FAILED to index {path}: {exc}")
    client.set(redis_client.STATE_REDIS_LAST_COMMIT, head)
    return counts, failed
