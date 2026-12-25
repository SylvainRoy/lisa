"""`python -m lisa.mcp_server`: Streamable HTTP on port 8000, path /mcp."""

import uvicorn
from starlette.applications import Starlette

from lisa.common.logging_utils import setup_logging
from lisa.mcp_server.server import create_server
from lisa.mcp_server.services import Services

PORT = 8000
# The port is only published on the loopback interface; checking Host and Origin
# stops web pages from reaching it through DNS rebinding.
ALLOWED_HOSTS = ["127.0.0.1", "127.0.0.1:*", "localhost", "localhost:*", "mcp:*"]


def create_app(services: Services | None = None) -> Starlette:
    return create_server(services).http_app(
        path="/mcp", host_origin_protection=True, allowed_hosts=ALLOWED_HOSTS
    )


def main() -> None:
    setup_logging()
    uvicorn.run(create_app(), host="0.0.0.0", port=PORT)


if __name__ == "__main__":
    main()
