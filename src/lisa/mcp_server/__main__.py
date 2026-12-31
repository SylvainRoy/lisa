"""`python -m lisa.mcp_server`: Streamable HTTP on port 8000, path /mcp."""

import uvicorn
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import JSONResponse

from lisa.common.logging_utils import setup_logging
from lisa.mcp_server.server import create_server
from lisa.mcp_server.services import Services

PORT = 8000
ALLOWED_HOSTS = [
    "127.0.0.1", "127.0.0.1:*", "localhost", "localhost:*", "[::1]", "[::1]:*", "mcp:*",
]


def create_app(services: Services | None = None) -> Starlette:
    services = services or Services()
    config = services.load_config()
    hosts = ALLOWED_HOSTS.copy()
    for name in sorted(config.network_hosts()):
        host = f"[{name}]" if ":" in name else name
        hosts.extend((host, f"{host}:*"))
    server = create_server(services)

    @server.custom_route("/health", methods=["GET"])
    async def health(request: Request) -> JSONResponse:
        return JSONResponse({"status": "ok"})

    return server.http_app(
        path="/mcp", host_origin_protection=True, allowed_hosts=hosts,
        stateless_http=bool(config.mcp_clients),
    )


def main() -> None:
    setup_logging()
    uvicorn.run(create_app(), host="0.0.0.0", port=PORT)


if __name__ == "__main__":
    main()
