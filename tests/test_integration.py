"""Against real servers; skipped unless both URLs are given. Both databases are wiped."""

import asyncio
import json
import os

import pytest
import yaml
from conftest import git
from fastmcp import Client
from fastmcp.exceptions import ToolError
from test_graph_io import GRAPH

from lisa.common import redis_client
from lisa.common.neo4j_client import Neo4jClient
from lisa.ingestion import graph_io, pipeline
from lisa.mcp_server.server import create_server
from lisa.mcp_server.services import Services

REDIS_URL = os.environ.get("LISA_TEST_REDIS_URL")
NEO4J_URI = os.environ.get("LISA_TEST_NEO4J_URI")
PASSWORD = os.environ.get("LISA_TEST_DB_PASSWORD", "")

pytestmark = pytest.mark.skipif(
    not (REDIS_URL and NEO4J_URI), reason="LISA_TEST_REDIS_URL / LISA_TEST_NEO4J_URI not set"
)


def test_graph_import_export_round_trip(world):
    world.config.security.db_password = PASSWORD
    world.services.neo4j = lambda config: Neo4jClient(config, NEO4J_URI)
    with Neo4jClient(world.config, NEO4J_URI) as neo4j:
        neo4j.execute("MATCH (n) DETACH DELETE n")
    (world.markdown / "loan.md").write_text("The bank lends.")
    git(world.markdown, "add", "-A")
    git(world.markdown, "commit", "-q", "-m", "loan")
    head = git(world.markdown, "rev-parse", "HEAD").strip()

    for _ in range(2):  # importing twice duplicates nothing
        result = graph_io.import_graph(GRAPH, True, world.services)
        assert result["warnings"] == []
        assert result["documents_matched_to_markdown"] == 1
        assert result["marked_commit"] == head
    exported, warnings = graph_io.export_graph(world.services)
    assert warnings == []
    assert yaml.safe_load(exported) == yaml.safe_load(GRAPH)

    # Nothing is left to extract, and imported relationships are permanent.
    check = pipeline.check(world.services)
    assert check["graph"] == {"updated": [], "removed": []}
    with Neo4jClient(world.config, NEO4J_URI) as neo4j:
        assert neo4j.get_last_commit() == head
        assert neo4j.execute(
            "MATCH (:Entity)-[r]->(:Entity) RETURN count(r) AS total, count(r.sources) AS sourced"
        ).records == [{"total": 4, "sourced": 0}]
        neo4j.execute("MATCH (n) DETACH DELETE n")
    graph_io.import_graph(exported, False, world.services)
    with Neo4jClient(world.config, NEO4J_URI) as neo4j:
        assert neo4j.get_last_commit() is None
    assert graph_io.export_graph(world.services) == (exported, [])

    # Extracting the matched document later does not rename it.
    pipeline.run_ingestion("test", world.services)
    with Neo4jClient(world.config, NEO4J_URI) as neo4j:
        assert neo4j.execute("MATCH (d:Document {path: 'loan.md'}) RETURN d.id AS id").records == [
            {"id": "life:document/loan"}
        ]


def test_ingest_rerun_and_delete(world):
    world.config.security.db_password = PASSWORD
    redis = redis_client.connect(world.config, REDIS_URL)
    redis.flushall()
    with Neo4jClient(world.config, NEO4J_URI) as neo4j:
        neo4j.execute("MATCH (n) DETACH DELETE n")
    world.services.redis = lambda config: redis
    world.services.neo4j = lambda config: Neo4jClient(config, NEO4J_URI)

    def extract(system, prompt):
        return json.dumps(
            {
                "document": {"document_type": "letter"},
                "entities": [
                    {
                        "class": "Contract",
                        "id": "life:contract/loan",
                        "quote": "alpha",
                        "properties": {
                            "name": "Loan",
                            "history": [{"amount": 1, "currency": "EUR"}],
                            "parties": [
                                {"party": "life:organization/bank", "role": "lender"},
                                {"party": "life:organization/bank", "role": "borrower"},
                            ],
                        },
                    },
                    {"class": "Organization", "id": "life:organization/bank"},
                ],
            }
        )

    world.gemini.generate_json = extract
    world.drive.add("a", "a.pdf", "alpha")
    world.drive.add("b", "b.pdf", "beta")

    def graph():
        with Neo4jClient(world.config, NEO4J_URI) as neo4j:
            return neo4j.execute(
                "MATCH (c:Contract:Entity {id: 'life:contract/loan'}) "
                "OPTIONAL MATCH (c)-[s:SUPPORTED_BY]->(d:Document) "
                "WITH c, collect(d.path) AS documents "
                "OPTIONAL MATCH (c)-[p:PARTIES]->(:Organization) "
                "RETURN size(c.history) AS history, documents, "
                "collect([p.role, size(p.sources)]) AS parties"
            ).records[0]

    for _ in range(2):
        report = pipeline.run_ingestion("test", world.services)
        assert report["status"] == "success", report["errors"]
        state = graph()
        assert state["history"] == 1
        assert sorted(state["documents"]) == ["a.md", "b.md"]
        assert sorted(state["parties"]) == [["borrower", 2], ["lender", 2]]
        # Forget the commit, as after a history rewrite: nothing must be duplicated.
        redis.delete(redis_client.STATE_REDIS_LAST_COMMIT)

    found = redis.ft(redis_client.CHUNK_INDEX).search("alpha")
    assert [d.doc_path for d in found.docs] == ["a.md"]

    del world.drive.files["a"]
    assert pipeline.run_ingestion("test", world.services)["status"] == "success"
    assert graph()["documents"] == ["b.md"]
    assert sorted(graph()["parties"]) == [["borrower", 1], ["lender", 1]]
    assert redis.ft(redis_client.CHUNK_INDEX).search("alpha").total == 0

    # A relationship written through query_graph survives the document that also states it.
    with Neo4jClient(world.config, NEO4J_URI) as neo4j:
        neo4j.execute(
            "MATCH (c:Entity {id: 'life:contract/loan'})-[p:PARTIES {role: 'lender'}]->() "
            "REMOVE p.sources"
        )
    redis.delete(redis_client.STATE_REDIS_LAST_COMMIT)

    del world.drive.files["b"]
    world.drive.add("c", "c.zip", "zip", mime_type="application/zip")
    assert pipeline.run_ingestion("test", world.services)["status"] == "success"
    assert graph() == {"history": 1, "documents": [], "parties": [["lender", None]]}

    async def tools():
        async with Client(create_server(services)) as client:
            assert (await client.call_tool("search_fulltext", {"query": "beta"})).data == []
            world.drive.add("d", "d.pdf", "gamma delta")
            assert pipeline.run_ingestion("test", world.services)["status"] == "success"
            for tool in ("search_fulltext", "search_vector"):
                [hit] = (
                    await client.call_tool(tool, {"query": "gamma, delta!"})
                ).structured_content["result"]
                assert hit["doc_path"] == "d.md" and hit["snippet"] == "# Scan\ngamma delta"
            written = await client.call_tool(
                "query_graph",
                {"cypher": "CREATE (n:Entity {id: 'life:x/y', at: datetime()}) RETURN n"},
            )
            assert written.structured_content["counters"]["nodes_created"] == 1
            assert written.structured_content["records"][0]["n"]["at"].startswith("20")
            with pytest.raises(ToolError, match="SyntaxError"):
                await client.call_tool("query_graph", {"cypher": "MATCH oops"})

    services = Services(
        load_config=lambda: world.config,
        redis=lambda config: redis,
        neo4j=lambda config: Neo4jClient(config, NEO4J_URI),
        gemini=lambda config: world.gemini,
    )
    asyncio.run(tools())
    assert pipeline.check(world.services)["errors"] == []
