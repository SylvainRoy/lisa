from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
from redis.exceptions import ResponseError

from lisa.common import neo4j_client, redis_client
from lisa.common.config import Config
from lisa.common.neo4j_client import Neo4jClient


def make_config():
    config = Config()
    config.security.db_password = "pw"
    return config


def test_redis_connect_uses_shared_password(monkeypatch):
    monkeypatch.setenv("LISA_REDIS_URL", "redis://redis:6379")

    kwargs = redis_client.connect(make_config()).connection_pool.connection_kwargs

    assert (kwargs["host"], kwargs["username"], kwargs["password"]) == ("redis", "default", "pw")


def test_database_clients_use_independent_credentials(monkeypatch):
    monkeypatch.setenv("LISA_NEO4J_URI", "bolt://neo4j:7687")
    graph_driver = MagicMock()
    monkeypatch.setattr(neo4j_client.neo4j.GraphDatabase, "driver", graph_driver)
    config = make_config()
    config.security.redis_password = "redis-password"
    config.security.neo4j_password = "neo4j-password"

    kwargs = redis_client.connect(config).connection_pool.connection_kwargs
    assert kwargs["password"] == "redis-password"
    Neo4jClient(config)
    graph_driver.assert_called_once_with("bolt://neo4j:7687", auth=("neo4j", "neo4j-password"))


def test_ensure_chunk_index_ignores_only_existing_index():
    client = MagicMock()
    create = client.ft.return_value.create_index

    create.side_effect = ResponseError("Index already exists")
    redis_client.ensure_chunk_index(client)

    create.side_effect = ResponseError("unknown command 'FT.CREATE'")
    with pytest.raises(ResponseError):
        redis_client.ensure_chunk_index(client)


def test_push_log_trims_to_limit():
    client = MagicMock()
    pipe = client.pipeline.return_value

    redis_client.push_log(client, redis_client.MCP_LOGS_KEY, {"tool": "x"}, 50)

    pipe.lpush.assert_called_once_with("lisa:logs:mcp", '{"tool": "x"}')
    pipe.ltrim.assert_called_once_with("lisa:logs:mcp", 0, 49)


def test_read_logs():
    client = MagicMock()
    client.lrange.return_value = ['{"run": 2}', '{"run": 1}']

    assert redis_client.read_logs(client, "key", 10) == [{"run": 2}, {"run": 1}]
    client.lrange.assert_called_once_with("key", 0, 9)
    assert redis_client.read_logs(client, "key", 0) == []


def test_neo4j_execute_and_state():
    driver = MagicMock()
    record = MagicMock()
    record.data.return_value = {"last_commit": "abc"}
    counters = SimpleNamespace(nodes_created=1, nodes_deleted=0, _contains_updates=True)
    driver.execute_query.return_value = ([record], SimpleNamespace(counters=counters), [])
    client = Neo4jClient(make_config(), driver=driver)

    result = client.execute("RETURN 1", {"a": 1})

    assert result.records == [{"last_commit": "abc"}]
    assert result.counters == {"nodes_created": 1}
    assert client.get_last_commit() == "abc"
    client.set_last_commit("def")
    assert driver.execute_query.call_args.kwargs["parameters_"] == {
        "id": neo4j_client.STATE_ID,
        "commit": "def",
    }
    driver.execute_query.return_value = ([], SimpleNamespace(counters=counters), [])
    assert client.get_last_commit() is None
