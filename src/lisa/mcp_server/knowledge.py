"""Retrieval tools over the markdown repository, the Redis index and the graph."""

import hashlib
import re
from array import array
from pathlib import Path
from typing import Annotated, Any

from fastmcp import FastMCP
from fastmcp.exceptions import ToolError
from fastmcp.server.dependencies import get_access_token
from pydantic import Field
from redis.commands.search.query import Query
from redis.exceptions import ResponseError

from lisa.common import git_utils, redis_client
from lisa.common.config import markdown_dir, ontology_dir
from lisa.ingestion.document_update import DocumentUpdate
from lisa.ingestion.ontology import Ontology
from lisa.mcp_server.ingestion import call_worker
from lisa.mcp_server.services import Services

TopK = Annotated[int, Field(ge=1, le=100)]
RETURN_FIELDS = ("doc_path", "source_url", "title", "chunk_index", "snippet")

GRAPH_CONVENTIONS = """\
## How the graph is stored
- Every entity has the label `Entity`, its class and parent classes, and a unique `id`
  (life:<kind>/<slug>). MERGE on (:Entity {id}) and then SET the class labels.
- A reference slot is a relationship named after the slot in upper case
  (e.g. employer -> [:EMPLOYER]). Contract parties are [:PARTIES {role}].
- Value objects are prefixed properties (gross_pay_amount, gross_pay_currency); lists of
  value objects are lists of JSON strings.
- Provenance: (entity)-[:SUPPORTED_BY {excerpt, confidence, verified}]->(:Document {path}),
  where `path` can be passed to read_document.
- Relationships written by ingestion list their documents in `sources`. Do not set
  `sources` on your own relationships, so that ingestion never removes them.
"""


def _execute_search(services: Services, query: Query, params: dict | None = None) -> list[Any]:
    client = services.redis(services.load_config())
    try:
        return client.ft(redis_client.CHUNK_INDEX).search(query, query_params=params).docs
    except ResponseError as exc:
        message = str(exc).lower()
        if "no such index" in message or "unknown index" in message:
            return []
        raise


def _chunk(document: Any, score: float) -> dict[str, Any]:
    result = {name: getattr(document, name, "") for name in RETURN_FIELDS}
    result["chunk_index"] = int(result["chunk_index"] or 0)
    # Indexing pads newlines so that RediSearch splits the words.
    result["snippet"] = result["snippet"].replace(" \n ", "\n")
    return {**result, "score": score}


def document_path(doc_path: str) -> Path:
    """Resolve `doc_path` inside the markdown repository, refusing anything else."""
    root = markdown_dir().resolve()
    try:
        path = (root / doc_path).resolve()
        relative = path.relative_to(root)
    except (ValueError, OSError, RuntimeError) as exc:
        raise ToolError(f"Invalid document path: {doc_path!r}") from exc
    if path.suffix.lower() != ".md" or any(p.startswith(".") for p in relative.parts):
        raise ToolError(f"Invalid document path: {doc_path!r}")
    if not path.is_file():
        raise ToolError(f"No such document: {doc_path!r}")
    return path


def _jsonable(value: Any) -> Any:
    if value is None or isinstance(value, (bool, int, float, str)):
        return value
    if isinstance(value, dict):
        return {key: _jsonable(item) for key, item in value.items()}
    if hasattr(value, "iso_format"):  # neo4j temporal types
        return value.iso_format()
    if isinstance(value, (list, tuple)):
        return [_jsonable(item) for item in value]
    return str(value)


def register(mcp: FastMCP, services: Services, legacy_token: str) -> None:
    @mcp.tool
    def search_vector(query: str, top_k: TopK = 10) -> list[dict[str, Any]]:
        """Semantic search over the documents. Returns ranked chunks (higher score is closer)."""
        config = services.load_config()
        [vector] = services.gemini(config).embed(
            [query], dim=redis_client.EMBEDDING_DIM, task_type="RETRIEVAL_QUERY"
        )
        search = (
            Query(f"*=>[KNN {top_k} @embedding $vector AS distance]")
            .sort_by("distance")
            .return_fields(*RETURN_FIELDS, "distance")
            .paging(0, top_k)
            .dialect(2)
        )
        documents = _execute_search(services, search, {"vector": array("f", vector).tobytes()})
        return [_chunk(d, round(1 - float(d.distance), 4)) for d in documents]

    @mcp.tool
    def search_fulltext(query: str, top_k: TopK = 10) -> list[dict[str, Any]]:
        """Keyword (BM25) search over the documents. All the words must match."""
        words = re.findall(r"\w+", query)
        if not words:
            raise ToolError("The query has no searchable word")
        search = (
            Query(" ".join(words))
            .scorer("BM25")
            .with_scores()
            .return_fields(*RETURN_FIELDS)
            .paging(0, top_k)
            .dialect(2)
        )
        return [_chunk(d, float(d.score)) for d in _execute_search(services, search)]

    @mcp.tool
    def read_document(doc_path: str) -> dict[str, str]:
        """Full Markdown and its SHA-256, by the `doc_path` returned by the searches."""
        data = document_path(doc_path).read_bytes()
        return {
            "content": data.decode("utf-8", errors="replace"),
            "sha256": hashlib.sha256(data).hexdigest(),
        }

    @mcp.tool
    def update_document(
        doc_path: str,
        expected_sha: str,
        content: str | None = None,
        old_text: str | None = None,
        new_text: str | None = None,
        reason: str | None = None,
    ) -> dict[str, Any]:
        """Correct existing Markdown. Use read_document's sha256 and follow ingestion_status."""
        access = get_access_token()
        token = access.token if access else legacy_token
        if not token:
            raise ToolError("Document updates require a configured MCP bearer token")
        update = DocumentUpdate(
            doc_path=doc_path,
            expected_sha=expected_sha,
            content=content,
            old_text=old_text,
            new_text=new_text,
            reason=reason,
        )
        try:
            update.prepare(markdown_dir())
        except (ValueError, git_utils.GitError, OSError) as exc:
            raise ToolError(str(exc)) from exc
        return call_worker(
            services, "POST", "/update-document",
            headers={"Authorization": f"Bearer {token}"},
            json=update.model_dump(),
        )

    @mcp.tool
    def query_graph(cypher: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
        """Run a read-write Cypher statement on the knowledge graph. Call get_ontology first.

        Returns the records and the counters of what was created, updated or deleted.
        """
        with services.neo4j(services.load_config()) as neo4j:
            result = neo4j.execute(cypher, params or {})
        return {"records": _jsonable(result.records), "counters": result.counters}

    @mcp.tool
    def get_ontology(full: bool = False) -> str:
        """Classes, properties, id format and storage conventions of the knowledge graph.

        Set `full` to get the whole LinkML YAML.
        """
        path = ontology_dir() / services.load_config().ingestion.ontology_file
        if not path.is_file():
            raise ToolError(f"Ontology file not found: {path}")
        if full:
            return path.read_text(encoding="utf-8")
        return (
            f"{GRAPH_CONVENTIONS}\nOntology (name*:type = required, [] = list, ->X = id of an X):"
            f"\n{Ontology(path).prompt()}"
        )
