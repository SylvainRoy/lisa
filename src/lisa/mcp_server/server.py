"""The Lisa MCP server: tools, bearer authentication and execution logs."""

import asyncio
import hmac
import json
import logging
import time
from typing import Any

from fastmcp import FastMCP
from fastmcp.server.auth import AccessToken, TokenVerifier
from fastmcp.server.middleware import Middleware, MiddlewareContext

from lisa.common import redis_client
from lisa.common.logging_utils import utc_now_iso
from lisa.mcp_server import ingestion, knowledge, workspace
from lisa.mcp_server.services import Services

MAX_ARG_CHARS = 200
MAX_ERROR_CHARS = 2000

logger = logging.getLogger("lisa.mcp")


def summarize(arguments: dict[str, Any] | None) -> str:
    parts = []
    for name, value in (arguments or {}).items():
        text = json.dumps(value, ensure_ascii=False, default=str)
        if len(text) > MAX_ARG_CHARS:
            text = f"{text[:MAX_ARG_CHARS]}..."
        parts.append(f"{name}={text}")
    return ", ".join(parts)


class ExecutionLog(Middleware):
    def __init__(self, services: Services) -> None:
        self.services = services

    def _push(self, entry: dict[str, Any]) -> None:
        try:
            client = self.services.redis(self.services.load_config())
            redis_client.push_log(
                client, redis_client.MCP_LOGS_KEY, entry, redis_client.MCP_LOGS_LIMIT
            )
        except Exception as exc:  # logging must never fail a tool call
            logger.warning("Could not log the tool execution: %s", exc)

    async def on_call_tool(self, context: MiddlewareContext, call_next: Any) -> Any:
        name = context.message.name
        arguments = context.message.arguments
        if name == "update_document":
            arguments = {"doc_path": (arguments or {}).get("doc_path")}
        entry = {
            "timestamp": utc_now_iso(),
            "tool": name,
            "args_summary": summarize(arguments),
            "duration_ms": 0,
            "status": "error",
            "error": None,
        }
        started = time.monotonic()
        try:
            result = await call_next(context)
            entry["status"] = "success"
            return result
        except BaseException as exc:
            entry["error"] = (str(exc) or type(exc).__name__)[:MAX_ERROR_CHARS]
            raise
        finally:
            entry["duration_ms"] = round((time.monotonic() - started) * 1000)
            await asyncio.to_thread(self._push, entry)


class BearerToken(TokenVerifier):
    def __init__(self, token: str) -> None:
        super().__init__()
        self._token = token.encode()

    async def verify_token(self, token: str) -> AccessToken | None:
        if not hmac.compare_digest(token.encode(), self._token):
            return None
        return AccessToken(token=token, client_id="lisa", scopes=[])


def create_server(services: Services | None = None) -> FastMCP:
    services = services or Services()
    token = services.load_config().security.mcp_bearer_token
    mcp = FastMCP(
        "Lisa",
        instructions=(
            "You are Lisa, Sylvain Roy's personal assistant. Always assume that Sylvain Roy "
            "is the person interacting with you.\n\n"
            "Personal knowledge base: documents (search, then read_document), a knowledge graph "
            "(get_ontology before query_graph), Gmail, Google Contacts and Calendar.\n\n"
            "Always consolidate and save the knowledge you gain in each session with Sylvain."
        ),
        auth=BearerToken(token) if token else None,
        middleware=[ExecutionLog(services)],
    )
    knowledge.register(mcp, services, token)
    for module in (workspace, ingestion):
        module.register(mcp, services)
    return mcp
