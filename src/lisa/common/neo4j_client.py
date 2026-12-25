"""Neo4j driver wrapper: Cypher execution and ingestion state."""

import os
from dataclasses import dataclass
from typing import Any

import neo4j

from lisa.common.config import Config

NEO4J_USER = "neo4j"
STATE_ID = "ingestion"


@dataclass
class CypherResult:
    records: list[dict[str, Any]]
    counters: dict[str, int]


class Neo4jClient:
    def __init__(
        self, config: Config, uri: str | None = None, driver: neo4j.Driver | None = None
    ) -> None:
        uri = uri or os.environ.get("LISA_NEO4J_URI") or "bolt://127.0.0.1:7687"
        self._driver = driver or neo4j.GraphDatabase.driver(
            uri, auth=(NEO4J_USER, config.security.db_password)
        )

    def __enter__(self) -> "Neo4jClient":
        return self

    def __exit__(self, *exc_info: object) -> None:
        self.close()

    def close(self) -> None:
        self._driver.close()

    def verify(self) -> None:
        self._driver.verify_connectivity()

    def execute(self, cypher: str, params: dict[str, Any] | None = None) -> CypherResult:
        """Run a read-write query; counters only lists the non-zero update counts."""
        records, summary, _ = self._driver.execute_query(cypher, parameters_=params or {})
        counters = {
            name: value
            for name, value in vars(summary.counters).items()
            if not name.startswith("_") and type(value) is int and value
        }
        return CypherResult([record.data() for record in records], counters)

    def execute_batch(self, statements: list[tuple[str, dict[str, Any]]]) -> None:
        """Run several write statements in one transaction."""

        def work(tx: neo4j.ManagedTransaction) -> None:
            for cypher, params in statements:
                tx.run(cypher, params).consume()

        with self._driver.session() as session:
            session.execute_write(work)

    def get_last_commit(self) -> str | None:
        result = self.execute(
            "MATCH (s:LisaState {id: $id}) RETURN s.last_commit AS last_commit", {"id": STATE_ID}
        )
        return result.records[0]["last_commit"] if result.records else None

    def set_last_commit(self, commit: str) -> None:
        self.execute(
            "MERGE (s:LisaState {id: $id}) SET s.last_commit = $commit",
            {"id": STATE_ID, "commit": commit},
        )
